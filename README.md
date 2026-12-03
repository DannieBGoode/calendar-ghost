# Calendar Ghost

*Your busy time, everywhere it needs to be.* Self-hosted one-way sync between Google and Outlook calendars, for you or your household.

A self-hosted, source-authoritative calendar synchronizer for Google Calendar and Outlook. Define a
directional rule from one calendar to another, including calendars owned by different Google or
Microsoft identities, or one of each, and keep a
privacy-controlled projection synchronized without copying invitations or depending on a hosted
coordinator.

> [!NOTE]
> Calendar Ghost is self-hosted software that writes to your calendars. You run it at your own
> risk: preview every rule before you enable it, and keep backups of its data directory.

<p align="center">
  <img src="web/src/assets/favicon.svg" alt="Calendar Ghost logo" width="96">
</p>

## Editions and license

This repository contains the Calendar Ghost Community Edition. It is one deployment designed for
self-hosting on a personal server, home lab, or small machine, for you alone, for people you invite,
or for people who verify their email when you choose Open, each with private calendars and rules. It uses one SQLite database and does not require a
Calendar Ghost account or hosted coordinator. There is no Community Edition subscription or license server; the operator provides
the infrastructure and remains responsible for any hosting or provider costs.

The Community Edition is genuine open-source software under the [GNU Affero General Public License,
version 3 or later](LICENSE). AGPL permits commercial use, including a competing service, when its
conditions are met. Calendar Ghost's official name and marks are separate from the software license;
see [TRADEMARKS.md](TRADEMARKS.md). A future Calendar Ghost hosted service will run this same open
code for people who do not want to operate it, with no closed components and with Plans on. Its
Plans may differ in how many rules, calendar accounts, and Integration Tokens you have and how soon
your calendars sync, including Instant Sync. They never limit how a rule protects your privacy, or
the tools to see and recover from a problem. A self-hosted installation has every feature and no
limits unless its own administrator turns Plans on
([ADR 0028](docs/adr/0028-plans-apart-from-commercial-mode.md)).

Read [Licensing and editions](docs/licensing.md) and [Data ownership and privacy](docs/data-ownership.md)
before deploying it with real calendars.

## See it in action

These screenshots use synthetic data and local generated avatar portraits from the development
preview, and follow your GitHub light or dark appearance. They contain no personal calendar
content and show the main self-hosted workflow: see rule health, inspect Activity, and manage
directional rules. The preview follows one fictional person, Sam, across three context-specific
identities: the Google accounts `sam@personal.example` and `sam@family.example`, and the Microsoft
account `sam@work.example`. The portraits keep Sam recognizable while the accessories and companion
make each part of their life distinct.

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/calendar-ghost-overview-dark.png">
  <img src="docs/assets/calendar-ghost-overview-light.png" alt="Calendar Ghost Overview showing healthy synchronization, rules, and recent changes" width="100%">
</picture>
</p>
<p align="center"><em>Overview: synchronization health, rules, and recent changes marked + added, − removed, ~ changed.</em></p>

<table>
  <tr>
    <td width="50%"><picture>
      <source media="(prefers-color-scheme: dark)" srcset="docs/assets/calendar-ghost-activity-dark.png">
      <img src="docs/assets/calendar-ghost-activity-light.png" alt="Calendar Ghost Activity showing event decisions and filters" width="100%">
    </picture></td>
    <td width="50%"><picture>
      <source media="(prefers-color-scheme: dark)" srcset="docs/assets/calendar-ghost-rules-dark.png">
      <img src="docs/assets/calendar-ghost-rules-light.png" alt="Calendar Ghost rules showing source and destination calendars" width="100%">
    </picture></td>
  </tr>
  <tr>
    <td align="center"><em>Activity explains what each rule did.</em></td>
    <td align="center"><em>Rules make source and destination ownership visible.</em></td>
  </tr>
</table>

## Why this project exists

Sharing availability between personal and work calendars often means granting broad access,
duplicating invitations, or trusting another hosted service. Calendar Ghost runs on your own
machine and creates only the destination representation selected by each rule.

- **Directional by design:** one rule observes exactly one source calendar and manages exactly one
  destination calendar.
- **Source authoritative:** destination edits, missing projections, and source cancellations are
  repaired during synchronization; reconciliation reports anything still different.
- **Privacy first:** new rules default to a `Busy` projection. Detail-copying remains opt-in and
  can optionally include guest names and email addresses in the description. Calendar Ghost
  leaves the destination attendee fields empty and sends no invitations.
- **Cross-account and cross-provider:** source and destination calendars may belong to different
  Google or Microsoft identities, so a personal Google calendar can show as busy time in Outlook.
- **Safe activation:** every rule must pass a side-effect-free preview before it can be enabled.
- **Self-contained:** SQLite, scheduling, the API, and the Web UI run as one lightweight service.
- **No telemetry:** a functional installation communicates only with the Google and Microsoft APIs
  needed for calendar synchronization or optional provider sign-in, and any notification endpoint
  you explicitly configure.

## Current capabilities

| Area | Behavior |
| --- | --- |
| Events | Timed events, all-day events, recurring series, single-occurrence changes, and cancellations |
| Policies | Busy-only or detail-copy projection; include or exclude all-day events; include or exclude contacts' birthdays; mark, sync, or skip events answered Maybe; sync unanswered invitations as Maybe or wait for an answer, per rule. Declined events are never synced |
| Scheduling | Source and destination incremental polling every five minutes, or up to every hour as a Plan sets, plus **Sync Now**; with a public HTTPS address, [Instant Sync](docs/instant-sync.md) runs a rule soon after Google or Microsoft reports a change |
| Reconciliation | Daily full pass plus **Reconcile Now**, which reports remaining drift and records conflicts as blocked |
| Loop prevention | Private managed-origin metadata prevents projections from becoming sources |
| Reliability | Stable operation keys, cursor-last persistence, retry backoff, and isolated rule failures |
| Incidents | Each person's Activity view, deduplication, optional email to each person, and the installation's SMTP recipient and webhook for installation incidents |
| Monitoring | Each person's Installation Status for monitors, homelab dashboards, and AI agents through `GET /api/v1/status` and an MCP server at `/mcp`, and Installation Health for administrators, authorized with Integration Tokens issued in Settings |
| Access | Email/password and optional administrator-enabled Google or Microsoft sign-in; Only me by default, Invitation only, or administrator-chosen Open with verified joining; verified email changes and password recovery when configured, administrator-issued reset links, single-use invitations, and an administrator role |
| Operator Overview | Administrators see on **People** whether each person's synchronization works and why not, with calendars only as "Calendar 1", "Calendar 2", and each person's rules, accounts, Activity, and provider calls counted; each person sees the same about themself in Settings |
| Storage | Database and log usage in Settings, administrator-chosen Activity retention, and log download or purge |
| Appearance | Device-aware light and dark themes with a browser-local override |
| Deployment | One Docker image and Compose service for `linux/amd64` and `linux/arm64` |

Supported providers:

| Provider | Accounts | Through |
| --- | --- | --- |
| Google Calendar | Personal Google accounts and Google Workspace | Google Calendar API |
| Outlook | Microsoft 365 work or school accounts and personal Outlook.com accounts | Microsoft Graph v1.0 ([ADR 0034](docs/adr/0034-outlook-through-microsoft-graph.md)) |

Outlook is verified with personal Microsoft accounts, such as Outlook.com and Hotmail. Microsoft
365 work or school accounts can connect, but are not yet verified: the checks in
[ADR 0034](docs/adr/0034-outlook-through-microsoft-graph.md) have not yet run against one.
A rule may read from one provider and write to the other. iCloud support is planned and shown as
coming soon on the landing page. CalDAV and ICS feeds remain architectural possibilities, not
supported features.

## Quick start with Docker

For the complete Google Cloud, Microsoft Entra, OAuth, LAN/HTTPS, backup, and recovery checklist,
see the [self-hosting guide](docs/self-hosting.md).

### Prerequisites

- Docker with Compose
- For Google calendars, a Google Cloud project and one or more Google accounts with Google Calendar
  enabled
- For Outlook calendars, a Microsoft Entra application registration and one or more Microsoft
  accounts

### 1. Register with your calendar providers

Register with Google, with Microsoft, or with both. A provider you do not register is not offered.

#### Google

In Google Cloud:

1. Enable the **Google Calendar API**.
2. Configure the Google Auth Platform consent screen. For an external app in testing, add every
   Google identity you intend to connect as a test user.
3. Create an **OAuth 2.0 Client ID** with application type **Web application**.
4. Add this exact authorized redirect URI:

   ```text
   http://localhost:8000/api/v1/oauth/google/callback
   ```

Google compares OAuth redirect URIs exactly, including scheme, host, port, path, and trailing
slash. See Google's guides for [enabling Workspace APIs](https://developers.google.com/workspace/guides/enable-apis),
[web-server OAuth](https://developers.google.com/identity/protocols/oauth2/web-server), and
[Calendar scopes](https://developers.google.com/workspace/calendar/api/auth).

Running on a Raspberry Pi or another LAN host? Google rejects plain-HTTP redirect URIs other than
`localhost`, so read [Google OAuth redirect URI on a LAN host](docs/deployment.md#google-oauth-redirect-uri-on-a-lan-host)
before registering the redirect URI.

The app requests event access and read-only calendar-list access for synchronization, plus basic
profile access (`openid`, `userinfo.profile`) so each Connected Account shows its Google name and
photo. Profile access is optional; without it, accounts show initials.

#### Microsoft

In the [Microsoft Entra admin center](https://entra.microsoft.com/), or in the
[Azure portal](https://portal.azure.com/) with a personal account, register an application with
**Any Entra ID Tenant + Personal Microsoft accounts**, a **Web** redirect URI
of `http://localhost:8000/api/v1/oauth/microsoft/callback`, the delegated Microsoft Graph
permissions `openid`, `email`, `offline_access`, `User.Read`, and `Calendars.ReadWrite`, and a client
secret. The secret expires on a date you choose, at most 24 months away; note it and rotate the
secret before then. The [self-hosting guide](docs/self-hosting.md#register-a-microsoft-entra-application)
walks through each step.

### 2. Configure local secrets

Copy the example file:

```sh
cp .env.example .env
```

Generate a 256-bit installation master key:

```sh
python3 -c 'import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())'
```

Then set these values in `.env`:

```dotenv
CALENDAR_SYNC_MASTER_KEY=PASTE_GENERATED_KEY_HERE
CALENDAR_SYNC_GOOGLE_CLIENT_ID=PASTE_GOOGLE_CLIENT_ID_HERE
CALENDAR_SYNC_GOOGLE_CLIENT_SECRET=PASTE_GOOGLE_CLIENT_SECRET_HERE
CALENDAR_SYNC_GOOGLE_REDIRECT_URI=http://localhost:8000/api/v1/oauth/google/callback
# For Outlook:
CALENDAR_SYNC_MICROSOFT_CLIENT_ID=PASTE_APPLICATION_CLIENT_ID_HERE
CALENDAR_SYNC_MICROSOFT_CLIENT_SECRET=PASTE_CLIENT_SECRET_VALUE_HERE
```

Leave out the lines of a provider you did not register. The master key encrypts stored Google and
Microsoft credentials. It is never sent to either. Back it up separately
from the database and never change it for an existing installation: losing it makes connected
account credentials unreadable.

### 3. Start the service

```sh
docker compose up -d --build
```

Open <http://localhost:8000>, create the administrator with your email and a password, and follow
the three-step setup:

1. Connect each Google or Microsoft identity you need.
2. Create a directional rule and choose its privacy, all-day, birthday, Maybe, and unanswered-invitation policies.
3. Preview the rule, inspect the result, and enable it.

The **Overview** leads with one plain-language health state and at most one next action:

| State | When | What to do |
| --- | --- | --- |
| Stopped | A rule is suspended, such as when a Google or Microsoft account's authorization expired | Reauthorize the account or review the rule |
| Needs a look | Rules keep running, but events were blocked or a problem kept happening | See the blocked events or the rule |
| Waiting for Google or Microsoft | The provider is limiting or failing requests; the rule retries by itself | Wait; check the provider's status page if it lasts more than a day |
| Paused | No rule is running after an earlier successful sync; rules may be paused or held by your plan | Start a paused rule, or open Your plan for held rules; held rules resume automatically when room returns |
| Setup | Nothing is synchronizing yet | Follow the three Getting started steps |
| Healthy | Every running rule is up to date | Nothing |

When several problems are open at once, the most urgent leads and the rest are listed under it.
Below the health state, the Overview lists the rules and the latest changes, each marked with what
it did to the destination calendar: **+** added (including an event put back), **−** removed,
**~** changed, or **×** blocked.

**Activity** is a table of what each rule did, grouped by day: the time, the event and when it
happens, what happened as what Calendar Ghost observed and what it did about it (such as
"Cancelled in Personal → removed from Work" or "Missing from Work → put back again"), and the rule.
Each outcome carries the same sign as on the Overview, with ✓ for an event already up to date and
⊘ for one skipped. Recurring events say whether the entry was about the whole series or one occurrence. A blocked
entry says what is now different in the destination calendar and whether anything needs doing. Each entry records its event's title and time when the run makes the decision,
so Activity names events without asking the provider and shows when an event was renamed. By default Activity lists changes, skips, and blocks; **All decisions** and **No change needed** also list
the checks that found an event already up to date. Choose a rule from the picker, which shows each
rule's calendars and accounts, or select a row's rule to filter to it. Select an entry to open its
details in a full-height drawer over the unchanged table: the event, what happened and why, the
copy in the destination calendar, and technical identifiers on demand. The drawer fills narrow
screens. The rule, filter, and open entry are kept in the address, so the view survives reloads
and can be linked.

The main sections have stable URLs at `/overview`, `/rules`, `/activity`, and `/settings`, so they
can be bookmarked and browser back/forward navigation works as expected. Settings has three tabs,
each at its own URL: **Your account** (`/settings/account`, where `/settings` opens),
**Connections** (`/settings/connections`, where Google or Microsoft returns after you connect an account), and,
for administrators, **Administration** (`/settings/administration`). Administrators who let other
people join also get **People** at `/people`, with Installation Health above everyone and each
person's sync status, each person's page at `/people/{id}`, and tabs for Invitations
(`/people/invitations`) and Plans (`/people/plans`). They never see anyone's calendar
names, connected account emails, or events ([data ownership](docs/data-ownership.md) lists exactly what
they see).

Open **View details** on a rule (`/rules/{id}`) to see its calendars, policy, projection count, and
latest runs. Changing any of its policies pauses the rule until it passes a new preview,
then rewrites existing projections on the next run. Changing a calendar removes the rule and creates
a new draft; removing a rule asks whether to delete its projections (recommended) or keep them as
ordinary events that are no longer managed. Removal never deletes an event whose ownership it cannot
verify; such events are left in place and listed under **Blocked** in Activity.

Use **Settings → Connections → Connected accounts** to review every authorized identity, connect
another Google or Microsoft account, check its calendar access, or disconnect it. Each row names
its account's provider, such as "Microsoft account · sam@work.example". **Check access** verifies
calendar-list and event permissions with read-only requests and reports how many visible calendars
can be used as destinations. Disconnecting removes stored credentials and degrades any
enabled rule that uses the identity; mappings, Managed Projections, and incremental positions are
preserved for safe reauthorization. A disconnected account, or one its provider stopped accepting, is
listed first, marked **Disconnected** or **Needs reauthorization**, says how many of its rules
stopped, and offers **Reauthorize account**, which is disabled until its provider's OAuth is configured.
Once the provider accepts the account again, rules that stopped only because its access lapsed restart on
their own. Accounts connected before profile photos were supported show initials until they are
connected again with **Connect**, which updates the existing identity in place.

Use **Settings → Administration → Storage** to see the database size, the number of Activity entries,
the oldest one, and any space earlier clearing left to reclaim, and clear Activity older than 30,
90, 180, or 365 days; an inline confirmation shows how many entries that removes before you confirm,
and offers **Reclaim space** when nothing is old enough but space is still left. The Logs row shows
the size and date range of the service's own rotating log files and offers **Download** and **Purge
logs**, so an administrator can retrieve or clear them without SSH access to the host.

Use **Settings → Administration → Identity email** to test identity SMTP to your own administrator
address. Its last verified time applies to the current configuration; mail-server acceptance does
not prove inbox delivery. This is separate from incident notifications; a matching successful test
lets an administrator choose **Open** under **Who can join**. Only me remains the default. See [identity email test readiness](docs/deployment.md#identity-email-test-readiness)
for secure SMTP and trusted-origin requirements. When configured, **Forgot password?** on sign-in
lets active Users request a single-use link lasting one hour; administrator-issued links retain
seven days. Reset ends existing sessions, removes provider sign-in methods, and requires a fresh password
sign-in. Calendar connections stay; link trusted sign-in providers again from Your account. No tested-email status is
required, and incident email preferences do not control recovery. Existing account email addresses
are trusted without retroactive verification: check yours, since its mailbox owner can reset your
password. See [password recovery](docs/deployment.md#password-recovery) for limits, lost-mail retry,
administrator fallback, and migration 36 backup/rollback guidance.

With **Open** chosen, sign-in offers **Create account**: request a link with your email, then
choose a password after verification. Requests never reveal whether an account exists. Invitations
also require verification under Open; Invitation only still works without email. Completed Users
appear in People without administrator approval and follow the Default Plan when Plans are on.
Lost readiness temporarily stops joining under Open while existing sign-in and sync continue.
Returning to Invitation only cancels unfinished public sign-ups; reopening does not restore them.
See [verified joining](docs/self-hosting.md#let-people-join-with-verified-email) and
[migration 38 and rollback](docs/deployment.md#migration-38-open-registration).

Google and Microsoft sign-in are optional and off by default. An administrator configures the
existing provider clients and separate sign-in callbacks, then enables each provider in
**Settings → Administration → Sign-in providers**. Link a provider under **Settings → Your account**;
calendar access still requires its own consent under **Settings → Connections**. Automatic first
linking requires a verified matching email on both the provider and Calendar Ghost; legacy or
unverified local accounts use password confirmation. A provider-only
User can set a password there and must do so before changing email or deleting themself.
Microsoft does not supply verified-email evidence for automatic linking: use an existing
password, or join through email verification first and explicitly link afterward. Under Only me,
a still-live Invitation with matching provider-verified email is the narrow exception to closed
joining; ordinary Invitation issuance and password acceptance remain unavailable. See
[provider sign-in setup and recovery](docs/self-hosting.md#sign-in-with-google-or-microsoft)
and [migration 39](docs/deployment.md#migration-39-provider-sign-in-storage).

In **Settings → Your account**, request an email change with your current password.
Your current address remains your sign-in and recovery address while a request is pending. Open
the single-use Email Change Link sent to the new address within 24 hours, sign in to the
requesting account if needed, and enter your current
password again. You can cancel or replace a pending request. After confirmation, the browser that
confirmed stays signed in, other browser sessions end, and Integration Tokens remain valid. If
mail does not arrive, check spam and configuration, then request another link within the limits;
delivery has no automatic retry. See [email changes](docs/self-hosting.md#change-your-email) and
[migration 37](docs/deployment.md#migration-37-email-change-proofs).

Check service health with:

```sh
curl --fail http://localhost:8000/health
```

Stop the installation without deleting its named data volume:

```sh
docker compose down
```

### 4. Connect monitors and AI agents (optional)

Uptime Kuma, homelab dashboards such as Homepage, and AI agents such as Claude Code or Codex can
read whether synchronization is healthy. Open **Settings → Connections → Integrations**, choose
**Show**, name a token for the tool that will use it, and choose **Issue token**. Copy the token: it
is shown once. A token only reads status; it can never change a rule or a calendar, and you can
revoke it at any time.

Read the status with any HTTP client:

```sh
curl -H "Authorization: Bearer $CALENDAR_GHOST_TOKEN" http://localhost:8000/api/v1/status
```

The answer names one overall `status` (`healthy`, `waiting`, `review`, `stopped`, `stalled`,
`paused`, or `setup`), a `needs_attention` flag for alerting, each current problem, and every rule.
AI agents use the MCP server at `/mcp` instead, for example:

```sh
claude mcp add --transport http calendar-ghost http://localhost:8000/mcp \
  --header "Authorization: Bearer ${CALENDAR_GHOST_TOKEN}"
```

Then ask the agent "Is my calendar sync healthy?". Codex and apps such as Claude Desktop connect too;
Settings shows ready-made examples for each tool, filled in with this installation's address. The
[self-hosting guide](docs/self-hosting.md#6-connect-monitors-and-agents) explains every field, each
status, and setup for Uptime Kuma, Homepage, Claude Code, Codex, and Claude Desktop.

## How synchronization works

The first run reads source events ending no earlier than 30 days before the run, with no future
cutoff, observes the destination calendar, and records each provider's incremental position for both
endpoints: Google's sync tokens, or for Outlook a Graph delta link and the time of the last listing
([ADR 0034](docs/adr/0034-outlook-through-microsoft-graph.md)). Later runs consume both change feeds, so a destination-only edit or deletion is repaired
on the next sync without repeatedly scanning every event. Both providers also report edits to
events of any age; an unsynced single event that ended more than 30 days ago is skipped, while an
already-synced event keeps being updated.

For every relevant source event, the domain chooses one action:

- **Create** a projection when none is mapped or the managed destination is missing.
- **Update** when source data or destination drift differs from the expected projection.
- **Delete** only when a mapping proves ownership and the source was cancelled or excluded.
- **Ignore** content that is current, excluded, or itself a managed projection.
- **Conflict** when identity or ownership is ambiguous; the system does not guess.

The cursor advances only after every change in the batch succeeds. Provider writes carry stable
operation keys so a retry after partial failure recovers the same logical projection instead of
creating a duplicate. See [the synchronization model](docs/sync-model.md) for the complete behavior.

## Privacy and security model

- Audit entries store each source event's title and time in plain text, so Activity can name
  events ([ADR 0014](docs/adr/0014-record-event-titles-on-audit-entries.md)). To say what changed
  in an event, SQLite also keeps its latest description, location, guest addresses, recurrence,
  and conferencing links, and 90 days of their earlier values, sealed with a key derived from the
  installation master key ([ADR 0017](docs/adr/0017-record-source-changes.md)). Values are stored
  as the provider returns them, including any meeting codes in descriptions. Treat the database and its
  backups as sensitive; together with the master key they reveal those details.
- Every record belongs to one person, and nobody sees another person's calendars, rules, Activity,
  or tokens; an administrator sees each person's email, role, state, last sign-in, and plan only
  ([ADR 0029](docs/adr/0029-isolate-users-in-one-sqlite-database.md),
  [ADR 0030](docs/adr/0030-users-administrators-and-registration.md)). Deleting a person removes
  them from the live database; backups keep them until they rotate out.
- Activity is kept until an administrator clears it. **Settings → Administration → Storage** shows the
  database size and Activity's entry count and oldest entry, and clears entries older than 30, 90,
  180, or 365 days, keeping, per rule and source event, the older entries newer ones are compared
  with (normally the latest entry older than the cutoff and the latest that recorded a title)
  ([ADR 0019](docs/adr/0019-administrator-chosen-activity-retention.md)).
- Mappings retain provider IDs, revisions, and a non-reversible projection fingerprint.
- Google and Microsoft access and refresh credentials are encrypted at rest with AES-256-GCM using
  the separate installation master key.
- Disconnecting an account discards its stored credentials without deleting rules,
  mappings, or Managed Projections.
- The OAuth flow requests event access and calendar discovery only: for Google, event access and
  read-only calendar-list discovery; for Microsoft, delegated `Calendars.ReadWrite` with sign-in
  scopes. It does not request general account, mail, or shared-calendar access.
- The account access check requests calendar metadata and, from one calendar, event IDs only. It
  does not retain event data or make provider writes.
- Google writes use `sendUpdates=none`, Outlook projections are appointments with no attendees and
  ask for no responses, and no projection contains native attendees or invitation data, so no write emails
  anyone.
- Calendar views and the operational API require a signed-in session, and answer 404 for another person's
  records. Failed sign-ins are throttled per email and per client address, and unusable invitation
  and password reset links per client address. `/health` remains public
  and intentionally minimal.
- Integration Tokens read their person's Installation Status only, through `GET /api/v1/status` and
  `/mcp`, and an administrator's token with `installation:read` also reads Installation Health at
  `GET /api/v1/installation/health`; every other route refuses them. Only a SHA-256 hash of each token is stored, the token is shown once,
  and it can be revoked at any time. Status names rules by their calendars and never contains event
  content, calendar IDs, or account emails ([ADR 0024](docs/adr/0024-integration-tokens-installation-status-and-mcp.md)).
- There is no mandatory analytics, license server, remote logging, or developer-operated backend.

For deployment hardening, backup expectations, and HTTPS guidance, read
[docs/deployment.md](docs/deployment.md) and the [data ownership guide](docs/data-ownership.md).
Report vulnerabilities privately as described in [SECURITY.md](SECURITY.md).

## Configuration reference

Docker Compose reads `.env` from the repository root. Real secrets must never be committed.

| Variable | Required | Purpose |
| --- | --- | --- |
| `CALENDAR_SYNC_DATABASE_PATH` | No | SQLite path; defaults locally to `./calendar-sync.db`, while Compose uses `/data/calendar-sync.db` |
| `CALENDAR_SYNC_MASTER_KEY` | To connect accounts or use provider sign-in | URL-safe Base64 value decoding to exactly 32 bytes |
| `CALENDAR_SYNC_GOOGLE_CLIENT_ID` | For Google | OAuth Web application client ID |
| `CALENDAR_SYNC_GOOGLE_CLIENT_SECRET` | For Google | OAuth Web application client secret |
| `CALENDAR_SYNC_GOOGLE_REDIRECT_URI` | For Google | Exact registered OAuth callback |
| `CALENDAR_SYNC_MICROSOFT_CLIENT_ID` | For Outlook | Microsoft Entra application (client) ID |
| `CALENDAR_SYNC_MICROSOFT_CLIENT_SECRET` | For Outlook | Client secret value; it expires on the date chosen when it was created |
| `CALENDAR_SYNC_MICROSOFT_REDIRECT_URI` | For Outlook | Exact registered redirect URI; defaults to `http://localhost:8000/api/v1/oauth/microsoft/callback` |
| `CALENDAR_SYNC_MICROSOFT_TENANT` | No | Which Microsoft accounts may connect: `common` (default, personal and work or school), `organizations`, `consumers`, or a tenant ID |
| `CALENDAR_SYNC_MICROSOFT_CLIENT_SECRET_EXPIRES` | No | The client secret's **Expires** date from Entra, such as `2027-04-12`; Installation Health warns from 30 days before it |
| `CALENDAR_SYNC_SECURE_COOKIES` | No | Set `true` when serving the app over HTTPS |
| `CALENDAR_SYNC_LOG_LEVEL` | No | Application log level (`DEBUG`, `INFO`, `WARNING`, `ERROR`); defaults to `INFO` |
| `CALENDAR_SYNC_LOG_DIR` | No | Directory for rotating log files; unset defaults to `logs` beside the database (`/data/logs` in Compose). Empty turns file logging off |
| `CALENDAR_SYNC_INCIDENT_WEBHOOK_URL` | No | Receives a JSON POST when a deduplicated incident opens |
| `CALENDAR_SYNC_SMTP_HOST` | No | SMTP server for email notifications |
| `CALENDAR_SYNC_SMTP_PORT` | No | SMTP port; defaults to `587` |
| `CALENDAR_SYNC_SMTP_USERNAME` | No | Optional SMTP authentication username |
| `CALENDAR_SYNC_SMTP_PASSWORD` | No | Optional SMTP authentication password |
| `CALENDAR_SYNC_SMTP_SENDER` | With SMTP | Email notification sender; with the host, each person receives their own incidents and private Plan grace and hold notices by email. Identity email requires a bare address, such as `ghost@example.com`, without a display name |
| `CALENDAR_SYNC_SMTP_RECIPIENT` | No | Operator who receives incidents about the installation itself, such as a stalled scheduler |
| `CALENDAR_SYNC_SMTP_STARTTLS` | No | Enable SMTP STARTTLS; defaults to `true` |
| `CALENDAR_SYNC_PUBLIC_URL` | No | Address people open Calendar Ghost at, such as `https://calendar.example.com`: an `http` or `https` address at the root of its host, with no path. Incident email then links to each person's next step. Unset sends email without a link. An `https` address that Google and Microsoft reach also turns on [Instant Sync](docs/instant-sync.md) |

**Email notifications** under **Settings → Your account** controls optional incident email and
private Plan grace and hold notices. Identity and security email is independent of this preference.

Notification delivery is best-effort. Incidents remain in Activity; Your plan and held-rule views
show Plan state even if a notice is lost. A delivery failure never stops later synchronization attempts.

Provider sign-in reuses these client IDs and secrets, with only `openid email profile` scopes.
Its callbacks derive from `CALENDAR_SYNC_PUBLIC_URL`, which must be an HTTPS root origin (HTTP
localhost or loopback for development); the calendar redirect variables do not select them.
Administrator enablement is stored in SQLite, off by default. Open provider admission additionally
requires matching tested identity email, just like verified email joining.

## Architecture

The project is a modular monolith with ports-and-adapters boundaries. The synchronization domain
contains no FastAPI, SQLite, Google SDK, Microsoft Graph client, React, OAuth, or Docker dependencies.

```mermaid
flowchart LR
    UI[Web UI and API] --> APP[Application use cases]
    WORKER[Scheduler] --> APP
    APP --> DOMAIN[Synchronization domain]
    APP --> GP[Calendar provider port]
    APP --> RP[Repository ports]
    GP --> ROUTER[Router by Provider Kind]
    ROUTER --> GOOGLE[Google adapter → Google Calendar]
    ROUTER --> MICROSOFT[Microsoft adapter → Microsoft Graph]
    RP --> SQLITE[SQLite adapter → SQLite]
```

Runtime frameworks and providers are replaceable edges around the product's core decisions. Read
[docs/architecture.md](docs/architecture.md), [docs/domain-model.md](docs/domain-model.md), and the
[architecture decision records](docs/adr/) before making structural changes. Canonical domain
language and settled product decisions live in [CONTEXT.md](CONTEXT.md).

## Local development

Backend requirements: Python 3.12. Frontend requirements: Node.js 22 or later and pnpm 12. With Node.js 22 to 24, `corepack enable` provides the pnpm version `web/package.json` names; run pnpm from `web/` or `site/`, since Corepack reads the version there.

```sh
python3.12 -m venv .venv
.venv/bin/pip install -e '.[dev]'
(cd web && pnpm install --frozen-lockfile)
```

Run FastAPI on port 8000:

```sh
FORWARDED_ALLOW_IPS= .venv/bin/uvicorn calendar_sync.interfaces.api.app:create_app --factory --reload --proxy-headers
```

In another terminal, run Vite on port 5173:

```sh
cd web && pnpm run dev
```

Vite proxies `/api` and `/health` to FastAPI. The OpenAPI interface is available at
<http://localhost:8000/api/docs>.

### Quality checks

```sh
.venv/bin/ruff format --check .
.venv/bin/ruff check .
.venv/bin/mypy
.venv/bin/lint-imports
.venv/bin/pytest --cov --cov-report=term-missing --cov-fail-under=80
cd web
pnpm audit --audit-level=high
pnpm run api:check
pnpm run typecheck
pnpm run lint
pnpm run doctor
pnpm run test
pnpm run build
cd ..
docker compose build
```

The normal test suite uses synthetic fixtures and fake providers; it never requires a personal
Google or Microsoft account. CI runs formatting, linting, strict type checking, tests, frontend
compilation, and multi-platform Docker builds.

See [docs/development.md](docs/development.md) for architecture rules and
[CONTRIBUTING.md](CONTRIBUTING.md) for the contribution workflow.

## Repository map

```text
AGENTS.md          Canonical project instructions for coding agents
src/calendar_sync/
  domain/          Provider-independent entities, value objects, policies, and decisions
  application/     Use cases and boundary protocols, one package per bounded context
  infrastructure/  Google, Microsoft, SQLite, security, scheduling, and notification adapters
  interfaces/      FastAPI routes, the MCP server, and the compiled Web UI
  bootstrap/       Explicit dependency composition
web/               React, TypeScript, Vite, Tailwind CSS, and shadcn-style component source
tests/             Domain, application, adapter, and public-boundary tests
docs/              Architecture, operation guides, domain references, and ADRs
```

## Project status and support

This repository currently targets `0.2.0` and follows semantic versioning. Persistent configuration
and SQLite migrations are treated as compatibility surfaces, but releases before 1.0 may still
change behavior before the first stable release.

- For setup and operational failures, start with [docs/troubleshooting.md](docs/troubleshooting.md).
- For questions and setup help, ask in
  [GitHub Discussions](https://github.com/DannieBGoode/calendar-ghost/discussions).
- For bugs and proposed changes, open a focused issue describing the observable problem and
  expected behavior. The bug report form asks for the details needed to reproduce it.
- For exploitable security issues, do **not** file a public issue; follow
  [SECURITY.md](SECURITY.md).

## Contributing

Contributions are welcome. Please read [CONTRIBUTING.md](CONTRIBUTING.md) and
[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) before opening a pull request. Changes to synchronization
behavior should include domain tests; hard-to-reverse architectural choices should include an ADR.

## License

Calendar Ghost Community Edition is available under the [GNU Affero General Public License, version 3
or later](LICENSE). This is an OSI-approved open-source license designed to keep source available
when modified software is offered over a network. See [Licensing and editions](docs/licensing.md) for
the relationship between the Community Edition and the future hosted service.

Copyright (C) 2026 Calendar Ghost contributors.

The Web UI bundles the Fraunces and Figtree typefaces, which are licensed under the SIL Open Font
License 1.1. Their notices are in [`web/public/licenses/`](web/public/licenses/) and ship with the
built interface at `/licenses/`.
