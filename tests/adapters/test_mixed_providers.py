"""Rules whose calendars belong to different providers: a Google source with an Outlook
destination, the reverse, and both at once without loops (ADR 0022, ADR 0034).

Each rule runs through the router to the real Google and Outlook adapters, against their fakes.
"""

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any

from calendar_sync.application.sync.synchronization import ExecuteSyncRule
from calendar_sync.domain.accounts import ConnectedAccountState, ProviderKind
from calendar_sync.domain.model import (
    ConnectedAccountId,
    EventStatus,
    ManagedOrigin,
    SyncRule,
    SyncRuleId,
    SyncRuleState,
)
from calendar_sync.infrastructure.google.provider import GoogleCalendarProvider
from calendar_sync.infrastructure.providers.routing import RoutingCalendarProvider
from tests.adapters.microsoft.test_calendar_provider_contract import MAILBOXES, outlook
from tests.fake_calendar import sync_use_case
from tests.fake_google_calendar_api import FakeGoogleCalendarApi
from tests.fake_microsoft_graph_api import FakeMicrosoftGraph
from tests.fakes.memory import (
    InMemoryUnitOfWorkFactory,
    InMemoryUserUnitOfWorkFactory,
)
from tests.helpers import NOW, endpoint
from tests.users import USER

GOOGLE_CALENDAR = endpoint("personal-account", "personal-calendar")
OUTLOOK_CALENDAR = endpoint("work-account", "work-calendar")
TO_OUTLOOK = SyncRule(
    SyncRuleId("google-to-outlook"), GOOGLE_CALENDAR, OUTLOOK_CALENDAR, state=SyncRuleState.ENABLED
)
TO_GOOGLE = SyncRule(
    SyncRuleId("outlook-to-google"), OUTLOOK_CALENDAR, GOOGLE_CALENDAR, state=SyncRuleState.ENABLED
)


@dataclass
class AccountKinds:
    def provider_of(self, account_id: ConnectedAccountId) -> ProviderKind | None:
        return {"personal-account": ProviderKind.GOOGLE, "work-account": ProviderKind.OUTLOOK}.get(
            account_id.value
        )


@dataclass
class Installation:
    google: FakeGoogleCalendarApi
    graph: FakeMicrosoftGraph
    factory: InMemoryUserUnitOfWorkFactory
    sync: ExecuteSyncRule

    def run(self, *rules: SyncRule) -> None:
        for rule in rules:
            self.sync.execute(rule.id)

    def outlook_events(self) -> list[Any]:
        return self.graph.events.in_calendar(MAILBOXES["work-account"][0], "work-calendar")

    def google_events(self) -> dict[str, Any]:
        return self.google.calendars.get(("personal-account", "personal-calendar"), {})


def _installation(*rules: SyncRule) -> Installation:
    google = FakeGoogleCalendarApi()
    outlook_provider, graph = outlook()
    router = RoutingCalendarProvider(
        AccountKinds(),
        {
            ProviderKind.GOOGLE: GoogleCalendarProvider(google.service_for),
            ProviderKind.OUTLOOK: outlook_provider,
        },
    )
    factory = InMemoryUnitOfWorkFactory().for_user(USER)
    # The User's own Connected Accounts, one on each provider.
    for account, kind in (
        ("personal-account", ProviderKind.GOOGLE),
        ("work-account", ProviderKind.OUTLOOK),
    ):
        factory.state.accounts[ConnectedAccountId(account)] = ConnectedAccountState.CONNECTED
        factory.state.providers[ConnectedAccountId(account)] = kind
    with factory() as uow:
        for rule in rules:
            uow.rules.add(rule)
        uow.commit()
    sync = sync_use_case(factory, router)
    return Installation(google, graph, factory, sync)


def _google_native(installation: Installation, event_id: str, title: str = "Dentist") -> None:
    installation.google.seed(
        GOOGLE_CALENDAR,
        {
            "id": event_id,
            "summary": title,
            "start": {"dateTime": NOW.isoformat()},
            "end": {"dateTime": (NOW + timedelta(hours=1)).isoformat()},
        },
    )


def _outlook_native(installation: Installation, title: str = "Planning") -> str:
    return installation.graph.events.seed(
        MAILBOXES["work-account"][0],
        "work-calendar",
        {
            "subject": title,
            "body": {"contentType": "text", "content": ""},
            "isAllDay": False,
            "start": {
                "dateTime": (NOW + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S"),
                "timeZone": "UTC",
            },
            "end": {
                "dateTime": (NOW + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%S"),
                "timeZone": "UTC",
            },
        },
    )


def _origin(event: Any) -> ManagedOrigin | None:
    from calendar_sync.infrastructure.microsoft.translation import to_domain_event

    return to_domain_event({"id": event.id, **event.fields}, OUTLOOK_CALENDAR).managed_origin


def test_a_google_event_projects_into_an_outlook_calendar_as_busy() -> None:
    installation = _installation(TO_OUTLOOK)
    _google_native(installation, "google-dentist")

    installation.run(TO_OUTLOOK)

    (projection,) = installation.outlook_events()
    assert projection.fields["subject"] == "Busy"
    origin = _origin(projection)
    assert origin is not None
    assert (origin.rule_id, origin.source.calendar, origin.source.event_id.value) == (
        TO_OUTLOOK.id,
        GOOGLE_CALENDAR,
        "google-dentist",
    )
    assert installation.graph.events.mail == []


def test_an_outlook_event_projects_into_a_google_calendar_and_its_removal_follows() -> None:
    installation = _installation(TO_GOOGLE)
    native = _outlook_native(installation)

    installation.run(TO_GOOGLE)
    (projection,) = installation.google_events().values()
    installation.graph.events._delete(MAILBOXES["work-account"][0], "work-calendar", native)
    installation.run(TO_GOOGLE)

    assert projection["summary"] == "Busy"
    assert projection["extendedProperties"]["private"]["gcs_rule_id"] == TO_GOOGLE.id.value
    remaining = [e for e in installation.google_events().values() if e.get("status") != "cancelled"]
    assert remaining == []


def test_rules_in_both_directions_never_copy_each_others_projections() -> None:
    installation = _installation(TO_OUTLOOK, TO_GOOGLE)
    _google_native(installation, "google-dentist")
    _outlook_native(installation)

    installation.run(TO_OUTLOOK, TO_GOOGLE)
    outlook_after_first = len(installation.outlook_events())
    google_after_first = len(installation.google_events())
    writes = (len(installation.google.writes), len(installation.graph.events.writes))
    installation.run(TO_OUTLOOK, TO_GOOGLE, TO_OUTLOOK, TO_GOOGLE)

    # One native and one projection on each side, and nothing written again.
    assert (outlook_after_first, google_after_first) == (2, 2)
    assert len(installation.outlook_events()) == 2
    assert len(installation.google_events()) == 2
    assert (len(installation.google.writes), len(installation.graph.events.writes)) == writes
    mappings = installation.factory.state.mappings
    assert {rule for rule, _ in mappings} == {TO_OUTLOOK.id, TO_GOOGLE.id}
    assert len(mappings) == 2


def test_a_projection_edited_in_outlook_is_put_back_from_google() -> None:
    installation = _installation(TO_OUTLOOK)
    _google_native(installation, "google-dentist")
    installation.run(TO_OUTLOOK)
    (projection,) = installation.outlook_events()
    installation.graph.events._patch(
        MAILBOXES["work-account"][0], "work-calendar", projection.id, {"subject": "Edited"}
    )

    installation.run(TO_OUTLOOK)

    (repaired,) = installation.outlook_events()
    assert repaired.fields["subject"] == "Busy"


def test_a_native_outlook_event_is_never_touched_by_a_rule_writing_to_its_calendar() -> None:
    installation = _installation(TO_OUTLOOK)
    native = _outlook_native(installation)
    _google_native(installation, "google-dentist")

    installation.run(TO_OUTLOOK, TO_OUTLOOK)

    assert installation.graph.events.stored[native].fields["subject"] == "Planning"
    assert native not in {event_id for _, event_id, _ in installation.graph.events.writes}
    cancelled = [
        e for e in installation.factory.state.audit if e.reason and "removed" in e.reason.value
    ]
    assert cancelled == []
    mapped = installation.factory.state.mappings.values()
    projections = [installation.sync.provider.get_event(m.destination) for m in mapped]
    assert all(e is None or e.status is EventStatus.CONFIRMED for e in projections)


def _hours(first: datetime, last: datetime) -> dict[str, dict[str, str]]:
    return {
        edge: {"dateTime": moment.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"}
        for edge, moment in (("start", first), ("end", last))
    }


def test_an_occurrence_made_all_day_in_google_settles_in_outlook() -> None:
    """Read as another occurrence, it would have its whole series rebuilt on every run."""
    installation = _installation(TO_OUTLOOK)
    first = NOW + timedelta(hours=2)
    installation.google.seed(
        GOOGLE_CALENDAR,
        {
            "id": "standup",
            "summary": "Standup",
            "start": {"dateTime": first.isoformat(), "timeZone": "UTC"},
            "end": {"dateTime": (first + timedelta(hours=1)).isoformat(), "timeZone": "UTC"},
            "recurrence": ["RRULE:FREQ=DAILY;COUNT=5"],
        },
    )
    installation.run(TO_OUTLOOK)
    second = first + timedelta(days=1)
    installation.google.seed(
        GOOGLE_CALENDAR,
        {
            "id": f"standup_{second.strftime('%Y%m%dT%H%M%SZ')}",
            "summary": "Standup",
            "recurringEventId": "standup",
            "originalStartTime": {"dateTime": second.isoformat()},
            "start": {"date": second.date().isoformat()},
            "end": {"date": (second.date() + timedelta(days=1)).isoformat()},
        },
    )
    installation.run(TO_OUTLOOK)
    written = len(installation.graph.events.writes)

    installation.run(TO_OUTLOOK, TO_OUTLOOK)

    assert installation.graph.events.writes[written:] == []
    (series,) = installation.outlook_events()
    (exception,) = series.exceptions.values()
    assert exception["isAllDay"] is True


def test_an_occurrence_made_all_day_in_outlook_is_all_day_in_google() -> None:
    installation = _installation(TO_GOOGLE)
    first = NOW + timedelta(hours=2)
    second = first + timedelta(days=1)
    series = installation.graph.events.seed(
        MAILBOXES["work-account"][0],
        "work-calendar",
        {
            "subject": "Standup",
            "body": {"contentType": "text", "content": ""},
            "isAllDay": False,
            **_hours(first, first + timedelta(hours=1)),
            "recurrence": {
                "pattern": {"type": "daily", "interval": 1},
                "range": {
                    "type": "numbered",
                    "startDate": first.date().isoformat(),
                    "numberOfOccurrences": 5,
                    "recurrenceTimeZone": "UTC",
                },
            },
        },
    )
    installation.run(TO_GOOGLE)
    midnight = datetime.combine(second.date(), time())
    installation.graph.events._patch(
        MAILBOXES["work-account"][0],
        "work-calendar",
        f"{series}.occ.{second.date().isoformat()}",
        {"isAllDay": True, **_hours(midnight, midnight + timedelta(days=1))},
    )

    installation.run(TO_GOOGLE, TO_GOOGLE)

    (occurrence,) = [e for e in installation.google_events().values() if "recurringEventId" in e]
    assert occurrence["status"] == "confirmed"
    assert occurrence["start"] == {"date": second.date().isoformat()}
