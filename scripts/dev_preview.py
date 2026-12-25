"""Development-only preview of the Web UI with synthetic data.

    .venv/bin/python scripts/dev_preview.py

This never touches a real installation:

- It writes only to its own preview database, ``dev-preview.db`` in the repository root, and marks
  it so it will refuse to reset or seed any database it did not create, including the one
  ``CALENDAR_SYNC_DATABASE_PATH`` names.
- Settings are built explicitly, never from the environment, so ``.env`` credentials, OAuth
  clients, the master key, SMTP, webhooks, and the scheduler are never loaded.
- Google and Microsoft are replaced by a read-only fake that answers event lookups from synthetic
  data and refuses every write; connecting an account only returns to Settings.
- It listens on 127.0.0.1 only.

The script lives outside ``src/``, so it is not part of the Python package or the container image.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, cast

from calendar_sync.application.identity.identity_email import (
    EmailTest,
    EmailTestState,
    IdentityEmailReason,
    IdentityEmailSetup,
    IdentityEmailTests,
)
from calendar_sync.application.identity.registration_ports import RegistrationEmailRequest
from calendar_sync.application.identity.sign_in import SetUpInstallation
from calendar_sync.application.operations.activity import InspectActivityEvent
from calendar_sync.application.operations.installation_health import (
    GetInstallationHealth,
    HintSources,
)
from calendar_sync.application.operations.operator_overview import OperatorOverview, UserStatuses
from calendar_sync.application.operations.ports import CauseSighting, SchedulerProgress
from calendar_sync.application.operations.status import GetInstallationStatus
from calendar_sync.application.shared.ports import Clock
from calendar_sync.application.sync.account_ports import (
    AccountAuthorization,
    AccountCalendars,
    CalendarAccess,
    ConnectedAccountRepository,
    DiscoveredCalendar,
)
from calendar_sync.application.sync.accounts import DiscoverCalendars, ListConnectedAccounts
from calendar_sync.application.sync.errors import ProviderFailure
from calendar_sync.application.sync.lapsed_authorization import LapsedAuthorizations
from calendar_sync.application.sync.preview import PreviewSyncRule
from calendar_sync.application.sync.provider_descriptors import (
    ProviderConnection,
    ProviderDescriptor,
    ProviderDirectory,
)
from calendar_sync.application.sync.provider_ports import (
    CalendarProvider,
    CalendarReader,
    ProviderChangeSet,
)
from calendar_sync.bootstrap.adapters import Adapters
from calendar_sync.bootstrap.config import Settings
from calendar_sync.bootstrap.container import Container, build_adapters, compose
from calendar_sync.bootstrap.shared import UserServices
from calendar_sync.domain.access import Role, User, UserId, UserState
from calendar_sync.domain.accounts import ConnectedAccount, ConnectedAccountState, ProviderKind
from calendar_sync.domain.audit import AuditAction, AuditEntry, AuditOutcome, RecordedEvent
from calendar_sync.domain.causes import Cause
from calendar_sync.domain.changes import SourceChange, SourceObservation
from calendar_sync.domain.model import (
    AllDayRange,
    CalendarEndpoint,
    CalendarEvent,
    CalendarId,
    ConnectedAccountId,
    EventId,
    EventRef,
    EventStatus,
    InvitationResponse,
    OccurrenceIdentity,
    Recurrence,
    SyncReason,
    SyncRule,
    SyncRuleId,
    SyncRuleState,
    TimedInterval,
    occurrence_start,
)
from calendar_sync.domain.providers import ProviderFailureKind
from calendar_sync.domain.runs import RuleRunOutcome, RunKind
from calendar_sync.domain.services import (
    EventProjector,
    ProjectionFingerprinter,
    SyncDecisionService,
)
from calendar_sync.infrastructure.google.guide import GOOGLE
from calendar_sync.infrastructure.microsoft.guide import MICROSOFT
from calendar_sync.infrastructure.persistence.activity_queries import SqliteActivityQueries
from calendar_sync.infrastructure.persistence.registration_admission import (
    SqliteRegistrationAdmission,
)
from calendar_sync.infrastructure.persistence.registration_readiness import (
    SqliteRegistrationReadiness,
)
from calendar_sync.infrastructure.persistence.sqlite.unit_of_work import SqliteUnitOfWorkFactory
from calendar_sync.infrastructure.security import CredentialCipher, HistoryCipher, token_hash

if TYPE_CHECKING or __package__:
    from scripts.dev_preview_plan_holds import PlanHoldsFixture, seed_plan_holds
    from scripts.dev_preview_sign_in import SignInFixture, sign_in_fixture
else:
    from dev_preview_plan_holds import PlanHoldsFixture, seed_plan_holds
    from dev_preview_sign_in import SignInFixture, sign_in_fixture

REPOSITORY = Path(__file__).resolve().parents[1]
PREVIEW_DATABASE = REPOSITORY / "dev-preview.db"
PREVIEW_EMAIL = "preview@preview.test"
# Simple to type, and long enough for the password policy.
PREVIEW_PASSWORD = "previewpreview"  # noqa: S105
ROBIN_EMAIL = "robin@example.test"
"""A second, ordinary User in every scenario but setup: healthy, unless one of their accounts lapsed
for the Cause Sam's did."""
MARKER_TABLE = "dev_preview_marker"

PROOF_TOKEN = "preview-verification-proof"  # noqa: S105
INVITATION_TOKEN = "preview-invitation"  # noqa: S105
FINGERPRINT = "development-preview-only"


class RegistrationFixture(StrEnum):
    READY_OPEN = "readyOpen"
    UNAVAILABLE = "unavailable"
    INVITATION_ONLY = "invitationOnly"


@dataclass(frozen=True, slots=True)
class _SyntheticQueue:
    tests: IdentityEmailTests
    clock: Clock
    database: Path

    def submit_registration(self, _request: RegistrationEmailRequest) -> bool:
        """Accept generically without retaining an address or sending mail."""
        return True

    def submit(self, test: EmailTest) -> bool:
        self.tests.record_success(test, "preview@preview.test", self.clock.now())
        return True

    def state(self, _actor: UserId) -> EmailTestState:
        return EmailTestState.ACCEPTED


def registration_fixture(
    container: Container, path: Path, clock: Clock, fixture: RegistrationFixture
) -> Container:
    """Exercise real admission/completion against a fixed proof in the marked preview database."""
    now = clock.now()
    unavailable = fixture is RegistrationFixture.UNAVAILABLE
    setup = IdentityEmailSetup(
        None if unavailable else FINGERPRINT,
        IdentityEmailReason.SMTP_MISSING if unavailable else None,
    )
    readiness = SqliteRegistrationReadiness(path, setup)
    queue = _SyntheticQueue(container.identity_email.show.tests, clock, path)
    with closing(sqlite3.connect(path)) as connection, connection:
        policy = "invitation_only" if fixture is RegistrationFixture.INVITATION_ONLY else "open"
        connection.execute(
            "UPDATE installation_settings SET registration_policy = ? WHERE singleton = 1",
            (policy,),
        )
        connection.execute(
            "UPDATE identity_email_readiness SET fingerprint = ?, tested_at = ? "
            "WHERE singleton = 1",
            (FINGERPRINT, now.isoformat()),
        )
        connection.execute(
            "INSERT INTO registration_proofs (token_hash, email, created_at, expires_at) "
            "VALUES (?, ?, ?, ?)",
            (
                token_hash(PROOF_TOKEN),
                "new-user@example.test",
                now.isoformat(),
                (now + timedelta(hours=24)).isoformat(),
            ),
        )
        connection.execute(
            "INSERT INTO invitations (id, token_hash, created_by, created_at, expires_at) "
            "VALUES (?, ?, (SELECT id FROM users WHERE email = ?), ?, ?)",
            (
                "preview-invitation",
                token_hash(INVITATION_TOKEN),
                "preview@preview.test",
                now.isoformat(),
                (now + timedelta(days=7)).isoformat(),
            ),
        )
    return _with_fixture_services(container, setup, readiness, queue)


def _with_fixture_services(
    container: Container,
    setup: IdentityEmailSetup,
    readiness: SqliteRegistrationReadiness,
    queue: _SyntheticQueue,
) -> Container:
    registrations = container.registrations
    admission = SqliteRegistrationAdmission(
        queue.database, CredentialCipher.generate_key(), queue.clock
    )
    identity_email = container.identity_email
    return replace(
        container,
        registrations=replace(
            registrations,
            readiness=readiness,
            request=replace(
                registrations.request,
                readiness=readiness,
                fingerprint=setup.fingerprint,
                queue=queue,
                admission=admission,
            ),
            check=replace(registrations.check, fingerprint=setup.fingerprint, admission=admission),
            complete=replace(
                registrations.complete, fingerprint=setup.fingerprint, admission=admission
            ),
        ),
        identity_email=replace(
            identity_email,
            show=replace(identity_email.show, setup=setup, queue=queue),
            request_test=replace(identity_email.request_test, setup=setup, queue=queue),
        ),
        administration=replace(
            container.administration,
            set_registration_policy=replace(
                container.administration.set_registration_policy, fingerprint=setup.fingerprint
            ),
        ),
    )


class NotAPreviewDatabase(RuntimeError):
    """The target database was not created by this script, so it must not be changed."""


@dataclass(frozen=True, slots=True)
class _FixedClock:
    """The preview's own fictional "now": its seeded history stays current no matter how long
    after it was generated the preview is actually opened."""

    moment: datetime

    def now(self) -> datetime:
        return self.moment


@dataclass(frozen=True, slots=True)
class _RecentSchedulerHeartbeat:
    """Reports a pass that completed moments ago.

    The preview never configures a master key, so `compose` never builds a real scheduler; without
    this, every scenario with an enabled rule would read "stalled" instead of its own health, since
    Installation Status correctly treats "no scheduler at all" that way for a real installation.
    Like a real pass, it lists the scenario's enabled rules, so a stale one can read overdue.
    """

    clock: Clock
    listed: frozenset[str]

    def progress(self) -> SchedulerProgress:
        now = self.clock.now()
        return SchedulerProgress(
            running_since=now,
            pass_started_at=None,
            last_completed_at=now,
            last_pass_rule_ids=self.listed,
        )


def reset_preview_database(path: Path) -> None:
    """Delete a previous preview database; refuse anything else, including the configured one."""
    configured = Path(os.environ.get("CALENDAR_SYNC_DATABASE_PATH", "./calendar-sync.db"))
    if path.resolve() == configured.resolve():
        raise NotAPreviewDatabase(f"{path} is the configured installation database")
    if not path.exists():
        return
    with closing(sqlite3.connect(path)) as connection:
        marked = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (MARKER_TABLE,)
        ).fetchone()
    if marked is None:
        raise NotAPreviewDatabase(f"{path} was not created by the development preview")
    for candidate in (path, path.with_name(f"{path.name}-wal"), path.with_name(f"{path.name}-shm")):
        candidate.unlink(missing_ok=True)


# Three synthetic identities make Sam's different contexts legible: the same fictional person
# appears in each portrait, while the email domains and styling show Personal, Family, and Work.
# Personal and Family are Google accounts and Work is a Microsoft account, so rules between them
# cross providers. Local generated portraits keep it deterministic and offline; a real installation
# uses the profile photo its provider returns instead.
PERSONAL_ACCOUNT = ConnectedAccountId("preview-sam-personal")
FAMILY_ACCOUNT = ConnectedAccountId("preview-sam-family")
WORK_ACCOUNT = ConnectedAccountId("preview-sam-work")
PERSONAL = CalendarEndpoint(PERSONAL_ACCOUNT, CalendarId("sam@personal.example"))
FAMILY = CalendarEndpoint(FAMILY_ACCOUNT, CalendarId("sam@family.example"))
WORK = CalendarEndpoint(WORK_ACCOUNT, CalendarId("sam@work.example"))
ACCOUNTS = (
    ConnectedAccount(
        PERSONAL_ACCOUNT,
        "Sam Rivera",
        "sam@personal.example",
        ConnectedAccountState.CONNECTED,
        avatar_url="/avatars/sam-personal.png",
        provider=ProviderKind.GOOGLE,
    ),
    ConnectedAccount(
        FAMILY_ACCOUNT,
        "Sam Rivera",
        "sam@family.example",
        ConnectedAccountState.CONNECTED,
        avatar_url="/avatars/sam-family.png",
        provider=ProviderKind.GOOGLE,
    ),
    ConnectedAccount(
        WORK_ACCOUNT,
        "Sam Rivera",
        "sam@work.example",
        ConnectedAccountState.CONNECTED,
        avatar_url="/avatars/sam-work.png",
        provider=ProviderKind.OUTLOOK,
    ),
)
CALENDARS = {
    "preview-sam-personal": [
        DiscoveredCalendar(
            "sam@personal.example", "Personal", access=CalendarAccess.OWNER, primary=True
        )
    ],
    "preview-sam-family": [
        DiscoveredCalendar(
            "sam@family.example", "Family", access=CalendarAccess.OWNER, primary=True
        )
    ],
    "preview-sam-work": [
        DiscoveredCalendar("sam@work.example", "Work", access=CalendarAccess.OWNER, primary=True)
    ],
}


@dataclass(frozen=True)
class SyntheticEvent:
    title: str
    day: int
    hour: int | None = 9
    status: EventStatus = EventStatus.CONFIRMED
    recurring: bool = False
    response: InvitationResponse = InvitationResponse.ACCEPTED
    birthday: bool = False


# Event identifiers the seed refers to; "deleted-event" is deliberately absent.
EVENTS = {
    "dentist": SyntheticEvent("Dentist appointment", 2, 11),
    "gym": SyntheticEvent("Gym with Alex", 3, 7, recurring=True),
    "school": SyntheticEvent("School pickup", 3, 15),
    "piano": SyntheticEvent("Piano lesson", 4, 17, recurring=True),
    "dinner": SyntheticEvent("Dinner at Marta's", 5, 19, EventStatus.CANCELLED),
    "flight": SyntheticEvent("Flight to Lisbon", 6, 8),
    "vet": SyntheticEvent("Vet check-up", 7, 10),
    "pta": SyntheticEvent("PTA meeting", 8, 18),
    "holiday": SyntheticEvent("Bank holiday", 9, None),
    "yoga": SyntheticEvent("Yoga", 10, 7, recurring=True),
    "standup": SyntheticEvent("Team standup", 1, 9, recurring=True),
    # Rows a Rule Preview shows apart: past, declined, answered Maybe, and a provider birthday.
    "book-club": SyntheticEvent("Book club", -6, 19),
    "lunch": SyntheticEvent("Lunch with Sam", 1, 13, response=InvitationResponse.DECLINED),
    "review": SyntheticEvent("Design review", 2, 14, response=InvitationResponse.TENTATIVE),
    "birthday": SyntheticEvent("Mum's birthday", 4, None, birthday=True),
    # Far enough ahead to fall in a later year, so its date must name the year.
    "reunion": SyntheticEvent("School reunion", 1365, 18),
}


class PreviewCalendar:
    """Read-only stand-in for both providers: event lookups answer from synthetic data."""

    def __init__(self, today: datetime) -> None:
        self.today = today.replace(hour=0, minute=0, second=0, microsecond=0)

    def get_event(self, reference: EventRef) -> CalendarEvent | None:
        synthetic = EVENTS.get(reference.event_id.value.removeprefix("copy-"))
        if synthetic is None:
            return None
        starts = self.today + timedelta(days=synthetic.day)
        time: TimedInterval | AllDayRange
        if synthetic.hour is None:
            time = AllDayRange(starts.date(), (starts + timedelta(days=1)).date())
        else:
            begins = starts + timedelta(hours=synthetic.hour)
            time = TimedInterval(begins, begins + timedelta(hours=1))
        projection = reference.event_id.value.startswith("copy-")
        return CalendarEvent(
            reference=reference,
            time=time,
            revision="preview",
            title="Busy" if projection else synthetic.title,
            status=synthetic.status,
            recurrence=Recurrence(("RRULE:FREQ=WEEKLY",)) if synthetic.recurring else None,
            web_link="https://calendar.google.com/calendar/",
            response=synthetic.response,
            is_birthday=synthetic.birthday,
        )

    def changes(
        self, calendar: CalendarEndpoint, _cursor: str | None, not_ended_before: datetime
    ) -> ProviderChangeSet:
        """Every synthetic event, as each calendar's first listing, so a Rule Preview has rows."""
        events = (self.get_event(EventRef(calendar, EventId(event_id))) for event_id in EVENTS)
        listed = tuple(
            event
            for event in events
            if event is not None and not event.ended_before(not_ended_before)
        )
        return ProviderChangeSet(
            (*listed, *self._changed_dates(calendar)), "preview", complete=True
        )

    def _changed_dates(self, calendar: CalendarEndpoint) -> tuple[CalendarEvent, ...]:
        """Two dates of the weekly gym series edited on their own: one moved, one cancelled."""
        series = self.get_event(EventRef(calendar, EventId("gym")))
        if series is None or not isinstance(series.time, TimedInterval):
            return ()
        moved_slot = series.time.starts_at + timedelta(weeks=1)
        cancelled_slot = series.time.starts_at + timedelta(weeks=2)
        moved_to = moved_slot + timedelta(hours=2)
        return (
            replace(
                series,
                reference=EventRef(calendar, EventId("gym_moved")),
                time=TimedInterval(moved_to, moved_to + timedelta(hours=1)),
                recurrence=None,
                occurrence=OccurrenceIdentity(EventId("gym"), occurrence_start(moved_slot)),
            ),
            replace(
                series,
                reference=EventRef(calendar, EventId("gym_cancelled")),
                time=None,
                status=EventStatus.CANCELLED,
                recurrence=None,
                occurrence=OccurrenceIdentity(EventId("gym"), occurrence_start(cancelled_slot)),
            ),
        )

    def has_live_occurrences(self, *_: object) -> bool:
        return True

    def __getattr__(self, name: str) -> Any:
        def refuse(*_: object, **__: object) -> NoReturn:
            raise ProviderFailure(
                ProviderFailureKind.PERMANENT, f"the development preview cannot {name}"
            )

        return refuse


@dataclass(frozen=True)
class PreviewAccounts:
    accounts: tuple[ConnectedAccount, ...]

    def list(self) -> tuple[ConnectedAccount, ...]:
        return self.accounts


class PreviewProviders:
    """Calendar discovery for both providers; connecting an account returns to Settings."""

    def calendars(self, account_id: ConnectedAccountId) -> list[DiscoveredCalendar]:
        return CALENDARS.get(account_id.value, [])

    def authorization_url(self, *_: object) -> str:
        return "/settings/connections"

    def __getattr__(self, name: str) -> Any:
        def refuse(*_: object, **__: object) -> NoReturn:
            raise RuntimeError(f"the development preview cannot {name}")

        return refuse


class Scenario(StrEnum):
    """The Overview state the preview starts in, so every health state can be seen."""

    REVIEW = "review"
    """Blocked events, one persisting into an Incident; every rule keeps running."""
    HEALTHY = "healthy"
    STOPPED = "stopped"
    """Google stopped accepting the Personal account, so both of its rules stopped for it."""
    WAITING = "waiting"
    """Google is limiting Family → Work's requests; the rule keeps retrying by itself."""
    SEVERAL = "several"
    """Stopped, waiting, and blocked at once, so the Overview lists every problem."""
    PAUSED = "paused"
    SETUP = "setup"
    """A new installation: no calendar account, rule, or history."""
    API_DISABLED = "api-disabled"
    """Sam and Robin both lost Google because the Calendar API is off: the administrator's Cause,
    which Installation Health suggests and only Sam, the administrator, can fix."""
    ACCESS_REVOKED = "access-revoked"
    """Sam and Robin both lost Google a week after connecting: each reauthorizes, and Installation
    Health suggests the OAuth app is in Testing mode."""
    OUTLOOK_CLIENT = "outlook-client"
    """Sam and Robin both lost their Microsoft accounts because Microsoft no longer accepts the
    installation's client secret: the administrator's Cause, on the Outlook side."""


# Why each scenario's Personal account lapsed (ADR 0031).
_LAPSE_CAUSES = {
    Scenario.STOPPED: Cause.ACCESS_REVOKED,
    Scenario.SEVERAL: Cause.ACCESS_REVOKED,
    Scenario.API_DISABLED: Cause.API_DISABLED,
    Scenario.ACCESS_REVOKED: Cause.ACCESS_REVOKED,
    Scenario.OUTLOOK_CLIENT: Cause.OAUTH_CLIENT_INVALID,
}
# The scenarios with Robin, who shares the Cause of Sam's lapse.
_SHARED = frozenset({Scenario.API_DISABLED, Scenario.ACCESS_REVOKED, Scenario.OUTLOOK_CLIENT})


_EXPIRED = frozenset(_LAPSE_CAUSES)
_LIMITED = frozenset({Scenario.WAITING, Scenario.SEVERAL})
_BLOCKED = frozenset({Scenario.REVIEW, Scenario.SEVERAL})
LIMITED_RULE = SyncRuleId("preview-family-work")


def _lapsed_account(scenario: Scenario) -> ConnectedAccountId:
    """Sam's account whose provider stopped accepting it: Work when the Cause is Microsoft's."""
    return WORK_ACCOUNT if scenario is Scenario.OUTLOOK_CLIENT else PERSONAL_ACCOUNT


def _lapsed_provider(scenario: Scenario) -> ProviderKind:
    return ProviderKind.OUTLOOK if scenario is Scenario.OUTLOOK_CLIENT else ProviderKind.GOOGLE


def _scenario_accounts(scenario: Scenario, now: datetime) -> tuple[ConnectedAccount, ...]:
    if scenario is Scenario.SETUP:
        return ()
    if scenario in _EXPIRED:
        # Lapsed Authorization: still connected, but its provider no longer accepts it (ADR 0027).
        lapsed_at = now - timedelta(minutes=60)
        return tuple(
            replace(account, authorization_lapsed_at=lapsed_at)
            if account.id == _lapsed_account(scenario)
            else account
            for account in ACCOUNTS
        )
    return ACCOUNTS


def _scenario_rules(scenario: Scenario) -> tuple[SyncRule, ...]:
    if scenario is Scenario.PAUSED:
        return tuple(replace(rule, state=SyncRuleState.PAUSED) for rule in PREVIEW_RULES)
    if scenario in _EXPIRED:
        lapsed = _lapsed_account(scenario)
        return tuple(
            rule.degrade(awaiting_reauthorization=True) if _uses(rule, lapsed) else rule
            for rule in PREVIEW_RULES
        )
    return PREVIEW_RULES


def _enabled_rule_ids(scenario: Scenario) -> frozenset[str]:
    return frozenset(
        rule.id.value for rule in _scenario_rules(scenario) if rule.state is SyncRuleState.ENABLED
    )


def _uses(rule: SyncRule, account: ConnectedAccountId) -> bool:
    return account in {rule.source.connected_account_id, rule.destination.connected_account_id}


def build_preview_container(
    path: Path = PREVIEW_DATABASE,
    now: datetime | None = None,
    *,
    scenario: Scenario = Scenario.REVIEW,
    registration: RegistrationFixture | None = None,
    sign_in: SignInFixture | None = None,
    plan_holds: PlanHoldsFixture | None = None,
    origin: str = "http://127.0.0.1:8001",
) -> Container:
    if plan_holds is not None and scenario is not Scenario.HEALTHY:
        raise ValueError("Plan Hold fixtures require --scenario healthy")
    reset_preview_database(path)
    # Explicit settings: nothing is read from the environment or .env.
    settings = Settings(path)
    adapters = build_adapters(settings)
    # A key of this process only, so seeded Source Changes can be unsealed; it never syncs.
    history = HistoryCipher(CredentialCipher.generate_key())
    adapters = replace(
        adapters,
        unit_of_work=SqliteUnitOfWorkFactory(path, adapters.clock, history).for_user,
        activity=lambda user: SqliteActivityQueries(path, user, history),
    )
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(f"CREATE TABLE {MARKER_TABLE} (created_at TEXT NOT NULL)")
        # The marker table name is a constant.
        connection.execute(
            f"INSERT INTO {MARKER_TABLE} VALUES (?)",  # noqa: S608
            (adapters.clock.now().isoformat(),),
        )
    moment = now or adapters.clock.now()
    preview_clock = _FixedClock(moment)
    providers = PreviewProviders()
    composed = compose(settings, adapters)
    sams = PreviewAccounts(_scenario_accounts(scenario, moment))
    robins = PreviewAccounts(_robin_accounts(moment, _robin_lapse(scenario)))

    def preview_services(user: UserId) -> UserServices:
        services = composed.for_user(user)
        units = adapters.unit_of_work(user)
        accounts = cast(ConnectedAccountRepository, robins if user == ROBIN else sams)
        # Only reads are substituted: without a master key nothing synchronizes or writes.
        return replace(
            services,
            inspect_activity_event=InspectActivityEvent(
                adapters.activity(user), units, cast(CalendarProvider, PreviewCalendar(moment))
            ),
            list_connected_accounts=ListConnectedAccounts(units, accounts),
            # Your plan counts the same accounts, so Connect stops at a Plan's account limit.
            show_own_plan=replace(services.show_own_plan, accounts=accounts),
            discover_calendars=DiscoverCalendars(
                cast(AccountCalendars, providers),
                units,
                accounts,
                LapsedAuthorizations(
                    units, adapters.incidents(user), adapters.clock, adapters.locks
                ),
            ),
            # Previews read the synthetic calendar and write nothing to it.
            preview_sync_rule=PreviewSyncRule(
                units,
                cast(CalendarReader, PreviewCalendar(moment)),
                EventProjector(),
                preview_clock,
                SyncDecisionService(EventProjector(), ProjectionFingerprinter()),
                adapters.locks,
            ),
            # The preview has no scheduler (no master key is ever configured here); a heartbeat
            # that always reports a recent pass keeps each scenario's own health visible instead
            # of "stalled", which is correct for a real installation with no scheduler at all.
            # The clock is pinned to the preview's own fictional `moment`, so its seeded history
            # never reads as overdue just because real time moved on since it was generated.
            get_installation_status=GetInstallationStatus(
                services.list_sync_rules,
                adapters.operations(user),
                preview_clock,
                _RecentSchedulerHeartbeat(preview_clock, _enabled_rule_ids(scenario)),
            ),
        )

    # The Operator Overview reads every User's status with the same heartbeat and pinned clock,
    # so People shows each preview User's health as their own Overview does.
    statuses = UserStatuses(
        adapters.installation_units,
        adapters.locks,
        preview_clock,
        _RecentSchedulerHeartbeat(preview_clock, _enabled_rule_ids(scenario)),
    )
    container = replace(
        composed,
        # Each provider's names and troubleshooting sections, with a flow that refuses to connect.
        providers=ProviderDirectory(
            (
                ProviderDescriptor(
                    GOOGLE,
                    configured=True,
                    connection=ProviderConnection(
                        cast(AccountAuthorization, providers), settings.google_redirect_uri
                    ),
                    calendars=cast(AccountCalendars, providers),
                ),
                ProviderDescriptor(
                    MICROSOFT,
                    configured=True,
                    connection=ProviderConnection(
                        cast(AccountAuthorization, providers), settings.microsoft_redirect_uri
                    ),
                    calendars=cast(AccountCalendars, providers),
                ),
            )
        ),
        account_calendars=cast(AccountCalendars, providers),
        user_services=preview_services,
        installation_health=GetInstallationHealth(
            adapters.users,
            lambda users: {user: status.health for user, status in statuses.of(users).items()},
            None,
            preview_clock,
            HintSources(_failure_causes(adapters), (GOOGLE, MICROSOFT)),
        ),
        operator_overview=OperatorOverview(
            adapters.users,
            statuses,
            adapters.installation_units,
            preview_clock,
            adapters.allowances,
            adapters.plan_catalog,
            adapters.plan_assignments,
        ),
    )
    SetUpInstallation(
        adapters.users, adapters.passwords, adapters.sessions, adapters.ids, adapters.clock
    ).execute(PREVIEW_EMAIL, PREVIEW_PASSWORD)
    if scenario is not Scenario.SETUP:
        _seed(adapters, path, preview_user(path), moment, scenario)
    # A new installation has only its first User.
    if scenario is not Scenario.SETUP:
        _seed_robin(adapters, path, moment, scenario)
    if plan_holds is not None:
        seed_plan_holds(adapters, ROBIN, moment, plan_holds)
    if registration is not None:
        container = registration_fixture(container, path, adapters.clock, registration)
    if sign_in is not None:
        container = sign_in_fixture(container, adapters, preview_user(path), sign_in, origin, path)
    return container


def preview_user(path: Path) -> UserId:
    """Sam, the preview's administrator, who owns everything it seeds but Robin's."""
    with closing(sqlite3.connect(path)) as connection:
        found = connection.execute("SELECT id FROM users WHERE email = ?", (PREVIEW_EMAIL,))
        return UserId(str(found.fetchone()[0]))


def _failure_causes(adapters: Adapters) -> Callable[[datetime], Sequence[CauseSighting]]:
    def read(since: datetime) -> Sequence[CauseSighting]:
        with adapters.installation_units() as installation:
            return installation.failure_causes(since)

    return read


ROBIN = UserId("preview-robin")
ROBIN_PERSONAL = ConnectedAccountId("preview-robin-personal")
ROBIN_WORK = ConnectedAccountId("preview-robin-work")
ROBIN_RULE = SyncRule(
    id=SyncRuleId("preview-robin-personal-work"),
    source=CalendarEndpoint(ROBIN_PERSONAL, CalendarId("robin@personal.example")),
    destination=CalendarEndpoint(ROBIN_WORK, CalendarId("robin@work.example")),
    state=SyncRuleState.ENABLED,
)
ROBIN_CALENDARS = {
    ROBIN_PERSONAL: DiscoveredCalendar(
        "robin@personal.example", "Robin", access=CalendarAccess.OWNER, primary=True
    ),
    ROBIN_WORK: DiscoveredCalendar(
        "robin@work.example", "Studio", access=CalendarAccess.OWNER, primary=True
    ),
}
# Robin's Personal account is Google's and their Work account is Microsoft's.
ROBIN_PROVIDERS = {ROBIN_PERSONAL: ProviderKind.GOOGLE, ROBIN_WORK: ProviderKind.OUTLOOK}
# Robin connected a week before Google stopped accepting the grant, as Testing mode does.
ROBIN_AUTHORIZED_BEFORE = timedelta(days=7, hours=1)


def _robin_lapse(scenario: Scenario) -> ConnectedAccountId | None:
    """Robin's account that lapsed with Sam's, for the same Cause and provider; none otherwise."""
    if scenario not in _SHARED:
        return None
    return ROBIN_WORK if _lapsed_provider(scenario) is ProviderKind.OUTLOOK else ROBIN_PERSONAL


def _robin_accounts(
    now: datetime, lapsed: ConnectedAccountId | None
) -> tuple[ConnectedAccount, ...]:
    lapsed_at = now - timedelta(minutes=50)
    return tuple(
        ConnectedAccount(
            account,
            "Robin Okafor",
            calendar.id,
            ConnectedAccountState.CONNECTED,
            provider=ROBIN_PROVIDERS[account],
            authorization_lapsed_at=lapsed_at if account == lapsed else None,
        )
        for account, calendar in ROBIN_CALENDARS.items()
    )


def _seed_robin(adapters: Adapters, path: Path, now: datetime, scenario: Scenario) -> None:
    """Robin, an ordinary User, whose account lapsed for the Cause Sam's did, if they share one."""
    lapsed = _robin_lapse(scenario)
    cause = _LAPSE_CAUSES[scenario] if lapsed else None
    provider = _lapsed_provider(scenario)
    adapters.users.add(
        User(ROBIN, ROBIN_EMAIL, Role.USER, UserState.ACTIVE, now - timedelta(days=20)),
        adapters.passwords.hash(PREVIEW_PASSWORD),
    )
    authorized = (now - ROBIN_AUTHORIZED_BEFORE).isoformat()
    opened = (now - timedelta(minutes=50)).isoformat()
    with closing(sqlite3.connect(path)) as connection, connection:
        # People is shown once someone else may join.
        connection.execute(
            "UPDATE installation_settings SET registration_policy = 'invitation_only'"
        )
        connection.executemany(
            """
            INSERT INTO connected_accounts (
                id, user_id, provider, display_name, email, encrypted_credentials,
                state, created_at, updated_at, authorization_lapsed_at
            ) VALUES (?, ?, ?, ?, ?, x'00', ?, ?, ?, ?)
            """,
            [
                (
                    account.id.value,
                    ROBIN.value,
                    account.provider.value,
                    account.display_name,
                    account.email,
                    account.state.value,
                    authorized,
                    authorized,
                    _stored_time(account.authorization_lapsed_at),
                )
                for account in _robin_accounts(now, lapsed)
            ],
        )
    with adapters.unit_of_work(ROBIN)() as uow:
        uow.rules.add(
            ROBIN_RULE if cause is None else ROBIN_RULE.degrade(awaiting_reauthorization=True)
        )
        uow.run_outcomes.record(
            RuleRunOutcome(ROBIN_RULE.id, RunKind.SYNC, now - timedelta(hours=2), succeeded=True)
        )
        for account, calendar in ROBIN_CALENDARS.items():
            uow.calendar_names.remember(account, [calendar])
        uow.commit()
    if lapsed is None or cause is None:
        return
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            """
            INSERT INTO incidents (
                id, deduplication_key, rule_id, account_id, category, state, summary,
                opened_at, updated_at, message_code, message_params, cause, user_id, provider
            ) VALUES (?, ?, NULL, ?, ?, 'open', ?, ?, ?, 'authorization_lapsed', ?, ?, ?, ?)
            """,
            (
                f"authorization:{lapsed.value}",
                f"authorization:{lapsed.value}",
                lapsed.value,
                _LAPSE_KINDS[cause],
                _lapse_summary(cause, provider),
                opened,
                (now - timedelta(minutes=3)).isoformat(),
                json.dumps({"kind": _LAPSE_KINDS[cause], "provider": provider.value}),
                cause.value,
                ROBIN.value,
                provider.value,
            ),
        )


# How a provider refuses for each Cause a preview lapse has, as the service records it.
_LAPSE_KINDS = {
    Cause.ACCESS_REVOKED: ProviderFailureKind.AUTHENTICATION,
    Cause.API_DISABLED: ProviderFailureKind.AUTHORIZATION,
    Cause.OAUTH_CLIENT_INVALID: ProviderFailureKind.AUTHENTICATION,
}
_CALENDAR_NAMES = {ProviderKind.GOOGLE: "Google Calendar", ProviderKind.OUTLOOK: "Outlook"}


def _lapse_summary(cause: Cause, provider: ProviderKind) -> str:
    """The lapse's summary, worded as the service words it."""
    calendar = _CALENDAR_NAMES[provider]
    if _LAPSE_KINDS[cause] is ProviderFailureKind.AUTHENTICATION:
        return f"Authorization for {calendar} expired"
    return f"Access to {calendar} was denied"


PREVIEW_RULES = (
    SyncRule(
        id=SyncRuleId("preview-personal-work"),
        source=PERSONAL,
        destination=WORK,
        state=SyncRuleState.ENABLED,
    ),
    SyncRule(
        id=SyncRuleId("preview-family-work"),
        source=FAMILY,
        destination=WORK,
        state=SyncRuleState.ENABLED,
    ),
    SyncRule(
        id=SyncRuleId("preview-work-personal"),
        source=WORK,
        destination=PERSONAL,
        state=SyncRuleState.ENABLED,
    ),
)


@dataclass(frozen=True)
class SeededEntry:
    """One synthetic Audit Entry, described by the values that vary across the history."""

    minutes_ago: int
    rule: str
    run: str | None
    action: str
    reason: str | None
    event: str | None
    projection: bool = True
    title: str | None = None
    """Overrides the recorded title, as Google's reports of renamed or deleted events do."""


def _history() -> Iterator[SeededEntry]:
    personal, family = "preview-personal-work", "preview-family-work"
    entry = SeededEntry
    # Oldest first, so identifiers ascend with time like a real history.
    yield entry(60 * 30, "preview-removed-rule", None, "create", "source_created", "standup")
    yield entry(60 * 29, "preview-removed-rule", None, "rule_removed", None, None)
    for event in ("dentist", "gym", "school", "piano", "pta", "vet", "dinner"):
        yield entry(60 * 26, personal, "preview-run-1", "create", "source_created", event)
    yield entry(
        60 * 26, personal, "preview-run-1", "create", "source_created", "flight", title="Flight"
    )
    yield entry(60 * 26, personal, "preview-run-1", "ignore", "all_day_excluded", "holiday", False)
    for event in ("dentist", "gym", "school", "piano", "pta"):
        yield entry(60 * 5, personal, "preview-run-2", "ignore", "projection_current", event)
    yield entry(60 * 5, personal, "preview-run-2", "update", "source_changed", "flight")
    yield entry(60 * 4, family, "preview-run-3", "create", "source_created", "yoga")
    yield entry(60 * 4, family, "preview-run-3", "ignore", "occurrence_current", "yoga")
    yield entry(60 * 4, family, "preview-run-3", "update", "occurrence_changed", "piano")
    for event in ("gym", "school", "piano", "dentist"):
        yield entry(60, personal, "preview-run-4", "ignore", "projection_current", event)
    yield entry(60, personal, "preview-run-4", "update", "destination_drift_repaired", "flight")
    yield entry(
        60, personal, "preview-run-4", "conflict", "destination_ownership_inconsistent", "vet"
    )
    # Runs that only confirmed events were up to date, as scheduled checks usually do.
    for minutes, run in ((50, "preview-quiet-1"), (40, "preview-quiet-2")):
        for event in ("dentist", "gym", "school"):
            yield entry(minutes, personal, run, "ignore", "projection_current", event)
    # A reconciliation large enough that its no-change checks load in pages.
    for _ in range(150):
        yield entry(30, family, "preview-reconcile", "ignore", "projection_current", "yoga")
    yield entry(30, family, "preview-reconcile", "update", "occurrence_drift_repaired", "piano")
    # Google reports a deleted event without its title; Activity names it from earlier entries.
    yield entry(20, personal, "preview-run-5", "delete", "source_cancelled", "dinner", title="")
    yield entry(20, personal, "preview-run-5", "delete", "source_cancelled", "deleted-event")
    yield entry(20, personal, "preview-run-5", "ignore", "projection_current", "gym")
    # The same repair on consecutive runs, which Recent changes counts on one line.
    for minutes, run in ((15, "preview-run-6"), (10, "preview-run-7")):
        yield entry(minutes, personal, run, "create", "projection_missing", "gym")
    # An occurrence the destination series does not have, blocked after checking the series.
    yield entry(8, family, "preview-run-8", "conflict", "destination_occurrence_missing", "piano")
    yield entry(5, personal, None, "policy_changed", None, None)
    # Answers to invitations: accepting a Maybe, declining, and one not answered yet.
    yield entry(3, personal, "preview-run-9", "update", "source_changed", "pta")
    yield entry(3, personal, "preview-run-9", "delete", "declined_removed", "school")
    yield entry(3, personal, "preview-run-9", "ignore", "awaiting_response", "dentist", False)


def _audit_entry(seeded: SeededEntry, calendar: PreviewCalendar, now: datetime) -> AuditEntry:
    event = seeded.event
    # Entries of the removed rule predate recorded events, as an upgraded installation's do.
    found = (
        calendar.get_event(EventRef(PERSONAL, EventId(event)))
        if event and seeded.rule != "preview-removed-rule"
        else None
    )
    recorded = RecordedEvent.of(found) if found else None
    if recorded is not None and seeded.title is not None:
        recorded = replace(recorded, title=seeded.title)
    change = _preview_change(found, seeded) if found else None
    return AuditEntry(
        occurred_at=now - timedelta(minutes=seeded.minutes_ago),
        rule_id=SyncRuleId(seeded.rule),
        action=AuditAction(seeded.action),
        outcome={"ignore": AuditOutcome.SKIPPED, "conflict": AuditOutcome.BLOCKED}.get(
            seeded.action, AuditOutcome.COMPLETED
        ),
        source_event_id=event,
        destination_event_id=f"copy-{event}" if event and seeded.projection else None,
        reason=SyncReason(seeded.reason) if seeded.reason is not None else None,
        run_id=seeded.run,
        event=recorded,
        change=change,
    )


# Seeded Source Changes: an update, and a guest change a Busy-Only rule does not show.
PREVIEW_CHANGES = {
    ("preview-run-2", "flight"): {
        "title": "Flight",
        "description": "Gate B12",
        "guests": ("ana@example.com", "ben@example.com"),
    },
    ("preview-run-4", "gym"): {"guests": ("ana@example.com",)},
    ("preview-run-9", "pta"): {"response": InvitationResponse.TENTATIVE},
}


def _preview_change(found: CalendarEvent, seeded: SeededEntry) -> SourceChange | None:
    earlier = PREVIEW_CHANGES.get((seeded.run or "", seeded.event or ""))
    if earlier is None:
        return None
    now = replace(
        found,
        description="Gate B14, boarding 9:40.\nBring the printed pass.",
        guests=("ana@example.com", "cleo@example.com"),
        conferencing=(),
    )
    before = SourceObservation.of(replace(now, revision="preview-0", **earlier))  # type: ignore[arg-type]
    after = SourceObservation.of(now)
    assert before is not None
    assert after is not None
    return SourceChange.between(before, after)


def _stored_time(value: datetime | None) -> str | None:
    """A time as SQLite stores it."""
    return value.isoformat() if value else None


def _authorized_at(scenario: Scenario, now: datetime) -> str:
    """When Sam last authorized their accounts: a week before the lapse Testing mode causes."""
    if scenario is Scenario.ACCESS_REVOKED:
        return (now - timedelta(minutes=60) - timedelta(days=7)).isoformat()
    return now.isoformat()


def _failed_provider(scenario: Scenario, rule: SyncRule) -> ProviderKind:
    """The provider a seeded failure names: the lapsed account's, or Google limiting requests."""
    return (
        _lapsed_provider(scenario) if rule.state is SyncRuleState.DEGRADED else ProviderKind.GOOGLE
    )


def _seed(adapters: Adapters, path: Path, user: UserId, now: datetime, scenario: Scenario) -> None:
    calendar = PreviewCalendar(now)
    rules = _scenario_rules(scenario)
    with closing(sqlite3.connect(path)) as connection, connection:
        # Records only, so the preview's accounts can be used by new rules; no credentials.
        connection.executemany(
            """
            INSERT INTO connected_accounts (
                id, user_id, provider, display_name, email, encrypted_credentials,
                state, created_at, updated_at, authorization_lapsed_at
            ) VALUES (?, ?, ?, ?, ?, x'00', ?, ?, ?, ?)
            """,
            [
                (
                    account.id.value,
                    user.value,
                    account.provider.value,
                    account.display_name,
                    account.email,
                    account.state.value,
                    _authorized_at(scenario, now),
                    _authorized_at(scenario, now),
                    _stored_time(account.authorization_lapsed_at),
                )
                for account in _scenario_accounts(scenario, now)
            ],
        )
    with adapters.unit_of_work(user)() as uow:
        for rule in rules:
            uow.rules.add(rule)
        for seeded in _history():
            uow.audit.append(_audit_entry(seeded, calendar, now))
        # Each rule's latest scheduled sync, so the Overview and Rules show when it last ran. A
        # failed run keeps the last success from before authorization expired or Google pushed back.
        for rule, minutes_ago in zip(rules, (3, 4, 2), strict=True):
            completed = now - timedelta(minutes=minutes_ago)
            failure = (
                _LAPSE_KINDS[_LAPSE_CAUSES[scenario]]
                if rule.state is SyncRuleState.DEGRADED
                else ProviderFailureKind.RATE_LIMIT
                if scenario in _LIMITED and rule.id == LIMITED_RULE
                else None
            )
            if failure is not None:
                # The repository keeps this success as the last one when the failure follows.
                earlier = now - timedelta(minutes=40)
                uow.run_outcomes.record(
                    RuleRunOutcome(rule.id, RunKind.SYNC, completed_at=earlier, succeeded=True)
                )
            uow.run_outcomes.record(
                RuleRunOutcome(
                    rule_id=rule.id,
                    kind=RunKind.SYNC,
                    completed_at=completed,
                    succeeded=failure is None,
                    failure_kind=failure,
                    failure_cause=_LAPSE_CAUSES.get(scenario, Cause.RATE_LIMITED)
                    if failure
                    else None,
                    failure_provider=_failed_provider(scenario, rule) if failure else None,
                )
            )
        uow.commit()
    with closing(sqlite3.connect(path)) as connection, connection:
        if scenario not in _BLOCKED:
            # A daily pass after the seeded history found nothing still blocked.
            connection.executemany(
                """
                INSERT INTO rule_block_checks (rule_id, user_id, audit_floor, checked_at)
                VALUES (?, ?, (SELECT MAX(id) FROM audit_entries), ?)
                """,
                [(rule.id.value, user.value, now.isoformat()) for rule in PREVIEW_RULES],
            )
        if scenario in _EXPIRED:
            lapsed, cause = _lapsed_account(scenario), _LAPSE_CAUSES[scenario]
            provider = _lapsed_provider(scenario)
            # One Incident for the account, however many of its rules stopped.
            connection.execute(
                """
                INSERT INTO incidents (
                    id, deduplication_key, rule_id, account_id, category, state, summary,
                    opened_at, updated_at, message_code, message_params, cause, user_id,
                    provider
                ) VALUES (?, ?, NULL, ?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"authorization:{lapsed.value}",
                    f"authorization:{lapsed.value}",
                    lapsed.value,
                    _LAPSE_KINDS[cause],
                    _lapse_summary(cause, provider),
                    (now - timedelta(minutes=60)).isoformat(),
                    (now - timedelta(minutes=2)).isoformat(),
                    "authorization_lapsed",
                    json.dumps({"kind": _LAPSE_KINDS[cause], "provider": provider.value}),
                    cause.value,
                    user.value,
                    provider.value,
                ),
            )
        # Provider Incidents, worded as the service words them.
        provider_incidents = []
        if scenario in _LIMITED:
            provider_incidents.append(
                (LIMITED_RULE, "rate_limit", "Google Calendar is limiting requests", 25)
            )
        connection.executemany(
            """
            INSERT INTO incidents (
                id, deduplication_key, rule_id, category, state, summary, opened_at, updated_at,
                message_code, message_params, cause, user_id, provider
            ) VALUES (?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, 'rate_limited', ?, 'google')
            """,
            [
                (
                    f"provider:{rule_id.value}",
                    f"provider:{rule_id.value}",
                    rule_id.value,
                    category,
                    summary,
                    (now - timedelta(minutes=minutes_ago)).isoformat(),
                    (now - timedelta(minutes=2)).isoformat(),
                    "provider_failure",
                    json.dumps({"kind": category, "provider": "google"}),
                    user.value,
                )
                for rule_id, category, summary, minutes_ago in provider_incidents
            ],
        )
        if scenario is Scenario.REVIEW:
            connection.execute(
                """
                INSERT INTO incidents (
                    id, deduplication_key, rule_id, category, state, summary, opened_at, updated_at,
                    message_code, message_params, user_id
                ) VALUES (?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?)
                """,
                (
                    "preview-incident",
                    "blocked:preview-personal-work",
                    "preview-personal-work",
                    "conflict",
                    "1 event could not be synced and was still blocked at the daily check.",
                    (now - timedelta(hours=1)).isoformat(),
                    (now - timedelta(hours=1)).isoformat(),
                    "events_still_blocked",
                    json.dumps({"count": 1}),
                    user.value,
                ),
            )
        connection.executemany(
            """
            INSERT INTO incidents (
                id, deduplication_key, rule_id, category, state, summary,
                opened_at, updated_at, resolved_at, resolution, message_code, message_params,
                user_id
            ) VALUES (?, ?, ?, ?, 'resolved', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    f"preview-resolved-{resolution}",
                    f"preview-resolved-{resolution}",
                    rule_id,
                    category,
                    summary,
                    (now - timedelta(days=days, hours=2)).isoformat(),
                    (now - timedelta(days=days)).isoformat(),
                    (now - timedelta(days=days)).isoformat(),
                    resolution,
                    message_code,
                    message_params,
                    user.value,
                )
                for rule_id, category, summary, days, resolution, message_code, message_params in (
                    (
                        "preview-personal-work",
                        "temporary",
                        "Google Calendar is temporarily unavailable",
                        1,
                        "sync_succeeded",
                        "provider_failure",
                        json.dumps({"kind": "temporary", "provider": "google"}),
                    ),
                    (
                        # Kept without a message so the legacy English-summary path stays visible.
                        "preview-removed-rule",
                        "permanent",
                        "Google Calendar rejected synchronization",
                        2,
                        "rule_removed",
                        None,
                        None,
                    ),
                )
            ],
        )
    # The names Google last gave each calendar, kept after an account's access expires.
    with adapters.unit_of_work(user)() as uow:
        for account_id, calendars in CALENDARS.items():
            uow.calendar_names.remember(ConnectedAccountId(account_id), calendars)
        uow.commit()


def main() -> None:
    parser = argparse.ArgumentParser(description="Development-only preview with synthetic data.")
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument(
        "--scenario",
        type=Scenario,
        choices=list(Scenario),
        default=Scenario.REVIEW,
        help="the Overview state to start in (default: review)",
    )
    parser.add_argument(
        "--plan-holds",
        type=PlanHoldsFixture,
        choices=list(PlanHoldsFixture),
        help="synthetic Plan Hold fixture on --scenario healthy; no scheduler or mail",
    )
    parser.add_argument(
        "--registration",
        type=RegistrationFixture,
        choices=list(RegistrationFixture),
        help="optional synthetic joining fixture; sends no email",
    )
    parser.add_argument(
        "--sign-in",
        type=SignInFixture,
        choices=list(SignInFixture),
        help="synthetic local provider sign-in; no provider calls",
    )
    arguments = parser.parse_args()
    port = arguments.port
    container = build_preview_container(
        scenario=arguments.scenario,
        registration=arguments.registration,
        sign_in=arguments.sign_in,
        plan_holds=arguments.plan_holds,
        origin=f"http://127.0.0.1:{port}",
    )

    import uvicorn

    from calendar_sync.interfaces.api.app import create_app

    print(
        "\n  DEVELOPMENT PREVIEW with synthetic data. Not a real installation.\n"
        f"  Database: {PREVIEW_DATABASE}\n"
        f"  Open http://127.0.0.1:{port}/activity and sign in with\n"
        f"  {PREVIEW_EMAIL} / {PREVIEW_PASSWORD}\n"
    )
    if arguments.sign_in is SignInFixture.PASSWORDLESS:
        print("  Passwordless fixture: use Sign in with Google to enter locally.\n")
    uvicorn.run(create_app(container), host="127.0.0.1", port=port)


if __name__ == "__main__":
    main()
