# Architecture

Calendar Ghost is a modular monolith: one repository, one deployable application, one SQLite database, and one Docker Compose service. Conceptual bounded contexts remain explicit without becoming network services.

## Edition boundary

The Community Edition runs as one installation: one SQLite database, one scheduler, and one
application process, serving one or more Users. It has no hosted account, billing path, or remote
control plane. This keeps the self-hosted data boundary visible in the code and makes backups and
ownership understandable to the operator.

Every record belongs to one User, and no User sees another's ([ADR 0029](adr/0029-isolate-users-in-one-sqlite-database.md),
[ADR 0030](adr/0030-users-administrators-and-registration.md)). Users sign in with email/password
or an optional enabled Provider Identity; an Installation Administrator is a User with a role,
not a separate account. The
Registration Policy starts at Only Me, so a household installation that one person runs behaves as
before. The future hosted service runs this same codebase (ADR 0023). The Operator Overview shows
administrators every User's health without their calendars. Plans, behind their own setting and
off by default, let an administrator limit how much each User who does not administer uses
(ADR 0028, [ADR 0038](adr/0038-plans-allowances-and-limits.md)). Billing behind Commercial Mode,
also off by default, follows in the phases of
`docs/superpowers/specs/2026-10-09-multi-user-design.md`.

## Bounded contexts

Each context is one package of `application/`, with shared ports in `ports.py` or focused
`*_ports.py` siblings and shared errors in `errors.py`
([ADR 0032](adr/0032-bounded-contexts-as-application-packages.md)):

- **Synchronization** (`application/sync`) owns Directional Sync Rules, transformation, mappings,
  source authority, loop prevention, idempotent actions, and the rule lifecycle. Reconciliation
  lives here too: it derives expected projections and proves provider state, independently of
  incremental synchronization. So do Connected Accounts and Lapsed Authorization, and rule health
  with the Incidents it reports, because each changes rules. Provider
  failures, retries, and provider call counts belong here. Calendar Watches of one User and
  their upkeep (`UpkeepWatches`) live here too.
- **Identity and Access** (`application/identity`) owns Users, their roles and sessions, the
  Registration Policy, Invitations and Password Reset Links, Provider Identities and usable
  sign-in methods, Integration Tokens, and Plans: their
  definitions, the Plans setting, and each User's own Plan.
- **Operations** (`application/operations`) owns Activity, Installation Status, Installation
  Health and Installation Hints, the Operator Overview, and storage. It also runs Instant Sync
  across Users: watch upkeep, the dispatch of Instant Sync Requests, and the Watch Notice inbox.
- **Shared** (`application/shared`) holds only what every context needs: the base application
  error, the clock, and identifiers.

Synchronization keeps its single `UnitOfWork` and `UnitOfWorkFactory` in `application/sync/ports.py`.
Its shared ports are grouped by responsibility in sibling `provider_ports.py`, `account_ports.py`,
`record_ports.py`, `health_ports.py`, `plan_ports.py`, and `run_ports.py`; the existing Instant Sync
ports stay in `watch_ports.py`. This module split does not split the unit of work.

Calendar Integration (provider authorization, discovery, change cursors, rate limits, and payload
translation) is the provider adapters in `infrastructure/google`, `infrastructure/microsoft`, and
`infrastructure/providers`, behind the Synchronization ports. Scheduling and notifications are infrastructure adapters too.

The contexts depend in one direction: `operations`, then `identity`, then `sync`, then `shared`.
User Deletion removes a User's rules, so Identity uses Synchronization; the Operator Overview reads
Users and their rules, so Operations uses both. Glossary concepts that more than one context names,
such as the Connected Account, Audit Entry, Incident report, Sync Run outcome, and Cause, live in
`domain/`.

## Dependency direction

```text
React UI / FastAPI / Scheduler
              |
              v
      Application use cases
              |
              v
   Synchronization domain
              ^
              |
 Google, Microsoft, and SQLite
 adapters implement application ports
```

The domain imports only Python's standard library and provider-neutral domain modules. Application services depend on protocols. The composition root constructs concrete adapters explicitly.
`lint-imports` enforces this direction through the contracts in `pyproject.toml`.

Web API routes only parse input, call one use case or port, and map its result or application
error to HTTP. `bootstrap/container.py` composes in two steps: `build_adapters` makes the SQLite and
provider adapters from Settings, and `compose` wires the use cases from them into the `Container`
the routes call. The root retains `Container` and those factory functions;
`bootstrap/adapters.py` declares `Adapters`, which every composition module reads;
`bootstrap/sync.py` composes provider descriptors and each User's synchronization services,
`bootstrap/identity.py` composes identity and administration, `bootstrap/operations.py` composes
Plans and the scheduled and Instant Sync loops, and `bootstrap/shared.py` holds `UserServices`
and shared address and mail helpers. Existing identity email composition stays in
`bootstrap/identity_email.py` and `bootstrap/identity_email_changes.py`. The `Container` holds
installation-wide services (identity, administration,
Installation Health, the Operator Overview, the scheduler) and `for_user`, which composes one User's use cases from
adapters made for that User: their unit of work, account store, Activity queries, incidents, and
Incident Notifications. A route resolves the signed-in User from the session and calls only that
User's use cases, so no use case can reach another User's records. A scheduled pass,
`ScheduledPass` in `application/operations/scheduled_pass.py`, lists due rules through the
installation-wide `InstallationUnitOfWork` and runs each with its owner's use cases, taking turns
between Users. It also expires Source Change values and old provider call counts, finishes
interrupted lapses, chooses which rules owe their daily full pass, retries, and records each run's
outcome. `SyncScheduler` in `infrastructure/scheduling.py` decides only when a pass starts and how
many rules run at once, in worker threads, and reports its progress; an import contract keeps it
from importing the Synchronization context or the domain. The `Container` holds no concrete adapter,
unit of work, or rule locks. Tests and the development preview substitute adapters before `compose`, or use cases after
it. `Adapters` holds ports, or functions that make a User's port, rather than concrete classes, so a
substitute needs only to honor the port. Use cases that need the installation master key are absent
without it, and one route guard answers 503 for them.

Time and identifiers come through ports too. `build_adapters` makes one `SystemClock`
(`infrastructure/clock.py`), one
`UuidIdGenerator`, and one `UuidRunIdGenerator`, and passes them to each adapter and use case that
reads the time or makes an identifier: sessions, OAuth states, Connected Accounts, incidents, rule
removal, providers' Retry-After dates, and Sync Run identifiers. Only the schema migration
bookkeeping in `initialize_database` reads the system clock directly. Tests pass a fixed clock to
check expiry and retry waits without sleeping.

`interfaces/api/app.py` is only the factory: it installs the container, registers the routers, and
serves the compiled Web UI after checking each requested file against the resolved static root. The
routes live in one `APIRouter` module per resource under `interfaces/api/routes/` (session, setup,
account, users, plans, accounts, rules, activity, incidents, storage, integrations, health). Each
module declares a small protocol for the container services it reads, since interfaces cannot import
bootstrap, and the factory's typed assignment lets mypy prove the container satisfies every one.
`interfaces/api/dependencies.py` holds the guards: `current_user` resolves the signed-in User and,
until the upgraded first User adds an email, refuses everything but the add-email step;
`user_services` gives a route that User's use cases; `administrator` refuses anyone but an
Installation Administrator before anything is looked up; `status_reader` and `installation_reader`
also accept an Integration Token with the right scope. `tests/adapters/test_api_authorization.py`
fails if any `/api/` route other than the documented public ones lacks a guard, sends a valid token
to every other route to prove each one refuses it, walks every route that names a record with a
second User's session to prove each answers 404, and refuses a User who does not administer on
every administrator route.

Provider authorization is split the same way. Each provider's package holds its OAuth flow,
credentials, and calendar discovery, configured by an `OAuthClientConfig` value that bootstrap
builds from Settings, such as `infrastructure/google/oauth.py` and
`infrastructure/microsoft/oauth.py`. The mechanics every flow shares live in
`infrastructure/oauth.py`: single-use states bound to the session of the User who began the flow,
PKCE, one token refresh per account at a time, and connecting only for a User still active.
Connected Accounts and their credentials, encrypted by the `CredentialCipher` in
`infrastructure/security.py`, live in `infrastructure/persistence/accounts.py`, which implements the
`ConnectedAccountRepository` port. Deleting an account and its rules is the `DeleteConnectedAccount`
use case, which deletes both in one unit of work; the adapters only delete their own records.

Rule health follows the same direction. The domain's `domain/health.py` holds the
`RuleHealthPolicy`: which failures require intervention and degrade the rule, the three-failure
Provider Incident threshold, and every incident key and summary. It reads a failure only through
`ProviderFailureFacts` in `domain/providers.py`, which `ProviderFailure` satisfies, so the domain
names no application error. `RuleHealth` in `application/sync/health.py` applies it through the
`RuleHealthRecords`,
`IncidentRepository`, and `IncidentNotifications` ports and the `Clock`. Each use case reports to it
through a protocol of its own: the scheduler through `RunHealth` after every Sync Run, Reconcile Now
through `FullPassRecords` after its full pass, Rule Removal through `RemovalIncidents` when lost
authorization stops it, and a preview through `RecoveryIncidents` when it finds an account's
authorization lost. A provider failure names the Connected Account whose request failed. An
authorization failure marks that account's Lapsed Authorization through `LapsedAuthorizations` in
`application/sync/lapsed_authorization.py`, which opens one Incident for the account rather than one per
rule; Reauthorization and a passing access check clear it and resume the rules it alone stopped
(ADR 0027). A lapse and a restoration each commit their steps one at a time, so each scheduler
pass first asks `InstallationUnitOfWork.users_with_unfinished_lapses` which Users an interruption
may have left with one partly done, and `RunHealth.finish_interrupted_lapses` finishes it for
each. A lapsed account's enabled rules stop, each under its write lock, and its Incident opens if
it is missing. An account authorized again has its open Incident resolved, and the rules the lapse
alone stopped resume. This step calls no provider; a failure is logged and tried again at the next
pass. An interrupted disconnection is not repaired here: the rules it stopped write nothing, and
retrying the disconnection completes it. The pass then checks again, through
`RecheckAdministratorLapses` and the ordinary access check, every account an administrator's Cause
lapsed, such as an expired client secret: its owner cannot fix that Cause, so once the
administrator has, the check passes and the rules restart with no action from their owner. It
checks each User at most once an hour (`RECHECK_INTERVAL`), and at once after a restart. The
checks run beside the pass's rules and share their concurrency limit, so a provider that answers
slowly holds up no rule; the rules a passing check restarts run at the next pass. A check that
still fails changes nothing and notifies nobody again. Scheduled runs and Rule Removal share one retry helper in
`application/sync/retry.py`, which retries only temporary and rate-limited failures.

A Sync Run is the `ExecuteSyncRule` use case in `application/sync/synchronization.py`. It holds the
rule's lock, applies the source batch and then the destination batch, and records a failed run; it
composes collaborators from its own ports for the rest. `ChangeFeedCursors` in `change_feeds.py`
reads both change feeds from the saved cursors and, only after both batches succeed, saves the next
cursors and records the run's outcome. `SynchronizeEvents` in `event_sync.py` decides one source event,
writes its projection, and records its Event Mapping and Audit Entry; `SynchronizeOccurrences` in
`occurrences.py` does the same for one occurrence of a series. `ExceptionReplays` in
`exception_replays.py` applies a new series' Occurrence Exceptions from the source, and
`own_writes.py` recognizes a projection the destination feed reports exactly as the rule last wrote
it. The domain's `SyncDecisionService` makes every decision; an occurrence's evidence reaches it as
one `OccurrenceSituation`.

Installation Status follows the same direction ([ADR 0024](adr/0024-integration-tokens-installation-status-and-mcp.md)).
`application/operations/status.py` decides the one verdict the Overview, `GET /api/v1/status`, and MCP share:
`assess_installation` is a pure function of the rule summaries, the operations overview, open
incidents, and the scheduler's `SchedulerProgress`, read through the `SchedulerHeartbeat` port that
`SyncScheduler` implements in memory. Each User's Installation Status covers their rules and the
installation problems that affect them. `RuleCounts`, beside it, counts its rules once: a rule has
stopped when it has a Stopped problem, and runs when it is enabled and has not stopped. The status
API and the Overview's `Dashboard` both read these counts, so they cannot disagree.
`application/operations/installation_health.py` sums every User's verdict into Installation Health for Installation Administrators, beside installation incidents,
such as a scheduler that stalled; `SchedulerWatch` reports that one to the installation's own
channels.

The Operator Overview, `application/operations/operator_overview.py`, is the other reader across Users.
`UserStatuses` reads a page of Users' rules, last runs, previews, accounts, open incidents, and open
blocks through `InstallationUnitOfWork.status_records`, in the same few queries however many rules
they have, and computes each User's verdict with the same `assess_installation`. The records hold no
calendar or account name; each calendar is labelled "Calendar 1", "Calendar 2" in the order the
User's rules were created (`sync_rules.creation_order`), so `status_payload.py` renders the result
with the one privacy contract the status API already uses. Installation Health counts the verdicts
`UserStatuses` computes, so People and its summary agree. `OperatorOverview` adds each User's
Resource Use from `InstallationUnitOfWork.resource_use`: counts of rules, Connected Accounts, and
Activity entries, and the provider calls each Sync Run, reconciliation, and Rule Removal adds to its
User's `provider_calls` row for that provider and UTC day. The scheduler pass discards days older
than 30. Once any Plan exists, it also adds each User's Plan, read for the whole page at once: their
Allowance, the Plan they have, and each of its limits they are over, from the counts
`InstallationUnitOfWork.plan_use` reads as each limit counts them; a failure to read Plans leaves
it out instead of failing People. `OperatorOverview.reach_of` counts, for People's Plans tab, how
many of the people each Plan limits are over it and how many have each count, and fails as the
Plans routes do (ADR 0038). `OperatorOverview.page` lists
Users for People, and `OperatorOverview.of` answers an administrator about one User; both come
from one function, so they cannot differ. `interfaces/access.py` holds the one access decision both transports use: a present
`Authorization` header decides alone and must carry the scope the route needs, and only the status
API also accepts a session. `interfaces/api/status_payload.py` translates a verdict into the
response both transports return. `interfaces/mcp/` serves the MCP SDK's stateless streamable HTTP
app as one exact `/mcp` route behind a gate that refuses a request before the SDK sees it, and
creates a fresh SDK server for each application lifespan. Only `interfaces/mcp` may import the
`mcp` package. Integration Tokens are stored by `infrastructure/integration_tokens.py` behind the
`IntegrationTokens` port, as SHA-256 hashes, each belonging to one User.

Plans follow the same direction ([ADR 0038](adr/0038-plans-allowances-and-limits.md)).
`domain/plans.py` holds the Plan values and `allowance_for`, which decides a User's `Allowance`
from whether Plans are on, whether the User administers, their own Plan, and the Default Plan.
Identity and Access owns the administrator's use cases in `application/identity/plans.py`, over
the `PlanCatalog` and `PlanAssignments` ports; billing will set a User's Plan through
`PlanAssignments` alone. Synchronization enforces the limits without importing Identity, through
the `Allowances` port it declares in `application/sync/plan_ports.py`: `EnableSyncRule` checks the rule
limit, the Connected Account store checks the account limit when it saves a new address, and
`IssueIntegrationToken` checks the token limit. `PlanCadence` in
`application/sync/watch_ports.py` turns each User's Allowance into their Sync Cadence. One
`SqlitePlans` (`infrastructure/persistence/plans.py`) implements the three ports, and
`build_adapters` passes the same instance as each, so every client depends only on the port it
uses. Each limit check reads the Allowance after its own transaction holds SQLite's writer lock,
and `SqlitePlans` writes under `BEGIN IMMEDIATE`, so a check and the limit it read cannot drift
apart; a read that fails refuses the request. `ShowOwnPlan` (`application/operations/own_plan.py`)
reads the Allowance and the User's counts for Your plan, and a read that fails there fails
`GET /api/v1/account/plan` too, rather than show limits nobody read. Plan settlement changes
nobody when an Allowance read fails, because assuming no limit would release holds. Other readers
fall back to no limits, so a fault in Plans never stops synchronization, sign-in, or the rules API.

Your plan reads eligible rule standings, stored grace, and the admission counter in one User
unit of work without writing. It reports counted rules separately from `held_rules`, and its
`rules` choices retain keep, creation, and identifier rank. The focused pure `grace_view` in
`application/operations/own_plan_holds.py` uses the current Allowance to predict counted holds
and reserved-place losses separately. It hides a grace that no longer applies or needs a fresh
deadline after a further lowering or admission, preserves a valid stored deadline even after
expiry, and never starts or clears a grace. Rule payloads include nullable `stop_cause`; detail
payloads also include `held_rules` so preflight and refused Starts explain held capacity alike.
These read contracts remain side-effect-free. Production settlement is composed separately as
`ScheduledPlanHolds`, before listing due rules.

`GET /api/v1/account/plan` exposes `rules_counted`, `held_rules`, nullable `grace` (`holds_at`,
`rule_limit`, predicted `held` and `reserved` losses), and ranked `rules` choices (`rule_id`,
`place`, `kept`). The session-only `PUT /api/v1/account/plan/kept-rules` accepts the complete
chosen set in `rule_ids` and replaces all keep marks atomically, returning 204 on success.
Unknown, foreign, or ineligible rule identifiers receive the same generic 404 `rule_not_found`;
too many choices receive 409 `too_many_kept_rules`, and contention receives 409
`plan_settlement_busy` with nothing saved. Integration Tokens authorize neither route. OpenAPI
remains the exhaustive request and response reference.

Read-only views follow the same direction. Activity and the dashboard ask the query protocols in
`application/operations/activity.py`, which a SQLite adapter answers; the Web API maps their provider-neutral
results to HTTP payloads and never opens the database itself. The rule that sorts Audit Entries
into changed, unchanged, skipped, and blocked lives there once, and the adapter's SQL mirrors it
under a test that proves they agree.

## Calendar provider roles

`application/sync/provider_ports.py` splits the calendar provider port by role, and each use case
receives only the roles it calls:

| Role | Operations | Received by |
| --- | --- | --- |
| `CalendarReader` | change feeds, event and occurrence lookups, managed-event listing | Rule Preview, Full Reconciliation |
| `ProjectionDeleter` | delete an owned projection | Rule Removal |
| `ProjectionWriter` | create, update, and delete owned projections | Sync Run |
| `OccurrenceWriter` | write and cancel single occurrences of an owned series | Sync Run |

`CalendarProvider` combines every role for the Sync Run. Rule Preview is side-effect-free by type:
it holds a `CalendarReader`, which declares no write.

Each provider's adapter implements every role it can honor. `RoutingCalendarProvider` and
`RoutingAccountCalendars` in `infrastructure/providers/routing.py` implement the same ports and
send each request to the adapter of the Provider Kind its Connected Account belongs to, so a rule's
calendars may belong to different providers (ADR 0022). The use cases receive the routers and
never name a provider.

The test fake, the router, and every adapter pass the Calendar Provider contract in
`tests/contracts/calendar_provider.py` before being composed: the fake and the router in
`tests/adapters/test_calendar_provider_contract.py`, and each adapter, through a fake of its
provider's API, in its own test package: `tests/adapters/google/` against a fake Google Calendar API,
and `tests/adapters/microsoft/` against a fake Microsoft Graph (`tests/fake_microsoft_graph_api.py`).
Mechanics every provider shares are tested once, in `tests/adapters/shared/`, and
`tests/adapters/test_mixed_providers.py` runs rules between a Google and an Outlook calendar, in
both directions at once, to prove neither copies the other's projections. The contract states,
through the ports alone, the ownership, idempotency, and listing guarantees the use cases rely on.
It covers recurring series too (ADR 0011): each occurrence resolves by its original start, only the
rule that owns a series, for the source series it projects, writes or cancels its occurrences, a
series that cannot be read never proves an occurrence absent, and a series whose every occurrence is
cancelled has none live. For change feeds, a cursor reports what was added and removed since it and
not an event left alone well before it, and a refused cursor answers with a full listing. Each
adapter's own tests cover what is particular to its provider
(`tests/adapters/google/test_provider.py`, `tests/adapters/microsoft/test_provider.py`).

## Provider descriptors

Each provider's package describes itself to bootstrap with a calendar `ProviderDescriptor`
(`application/sync/provider_descriptors.py`), and nothing outside that package knows anything else
about the provider ([ADR 0022](adr/0022-route-calendar-requests-by-provider.md), amended):

- its `ProviderGuide`: the Provider Kind, the slug its connection flow lives under
  (`/api/v1/oauth/{slug}/`), its display and calendar names, the troubleshooting section for each
  Cause it can raise, and any Installation Hint only it explains;
- whether the installation configured it, its OAuth flow (`AccountAuthorization`) and redirect URI;
- its calendar roles: `AccountCalendars` and `CalendarProvider`;
- when the provider can report changes, its `CalendarWatcher`, which chooses a Watch Scope and
  creates, extends, adopts, and stops Watch Registrations, and its `NoticeReader`, which turns a
  neutral `NoticeRequest` (headers, query, body) into Watch Notices, so no Starlette type crosses
  the descriptor ([ADR 0036](adr/0036-instant-sync-through-provider-notices.md)).

`calendar_providers` in `bootstrap/sync.py` composes the descriptors into a
`ProviderDirectory`. Routing builds its adapter map from it, Installation Hints read the guides, and
the Web API lists the connectable providers at `GET /api/v1/providers` and runs their flows. Without
the installation master key, a descriptor offers only its guide.

Provider sign-in has a separate `ProviderSignInDescriptor` in
`application/identity/provider_sign_in_ports.py`. Each provider's `descriptor.py` exposes its
sign-in factory beside its calendar factory; `bootstrap/provider_sign_in.py` composes these
through the identity ports using the existing OAuth client settings. The calendar descriptor
stays in Synchronization and cannot depend upward on Identity. Provider-specific issuer policy
stays inside each provider package; neutral OIDC mechanics and route handlers do not branch on
provider names. See the [identity descriptor amendment](adr/0022-route-calendar-requests-by-provider.md#amendment-identity-descriptors-2026-10-21).

Only a Provider Kind names a provider in the domain, application, and interfaces, and no module
outside a provider's package names a Provider Kind member: `tests/test_provider_neutrality.py`
fails otherwise. Its one exception is `interfaces/api/routes/compatibility.py`, which keeps
`GET /api/v1/google/configuration` for earlier clients. Import-linter (`pyproject.toml`) enforces
the rest, with no `ignored_imports` for any provider:

- the domain and application import no provider package, SDK, or HTTP client;
- the neutral infrastructure (`oauth`, `providers`, `provider_calls`, `retry_after`, persistence)
  imports neither `infrastructure.google` nor `infrastructure.microsoft`;
- `infrastructure.google` and `infrastructure.microsoft` never import each other;
- the Google client libraries stay in `infrastructure.google`, and `httpx`, which reaches Microsoft
  Graph, stays in `infrastructure.microsoft`.

`tests/adapters/microsoft/` also proves no Microsoft answer leaks: Graph's `message` and the
identity platform's `error_description` are never kept, logged, or returned. The privacy sentinels
in `tests/adapters/test_operator_overview_api.py` include a person with Microsoft accounts, whose
emails, calendars, events, and Microsoft's words never reach People, incidents, notifications, or
logs.

To add a provider:

1. Write an ADR on how its API meets the Calendar Provider contract, as ADR 0034 does for Graph.
2. Add its Provider Kind to `domain/accounts.py` and its settings to `bootstrap/config.py`.
3. Create `infrastructure/<provider>/` with its guide, adapter, translation, OAuth flow on the
   shared mechanics in `infrastructure/oauth.py`, Cause mapping, and `descriptor.py`.
4. Add one line to `calendar_providers` in `bootstrap/sync.py`, and import-linter contracts
   that keep its SDK in its package and it independent of the other providers.
5. Give it a test package under `tests/adapters/<provider>/` that runs the Calendar Provider
   contract through a fake of its API, a table-driven Cause test, and a privacy leak test.
6. Write its sections of `docs/troubleshooting.md` under the anchors its guide names
   (`tests/test_troubleshooting_anchors.py` checks them), its setup in `docs/self-hosting.md`, and
   its Web UI catalog entries in `common.json`: `provider`, `providerName`, `providerAccount`,
   `providerApi`, `providerConsole`, and `providerStatus`.

## Instant Sync loops

Two asyncio loops start and stop with the scheduler in the FastAPI lifespan
(`infrastructure/scheduling.py`), and only when the installation has an `https` public address and
the Installation Master Key:

- `WatchKeeper` runs `WatchUpkeep` every five minutes in one worker thread of its own, one User
  after another, with a budget of 200 provider calls a cycle. The Users a cycle did not reach go
  first in the next, then Users with nothing planned yet, then the rest by their earliest due
  work. Slow provider calls never delay rule runs or the scheduler's heartbeat.
- `InstantSyncDispatcher` wakes when the notice route, back on the event loop after the inbox
  write, sets its event, and on a timer for the earliest moment a pending request becomes due, at
  least every minute. It holds a reservation for each rule it queued, runs at most 2 at once apart
  from the scheduler's 4, and runs each through `ScheduledPass.run` before acknowledging its
  request.

The scheduler and both loops run their work on worker threads of their own, sized to their
concurrency, never on the event loop's default threads, which `asyncio.to_thread` takes for the
Web API's requests. The notice route records notices on AnyIO's worker threads, so a provider
waiting seconds for an answer never waits behind sync runs.

The public route `POST /api/v1/watch-notices/{provider_slug}/{registration_id}` streams at most
64 KB, asks the provider's `NoticeReader` to read it, and hands the notices to the
`WatchNoticeInbox`. The inbox is the one public-route writer that crosses Users (ADR 0029,
amended): one short transaction on a connection that waits at most one second for SQLite's lock,
writing only registrations, Instant Sync Requests, and Delivery Evidence, and reading besides
only accounts, watches and their coverage, and rules, with no provider call.
Without an `https` public address the route answers `404`, as for any unknown API path.

## Logging

`service_container` configures the `calendar_sync` logger from `CALENDAR_SYNC_LOG_LEVEL` before
it composes anything. Uvicorn's loggers keep Uvicorn's levels and handlers; filters only take the
query and a Watch Notice's registration out of their request lines, and the text out of their
errors. The Sync Run, reconciliation, and Rule Removal log their lifecycle with standard `logging`,
naming rules and runs by identifier only. Their closing lines include how the run's provider calls went, read from the
`ProviderCallStats` port: `measure()` returns a `ProviderCallTally` that the provider adds each
call to while the run is in progress. Each adapter sends every request through one helper that
times it, and `infrastructure/provider_calls.py` keeps each measured run's tally in a
context variable, so runs on different worker threads never share one; its `record_token_refresh()`
counts a renewed access token toward the current run. Use cases default to
`UntalliedProviderCalls`, so test fakes need nothing.

## Transaction boundary

A calendar provider and SQLite cannot share an atomic transaction. A Sync Run therefore uses stable operation
keys, provider ownership metadata, and retry-safe writes. Acknowledged event operations commit
individually to keep SQLite write locks away from later network calls; source and destination
incremental cursors commit last, after both batches complete. If the process stops after a provider
write but before persistence commits, retrying the same operation key recovers the same managed
projection rather than creating a duplicate.

## Persistence

Every SQLite connection in the application opens through
`infrastructure/persistence/connections.py`: foreign keys are enforced, rows are read by column
name, a writer waits up to five seconds for another's lock, and `transaction()` commits, rolls back,
and closes in one block. A test fails if any other module under `src/calendar_sync` calls
`sqlite3.connect`, so a setting added there applies to every adapter.

`infrastructure/persistence/migrations.py` applies the schema migrations at startup.
`infrastructure/persistence/sqlite/unit_of_work.py` holds one User's unit of work. Its
Synchronization repositories live in `sqlite/sync/accounts.py`, `sqlite/sync/rules.py`,
`sqlite/sync/mappings.py`, and `sqlite/sync/records.py`, with the ownership helper in
`sqlite/shared.py`; `stored_times.py` reads an optional stored time. The existing identity and operations adapters remain in their focused
persistence modules, and `infrastructure/persistence/installation.py` holds the installation-wide
unit of work. The in-memory store that application tests use lives in `tests/fakes/` and separates
the same scopes: `memory.py` holds one User's unit of work, and `memory_installation.py` the
installation-wide one.

Every table holding a User's records carries `user_id`. A child refers to its parent by identifier
and User together, such as a mapping's `(rule_id, user_id)` to its rule's `(id, user_id)`, so SQLite
refuses a record whose User differs from its parent's, and a rule's accounts must be its own User's.
Each repository of a User's unit of work adds that User to every statement, and an upsert that meets
another User's record is refused rather than skipped. Deleting a User deletes everything they own
through these references. `tests/adapters/test_user_isolation_schema.py` checks the schema, and that
only the scheduled pass and the Instant Sync loops, the Operator Overview, the migrations, and the
composition root reach `InstallationUnitOfWork`. The Watch Notice inbox crosses Users through its
own narrow port instead.

The in-memory unit of work that application tests use and the SQLite one both pass the persistence
contract in `tests/contracts/persistence.py`. It states, through the ports alone, the behavior use
cases rely on: writes are discarded until committed, rule removal takes a rule's records with it
and resolves its open Incidents, purging a rule or deleting an account deletes their Incidents, a
record without its rule or series is refused, a rule's accounts must be its User's when the unit
commits, identities stay unique, listings come back in a fixed order, Installation Status reads
each User's open Incidents and blocks, and a second User with the same calendar and event
identifiers reads, changes, and deletes nothing of the first User's. Both stores refuse a write
with the same errors from `application/sync/errors.py`: `DuplicateDirectionalRelationship`,
`IdentityCollision`, or `MissingReference`, each a `RecordRefused`. SQLite's constraint failures
become these in `infrastructure/persistence/refusals.py`, including those raised at commit, so no
use case catches `sqlite3.IntegrityError`. The in-memory store keeps each User's records in a
partition of their own. It keeps no daily block checks, so every block that is still its event's
latest decision is open there. It does not make the two interchangeable in every respect; when a
use case starts relying on another storage behavior, add it to the contract.

## Public compatibility surfaces

Database migrations, environment configuration, HTTP API payloads, provider ownership metadata, and persisted domain states are compatibility surfaces. The `GET /api/v1/status` and `GET /api/v1/installation/health` payloads, the Integration Token format and scopes, and the MCP tool names and results are read by monitors, dashboards, and agents outside this repository, so a change to them must stay backward compatible or be announced as a breaking change. Releases must migrate them rather than asking operators to delete SQLite state.

## Plan Hold engine and activation boundary

`domain/plan_hold.py` decides grace, rank, holds, reserved-place give-ups, and releases without
provider or framework dependencies. `PlanHolds` and `ChooseKeptRules` in `application/sync/plan_holds.py`
write only through their User's unit of work. Operations' `ScheduledPlanHolds` reads installation
standings, reads Allowances in chunks of 500 Users, and rotates through at most 100 changed Users
per pass, including failed or busy attempts. A failed bulk Allowance read changes nobody. The scheduled
step follows interrupted-lapse recovery and precedes listing due rules, so released rules can run
in the same pass. Production composition supplies `ScheduledPlanHolds` using the same Allowances,
User services, clock, and process-shared locks as keep choice (ADR 0039). Your plan shows grace,
predicted holds and reserved-place give-ups, and the inline whole-set keep form. Held-rule views
explain automatic release and offer that choice. The visible controls and activation ship together.
Status and MCP expose `stop_cause` and `counts.held`: a held rule is `degraded` without a Stopped
problem. Monitors read `stop_cause` or `needs_attention`. Raw status incident/block totals and
Activity retain held-owned records; Dashboard excludes them from attention counts.

Settlement and keep choice share a per-User `SettleLocks` lock, discover eligible rule identifiers,
and try their write locks without waiting, in identifier order. Contention releases acquired
locks and raises `PlanSettlementBusy`; the pass rotates to another User. A fresh unit of work then
calls `PlanGraceRecord.acquire()`, a no-op UPDATE of its own User row, as its first statement to
take SQLite's writer lock before reading fresh Allowance, grace, standings, and account authorization.
Fresh rules count but are changed only when their write locks were acquired. An expired grace
survives until remaining excess is settled. A keep choice that would change a fresh unlocked
eligible rule's mark raises `PlanSettlementBusy`, rolling back the whole choice. No provider call
runs in this transaction. SQLite retains its five-second writer timeout.

The scheduler's Plan mail sender owns one worker for the Scheduler object's lifetime and never
uses rule slots or pass completion. Each pass collects notices locally and hands them off only
after successful rule listing. One sending batch holds at most 100 notices; while it sends, one
latest pending notice per User replaces stale pending notices, with no second batch drained until
the first finishes. Sender cancellation is awaited without waiting for an already-running bounded
SMTP call or blocking the event loop on executor shutdown. Failed or cancelled preparation,
shutdown, restart, and SMTP failure can lose notices; delivery has no durable outbox or retry.
Your plan and held-rule views retain Plan state when notices are lost or coalesced. Identity and
security mail is independent of Email notifications.

## Identity email test boundary

The identity context owns Identity Email Readiness and administrator test admission through narrow
ports, independently of incident notifications. Bootstrap composes a dedicated SMTP adapter,
SQLite readiness/admission store, and bounded in-memory worker. The transport verifies STARTTLS
certificates for remote SMTP; configuration accepts HTTPS root origins with only localhost or
literal loopback HTTP exceptions. A Master Key is required to bind persisted readiness to current
settings without storing SMTP secrets. SQLite connections use the shared connection factory;
email-change proof and admission writes and all new anonymous registration storage phases wait
at most 0.1 seconds for a SQLite lock. Registration uses dedicated session and last-sign-in
adapters with the same short wait after admission commits. Ordinary User, Session, and credential
writers retain their five-second wait. SMTP runs outside
database transactions and the event loop, in one sending thread. One worker holds at most ten
waiting tests, carries no queued passwords, and performs no retries. The worker's latest attempt
state belongs to the requesting administrator; installation-wide matching readiness survives
restart. The administrator-only GET
returns configuration usability, matching tested time, and that actor's state. The bodyless POST
accepts work with 202, not an assertion of SMTP success. The Web UI polls only queued/sending work.

Migration 35 adds readiness and admission counters without changing existing registration or
account email updates. See [deployment](deployment.md#identity-email-test-readiness) for the
stopped-service backup and matching backup/image rollback procedure. Identity test mail ignores
incident preferences and the installation recipient; incident composition stays unchanged.

## Password recovery boundary

Public recovery uses narrow identity ports and never receives `InstallationUnitOfWork`. The request
path normalizes and bounds input, admits network/email budgets, and queues work without looking up
a User or sending SMTP. The worker resolves eligibility and issues a credential-bound proof later.
Unknown, disabled, and eligible addresses have the same accepted response, including queue refusal
and delivery failure. Malformed input is rejected independently of accounts. This does not promise
constant delivery latency: aggregate SMTP timing remains observable to mailbox owners.

The worker reserves a shared lane for ten waiting administrator tests, email changes,
and old-address notices, plus separate lanes for fifty waiting reset requests and fifty waiting
registration requests. Nonempty lanes take fair turns on one SMTP thread. Queued addresses and
transient proofs remain in memory, with no plaintext-token outbox or retries. Identity mail always uses the validated configured
origin, never Host or forwarded headers. Uvicorn resolves client addresses only through explicit
`FORWARDED_ALLOW_IPS` trust; reset admission groups IPv6 by /64.

The bounded memory gate precedes SQLite. With a Master Key, admitted counters persist as
purpose-separated HMAC digests derived with HKDF, so restart keeps allowances without retaining
plaintext addresses or client networks. The worker starts even without identity SMTP or a Master
Key, so registration cleanup continues; mail lanes refuse admission when delivery is unavailable.
Reset cleanup requires the durable reset admission adapter, composed only with a Master Key.
With that adapter, admitted requests, completion attempts, and hourly worker maintenance clean
obsolete reset counters and expired, used, or revoked reset proofs in batches of at most 500.
Without a Master Key, reset cleanup is unavailable and token/completion limits use bounded memory
only. Registration cleanup still runs without a key, aiming for removal within 24 hours while
running. Token checks never purge proofs; recording an invalid token may purge only obsolete
counters. See
[retention and rotation](deployment.md#recovery-retention-and-master-key-rotation).

Both reset kinds share atomic credential completion: the final SQLite write lock rechecks current
time, active state, and monotonic credential revision, then updates password/revision and ends all
sessions and sibling proofs together. Password hashing and SMTP stay outside transactions. Guarded
own-password/email changes reject stale confirmation if a reset won first; later valid sign-ins
remain usable. Migration 36 revokes legacy unbound proofs while preserving passwords and sessions.
Email-change completion and cancellation use owned proof records. Completion retains the live
confirming session and Integration Tokens, ends the other sessions, and invalidates reset and
sibling email proofs under the same lock. It checks address uniqueness at confirmation; the
proposed address reserves nothing. Password verification and SMTP stay outside the write lock.

## Verified email change boundary

The Identity context owns status, request, cancellation, proof check, and confirmation through
narrow ports. API routes require the owning signed-in session, including proof checks. The direct
email route uses the same mode decision, so usable identity SMTP requires verification; the
upgraded first administrator may still add their initial email in a restricted session. The
security mail worker rechecks the current request, active User, revision, and configuration
fingerprint before preparing a hash-only proof. It queues an old-address notice only after the
credential commit; a lost notice does not roll back the change.

Migration 37 adds owned proof and issuance rows plus separate anonymous network counters.
Purpose-separated HMAC digests protect persisted admission keys when the Master Key is present.
The maintenance worker removes obsolete records in bounded batches even without SMTP or a Master Key.
See [deployment](deployment.md#migration-37-email-change-proofs) for upgrade and restore steps.

## Verified registration boundary

Pure decisions in `domain/registration.py` separate issuing Invitations, accepting them directly,
and completing verified registration. Narrow Identity ports in `registration_ports.py` coordinate
request, check, and completion; `bootstrap/registration.py` composes their SQLite adapters. Public
writers never receive `InstallationUnitOfWork`. Pending Registrations belong to no User and
reserve no email or Invitation. `GET /api/v1/setup` adds account-independent public availability;
a registration storage failure hides joining without hiding existing sign-in.

The request admits its bounded memory gate, reads policy/readiness, records independent durable
registration allowances, and queues volatile mail without awaiting account lookup or SMTP. The
worker rechecks fingerprint, eligibility, policy, Invitation, and readiness while preparing a
hash-only proof. A read-only check neither consumes nor purges proofs. Completion admits its
password budget before lookup or hashing, hashes outside the write lock, then atomically rechecks
fresh time, policy, readiness under Open, Invitation validity, and email uniqueness. It creates one
ordinary User with no own Plan and consumes all registration siblings for that email, plus its
Invitation if present. Only afterward does guarded session creation run; session/storage failure
leaves the User committed and able to sign in normally. Replay creates no additional User.

Migration 38 preserves installation settings and adds only registration proofs and independent
purpose-separated admission counters. All registration SQLite phases, including reads, admission,
proof completion, cleanup, post-commit session/sign-in writes, and complete response assembly,
use 100 ms waits. Response assembly reuses Instant Sync availability with bounded User, watch,
Allowance, Delivery Evidence, and Provider Kind reads; Plans faults keep their existing fail-open
behavior. Read failures after account creation return private sign-in recovery without a cookie;
the cookie is set only after response assembly succeeds. Ordinary identity and direct Invitation
reads/writes keep five seconds. Identity mail uses the configured trusted origin, fragment
tokens, and no-store/no-referrer pages and responses. No token, address, password, body, account
eligibility, or provider exception text reaches logs. See
[deployment](deployment.md#verified-registration) for limits, lossy queues, retention, and rollback.

## Provider sign-in boundary

`domain/provider_identity.py` decides linking, admission, and whether a usable sign-in method
remains. Identity use cases orchestrate narrow ports for configuration, proofs, admission, and
owned methods; public writers never receive `InstallationUnitOfWork`. Separate identity
descriptors preserve the downward context dependencies described above. A Provider Identity
belongs to one User by exact validated issuer and `sub`, with a global uniqueness constraint.
Email is linking/admission evidence, never a replacement identity key. Automatic linking also
requires the matching User's Local Email Verification, read in the final transaction; otherwise
password proof is required (ADR 0041). It creates
no Connected Account, consumes no Connected Account Allowance, and changes no calendar consent.

`infrastructure/oidc.py` uses Authlib's authorization-code/PKCE mechanics and joserfc's RS256
signature verification. The adapter checks audience/authorized party, nonce, issuance and expiry
with 60 seconds of clock skew, and bounded subject. Provider packages own trusted endpoints,
issuer and tenant rules. Microsoft validates the tenant-expanded token and signing-key issuers
and treats email as unverified. Unlinked identities with unverified email receive the same
password-link flow whether a User exists or not; explicit linking proves the initiating live
session instead. Tokens
are discarded after translating claims, with no stored provider access/refresh tokens.

Migration 39 makes password absence explicit as SQL NULL, adds conservative Local Email
Verification, and adds the owned identities, separate
anonymous and session-owned flow records, pending proofs, settings, and admission counters.
State, browser binding, and pending proof values persist only as hashes; context is sealed with a
purpose-derived Master Key. A callback claims its single-use flow before provider exchange.
Final admission holds a short SQLite write lock to recheck time, configuration, provider
enablement, ownership, credentials, active state, policy/readiness, and any Invitation. Identity
binding, a new ordinary User with no own Plan when permitted, proof consumption, and a fresh
seven-day session commit together. Owned linking retains its initiating session. Network calls,
sealing, and password hashing stay outside that lock. Public flow storage uses 100 ms waits;
owned method writes retain the ordinary five-second wait.

Only Me's one-User restriction applies when choosing the policy. Later provider admission can
consume a still-live Invitation with matching provider-verified email under Only Me, without
changing the policy or enabling ordinary Invitation issuance/acceptance. People remains reachable
when other Users or live Invitations exist; the administrator can revoke a live Invitation there. Open admission requires current matching identity email readiness.
Unlinking or provider disablement checks remaining configured and enabled methods atomically;
an environment change may still interrupt access. First-password setting and owned method
changes advance the credential revision, preserve the current session, and revoke other sessions
and pending credential proofs. Password-confirmed email change and User Deletion require a
provider-only User to set a password first. See
[operation and recovery](deployment.md#provider-sign-in-limits-and-recovery) and
[migration 39](deployment.md#migration-39-provider-sign-in-storage).

### Offline restoration composition

`bootstrap/restore.py` composes `application/operations/restoration.py` with the narrow
`RestoreStore` port, `SqliteRestoreStore`, credential encryption, password hashing, and a clock.
`interfaces/restore.py` owns terminal parsing and hidden password confirmation. This separate
process never starts the normal container, API lifespan, network adapters, or workers. The store
opens SQLite only through `connections.py`. Its explicit stopped-service preparation crosses
Users through this dedicated port, without adding an `InstallationUnitOfWork` receiver.
See [the local operator commands](development.md#offline-restoration-command).
