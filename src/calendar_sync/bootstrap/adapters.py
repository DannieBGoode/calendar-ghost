"""The adapters every composition module reads, below `container.py`, which builds them."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from calendar_sync.application.identity.credentials import CredentialChanges
from calendar_sync.application.identity.password_reset import SelfServicePasswordResets
from calendar_sync.application.identity.ports import (
    IntegrationTokenAuthentication,
    IntegrationTokens,
    Invitations,
    PasswordHasher,
    PasswordResetLinks,
    PlanAssignments,
    PlanCatalog,
    RegistrationSettings,
    Sessions,
    SignInThrottle,
    UserDirectory,
)
from calendar_sync.application.identity.reset_admission import ResetAdmission
from calendar_sync.application.operations.activity import ActivityQueries, OperationsQueries
from calendar_sync.application.operations.installation_health import InstallationNotifications
from calendar_sync.application.operations.ports import (
    DatabaseStorage,
    InstallationUnitOfWorkFactory,
    LogFiles,
    WatchNoticeInbox,
)
from calendar_sync.application.shared.ports import Clock, IdGenerator
from calendar_sync.application.sync.account_ports import (
    AccountCalendars,
    ConnectedAccountRepository,
)
from calendar_sync.application.sync.health_ports import (
    IncidentNotifications,
    IncidentRepository,
    RuleHealthRecords,
)
from calendar_sync.application.sync.instant_sync import AccountBackoff
from calendar_sync.application.sync.locking import RuleLocks
from calendar_sync.application.sync.manual_runs import RunThrottle
from calendar_sync.application.sync.plan_holds import PlanNotices
from calendar_sync.application.sync.plan_ports import Allowances
from calendar_sync.application.sync.ports import UnitOfWorkFactory
from calendar_sync.application.sync.provider_descriptors import ProviderDirectory
from calendar_sync.application.sync.provider_ports import CalendarProvider
from calendar_sync.application.sync.run_log import UntalliedProviderCalls
from calendar_sync.application.sync.run_ports import ProviderCallStats, RunIdGenerator
from calendar_sync.application.sync.watch_ports import (
    DeliveryEvidenceLog,
    EveryUserInstant,
    SyncCadencePolicy,
)
from calendar_sync.bootstrap.identity_email import IdentityEmailAdapters
from calendar_sync.domain.access import UserId
from calendar_sync.infrastructure.providers.routing import RoutingCalendarWatcher


@dataclass(frozen=True, slots=True)
class Adapters:
    """The adapters one installation's use cases are composed from.

    Those holding Users' records are made per User, so a use case receives only its User's.
    `build_adapters` makes them from Settings; tests and the development preview substitute some
    before `compose` wires the use cases.
    """

    unit_of_work: Callable[[UserId], UnitOfWorkFactory]
    installation_units: InstallationUnitOfWorkFactory
    """Only the scheduler and the Operator Overview read across Users (ADR 0029)."""
    locks: RuleLocks
    clock: Clock
    ids: IdGenerator
    run_ids: RunIdGenerator
    users: UserDirectory
    sessions: Sessions
    passwords: PasswordHasher
    sign_in_throttle: SignInThrottle
    link_throttle: SignInThrottle
    """Unusable Invitation and Password Reset Links per client, apart from failed sign-ins."""
    run_throttle: RunThrottle
    """One per process: each User's manual runs, counted across their requests."""
    identity_email: IdentityEmailAdapters
    reset_admission: ResetAdmission
    registration: RegistrationSettings
    invitations: Invitations
    password_resets: PasswordResetLinks
    self_service_resets: SelfServicePasswordResets
    credential_changes: CredentialChanges
    activity: Callable[[UserId], ActivityQueries]
    operations: Callable[[UserId], OperationsQueries]
    health_records: Callable[[UserId], RuleHealthRecords]
    incidents: Callable[[UserId], IncidentRepository]
    database_storage: DatabaseStorage
    integration_tokens: Callable[[UserId], IntegrationTokens]
    token_authentication: IntegrationTokenAuthentication
    delivery_evidence: DeliveryEvidenceLog
    """Whether each provider's Watch Notices reach the installation's address."""
    watch_inbox: WatchNoticeInbox
    allowances: Allowances
    """What each User may use now, as their Plan allows (ADR 0038)."""
    plan_catalog: PlanCatalog
    plan_assignments: PlanAssignments
    """The one way a User's own Plan changes: administrators now, billing later."""
    notifications: Callable[[UserId], IncidentNotifications | None] = lambda _owner: None
    """Each User's own Incident Notifications, by email when the installation sends it."""
    plan_notices: Callable[[UserId], PlanNotices | None] = lambda _owner: None
    installation_notifications: InstallationNotifications | None = None
    """The installation's SMTP recipient and webhook, which hear only installation incidents."""
    sends_email: bool = False
    accounts: Callable[[UserId], ConnectedAccountRepository] | None = None
    providers: ProviderDirectory = field(default_factory=ProviderDirectory)
    """Each calendar provider's descriptor: its names, troubleshooting sections, connection flow,
    and adapters (ADR 0022)."""
    account_calendars: AccountCalendars | None = None
    """Lists each account's calendars through its provider's adapter."""
    watchers: RoutingCalendarWatcher | None = None
    """Each account's provider's Calendar Watcher, where accounts can be stored."""
    sync_cadence: SyncCadencePolicy = field(default_factory=EveryUserInstant)
    """Each User's Sync Cadence. `build_adapters` reads it from each User's Plan (`PlanCadence`,
    ADR 0038); this default gives every User Instant Sync, as Plans off does (ADR 0028)."""
    watch_backoff: AccountBackoff = field(default_factory=AccountBackoff)
    """One per process: how long each account waits before upkeep asks its provider again,
    shared by every User's upkeep."""
    calendar_provider: CalendarProvider | None = None
    call_stats: ProviderCallStats = field(default_factory=UntalliedProviderCalls)
    """Counts the calendar provider's calls for each run's log lines."""
    log_files: LogFiles | None = None
