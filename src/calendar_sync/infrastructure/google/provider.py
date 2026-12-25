from __future__ import annotations

import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from google.auth.exceptions import RefreshError, TransportError

from calendar_sync.application.shared.ports import Clock
from calendar_sync.application.sync.errors import ProjectionOwnershipMismatch, ProviderFailure
from calendar_sync.application.sync.provider_ports import CreatedProjection, ProviderChangeSet
from calendar_sync.domain.accounts import ProviderKind
from calendar_sync.domain.causes import Cause
from calendar_sync.domain.model import (
    CalendarEndpoint,
    CalendarEvent,
    ConnectedAccountId,
    EventProjection,
    EventRef,
    EventStatus,
    ManagedOrigin,
    OccurrenceStart,
    SyncRuleId,
    TransformationPolicy,
)
from calendar_sync.domain.providers import ProviderFailureKind
from calendar_sync.infrastructure.clock import SystemClock
from calendar_sync.infrastructure.google.causes import (
    QUOTA_REASONS,
    RATE_LIMIT_REASONS,
    UnusableAnswer,
    cause_of,
    grant_refused,
    http_reasons,
    json_answer,
    status_code,
    unanswered,
)
from calendar_sync.infrastructure.google.client import (
    EventsClient,
    EventsQuery,
    GoogleRequest,
    InstancesQuery,
    Page,
)
from calendar_sync.infrastructure.google.guide import GOOGLE
from calendar_sync.infrastructure.google.translation import (
    OPERATION_PROPERTY,
    RULE_PROPERTY,
    GoogleEventTranslationError,
    format_occurrence_start,
    projection_payload,
    to_domain_event,
)
from calendar_sync.infrastructure.provider_calls import CredentialReads, record_call
from calendar_sync.infrastructure.retry_after import retry_after_seconds


class GoogleCalendarProvider:
    """Google Calendar implementation of every application calendar role (CalendarProvider)."""

    def __init__(
        self,
        service_for: Callable[[ConnectedAccountId], EventsClient],
        clock: Clock | None = None,
        timer: Callable[[], float] = time.monotonic,
    ) -> None:
        self._service_for = service_for
        self._clock = clock or SystemClock()
        self._credentials_read = CredentialReads()
        # Seconds from an arbitrary start, for timing calls; the clock tells wall time.
        self._timer = timer

    def _service(self, account: ConnectedAccountId) -> EventsClient:
        """The account's Calendar service, built from its credentials as they are now."""
        self._credentials_read.record(account, self._clock.now())
        return self._service_for(account)

    def _call[Answer](self, operation: str, request: GoogleRequest[Answer]) -> Answer:
        """Send one Google request, tallying and logging it by its operation name alone."""
        return send(operation, request, self._timer)

    def changes(
        self,
        source: CalendarEndpoint,
        cursor: str | None,
        not_ended_before: datetime,
    ) -> ProviderChangeSet:
        parameters: EventsQuery = {
            "calendarId": source.calendar_id.value,
            "showDeleted": True,
            "singleEvents": False,
            "maxResults": 2500,
        }
        if cursor:
            parameters["syncToken"] = cursor
        else:
            parameters["timeMin"] = not_ended_before.isoformat()

        items: list[CalendarEvent] = []
        try:
            events_api = self._service(source.connected_account_id).events()
            while True:
                response = self._call("events.list", events_api.list(**parameters))
                items.extend(to_domain_event(item, source) for item in events_of(response))
                page_token = response.get("nextPageToken")
                if not page_token:
                    next_cursor = response.get("nextSyncToken")
                    if not isinstance(next_cursor, str):
                        raise ProviderFailure(
                            ProviderFailureKind.PERMANENT,
                            "Google response did not include a synchronization token",
                            provider=ProviderKind.GOOGLE,
                            provider_label=GOOGLE.calendar_name,
                        )
                    return ProviderChangeSet(tuple(items), next_cursor, complete=not cursor)
                parameters["pageToken"] = page_token
        except ProviderFailure:
            raise
        except Exception as error:
            if cursor is not None and status_code(error) == 410:
                return self.changes(source, None, not_ended_before)
            raise self._failure(error, source.connected_account_id) from error

    def get_event(self, reference: EventRef) -> CalendarEvent | None:
        try:
            payload = self._call(
                "events.get",
                self._service(reference.calendar.connected_account_id)
                .events()
                .get(
                    calendarId=reference.calendar.calendar_id.value,
                    eventId=reference.event_id.value,
                ),
            )
            return to_domain_event(payload, reference.calendar)
        except Exception as error:
            if status_code(error) == 404:
                return None
            raise self._failure(error, reference.calendar.connected_account_id) from error

    def find_projection(
        self, destination: CalendarEndpoint, operation_key: str
    ) -> CalendarEvent | None:
        """The projection one Operation Key wrote, from every page Google answers; more than one
        event carrying the key is never told apart."""
        found = self._list(
            destination,
            {
                "calendarId": destination.calendar_id.value,
                "privateExtendedProperty": f"{OPERATION_PROPERTY}={operation_key}",
                "showDeleted": False,
                "maxResults": 2,
            },
        )
        if len(found) > 1:
            raise _mismatch("Google holds more than one event for one Operation Key")
        return found[0] if found else None

    def create_projection(
        self,
        destination: CalendarEndpoint,
        source: EventRef,
        rule_id: SyncRuleId,
        projection: EventProjection,
        operation_key: str,
    ) -> CreatedProjection:
        existing = self.find_projection(destination, operation_key)
        if existing is not None:
            if not _owned(existing.managed_origin, rule_id, source):
                raise _mismatch("Google event does not carry compatible ownership metadata")
            return CreatedProjection(existing)
        try:
            payload = self._call(
                "events.insert",
                self._service(destination.connected_account_id)
                .events()
                .insert(
                    calendarId=destination.calendar_id.value,
                    body=projection_payload(projection, rule_id, source, operation_key),
                    sendUpdates="none",
                ),
            )
            return CreatedProjection(to_domain_event(payload, destination))
        except Exception as error:
            raise self._failure(error, destination.connected_account_id) from error

    def update_projection(
        self,
        destination: EventRef,
        source: EventRef,
        rule_id: SyncRuleId,
        projection: EventProjection,
        operation_key: str,
    ) -> CalendarEvent:
        existing = self.get_event(destination)
        if existing is None or not _owned(existing.managed_origin, rule_id, source):
            raise _mismatch("Google event does not carry compatible ownership metadata")
        try:
            payload = self._call(
                "events.update",
                self._service(destination.calendar.connected_account_id)
                .events()
                .update(
                    calendarId=destination.calendar.calendar_id.value,
                    eventId=destination.event_id.value,
                    body=projection_payload(projection, rule_id, source, operation_key),
                    sendUpdates="none",
                ),
            )
            return to_domain_event(payload, destination.calendar)
        except Exception as error:
            raise self._failure(
                error, destination.calendar.connected_account_id, event_scoped=True
            ) from error

    def delete_projection(
        self,
        destination: EventRef,
        source: EventRef,
        rule_id: SyncRuleId,
        # Deleting is idempotent, so it needs no Operation Key.
        operation_key: str,  # noqa: ARG002
    ) -> None:
        existing = self.get_event(destination)
        if existing is None or existing.status is EventStatus.CANCELLED:
            return
        if not _owned(existing.managed_origin, rule_id, source):
            raise _mismatch("Google event does not carry compatible ownership metadata")
        try:
            self._call(
                "events.delete",
                self._service(destination.calendar.connected_account_id)
                .events()
                .delete(
                    calendarId=destination.calendar.calendar_id.value,
                    eventId=destination.event_id.value,
                    sendUpdates="none",
                ),
            )
        except Exception as error:
            if status_code(error) not in {404, 410}:
                raise self._failure(error, destination.calendar.connected_account_id) from error

    def list_events(
        self, calendar: CalendarEndpoint, not_ended_before: datetime
    ) -> Sequence[CalendarEvent]:
        return self._list(
            calendar,
            {
                "calendarId": calendar.calendar_id.value,
                "showDeleted": True,
                "singleEvents": False,
                "timeMin": not_ended_before.isoformat(),
                "maxResults": 2500,
            },
        )

    def managed_events(
        self, destination: CalendarEndpoint, rule_id: SyncRuleId, not_ended_before: datetime
    ) -> Sequence[CalendarEvent]:
        return self._list(
            destination,
            {
                "calendarId": destination.calendar_id.value,
                "privateExtendedProperty": f"{RULE_PROPERTY}={rule_id.value}",
                "showDeleted": False,
                "singleEvents": False,
                "timeMin": not_ended_before.isoformat(),
                "maxResults": 2500,
            },
        )

    def _list(self, calendar: CalendarEndpoint, parameters: EventsQuery) -> Sequence[CalendarEvent]:
        """Every page of one events.list request, without asking for a synchronization token."""
        try:
            events_api = self._service(calendar.connected_account_id).events()
            items: list[CalendarEvent] = []
            while True:
                response = self._call("events.list", events_api.list(**parameters))
                items.extend(to_domain_event(item, calendar) for item in events_of(response))
                page_token = response.get("nextPageToken")
                if not page_token:
                    return tuple(items)
                parameters["pageToken"] = page_token
        except Exception as error:
            raise self._failure(error, calendar.connected_account_id) from error

    def get_occurrence(
        self, series: EventRef, original_start: OccurrenceStart
    ) -> CalendarEvent | None:
        # No maxResults: Google pages before it filters by originalStart, so a one-result page
        # comes back empty for an occurrence that was moved and absence would be reported.
        parameters: InstancesQuery = {
            "calendarId": series.calendar.calendar_id.value,
            "eventId": series.event_id.value,
            "originalStart": format_occurrence_start(original_start),
            "showDeleted": True,
        }
        try:
            events_api = self._service(series.calendar.connected_account_id).events()
            for _ in range(OCCURRENCE_PAGE_LIMIT):
                response = self._call("events.instances", events_api.instances(**parameters))
                for item in events_of(response):
                    candidate = to_domain_event(item, series.calendar)
                    # Never trust a positional result: the instance must name the requested start.
                    if (
                        candidate.occurrence is not None
                        and candidate.occurrence.series_event_id == series.event_id
                        and candidate.occurrence.original_start == original_start
                    ):
                        return candidate
                page_token = response.get("nextPageToken")
                if not page_token:
                    return None
                parameters["pageToken"] = page_token
        except Exception as error:
            # A missing series proves nothing about its occurrences; only an answered lookup may
            # report absence, because absence can authorize cancelling a destination occurrence.
            if status_code(error) in {404, 410}:
                raise ProviderFailure(
                    ProviderFailureKind.TEMPORARY,
                    "Google series could not be read while resolving an occurrence",
                    provider=ProviderKind.GOOGLE,
                    provider_label=GOOGLE.calendar_name,
                ) from error
            raise self._failure(error, series.calendar.connected_account_id) from error
        # Pages beyond the limit were not read, so the occurrence is not proven absent.
        raise ProviderFailure(
            ProviderFailureKind.TEMPORARY,
            "Google did not finish resolving an occurrence within the page limit",
            provider=ProviderKind.GOOGLE,
            provider_label=GOOGLE.calendar_name,
        )

    def list_occurrences(
        self, series: EventRef, original_starts: Collection[OccurrenceStart]
    ) -> Mapping[OccurrenceStart, CalendarEvent]:
        wanted = set(original_starts)
        if not wanted:
            return {}
        parameters: InstancesQuery = {
            "calendarId": series.calendar.calendar_id.value,
            "eventId": series.event_id.value,
            "showDeleted": True,
            "maxResults": 2500,
            "fields": OCCURRENCE_EXCEPTION_FIELDS,
            # No timeMin: it filters by where an instance is now, not by its original start. The
            # bound only keeps an endless series from paging on; anything past it is looked up.
            "timeMax": (max(map(_as_instant, wanted)) + OCCURRENCE_LISTING_MARGIN).isoformat(),
        }
        found: dict[OccurrenceStart, CalendarEvent] = {}
        try:
            events_api = self._service(series.calendar.connected_account_id).events()
            for _ in range(OCCURRENCE_PAGE_LIMIT):
                response = self._call("events.instances", events_api.instances(**parameters))
                for item in events_of(response):
                    candidate = to_domain_event(item, series.calendar)
                    identity = candidate.occurrence
                    # Never trust a positional result: the instance must name its series and start.
                    if (
                        identity is not None
                        and identity.series_event_id == series.event_id
                        and identity.original_start in wanted
                    ):
                        found[identity.original_start] = candidate
                page_token = response.get("nextPageToken")
                if not page_token or len(found) == len(wanted):
                    break
                parameters["pageToken"] = page_token
        except Exception as error:
            # A series Google cannot expand answers nothing; each lookup then decides on its own.
            if status_code(error) in UNLISTABLE_SERIES_STATUSES:
                return {}
            raise self._failure(error, series.calendar.connected_account_id) from error
        return found

    def has_live_occurrences(
        self,
        series: EventRef,
        policy: TransformationPolicy,
        not_ended_before: datetime | None = None,
    ) -> bool:
        parameters: InstancesQuery = {
            "calendarId": series.calendar.calendar_id.value,
            "eventId": series.event_id.value,
            "showDeleted": False,
            "maxResults": LIVE_OCCURRENCE_PAGE_SIZE,
            "fields": LIVE_OCCURRENCE_FIELDS,
        }
        if not_ended_before is not None:
            # timeMin filters by where an instance ends now, so one moved into the window counts.
            # It is exclusive and dates all-day instances in the calendar's zone, so the lookup
            # asks from earlier and keeps only the instances the sync window keeps.
            parameters["timeMin"] = (not_ended_before - LIVE_WINDOW_MARGIN).isoformat()
        try:
            events_api = self._service(series.calendar.connected_account_id).events()
            for _ in range(OCCURRENCE_PAGE_LIMIT):
                response = self._call("events.instances", events_api.instances(**parameters))
                # showDeleted=False should omit cancelled instances; the status is checked anyway,
                # because counting one as live would recreate a series that can only be cancelled.
                instances = (to_domain_event(item, series.calendar) for item in events_of(response))
                if any(
                    policy.projects(instance)
                    and (not_ended_before is None or not instance.ended_before(not_ended_before))
                    for instance in instances
                ):
                    return True
                # A filtered page may be empty while later pages still hold live instances.
                page_token = response.get("nextPageToken")
                if not page_token:
                    return False
                parameters["pageToken"] = page_token
        except Exception as error:
            # Only an answered lookup may report that none remain. A series Google cannot expand
            # counts as live, so it keeps synchronizing instead of failing the whole rule.
            if status_code(error) in UNLISTABLE_SERIES_STATUSES:
                return True
            raise self._failure(error, series.calendar.connected_account_id) from error
        # Pages beyond the limit were not read, so the series is not proven empty.
        return True

    def occurrence_exceptions(
        self, series: EventRef, not_ended_before: datetime
    ) -> Sequence[CalendarEvent]:
        parameters: InstancesQuery = {
            "calendarId": series.calendar.calendar_id.value,
            "eventId": series.event_id.value,
            "showDeleted": True,
            # timeMin filters by where an instance is now, which would drop an occurrence moved
            # out of the window whose original slot is still in it; the window is applied below.
            "maxResults": 2500,
            "fields": OCCURRENCE_EXCEPTION_FIELDS,
        }
        # The master is the regular occurrence every unmodified instance repeats.
        master = self.get_event(series)
        if master is None or master.status is EventStatus.CANCELLED:
            return ()
        exceptions: list[CalendarEvent] = []
        try:
            events_api = self._service(series.calendar.connected_account_id).events()
            for _ in range(OCCURRENCE_PAGE_LIMIT):
                response = self._call("events.instances", events_api.instances(**parameters))
                for item in events_of(response):
                    instance = to_domain_event(item, series.calendar)
                    if instance.is_exception_of(master) and instance.occurrence_reaches(
                        not_ended_before
                    ):
                        exceptions.append(instance)
                page_token = response.get("nextPageToken")
                if not page_token:
                    break
                parameters["pageToken"] = page_token
        except Exception as error:
            if status_code(error) in UNLISTABLE_SERIES_STATUSES:
                return ()
            raise self._failure(error, series.calendar.connected_account_id) from error
        return tuple(exceptions)

    def write_occurrence(
        self,
        destination_series: EventRef,
        original_start: OccurrenceStart,
        source_series: EventRef,
        rule_id: SyncRuleId,
        projection: EventProjection,
        operation_key: str,
    ) -> CalendarEvent:
        instance = self._owned_occurrence(
            destination_series, original_start, source_series, rule_id
        )
        if instance is None:
            raise ProviderFailure(
                ProviderFailureKind.PERMANENT,
                "Google occurrence could not be resolved",
                provider=ProviderKind.GOOGLE,
                provider_label=GOOGLE.calendar_name,
            )
        body = projection_payload(
            projection, rule_id, source_series, operation_key, original_start=original_start
        )
        body["status"] = "confirmed"
        try:
            payload = self._call(
                "events.patch",
                self._service(destination_series.calendar.connected_account_id)
                .events()
                .patch(
                    calendarId=destination_series.calendar.calendar_id.value,
                    eventId=instance.reference.event_id.value,
                    body=body,
                    sendUpdates="none",
                ),
            )
            return to_domain_event(payload, destination_series.calendar)
        except Exception as error:
            raise self._failure(
                error, destination_series.calendar.connected_account_id, event_scoped=True
            ) from error

    def cancel_occurrence(
        self,
        destination_series: EventRef,
        original_start: OccurrenceStart,
        source_series: EventRef,
        rule_id: SyncRuleId,
        # Cancelling is idempotent, so it needs no Operation Key.
        operation_key: str,  # noqa: ARG002
    ) -> None:
        instance = self._owned_occurrence(
            destination_series, original_start, source_series, rule_id
        )
        if instance is None or instance.status is EventStatus.CANCELLED:
            return
        try:
            self._call(
                "events.delete",
                self._service(destination_series.calendar.connected_account_id)
                .events()
                .delete(
                    calendarId=destination_series.calendar.calendar_id.value,
                    eventId=instance.reference.event_id.value,
                    sendUpdates="none",
                ),
            )
        except Exception as error:
            if status_code(error) not in {404, 410}:
                raise self._failure(
                    error, destination_series.calendar.connected_account_id
                ) from error

    def _failure(
        self, error: Exception, account: ConnectedAccountId, *, event_scoped: bool = False
    ) -> ProviderFailure:
        # When the request read the account's credentials tells whether a Reauthorization has
        # replaced them since.
        now = self._clock.now()
        attempted_at = self._credentials_read.last(account, default=now)
        return google_failure(
            error, account, attempted_at=attempted_at, now=now, event_scoped=event_scoped
        )

    def _owned_occurrence(
        self,
        destination_series: EventRef,
        original_start: OccurrenceStart,
        source_series: EventRef,
        rule_id: SyncRuleId,
    ) -> CalendarEvent | None:
        instance = self.get_occurrence(destination_series, original_start)
        if instance is None:
            return None
        master = self.get_event(destination_series)
        if not (
            master is not None
            and _owned(master.managed_origin, rule_id, source_series)
            and (
                instance.managed_origin is None
                or _owned(instance.managed_origin, rule_id, source_series)
            )
        ):
            raise ProviderFailure(
                ProviderFailureKind.PERMANENT,
                "Google occurrence does not carry compatible ownership metadata",
                provider=ProviderKind.GOOGLE,
                provider_label=GOOGLE.calendar_name,
            )
        return instance


def _as_instant(start: OccurrenceStart) -> datetime:
    if isinstance(start, datetime):
        return start.astimezone(UTC)
    return datetime(start.year, start.month, start.day, tzinfo=UTC)


def _mismatch(detail: str) -> ProjectionOwnershipMismatch:
    return ProjectionOwnershipMismatch(
        detail, provider=ProviderKind.GOOGLE, provider_label=GOOGLE.calendar_name
    )


def _owned(origin: ManagedOrigin | None, rule_id: SyncRuleId, source: EventRef) -> bool:
    return origin is not None and origin.rule_id == rule_id and origin.source == source


def events_of(page: Page) -> list[dict[str, object]]:
    """A listing page's events. Only a page that says it lists events may leave `items` out when it
    is empty; any other without a list proves nothing, so no occurrence missing from it is ever read
    as cancelled."""
    items = page.get("items", [] if page.get("kind") == "calendar#events" else None)
    if not isinstance(items, list):
        raise UnusableAnswer
    return items


# Google answers these with success alone, so an empty body is their whole answer.
ANSWERED_WITHOUT_BODY = frozenset({"events.delete", "channels.stop"})


def send[Answer](
    operation: str, request: GoogleRequest[Answer], timer: Callable[[], float]
) -> Answer:
    """Send one Google request, tallying and logging it by its operation name alone."""
    started = timer()
    status: int | None = 200
    rate_limited = False
    try:
        answer = request.execute()
        return answer if operation in ANSWERED_WITHOUT_BODY else json_answer(answer)
    except Exception as error:
        status = status_code(error)
        rate_limited = status == 429 or (status == 403 and _is_rate_limit_error(error))
        raise
    finally:
        record_call(
            ProviderKind.GOOGLE,
            operation,
            status,
            timer() - started,
            rate_limited=rate_limited,
        )


def google_failure(
    error: Exception,
    account: ConnectedAccountId,
    *,
    attempted_at: datetime,
    now: datetime,
    event_scoped: bool = False,
) -> ProviderFailure:
    """A Google error as the provider failure the account's request met.

    The account names whose access to renew when Google rejected its credentials, and
    `attempted_at`, when the request read them, tells whether a Reauthorization has replaced them
    since (ADR 0027). `now` turns a Retry-After date into the seconds the retry helper waits. A
    write to one event its calendar just listed or returned names that event alone
    (`event_scoped`).
    """
    return replace(
        _provider_failure(error, now, event_scoped),
        account_id=account,
        provider=ProviderKind.GOOGLE,
        provider_label=GOOGLE.calendar_name,
        attempted_at=attempted_at,
    )


def _provider_failure(error: Exception, now: datetime, event_scoped: bool) -> ProviderFailure:
    # Refreshing the access token fails before any request is sent, so it carries no status. Its
    # text can quote the token endpoint's response, so it is not kept.
    status = status_code(error)
    cause = cause_of(error, status, event_scoped=event_scoped)
    if isinstance(error, RefreshError):
        if not grant_refused(error):
            return ProviderFailure(
                ProviderFailureKind.TEMPORARY,
                "Google could not refresh access right now",
                cause=cause,
            )
        return ProviderFailure(
            ProviderFailureKind.AUTHENTICATION,
            "Google no longer accepts this account's access",
            cause=cause,
        )
    if isinstance(error, TransportError):
        return ProviderFailure(
            ProviderFailureKind.TEMPORARY,
            "Google could not be reached to refresh access",
            cause=cause,
        )
    if unanswered(error):
        # A timeout or dropped connection refuses nothing, so a later attempt can succeed. A
        # repeated create is safe: it looks for its Operation Key first.
        return ProviderFailure(ProviderFailureKind.TEMPORARY, "Google did not answer", cause=cause)
    if isinstance(error, GoogleEventTranslationError):
        return ProviderFailure(
            ProviderFailureKind.PERMANENT, "Google answered an event this release cannot read"
        )
    if status is None:
        # Google refused nothing, as when the database is locked: a Cause would blame Google.
        return ProviderFailure(ProviderFailureKind.INFRASTRUCTURE, type(error).__name__)
    # Google's own text quotes the request, which names the calendar, so only its codes are kept.
    detail = " ".join([f"Google answered {status}", *sorted(http_reasons(error))])
    kind = _answered_kind(error, status, cause)
    return ProviderFailure(kind, detail, _retry_after_seconds(error, now), cause=cause)


def _answered_kind(error: Exception, status: int, cause: Cause) -> ProviderFailureKind:
    """What a Calendar API answer means for the rule that met it."""
    if status == 401:
        return ProviderFailureKind.AUTHENTICATION
    if status == 429 or (status == 403 and _is_rate_limit_error(error)):
        return ProviderFailureKind.RATE_LIMIT
    if status == 403 and cause is not Cause.CALENDAR_FORBIDDEN:
        return ProviderFailureKind.AUTHORIZATION
    if status >= 500:
        return ProviderFailureKind.TEMPORARY
    # Among them a calendar the account may not change: its rule stops for another calendar, while
    # the account and its other calendars keep working; reauthorizing would not help (ADR 0031).
    return ProviderFailureKind.PERMANENT


# Instances are read only for their status and start, so one page covers most series.
LIVE_OCCURRENCE_PAGE_SIZE = 250
# Further than any calendar zone's offset and timeMin's exclusive bound reach.
LIVE_WINDOW_MARGIN = timedelta(days=2)
# Instance listings run under the rule's write lock, so a long expansion is read only this far.
OCCURRENCE_PAGE_LIMIT = 20
# Only what translation reads. Guest addresses and conferencing describe Source Changes (ADR 0017).
# Guest names and visibility are used by the optional guest list in a Details Projection. The
# calendar's own attendee entry carries its Invitation Response (ADR 0018).
OCCURRENCE_EXCEPTION_FIELDS = (
    "kind,items(id,etag,updated,status,start,end,summary,description,location,recurringEventId,"
    "originalStartTime,extendedProperties,htmlLink,attendees(email,displayName,self,responseStatus,organizer,additionalGuests),"
    "attendeesOmitted,guestsCanSeeOtherGuests,conferenceData(entryPoints(uri)),hangoutLink),nextPageToken"
)
# What deciding whether a rule projects an instance reads: its time and its own answer (ADR 0018).
LIVE_OCCURRENCE_FIELDS = (
    "kind,items(id,status,start,end,attendees(self,responseStatus)),nextPageToken"
)
# How far past the latest requested start a series listing reaches, for occurrences moved later.
OCCURRENCE_LISTING_MARGIN = timedelta(days=31)
# Answers meaning Google cannot expand this series, rather than that the request failed.
UNLISTABLE_SERIES_STATUSES = frozenset({400, 404, 410})


def _retry_after_seconds(error: Exception, now: datetime) -> int | None:
    """Google's Retry-After header, read as for every provider."""
    response = getattr(error, "resp", None)
    value = response.get("retry-after") if isinstance(response, Mapping) else None
    return retry_after_seconds(value if isinstance(value, str) else None, now)


def _is_rate_limit_error(error: Exception) -> bool:
    # A used-up daily quota resets by itself, so it is retried like a rate limit (ADR 0031).
    return bool(http_reasons(error) & (RATE_LIMIT_REASONS | QUOTA_REASONS))
