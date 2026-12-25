from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime

from calendar_sync.domain.errors import DomainValidationError
from calendar_sync.domain.guests import Guest
from calendar_sync.domain.model import (
    AllDayRange,
    CalendarEndpoint,
    CalendarEvent,
    CalendarId,
    ConnectedAccountId,
    EventId,
    EventProjection,
    EventRef,
    EventStatus,
    EventTime,
    InvitationResponse,
    ManagedOrigin,
    OccurrenceIdentity,
    OccurrenceStart,
    Recurrence,
    SyncRuleId,
    TimedInterval,
    occurrence_start,
)
from calendar_sync.infrastructure.google.client import EventBody

RULE_PROPERTY = "gcs_rule_id"
SOURCE_ACCOUNT_PROPERTY = "gcs_source_account_id"
SOURCE_CALENDAR_PROPERTY = "gcs_source_calendar_id"
SOURCE_EVENT_PROPERTY = "gcs_source_event_id"
OPERATION_PROPERTY = "gcs_operation_key"
ORIGINAL_START_PROPERTY = "gcs_source_original_start"


class GoogleEventTranslationError(ValueError):
    pass


def to_domain_event(payload: Mapping[str, object], endpoint: CalendarEndpoint) -> CalendarEvent:
    """One Google event. GoogleEventTranslationError when no Calendar Event can hold it."""
    try:
        return _event(payload, endpoint)
    except DomainValidationError as error:
        # Such as an all-day event that ends on the day it starts.
        raise GoogleEventTranslationError("Google answered an event that cannot exist") from error


def _event(payload: Mapping[str, object], endpoint: CalendarEndpoint) -> CalendarEvent:
    event_id = _required_string(payload, "id")
    revision = str(payload.get("etag") or payload.get("updated") or event_id)
    status = (
        EventStatus.CANCELLED if payload.get("status") == "cancelled" else EventStatus.CONFIRMED
    )
    time = _parse_time(payload, allow_missing=status is EventStatus.CANCELLED)
    recurrence_lines = payload.get("recurrence")
    recurrence = (
        Recurrence(tuple(str(line) for line in recurrence_lines))
        if isinstance(recurrence_lines, list) and recurrence_lines
        else None
    )
    recurring_event_id = payload.get("recurringEventId")
    original_start = payload.get("originalStartTime")
    occurrence = None
    if isinstance(recurring_event_id, str) and isinstance(original_start, Mapping):
        parsed_start = _parse_original_start(original_start)
        if parsed_start is not None:
            occurrence = OccurrenceIdentity(EventId(recurring_event_id), parsed_start)
    html_link = payload.get("htmlLink")
    guests, shareable_guests = (None, ()) if status is EventStatus.CANCELLED else _guests(payload)

    return CalendarEvent(
        reference=EventRef(endpoint, EventId(event_id)),
        time=time,
        revision=revision,
        status=status,
        title=str(payload.get("summary") or ""),
        description=str(payload.get("description") or ""),
        location=str(payload.get("location") or ""),
        recurrence=recurrence,
        occurrence=occurrence,
        managed_origin=_managed_origin(payload),
        web_link=(
            html_link if isinstance(html_link, str) and html_link.startswith("https://") else None
        ),
        guests=guests,
        shareable_guests=shareable_guests,
        has_native_attendees=bool(payload.get("attendees") or payload.get("attendeesOmitted")),
        conferencing=None if status is EventStatus.CANCELLED else _conferencing(payload),
        response=_response(payload),
        is_birthday=payload.get("eventType") == "birthday",
    )


def _guests(payload: Mapping[str, object]) -> tuple[tuple[str, ...] | None, tuple[Guest, ...]]:
    """Identify guests for Activity and make only a complete, visible list shareable."""
    if payload.get("attendeesOmitted") is True:
        return None, ()
    attendees = payload.get("attendees")
    if not isinstance(attendees, list):
        return (), ()
    addresses: set[str] = set()
    shareable: set[Guest] = set()
    complete = payload.get("guestsCanSeeOtherGuests") is not False
    for attendee in attendees:
        if not isinstance(attendee, Mapping):
            complete = False
            continue
        guest = Guest.from_values(attendee.get("email"), attendee.get("displayName"))
        if guest is None:
            complete = False
            continue
        addresses.add(guest.email)
        if attendee.get("organizer") is not True:
            shareable.add(guest)
        if attendee.get("additionalGuests"):
            complete = False
    return tuple(sorted(addresses)), tuple(sorted(shareable)) if complete else ()


_RESPONSES = {
    "accepted": InvitationResponse.ACCEPTED,
    "tentative": InvitationResponse.TENTATIVE,
    "declined": InvitationResponse.DECLINED,
    "needsAction": InvitationResponse.AWAITING,
}


def _response(payload: Mapping[str, object]) -> InvitationResponse:
    """The calendar's own answer: Google marks its attendee entry `self`.

    Without one, the calendar was not invited, so the event is its own. An unknown answer reads
    as accepted, so the event keeps synchronizing.
    """
    attendees = payload.get("attendees")
    if not isinstance(attendees, list):
        return InvitationResponse.ACCEPTED
    for attendee in attendees:
        if isinstance(attendee, Mapping) and attendee.get("self") is True:
            return _RESPONSES.get(str(attendee.get("responseStatus")), InvitationResponse.ACCEPTED)
    return InvitationResponse.ACCEPTED


def _conferencing(payload: Mapping[str, object]) -> tuple[str, ...]:
    """Every conferencing entry point, including the Google Meet link."""
    uris: set[str] = set()
    link = payload.get("hangoutLink")
    if isinstance(link, str) and link:
        uris.add(link)
    conference = payload.get("conferenceData")
    entry_points = conference.get("entryPoints") if isinstance(conference, Mapping) else None
    if isinstance(entry_points, list):
        uris.update(
            point["uri"]
            for point in entry_points
            if isinstance(point, Mapping) and isinstance(point.get("uri"), str) and point["uri"]
        )
    return tuple(sorted(uris))


def projection_payload(
    projection: EventProjection,
    rule_id: SyncRuleId,
    source: EventRef,
    operation_key: str,
    *,
    original_start: OccurrenceStart | None = None,
) -> EventBody:
    start, end = _time_payload(projection)
    body: EventBody = {
        "summary": projection.title,
        "description": projection.description,
        "location": projection.location,
        "start": start,
        "end": end,
        "extendedProperties": {
            "private": {
                RULE_PROPERTY: rule_id.value,
                SOURCE_ACCOUNT_PROPERTY: source.calendar.connected_account_id.value,
                SOURCE_CALENDAR_PROPERTY: source.calendar.calendar_id.value,
                SOURCE_EVENT_PROPERTY: source.event_id.value,
                OPERATION_PROPERTY: operation_key,
            }
        },
    }
    if original_start is not None:
        body["extendedProperties"]["private"][ORIGINAL_START_PROPERTY] = format_occurrence_start(
            original_start
        )
    if projection.recurrence is not None:
        body["recurrence"] = list(projection.recurrence.lines)
    return body


def _parse_time(payload: Mapping[str, object], *, allow_missing: bool = False) -> EventTime | None:
    start = payload.get("start")
    end = payload.get("end")
    if not isinstance(start, Mapping) or not isinstance(end, Mapping):
        if allow_missing:
            return None
        raise GoogleEventTranslationError("Google event is missing start or end")

    start_date = start.get("date")
    end_date = end.get("date")
    if isinstance(start_date, str) and isinstance(end_date, str):
        return AllDayRange(_parse_date(start_date), _parse_date(end_date))

    start_time = start.get("dateTime")
    end_time = end.get("dateTime")
    if isinstance(start_time, str) and isinstance(end_time, str):
        return TimedInterval(
            _parse_datetime(start_time), _parse_datetime(end_time), _time_zone(start)
        )
    raise GoogleEventTranslationError("Google event has incompatible start and end values")


def _time_payload(projection: EventProjection) -> tuple[dict[str, str], dict[str, str]]:
    if isinstance(projection.time, AllDayRange):
        return (
            {"date": projection.time.starts_on.isoformat()},
            {"date": projection.time.ends_before.isoformat()},
        )
    start = {"dateTime": projection.time.starts_at.isoformat()}
    end = {"dateTime": projection.time.ends_at.isoformat()}
    # Google expands a series in its zone; without it, daylight-saving changes shift occurrences.
    if projection.recurrence is not None and projection.time.time_zone is not None:
        start["timeZone"] = projection.time.time_zone
        end["timeZone"] = projection.time.time_zone
    return start, end


def _managed_origin(payload: Mapping[str, object]) -> ManagedOrigin | None:
    extended = payload.get("extendedProperties")
    if not isinstance(extended, Mapping):
        return None
    private = extended.get("private")
    if not isinstance(private, Mapping):
        return None
    values = (
        private.get(RULE_PROPERTY),
        private.get(SOURCE_ACCOUNT_PROPERTY),
        private.get(SOURCE_CALENDAR_PROPERTY),
        private.get(SOURCE_EVENT_PROPERTY),
    )
    if not all(isinstance(value, str) and value for value in values):
        return None
    rule, account, calendar, event = values
    assert isinstance(rule, str)
    assert isinstance(account, str)
    assert isinstance(calendar, str)
    assert isinstance(event, str)
    source_endpoint = CalendarEndpoint(ConnectedAccountId(account), CalendarId(calendar))
    return ManagedOrigin(SyncRuleId(rule), EventRef(source_endpoint, EventId(event)))


def _time_zone(value: Mapping[str, object]) -> str | None:
    zone = value.get("timeZone")
    return zone if isinstance(zone, str) and zone.strip() else None


def format_occurrence_start(value: OccurrenceStart) -> str:
    if isinstance(value, datetime):
        return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return value.isoformat()


def _parse_original_start(value: Mapping[str, object]) -> OccurrenceStart | None:
    timed = value.get("dateTime")
    if isinstance(timed, str):
        return occurrence_start(_parse_datetime(timed))
    all_day = value.get("date")
    if isinstance(all_day, str):
        return _parse_date(all_day)
    return None


def _required_string(payload: Mapping[str, object], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value:
        raise GoogleEventTranslationError(f"Google event is missing {key}")
    return value


def _parse_date(value: str) -> date:
    return _parsed(date.fromisoformat, value)


def _parse_datetime(value: str) -> datetime:
    return _parsed(datetime.fromisoformat, value)


def _parsed[Moment](parse: Callable[[str], Moment], value: str) -> Moment:
    try:
        return parse(value)
    except ValueError as error:
        raise GoogleEventTranslationError(
            "Google answered a date this release cannot read"
        ) from error
