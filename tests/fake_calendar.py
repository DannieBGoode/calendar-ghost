"""A provider fake that models series masters, their expansions, exceptions, and change feeds."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime

from calendar_sync.application.sync.errors import (
    ProjectionOwnershipMismatch,
    ProviderFailure,
    UnsupportedProjection,
)
from calendar_sync.application.sync.locking import RuleLocks
from calendar_sync.application.sync.ports import UnitOfWorkFactory
from calendar_sync.application.sync.provider_ports import (
    CalendarProvider,
    CalendarReader,
    CreatedProjection,
    ProviderChangeSet,
)
from calendar_sync.application.sync.reconciliation import ReconcileSyncRule
from calendar_sync.application.sync.synchronization import ExecuteSyncRule
from calendar_sync.domain.model import (
    AllDayRange,
    CalendarEndpoint,
    CalendarEvent,
    EventId,
    EventProjection,
    EventRef,
    EventStatus,
    ManagedOrigin,
    OccurrenceIdentity,
    OccurrenceStart,
    SyncReason,
    SyncRule,
    SyncRuleId,
    TimedInterval,
    TransformationPolicy,
)
from calendar_sync.domain.providers import ProviderFailureKind
from calendar_sync.domain.services import (
    EventProjector,
    ProjectionFingerprinter,
    ReconciliationService,
    SyncDecisionService,
)
from calendar_sync.infrastructure.identifiers import UuidRunIdGenerator
from calendar_sync.infrastructure.persistence.memory import InMemoryUserUnitOfWorkFactory
from tests.helpers import NOW, instance_id, rule
from tests.users import RULE_ACCOUNTS, memory_units, rule_accounts


@dataclass
class FixedClock:
    def now(self) -> datetime:
        return NOW


def _owned(origin: ManagedOrigin | None, rule_id: SyncRuleId, source: EventRef) -> bool:
    return origin is not None and origin.rule_id == rule_id and origin.source == source


def _denied() -> ProviderFailure:
    return ProjectionOwnershipMismatch("incompatible ownership metadata")


@dataclass
class FakeCalendars:
    events: dict[EventRef, CalendarEvent] = field(default_factory=dict)
    expansions: dict[EventRef, tuple[OccurrenceStart, ...]] = field(default_factory=dict)
    feeds: dict[CalendarEndpoint, list[CalendarEvent]] = field(default_factory=dict)
    writes: list[tuple[str, str]] = field(default_factory=list)
    unreadable: set[EventRef] = field(default_factory=set)
    reads: list[EventRef] = field(default_factory=list)
    expired: set[CalendarEndpoint] = field(default_factory=set)
    """Calendars whose next cursor is rejected, so their feed falls back to a full listing."""
    """Every single-event and single-occurrence lookup, in order."""
    operations: dict[str, EventRef] = field(default_factory=dict)
    copies: dict[str, list[EventRef]] = field(default_factory=dict)
    """Events copied with an Operation Key, by that key."""
    created: int = 0
    unsupported: set[EventRef] = field(default_factory=set)
    """Sources whose projections, as created or updated, this destination cannot hold."""
    unsupported_occurrences: set[OccurrenceStart] = field(default_factory=set)
    """Occurrences this destination cannot write, such as one moved past its neighbour."""
    unsupported_reason: SyncReason = SyncReason.PROJECTION_UNSUPPORTED
    """Why this destination refuses what `unsupported` and `unsupported_occurrences` name."""
    restores_cancelled: bool = True
    """Whether a cancelled occurrence can be confirmed again, as Google can and Outlook cannot."""
    undeletable: set[EventRef] = field(default_factory=set)
    """Projections this destination cannot delete without notifying anyone, such as one someone
    invited guests to."""
    exception_listings: list[EventRef] = field(default_factory=list)
    listings: list[CalendarEndpoint] = field(default_factory=list)
    managed_listings: list[CalendarEndpoint] = field(default_factory=list)
    """Calendars listed in full by `list_events`, in order."""
    """Every series whose exceptions were listed, in order."""

    def put(
        self, event: CalendarEvent, *, starts: tuple[OccurrenceStart, ...] = ()
    ) -> CalendarEvent:
        self.events[event.reference] = event
        if event.recurrence is not None:
            self.expansions[event.reference] = starts
        return event

    def report(self, *events: CalendarEvent) -> None:
        for event in events:
            self.feeds.setdefault(event.reference.calendar, []).append(event)

    def instances_of(self, series: EventRef) -> list[CalendarEvent]:
        return [
            event
            for event in self.events.values()
            if event.occurrence is not None
            and event.reference.calendar == series.calendar
            and event.occurrence.series_event_id == series.event_id
        ]

    def changes(
        self, source: CalendarEndpoint, cursor: str | None, not_ended_before: datetime
    ) -> ProviderChangeSet:
        if source in self.expired:
            self.expired.discard(source)
            cursor = None
        # A cursor is a position in the calendar's feed. Reading from it moves nothing, as with a
        # provider's sync token: only saving the next cursor does, so a reader may look ahead.
        feed = self.feeds.setdefault(source, [])
        if cursor is None:
            items = tuple(
                event
                for event in self.events.values()
                if event.reference.calendar == source and self._in_window(event, not_ended_before)
            )
        else:
            items = tuple(feed[_position(cursor) :])
        return ProviderChangeSet(
            items, f"cursor-{source.calendar_id.value}@{len(feed)}", complete=cursor is None
        )

    @staticmethod
    def _in_window(event: CalendarEvent, not_ended_before: datetime) -> bool:
        # Series masters span their expansion; exceptions and singles are filtered by end.
        if event.recurrence is not None or event.time is None:
            return True
        if isinstance(event.time, AllDayRange):
            return event.time.ends_before >= not_ended_before.date()
        return event.time.ends_at >= not_ended_before

    def get_event(self, reference: EventRef) -> CalendarEvent | None:
        self.reads.append(reference)
        if reference in self.unreadable:
            return None
        return self.events.get(reference)

    def get_occurrence(
        self, series: EventRef, original_start: OccurrenceStart
    ) -> CalendarEvent | None:
        self.reads.append(series)
        master = self.events.get(series)
        if master is None:
            raise ProviderFailure(ProviderFailureKind.TEMPORARY, "series could not be read")
        if master.status is EventStatus.CANCELLED:
            return None
        if original_start not in self.expansions.get(series, ()):
            return None
        reference = EventRef(
            series.calendar, EventId(instance_id(series.event_id.value, original_start))
        )
        stored = self.events.get(reference)
        return stored if stored is not None else self._expand(master, original_start, reference)

    def list_occurrences(
        self, series: EventRef, original_starts: Collection[OccurrenceStart]
    ) -> Mapping[OccurrenceStart, CalendarEvent]:
        # Answers through get_occurrence, so a test overriding it shapes both lookups alike.
        found = {start: self.get_occurrence(series, start) for start in original_starts}
        return {start: event for start, event in found.items() if event is not None}

    def has_live_occurrences(
        self,
        series: EventRef,
        policy: TransformationPolicy,
        not_ended_before: datetime | None = None,
    ) -> bool:
        self.reads.append(series)
        master = self.events.get(series)
        if master is None:
            raise ProviderFailure(ProviderFailureKind.TEMPORARY, "series could not be read")
        if master.status is not EventStatus.CONFIRMED:
            return False
        instances = (self._instance(master, start) for start in self.live_starts(series))
        return any(
            policy.projects(instance)
            and (not_ended_before is None or not instance.ended_before(not_ended_before))
            for instance in instances
        )

    def occurrence_exceptions(
        self, series: EventRef, not_ended_before: datetime
    ) -> tuple[CalendarEvent, ...]:
        self.exception_listings.append(series)
        master = self.events.get(series)
        if master is None or master.status is not EventStatus.CONFIRMED:
            return ()
        return tuple(
            instance
            for instance in self.instances_of(series)
            if instance.is_exception_of(master) and instance.occurrence_reaches(not_ended_before)
        )

    def _instance(self, master: CalendarEvent, start: OccurrenceStart) -> CalendarEvent:
        """The occurrence as stored, or as the master expands it."""
        series = master.reference
        reference = EventRef(series.calendar, EventId(instance_id(series.event_id.value, start)))
        stored = self.events.get(reference)
        return stored if stored is not None else self._expand(master, start, reference)

    @staticmethod
    def _expand(
        master: CalendarEvent, start: OccurrenceStart, reference: EventRef
    ) -> CalendarEvent:
        if isinstance(master.time, TimedInterval):
            assert isinstance(start, datetime)
            time: TimedInterval | AllDayRange = TimedInterval(
                start, start + (master.time.ends_at - master.time.starts_at)
            )
        else:
            assert isinstance(master.time, AllDayRange)
            assert not isinstance(start, datetime)
            time = AllDayRange(start, start + (master.time.ends_before - master.time.starts_on))
        return CalendarEvent(
            reference=reference,
            time=time,
            revision=master.revision,
            title=master.title,
            description=master.description,
            location=master.location,
            occurrence=OccurrenceIdentity(master.reference.event_id, start),
            managed_origin=master.managed_origin,
            response=master.response,
        )

    def duplicate(self, reference: EventRef) -> EventRef:
        """Copy a projection with its Operation Key under a new identifier; the copy's."""
        copied = EventRef(reference.calendar, EventId(f"{reference.event_id.value}-copy"))
        self.events[copied] = replace(self.events[reference], reference=copied)
        key = next(key for key, made in self.operations.items() if made == reference)
        self.copies.setdefault(key, []).append(copied)
        return copied

    def find_projection(
        self, destination: CalendarEndpoint, operation_key: str
    ) -> CalendarEvent | None:
        made = self.operations.get(operation_key)
        candidates = [made, *self.copies.get(operation_key, [])] if made is not None else []
        found = [
            event
            for event in (self.events.get(reference) for reference in candidates)
            # Like Google's showDeleted=False lookup, a cancelled projection is not found.
            if event is not None and event.status is EventStatus.CONFIRMED
        ]
        if len(found) > 1:
            raise ProjectionOwnershipMismatch("two events carry one Operation Key")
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
                raise _denied()
            return CreatedProjection(existing)
        if source in self.unsupported:
            raise UnsupportedProjection(
                "this destination cannot hold the projection", self.unsupported_reason
            )
        self.created += 1
        reference = EventRef(destination, EventId(f"projection-{self.created}"))
        created = CalendarEvent(
            reference=reference,
            time=projection.time,
            revision=f"projection-{self.created}-r1",
            title=projection.title,
            description=projection.description,
            location=projection.location,
            recurrence=projection.recurrence,
            managed_origin=ManagedOrigin(rule_id, source),
        )
        self.events[reference] = created
        self.operations[operation_key] = reference
        if projection.recurrence is not None:
            self.expansions[reference] = self.expansions.get(source, ())
        self.writes.append(("create", reference.event_id.value))
        return CreatedProjection(created)

    def update_projection(
        self,
        destination: EventRef,
        source: EventRef,
        rule_id: SyncRuleId,
        projection: EventProjection,
        operation_key: str,
    ) -> CalendarEvent:
        existing = self.events.get(destination)
        if existing is None or not _owned(existing.managed_origin, rule_id, source):
            raise _denied()
        if source in self.unsupported:
            raise UnsupportedProjection(
                "this destination cannot hold the projection", self.unsupported_reason
            )
        updated = replace(
            existing,
            time=projection.time,
            title=projection.title,
            description=projection.description,
            location=projection.location,
            recurrence=projection.recurrence,
            revision=f"{existing.revision}+",
            status=EventStatus.CONFIRMED,
        )
        self.events[destination] = updated
        if projection.recurrence is not None:
            starts = self.expansions.get(source, ())
            self.expansions[destination] = starts
            # Like Google, a series update drops exceptions that left the series.
            for instance in self.instances_of(destination):
                assert instance.occurrence is not None
                if instance.occurrence.original_start not in starts:
                    del self.events[instance.reference]
        self.writes.append(("update", destination.event_id.value))
        return updated

    def delete_projection(
        self, destination: EventRef, source: EventRef, rule_id: SyncRuleId, operation_key: str
    ) -> None:
        existing = self.events.get(destination)
        if existing is None or existing.status is EventStatus.CANCELLED:
            return
        if not _owned(existing.managed_origin, rule_id, source):
            raise _denied()
        if destination in self.undeletable:
            raise UnsupportedProjection(
                "this destination cannot delete the projection quietly",
                SyncReason.PROJECTION_HAS_GUESTS,
            )
        for instance in self.instances_of(destination):
            del self.events[instance.reference]
        del self.events[destination]
        self.expansions.pop(destination, None)
        self.writes.append(("delete", destination.event_id.value))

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
            raise ProviderFailure(ProviderFailureKind.PERMANENT, "occurrence could not be resolved")
        if original_start in self.unsupported_occurrences:
            raise UnsupportedProjection(
                "this destination cannot write the occurrence", self.unsupported_reason
            )
        if instance.status is EventStatus.CANCELLED and not self.restores_cancelled:
            raise UnsupportedProjection(
                "this destination cannot restore the occurrence",
                SyncReason.OCCURRENCE_NOT_RESTORABLE,
            )
        written = replace(
            instance,
            time=projection.time,
            title=projection.title,
            description=projection.description,
            location=projection.location,
            status=EventStatus.CONFIRMED,
            revision=f"{instance.revision}+",
            managed_origin=ManagedOrigin(rule_id, source_series),
        )
        self.events[instance.reference] = written
        self.writes.append(("write_occurrence", instance.reference.event_id.value))
        return written

    def cancel_occurrence(
        self,
        destination_series: EventRef,
        original_start: OccurrenceStart,
        source_series: EventRef,
        rule_id: SyncRuleId,
        operation_key: str,
    ) -> None:
        instance = self._owned_occurrence(
            destination_series, original_start, source_series, rule_id
        )
        if instance is None or instance.status is EventStatus.CANCELLED:
            return
        # Google's cancelled exceptions carry no content and no private metadata.
        self.events[instance.reference] = replace(
            instance,
            status=EventStatus.CANCELLED,
            time=None,
            title="",
            description="",
            location="",
            managed_origin=None,
            revision=f"{instance.revision}+",
        )
        self.writes.append(("cancel_occurrence", instance.reference.event_id.value))
        # Like Google, cancelling the last live instance cancels the whole series.
        if not self.live_starts(destination_series):
            master = self.events[destination_series]
            self.events[destination_series] = replace(
                master, status=EventStatus.CANCELLED, revision=f"{master.revision}+"
            )

    def live_starts(self, series: EventRef) -> tuple[OccurrenceStart, ...]:
        cancelled = {
            instance.occurrence.original_start
            for instance in self.instances_of(series)
            if instance.occurrence is not None and instance.status is EventStatus.CANCELLED
        }
        return tuple(start for start in self.expansions.get(series, ()) if start not in cancelled)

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
        master = self.events.get(destination_series)
        if master is None or not _owned(master.managed_origin, rule_id, source_series):
            raise _denied()
        if instance.managed_origin is not None and not _owned(
            instance.managed_origin, rule_id, source_series
        ):
            raise _denied()
        return instance

    def list_events(
        self, calendar: CalendarEndpoint, not_ended_before: datetime
    ) -> tuple[CalendarEvent, ...]:
        self.listings.append(calendar)
        return tuple(
            event
            for event in self.events.values()
            if event.reference.calendar == calendar
            and event.reference not in self.unreadable
            and self._in_window(event, not_ended_before)
        )

    def managed_events(
        self, destination: CalendarEndpoint, rule_id: SyncRuleId, not_ended_before: datetime
    ) -> tuple[CalendarEvent, ...]:
        self.managed_listings.append(destination)
        return tuple(
            event
            for event in self.events.values()
            if event.reference.calendar == destination
            and event.status is EventStatus.CONFIRMED
            and event.managed_origin is not None
            and event.managed_origin.rule_id == rule_id
            and self._in_window(event, not_ended_before)
        )


def enabled_rule_factory(rule_: SyncRule | None = None) -> InMemoryUserUnitOfWorkFactory:
    added = rule_ or rule()
    factory = memory_units(accounts=(*RULE_ACCOUNTS, *rule_accounts(added)))
    with factory() as uow:
        uow.rules.add(added)
        uow.commit()
    return factory


def sync_use_case(
    factory: UnitOfWorkFactory, calendars: CalendarProvider, locks: RuleLocks | None = None
) -> ExecuteSyncRule:
    """A Sync Run as the application composes it, at NOW."""
    fingerprinter = ProjectionFingerprinter()
    return ExecuteSyncRule(
        factory,
        calendars,
        SyncDecisionService(EventProjector(), fingerprinter),
        fingerprinter,
        FixedClock(),
        UuidRunIdGenerator(),
        locks=locks if locks is not None else RuleLocks(),
    )


def reconcile_use_case(
    factory: UnitOfWorkFactory, calendars: CalendarReader, locks: RuleLocks | None = None
) -> ReconcileSyncRule:
    """A Reconciliation as the application composes it, at NOW."""
    return ReconcileSyncRule(
        factory,
        calendars,
        EventProjector(),
        ReconciliationService(ProjectionFingerprinter()),
        FixedClock(),
        UuidRunIdGenerator(),
        locks=locks if locks is not None else RuleLocks(),
    )


# Every provider operation that changes a calendar; CalendarReader declares none of them.
WRITE_OPERATIONS = (
    "create_projection",
    "update_projection",
    "delete_projection",
    "write_occurrence",
    "cancel_occurrence",
)


class ReaderOnlyCalendar:
    """Exposes only the CalendarReader role of another fake, so any write is an AttributeError."""

    def __init__(self, calendar: CalendarReader) -> None:
        self._calendar = calendar

    def changes(
        self, source: CalendarEndpoint, cursor: str | None, not_ended_before: datetime
    ) -> ProviderChangeSet:
        return self._calendar.changes(source, cursor, not_ended_before)

    def get_event(self, reference: EventRef) -> CalendarEvent | None:
        return self._calendar.get_event(reference)

    def find_projection(
        self, destination: CalendarEndpoint, operation_key: str
    ) -> CalendarEvent | None:
        return self._calendar.find_projection(destination, operation_key)

    def list_events(
        self, calendar: CalendarEndpoint, not_ended_before: datetime
    ) -> Sequence[CalendarEvent]:
        return self._calendar.list_events(calendar, not_ended_before)

    def managed_events(
        self, destination: CalendarEndpoint, rule_id: SyncRuleId, not_ended_before: datetime
    ) -> Sequence[CalendarEvent]:
        return self._calendar.managed_events(destination, rule_id, not_ended_before)

    def get_occurrence(
        self, series: EventRef, original_start: OccurrenceStart
    ) -> CalendarEvent | None:
        return self._calendar.get_occurrence(series, original_start)

    def list_occurrences(
        self, series: EventRef, original_starts: Collection[OccurrenceStart]
    ) -> Mapping[OccurrenceStart, CalendarEvent]:
        return self._calendar.list_occurrences(series, original_starts)

    def has_live_occurrences(
        self,
        series: EventRef,
        policy: TransformationPolicy,
        not_ended_before: datetime | None = None,
    ) -> bool:
        return self._calendar.has_live_occurrences(series, policy, not_ended_before)

    def occurrence_exceptions(
        self, series: EventRef, not_ended_before: datetime
    ) -> Sequence[CalendarEvent]:
        return self._calendar.occurrence_exceptions(series, not_ended_before)


def _position(cursor: str) -> int:
    """Where a cursor this fake handed out points in its feed; any other reads from the start."""
    _, _, position = cursor.rpartition("@")
    return int(position) if position.isdigit() else 0
