from __future__ import annotations

from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Self

from calendar_sync.domain.errors import DomainValidationError, InvalidStateTransition
from calendar_sync.domain.guests import Guest


def _require_non_empty(value: str, label: str) -> None:
    if not value or value.isspace():
        raise DomainValidationError(f"{label} must not be empty")


@dataclass(frozen=True, slots=True)
class ConnectedAccountId:
    value: str

    def __post_init__(self) -> None:
        _require_non_empty(self.value, "connected account id")


@dataclass(frozen=True, slots=True)
class CalendarId:
    value: str

    def __post_init__(self) -> None:
        _require_non_empty(self.value, "calendar id")


@dataclass(frozen=True, slots=True)
class EventId:
    value: str

    def __post_init__(self) -> None:
        _require_non_empty(self.value, "event id")


@dataclass(frozen=True, slots=True)
class SyncRuleId:
    value: str

    def __post_init__(self) -> None:
        _require_non_empty(self.value, "sync rule id")


@dataclass(frozen=True, slots=True)
class EventMappingId:
    value: str

    def __post_init__(self) -> None:
        _require_non_empty(self.value, "event mapping id")


@dataclass(frozen=True, slots=True)
class OccurrenceMappingId:
    value: str

    def __post_init__(self) -> None:
        _require_non_empty(self.value, "occurrence mapping id")


@dataclass(frozen=True, slots=True)
class CalendarEndpoint:
    connected_account_id: ConnectedAccountId
    calendar_id: CalendarId


@dataclass(frozen=True, slots=True)
class EventRef:
    calendar: CalendarEndpoint
    event_id: EventId


@dataclass(frozen=True, slots=True)
class TimedInterval:
    starts_at: datetime
    ends_at: datetime
    time_zone: str | None = None
    """IANA zone that anchors recurrence expansion; meaningful only for a series."""

    def __post_init__(self) -> None:
        if self.starts_at.tzinfo is None or self.ends_at.tzinfo is None:
            raise DomainValidationError("timed event bounds must include a timezone")
        # An event may end as it starts: calendar providers keep such events, as some reminders are.
        if self.ends_at < self.starts_at:
            raise DomainValidationError("event end must not be before its start")
        if self.time_zone is not None:
            _require_non_empty(self.time_zone, "time zone")


@dataclass(frozen=True, slots=True)
class AllDayRange:
    starts_on: date
    ends_before: date

    def __post_init__(self) -> None:
        if self.ends_before <= self.starts_on:
            raise DomainValidationError("all-day event end date must follow its start date")


EventTime = TimedInterval | AllDayRange


@dataclass(frozen=True, slots=True)
class Recurrence:
    """Provider-neutral iCalendar recurrence lines, including RRULE/RDATE/EXDATE."""

    lines: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.lines or any(not line.strip() for line in self.lines):
            raise DomainValidationError("recurrence must contain non-empty iCalendar lines")


OccurrenceStart = datetime | date
"""An occurrence's original start: a UTC instant for timed series, a date for all-day series."""


def occurrence_start(value: datetime | date) -> OccurrenceStart:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise DomainValidationError("timed occurrence starts must include a timezone")
        return value.astimezone(UTC)
    return value


@dataclass(frozen=True, slots=True)
class OccurrenceIdentity:
    series_event_id: EventId
    original_start: OccurrenceStart

    def __post_init__(self) -> None:
        if isinstance(
            self.original_start, datetime
        ) and self.original_start.utcoffset() != timedelta(0):
            raise DomainValidationError("occurrence original start must be normalized to UTC")


@dataclass(frozen=True, slots=True)
class ManagedOrigin:
    rule_id: SyncRuleId
    source: EventRef

    def owns(self, rule: SyncRule, source: EventRef) -> bool:
        """Whether this origin marks the projection `rule` manages for `source`."""
        return self.rule_id == rule.id and self.source == source


class EventStatus(StrEnum):
    CONFIRMED = "confirmed"
    CANCELLED = "cancelled"


class ProjectionContent(StrEnum):
    """Whether a rule writes Busy-Only or Details Projections; stored and sent as privacy_policy."""

    BUSY_ONLY = "busy_only"
    DETAILS = "copy_details"


class AllDaySyncPolicy(StrEnum):
    INCLUDE = "include"
    EXCLUDE = "exclude"


class BirthdayPolicy(StrEnum):
    """Whether a rule projects the birthdays a provider keeps among a calendar's events."""

    INCLUDE = "include"
    EXCLUDE = "exclude"


class InvitationResponse(StrEnum):
    """How the Source Calendar answered an event's invitation.

    An event the Source Calendar was not invited to, such as one it organizes, counts as accepted.
    """

    ACCEPTED = "accepted"
    TENTATIVE = "tentative"
    DECLINED = "declined"
    AWAITING = "needs_action"


class TentativeEventPolicy(StrEnum):
    """What a rule does with an event the Source Calendar answered Maybe to."""

    SYNC = "sync"
    """Project it like an accepted event."""
    MARK = "mark"
    """Project it with a title that says it is tentative."""
    SKIP = "skip"
    """Project nothing."""


class UnansweredInvitationPolicy(StrEnum):
    """What a rule does with an invitation the Source Calendar has not answered yet."""

    WAIT = "wait"
    """Project nothing until it is answered."""
    AS_TENTATIVE = "as_tentative"
    """Treat it as answered Maybe."""


class Exclusion(StrEnum):
    """Why a rule's Transformation Policy projects no event like this one."""

    ALL_DAY = "all_day"
    BIRTHDAY = "birthday"
    DECLINED = "declined"
    TENTATIVE = "tentative"
    AWAITING_RESPONSE = "awaiting_response"

    @property
    def skip_reason(self) -> SyncReason:
        """Why an event never projected stays that way."""
        return _EXCLUSION_REASONS[self][0]

    @property
    def removal_reason(self) -> SyncReason:
        """Why an event's projection, or an occurrence's, is removed."""
        return _EXCLUSION_REASONS[self][1]


class ProjectionHandling(StrEnum):
    """What Rule Removal does with mapped Managed Projections."""

    DELETE = "delete"
    DETACH = "detach"


class SyncRuleState(StrEnum):
    DRAFT = "draft"
    PREVIEWED = "dry_run_validated"
    ENABLED = "enabled"
    PAUSED = "paused"
    DEGRADED = "degraded"
    REMOVING = "disabled"


# A previewed rule may preview again, so its preview can be refreshed before it is enabled.
_PREVIEWABLE = frozenset(
    {
        SyncRuleState.DRAFT,
        SyncRuleState.PREVIEWED,
        SyncRuleState.PAUSED,
        SyncRuleState.DEGRADED,
    }
)
# States that could still write, or be enabled, without a disconnected account's authorization.
_DEGRADED_ON_DISCONNECT = frozenset({SyncRuleState.PREVIEWED, SyncRuleState.ENABLED})
# A Rule Replacement draft keeps its place under the rule limit until it starts (ADR 0038).
KEEPS_PLACE = frozenset({SyncRuleState.DRAFT, SyncRuleState.PREVIEWED})


@dataclass(frozen=True, slots=True)
class TransformationPolicy:
    content: ProjectionContent = ProjectionContent.BUSY_ONLY
    all_day: AllDaySyncPolicy = AllDaySyncPolicy.INCLUDE
    busy_title: str = "Busy"
    tentative: TentativeEventPolicy = TentativeEventPolicy.MARK
    unanswered: UnansweredInvitationPolicy = UnansweredInvitationPolicy.AS_TENTATIVE
    birthdays: BirthdayPolicy = BirthdayPolicy.EXCLUDE
    include_guest_list: bool = False

    def __post_init__(self) -> None:
        if self.content is ProjectionContent.BUSY_ONLY:
            _require_non_empty(self.busy_title, "busy title")
            object.__setattr__(self, "include_guest_list", False)

    @property
    def includes_all_day(self) -> bool:
        return self.all_day is not AllDaySyncPolicy.EXCLUDE

    def response_to(self, event: CalendarEvent) -> InvitationResponse:
        """The event's Invitation Response, with an unanswered one read as this rule says."""
        if (
            event.response is InvitationResponse.AWAITING
            and self.unanswered is UnansweredInvitationPolicy.AS_TENTATIVE
        ):
            return InvitationResponse.TENTATIVE
        return event.response

    def exclusion(self, event: CalendarEvent) -> Exclusion | None:
        """Why this policy projects no event like this one; None when it projects it."""
        if event.is_birthday and self.birthdays is BirthdayPolicy.EXCLUDE:
            return Exclusion.BIRTHDAY
        if event.is_all_day and not self.includes_all_day:
            return Exclusion.ALL_DAY
        response = self.response_to(event)
        if response is InvitationResponse.DECLINED:
            return Exclusion.DECLINED
        if response is InvitationResponse.AWAITING:
            return Exclusion.AWAITING_RESPONSE
        if response is InvitationResponse.TENTATIVE and self.tentative is TentativeEventPolicy.SKIP:
            return Exclusion.TENTATIVE
        return None

    def marks_tentative(self, event: CalendarEvent) -> bool:
        """Whether the event's projection says it is tentative."""
        return (
            self.tentative is TentativeEventPolicy.MARK
            and self.response_to(event) is InvitationResponse.TENTATIVE
        )

    def projects(self, event: CalendarEvent) -> bool:
        """Whether this policy projects a live event; a cancelled one is never projected.

        Adapters ask this while listing a series' occurrences, so whether a series still has one
        to project is decided here once, for every provider (ADR 0022).
        """
        return event.status is EventStatus.CONFIRMED and self.exclusion(event) is None


@dataclass(frozen=True, slots=True)
class CalendarEvent:
    reference: EventRef
    time: EventTime | None
    revision: str
    status: EventStatus = EventStatus.CONFIRMED
    title: str = ""
    description: str = ""
    location: str = ""
    recurrence: Recurrence | None = None
    occurrence: OccurrenceIdentity | None = None
    managed_origin: ManagedOrigin | None = None
    web_link: str | None = None
    guests: tuple[str, ...] | None = None
    """Attendee email addresses, never projected; None when the provider did not list them all."""
    conferencing: tuple[str, ...] | None = None
    """Conferencing entry points, never projected; None when the provider did not return them."""
    response: InvitationResponse = InvitationResponse.ACCEPTED
    is_birthday: bool = False
    """Whether its provider keeps it as a birthday, such as one added from a contact."""

    shareable_guests: tuple[Guest, ...] = ()
    """The guest identities the source allows the rule to show in a description."""
    has_native_attendees: bool = False
    """Whether the provider reported attendee records, even without usable guest addresses."""

    def __post_init__(self) -> None:
        _require_non_empty(self.revision, "event revision")
        if self.status is EventStatus.CONFIRMED and self.time is None:
            raise DomainValidationError("confirmed events must include a time")

    @property
    def is_all_day(self) -> bool:
        return isinstance(self.time, AllDayRange)

    def ended_before(self, instant: datetime) -> bool:
        """Whether a single event ended before an instant; a series spans its whole expansion."""
        if self.recurrence is not None or self.time is None:
            return False
        if isinstance(self.time, AllDayRange):
            return self.time.ends_before < instant.date()
        return self.time.ends_at < instant

    def occurrence_reaches(self, instant: datetime) -> bool:
        """Whether an occurrence's original slot, or the time it was moved to, reaches an instant.

        Either one inside the sync window matters: a destination series shows the original slot
        until the exception is applied, and a moved occurrence belongs where it now is.
        """
        if self.occurrence is None:
            raise DomainValidationError("only an occurrence has an original slot")
        original = self.occurrence.original_start
        boundary: date | datetime = instant if isinstance(original, datetime) else instant.date()
        return original >= boundary or (self.time is not None and not self.ended_before(instant))

    def as_single(self) -> CalendarEvent:
        """This occurrence read on its own, as a single event: how an occurrence whose series its
        calendar does not show is synchronized, such as one meeting of a series someone invited
        the calendar to."""
        return replace(self, occurrence=None)

    def is_exception_of(self, series: CalendarEvent) -> bool:
        """Whether this occurrence of `series` is cancelled or differs from its regular one.

        Times are compared as instants, so an occurrence a provider reports in another UTC offset
        is still the regular one.
        """
        identity = self.occurrence
        if identity is None or identity.series_event_id != series.reference.event_id:
            return False
        if self.status is EventStatus.CANCELLED:
            return True
        if (self.title, self.description, self.location, self.response, self.shareable_guests) != (
            series.title,
            series.description,
            series.location,
            series.response,
            series.shareable_guests,
        ):
            return True
        time, regular, original = self.time, series.time, identity.original_start
        if isinstance(time, TimedInterval) and isinstance(regular, TimedInterval):
            return (
                occurrence_start(time.starts_at) != original
                or time.ends_at - time.starts_at != regular.ends_at - regular.starts_at
            )
        if isinstance(time, AllDayRange) and isinstance(regular, AllDayRange):
            return (
                time.starts_on != original
                or time.ends_before - time.starts_on != regular.ends_before - regular.starts_on
            )
        # The occurrence switched between timed and all-day.
        return True

    def regular_occurrence(self, reference: EventRef, original_start: OccurrenceStart) -> Self:
        """This series' occurrence at `original_start` as its recurrence shows it, before any
        change to that one occurrence: what a series just written holds there."""
        time: EventTime
        if isinstance(self.time, TimedInterval) and isinstance(original_start, datetime):
            time = TimedInterval(
                original_start, original_start + (self.time.ends_at - self.time.starts_at)
            )
        elif isinstance(self.time, AllDayRange) and not isinstance(original_start, datetime):
            time = AllDayRange(
                original_start, original_start + (self.time.ends_before - self.time.starts_on)
            )
        else:
            raise DomainValidationError("an occurrence starts as its series does")
        return replace(
            self,
            reference=reference,
            time=time,
            recurrence=None,
            occurrence=OccurrenceIdentity(self.reference.event_id, original_start),
        )


@dataclass(frozen=True, slots=True)
class EventProjection:
    time: EventTime
    title: str
    description: str = ""
    location: str = ""
    recurrence: Recurrence | None = None


class RuleStopCause(StrEnum):
    LAPSED_AUTHORIZATION = "lapsed_authorization"
    PLAN_HOLD = "plan_hold"


@dataclass(frozen=True, slots=True)
class SyncRule:
    id: SyncRuleId
    source: CalendarEndpoint
    destination: CalendarEndpoint
    transformation: TransformationPolicy = field(default_factory=TransformationPolicy)
    initial_lookback_days: int = 30
    state: SyncRuleState = SyncRuleState.DRAFT
    reprojection_required: bool = False
    awaiting_reauthorization: bool = False
    """Degraded only by Lapsed Authorization, so it resumes once its accounts are authorized
    again instead of needing a recovery preview (ADR 0027)."""
    keeps_place: bool = False
    """A Rule Replacement draft that holds the place of the rule it replaced under its User's rule
    limit, until it starts or is removed (ADR 0038). Not part of material_signature."""
    held_by_plan: bool = False
    """A Plan Hold resumes when a place is free; it replaces any lapse-only stop cause."""

    def __post_init__(self) -> None:
        if self.source == self.destination:
            raise DomainValidationError("a directional sync rule cannot target its source")
        if self.initial_lookback_days < 0:
            raise DomainValidationError("initial lookback days cannot be negative")
        if self.keeps_place and self.state not in KEEPS_PLACE:
            raise DomainValidationError("only a draft or previewed rule keeps a place")
        if self.held_by_plan and self.state is not SyncRuleState.DEGRADED:
            raise DomainValidationError("only a degraded rule can be held by its plan")
        if self.held_by_plan and self.awaiting_reauthorization:
            raise DomainValidationError("a plan hold and lapsed authorization cannot coexist")

    def uses_account(self, account_id: ConnectedAccountId) -> bool:
        """Whether either calendar of this rule belongs to the Connected Account."""
        return account_id in {
            self.source.connected_account_id,
            self.destination.connected_account_id,
        }

    @property
    def material_signature(self) -> tuple[object, ...]:
        return (self.source, self.destination, self.transformation, self.initial_lookback_days)

    @property
    def synchronizes(self) -> bool:
        """Whether Sync Runs may execute the rule; only an Enabled Rule synchronizes."""
        return self.state is SyncRuleState.ENABLED

    @property
    def can_preview(self) -> bool:
        """Whether a Rule Preview may validate the rule in its current state."""
        return self.state in _PREVIEWABLE

    @property
    def stopped_by_lapsed_authorization(self) -> bool:
        """Degraded only by Lapsed Authorization, so it resumes without a preview (ADR 0027)."""
        return self.state is SyncRuleState.DEGRADED and self.awaiting_reauthorization

    @property
    def stopped_by_plan_hold(self) -> bool:
        return self.state is SyncRuleState.DEGRADED and self.held_by_plan

    @property
    def stop_cause(self) -> RuleStopCause | None:
        if self.stopped_by_lapsed_authorization:
            return RuleStopCause.LAPSED_AUTHORIZATION
        if self.stopped_by_plan_hold:
            return RuleStopCause.PLAN_HOLD
        return None

    @property
    def holdable(self) -> bool:
        """Enabled, or stopped only by Lapsed Authorization: a rule that runs, or resumes on its
        own, and so takes a place under its User's rule limit (ADR 0038)."""
        return self.synchronizes or self.stopped_by_lapsed_authorization

    @property
    def counts_toward_plan(self) -> bool:
        """Whether the rule takes one of the places its User's Plan allows: it runs, resumes on
        its own, or is a Rule Replacement draft keeping the place of the rule it replaced."""
        return self.holdable or self.keeps_place

    def eligible(self, event: CalendarEvent) -> bool:
        """Whether the rule projects a source event: a Native Event, not cancelled, that its
        Transformation Policy does not exclude.

        A Sync Run makes the same decision in `SyncDecisionService.decide`, which also says why.
        """
        return event.managed_origin is None and self.transformation.projects(event)

    def mark_previewed(self) -> Self:
        if not self.can_preview:
            raise InvalidStateTransition(f"cannot validate a rule in state {self.state}")
        if self.stopped_by_plan_hold:
            return self
        return replace(self, state=SyncRuleState.PREVIEWED, awaiting_reauthorization=False)

    def enable(self) -> Self:
        """Start the rule; a Rule Replacement draft now counts as enabled, not by a kept place."""
        if self.state is not SyncRuleState.PREVIEWED:
            raise InvalidStateTransition(f"cannot enable a rule in state {self.state}")
        return replace(self, state=SyncRuleState.ENABLED, keeps_place=False)

    def pause(self) -> Self:
        if self.state not in {SyncRuleState.ENABLED, SyncRuleState.DEGRADED}:
            raise InvalidStateTransition(f"cannot pause a rule in state {self.state}")
        return replace(
            self, state=SyncRuleState.PAUSED, awaiting_reauthorization=False, held_by_plan=False
        )

    def degrade(self, *, awaiting_reauthorization: bool = False) -> Self:
        """Stop the rule; one stopped only by Lapsed Authorization awaits reauthorization."""
        if self.state not in {SyncRuleState.PREVIEWED, SyncRuleState.ENABLED}:
            raise InvalidStateTransition(f"cannot degrade a rule in state {self.state}")
        return replace(
            self,
            state=SyncRuleState.DEGRADED,
            awaiting_reauthorization=awaiting_reauthorization,
            keeps_place=False,
            held_by_plan=False,
        )

    def resume_after_reauthorization(self) -> Self:
        """Return a rule stopped only by Lapsed Authorization to scheduled synchronization."""
        if not self.stopped_by_lapsed_authorization:
            raise InvalidStateTransition(
                "only a rule stopped by lapsed authorization resumes without a preview"
            )
        return replace(self, state=SyncRuleState.ENABLED, awaiting_reauthorization=False)

    def require_preview(self) -> Self:
        """A stopped rule whose recovery now needs a preview, whatever stopped it first; it keeps
        no place under its User's rule limit."""
        return replace(self, awaiting_reauthorization=False, keeps_place=False, held_by_plan=False)

    def on_account_disconnected(self) -> Self:
        """The rule once one of its Connected Accounts is disconnected; itself if unchanged.

        A rule that could still write, or be enabled, stops. Disconnecting is a deliberate stop,
        so a rule stopped by Lapsed Authorization needs a preview to recover, and a Rule
        Replacement draft gives up the place it kept.
        """
        if self.state in _DEGRADED_ON_DISCONNECT:
            return self.degrade()
        if self.awaiting_reauthorization or self.held_by_plan:
            return self.require_preview()
        if self.keeps_place:
            return replace(self, keeps_place=False)
        return self

    def change_policy(self, transformation: TransformationPolicy) -> Self:
        """Apply a Material Rule Change; the rule must pass a new Rule Preview afterwards."""
        if self.state is SyncRuleState.REMOVING:
            raise InvalidStateTransition("cannot change a rule while its removal is incomplete")
        if transformation == self.transformation:
            return self
        if self.state in {SyncRuleState.ENABLED, SyncRuleState.PAUSED}:
            state = SyncRuleState.PAUSED
        elif self.state is SyncRuleState.DEGRADED:
            state = SyncRuleState.DEGRADED
        else:
            state = SyncRuleState.DRAFT
        return replace(
            self,
            transformation=transformation,
            state=state,
            reprojection_required=True,
            awaiting_reauthorization=False,
            held_by_plan=False,
        )

    def complete_reprojection(self) -> Self:
        return replace(self, reprojection_required=False)

    def begin_removal(self) -> Self:
        """Removing marks a Rule Removal that started and has not finished."""
        return replace(
            self,
            state=SyncRuleState.REMOVING,
            awaiting_reauthorization=False,
            keeps_place=False,
            held_by_plan=False,
        )

    def take_place_of(self, old: SyncRule) -> Self:
        """This new Rule Replacement draft, keeping the place `old` took under its User's rule
        limit; a rule that did not count leaves no place to keep (ADR 0038)."""
        if self.state not in KEEPS_PLACE:
            raise InvalidStateTransition("only a new draft takes the place of the rule it replaces")
        return replace(self, keeps_place=old.counts_toward_plan)

    def give_up_place(self) -> Self:
        """A Rule Replacement draft loses its reserved place without changing its content."""
        return replace(self, keeps_place=False)

    def hold(self) -> Self:
        """Stop a counted rule until its User's Plan has room for it again."""
        if not self.holdable:
            raise InvalidStateTransition("only a holdable rule can be held by its plan")
        return replace(
            self,
            state=SyncRuleState.DEGRADED,
            held_by_plan=True,
            awaiting_reauthorization=False,
        )

    def release_hold(self, authorized: bool) -> Self:
        """Take a free place, resuming now or after both accounts are authorized again."""
        if not self.stopped_by_plan_hold:
            raise InvalidStateTransition("only a held rule can be released")
        return replace(
            self,
            state=SyncRuleState.ENABLED if authorized else SyncRuleState.DEGRADED,
            held_by_plan=False,
            awaiting_reauthorization=not authorized,
        )


@dataclass(frozen=True, slots=True)
class ProjectionFingerprint:
    value: str

    def __post_init__(self) -> None:
        _require_non_empty(self.value, "projection fingerprint")


@dataclass(frozen=True, slots=True)
class EventMapping:
    id: EventMappingId
    rule_id: SyncRuleId
    source: EventRef
    destination: EventRef
    source_revision: str
    projection_fingerprint: ProjectionFingerprint
    occurrence: OccurrenceIdentity | None = None
    """The occurrence this mapping projects on its own, while its calendar does not show its
    series (ADR 0011); None for any other event."""

    def __post_init__(self) -> None:
        _require_non_empty(self.source_revision, "mapped source revision")

    def belongs_to(self, rule: SyncRule) -> bool:
        """Whether this mapping lies within the rule's directional relationship."""
        return self.rule_id == rule.id and self.destination.calendar == rule.destination

    def confirm_revision(self, revision: str) -> Self:
        """The mapping once the destination is known to show the source at `revision`."""
        return replace(self, source_revision=revision)

    def record_projection(
        self,
        revision: str,
        fingerprint: ProjectionFingerprint,
        destination: EventRef | None = None,
    ) -> Self:
        """The mapping once the destination shows the projection `fingerprint` names.

        `destination` is the projection's reference when a write returned one; otherwise it stays.
        """
        return replace(
            self,
            destination=self.destination if destination is None else destination,
            source_revision=revision,
            projection_fingerprint=fingerprint,
        )


class OccurrenceState(StrEnum):
    MODIFIED = "modified"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class OccurrenceMapping:
    """Ownership evidence for one destination occurrence written under a Series Mapping."""

    id: OccurrenceMappingId
    series_mapping_id: EventMappingId
    original_start: OccurrenceStart
    source: EventRef
    destination: EventRef
    state: OccurrenceState
    source_revision: str
    projection_fingerprint: ProjectionFingerprint | None = None

    def __post_init__(self) -> None:
        _require_non_empty(self.source_revision, "mapped source revision")
        if (self.state is OccurrenceState.MODIFIED) != (self.projection_fingerprint is not None):
            raise DomainValidationError("only modified occurrences carry a projection fingerprint")


class SyncAction(StrEnum):
    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"
    IGNORE = "ignore"
    CONFLICT = "conflict"


class SyncReason(StrEnum):
    """Stable, content-free explanation codes recorded with every synchronization decision."""

    SOURCE_CREATED = "source_created"
    PROJECTION_MISSING = "projection_missing"
    SOURCE_CHANGED = "source_changed"
    DESTINATION_DRIFT_REPAIRED = "destination_drift_repaired"
    POLICY_APPLIED = "policy_applied"
    """A changed policy rewrote a projection still as this rule last wrote it."""
    SOURCE_CANCELLED = "source_cancelled"
    ALL_DAY_EXCLUDED_REMOVED = "all_day_excluded_removed"
    BIRTHDAY_REMOVED = "birthday_removed"
    DECLINED_REMOVED = "declined_removed"
    TENTATIVE_EXCLUDED_REMOVED = "tentative_excluded_removed"
    AWAITING_RESPONSE_REMOVED = "awaiting_response_removed"
    PROJECTION_CURRENT = "projection_current"
    OUTSIDE_SOURCE_CALENDAR = "outside_source_calendar"
    MANAGED_PROJECTION_SOURCE = "managed_projection_source"
    RECURRING_UNSUPPORTED = "recurring_unsupported"
    CANCELLED_WITHOUT_PROJECTION = "cancelled_without_projection"
    ALL_DAY_EXCLUDED = "all_day_excluded"
    BIRTHDAY = "birthday"
    DECLINED = "declined"
    TENTATIVE_EXCLUDED = "tentative_excluded"
    AWAITING_RESPONSE = "awaiting_response"
    BEFORE_SYNC_WINDOW = "before_sync_window"
    MAPPING_INCONSISTENT = "mapping_inconsistent"
    DESTINATION_IDENTITY_INCONSISTENT = "destination_identity_inconsistent"
    DESTINATION_OWNERSHIP_INCONSISTENT = "destination_ownership_inconsistent"
    SOURCE_UNVERIFIABLE = "source_unverifiable"
    OCCURRENCE_CHANGED = "occurrence_changed"
    OCCURRENCE_CANCELLED = "occurrence_cancelled"
    OCCURRENCE_REMOVED_FROM_SERIES = "occurrence_removed_from_series"
    OCCURRENCE_DRIFT_REPAIRED = "occurrence_drift_repaired"
    OCCURRENCE_CURRENT = "occurrence_current"
    OCCURRENCE_ALREADY_CANCELLED = "occurrence_already_cancelled"
    OCCURRENCE_RETIRED = "occurrence_retired"
    SERIES_NOT_SYNCHRONIZED = "series_not_synchronized"
    DESTINATION_OCCURRENCE_MISSING = "destination_occurrence_missing"
    SERIES_WITHOUT_OCCURRENCES = "series_without_occurrences"
    SERIES_WITHOUT_OCCURRENCES_REMOVED = "series_without_occurrences_removed"
    PROJECTION_UNMAPPED = "projection_unmapped"
    PROJECTION_UNSUPPORTED = "projection_unsupported"
    """The destination's provider cannot repeat the projection exactly, such as its recurrence or
    time zone, so nothing was written."""
    OCCURRENCE_PAST_NEIGHBOUR = "occurrence_past_neighbour"
    """The destination cannot move an occurrence to or past a neighbouring occurrence's day."""
    OCCURRENCE_NOT_RESTORABLE = "occurrence_not_restorable"
    """The destination cannot bring back an occurrence deleted in it, nor rebuild its series."""
    PROJECTION_HAS_GUESTS = "projection_has_guests"
    """Someone invited guests to the projection in the destination; writing it would email them."""
    SERIES_REBUILT = "series_rebuilt"
    OCCURRENCE_JOINED_SERIES = "occurrence_joined_series"
    """An occurrence projected on its own while its series was not shown; now its series is, so
    the single projection is removed and the series shows it."""
    """The destination series was written again to bring back an occurrence deleted in it."""


_EXCLUSION_REASONS = {
    Exclusion.ALL_DAY: (SyncReason.ALL_DAY_EXCLUDED, SyncReason.ALL_DAY_EXCLUDED_REMOVED),
    Exclusion.BIRTHDAY: (SyncReason.BIRTHDAY, SyncReason.BIRTHDAY_REMOVED),
    Exclusion.DECLINED: (SyncReason.DECLINED, SyncReason.DECLINED_REMOVED),
    Exclusion.TENTATIVE: (SyncReason.TENTATIVE_EXCLUDED, SyncReason.TENTATIVE_EXCLUDED_REMOVED),
    Exclusion.AWAITING_RESPONSE: (
        SyncReason.AWAITING_RESPONSE,
        SyncReason.AWAITING_RESPONSE_REMOVED,
    ),
}


@dataclass(frozen=True, slots=True)
class SyncDecision:
    action: SyncAction
    reason: SyncReason
    projection: EventProjection | None = None


@dataclass(frozen=True, slots=True)
class OccurrenceSituation:
    """The evidence one occurrence decision weighs; `None` means no such event or mapping exists."""

    source_series: CalendarEvent
    series_mapping: EventMapping | None
    original_start: OccurrenceStart
    source_occurrence: CalendarEvent | None
    occurrence_mapping: OccurrenceMapping | None
    destination_series: CalendarEvent | None
    destination_occurrence: CalendarEvent | None
    destination_reported: bool = False
    """The destination feed reported this occurrence, so a difference is drift."""
    has_live_occurrences: bool = True
    """The source series still has an occurrence this rule projects."""


class DriftKind(StrEnum):
    """How a mapped projection differs from what its source calls for; content, never identity."""

    MISSING = "missing"
    UNEXPECTED = "unexpected"
    INCORRECT_PROJECTION = "incorrect_projection"


@dataclass(frozen=True, slots=True)
class ReconciliationDrift:
    kind: DriftKind
    source: EventRef | None
    destination: EventRef | None
    detail: str


@dataclass(frozen=True, slots=True)
class ReconciliationConflict:
    """A mapping or managed event whose identity a Full Reconciliation cannot prove.

    Like a Sync Run's, it blocks writes to that one event, so it is never counted as drift.
    """

    reason: SyncReason
    source: EventRef | None
    destination: EventRef | None
    detail: str


class NoProjectionExpected(StrEnum):
    """Why a mapped source that could be read calls for no projection."""

    INELIGIBLE = "ineligible"
    """Cancelled, or excluded by the rule's policy: a projection left behind is drift."""
    MANAGED_SOURCE = "managed_source"
    """The source is itself a Managed Projection, so the mapping is a Conflict."""


@dataclass(frozen=True, slots=True)
class OccurrenceCheck:
    """Expected and actual state of one recorded occurrence; `expected=None` means cancelled."""

    mapping: OccurrenceMapping
    destination_series: EventRef
    expected: EventProjection | None
    actual: CalendarEvent | None


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    rule_id: SyncRuleId
    checked_mappings: int
    drift: tuple[ReconciliationDrift, ...]
    conflicts: tuple[ReconciliationConflict, ...] = ()

    @property
    def is_consistent(self) -> bool:
        return not self.drift and not self.conflicts

    def excluding(self, sources: AbstractSet[EventRef]) -> ReconciliationReport:
        """This report without findings about `sources`, which were already reported elsewhere."""
        return replace(
            self,
            drift=tuple(item for item in self.drift if item.source not in sources),
            conflicts=tuple(item for item in self.conflicts if item.source not in sources),
        )
