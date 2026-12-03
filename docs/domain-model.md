# Domain model

The canonical glossary is [CONTEXT.md](../CONTEXT.md). This document explains aggregate boundaries and invariants.

## Directional Sync Rule aggregate

A Directional Sync Rule identifies one source Calendar Endpoint and one destination Calendar Endpoint. Each endpoint combines a Connected Account identity with a provider calendar identity, so a rule may cross Google identities. Rules may form one-to-many or many-to-one topologies, but an exact directional relationship is unique.

The rule owns its Transformation Policy, all-day eligibility, Birthday Policy, Tentative Event and Unanswered Invitation Policies, initial lookback, and lifecycle. A new or materially changed rule must pass Rule Preview before enabling. Editing any of these policies sets a persisted reprojection flag that the next successful Sync Run clears after rewriting every mapped projection. Source and destination are fixed for the life of a rule; changing either is a Rule Replacement.

Invariants:

- Source and destination endpoints cannot be identical.
- Busy-only is the default transformation policy.
- All-day events are included by default and may be excluded per rule.
- Birthdays a provider keeps among a calendar's events are excluded by default and may be included per rule ([ADR 0035](adr/0035-leave-out-birthdays-unless-a-rule-syncs-them.md)).
- Declined events are never projected. Events answered Maybe are marked as tentative by default, and unanswered invitations are treated as Maybe by default; both may be changed per rule ([ADR 0018](adr/0018-project-by-invitation-response.md)).
- Destination content is never authoritative.
- Managed projections are never eligible sources. `SyncRule.eligible` is the one rule for which
  source events a rule projects: Native Events, not cancelled, that its policy does not exclude.
  Rule Preview and Full Reconciliation ask it; a Sync Run decides the same while naming the reason.

## Event Mapping aggregate

An Event Mapping is the durable ownership link between one source Event Reference and one destination Event Reference under one rule. It stores identities, source revision, and a non-reversible Projection Fingerprint, not event content.

Invariants:

- A mapping belongs to exactly one directional rule.
- One source maps to at most one destination under a rule.
- One managed destination maps to at most one source under a rule.
- Update or deletion requires a valid mapping and matching origin metadata.
- Identity ambiguity is a Conflict; content difference is Drift.

An Event Mapping whose source is an Event Series is a Series Mapping. It may own Occurrence Mappings:
one per destination occurrence the application wrote, keyed by the occurrence's original start and
recording whether the occurrence is `modified` or `cancelled`, its source revision, and (for
modified occurrences) a Projection Fingerprint.

- At most one Occurrence Mapping exists per Series Mapping and original start.
- Occurrence Mappings are removed with their Series Mapping, including on Rule Removal.
- Occurrence Mappings are not counted as managed projections; a series counts once.
- Writing an occurrence requires the Series Mapping, a destination series carrying this rule's
  Managed Origin, and an occurrence whose parent is exactly that series.
- When no occurrence of the source series remains that the rule would project, the Series Mapping
  stays dormant without a destination series and keeps its `cancelled` Occurrence Mappings, so
  restoring one occurrence cannot bring back the others.
- A Series Mapping created by an incremental run carries a pending exception replay until every
  source Occurrence Exception has been applied; the replay is removed with its Series Mapping.

## Reconciliation report

A Full Reconciliation produces a `ReconciliationReport` for one rule: the number of mappings it
checked, the Drift it found, and the Conflicts it found. Drift is a content difference between a
mapped projection and what its source calls for (`missing`, `unexpected`, `incorrect_projection`).
A Conflict carries a `SyncReason`: `mapping_inconsistent` for a mapping outside the rule's
relationship or whose source is itself a managed projection, `source_unverifiable` for a mapping
whose source cannot be read, and `projection_unmapped` for a managed event with no mapping. A report
is consistent only when both are empty, so a Conflict leaves the rule inconsistent without counting
as Drift. It covers only mappings whose source or projection reaches the rule's sync window ([ADR 0016](adr/0016-reconcile-within-the-sync-window.md)), and `checked_mappings` counts those. The report never implies a repair; see [ADR 0015](adr/0015-reconciliation-reports-conflicts-apart-from-drift.md).

## Calendar Event values

A Calendar Event is a transient provider-neutral representation. Its time is either a timezone-aware Timed Interval or an All-Day Range with an exclusive end date. Recurring events retain Event Series, Occurrence, and Occurrence Exception identity. An occurrence's original start is normalized to a UTC instant (timed series) or a date (all-day series) so both calendars identify it identically, and a timed series keeps its IANA time zone so its recurrence expands at the same local times across daylight-saving changes.

Native attendees, organizer identity, conferencing links, and attachments do not enter an Event Projection. A Details Projection can append a Guest List as description text (ADR 0042). A Calendar Event carries shareable guest identities for projection separately from the guest addresses and conferencing entry points used to describe Source Changes. `None` for those tracked values means the provider did not return them all. Event content stays out of operational persistence except the source event's title and time on each Audit Entry (ADR 0014), and the sealed Source Observations and Source Change values Activity shows (ADR 0017).

## Source Observations and Source Changes

`domain/changes.py` holds a Source Observation: the tracked details of a source event a rule last saw, namely its title, time, description, location, guests, recurrence, and conferencing entry points. Guests are a set of lower-cased email addresses, so responses to invitations and display names are not tracked. `SourceChange.between` compares two observations and names the fields that differ, in that order; unknown guests or conferencing on either side are not compared. `SourceObservation.completed_by` keeps the last complete guest or conferencing list when a new observation has none, so a guest removed before the next complete list is still reported. Cancelled events and Managed Projections are not observed. `SourceComparison` (`domain/changes.py`) says how an event's new revision stands against its observation: `changed`, `untracked` (a new revision with no tracked difference), `same_revision`, `cancelled`, or `no_baseline`. Its `completes_baseline` flag marks a new observation that knows more than the stored one, so the event still has something new to record. Activity leaves out an `ignore` decision that repeats the event's previous entry with nothing new (`repeats_previous` in `domain/audit.py`), and every entry records why its run read the calendars and which work found the event; see [ADR 0037](adr/ 0037-record-a-decision-only-when-it-says-something-new.md).

## State machines

```text
Draft -> Previewed ----> Enabled -> Paused
             |              |
             -> Degraded <--|

any state -> Removing (Rule Removal incomplete) -> removed
```

Only a successfully previewed configuration can become Enabled, and a Previewed rule may be previewed
again, which refreshes what its preview shows. An Enabled Rule can be Paused from
the Web UI. A Material Rule Change returns Enabled and Paused rules to Paused, Draft and
Previewed rules to Draft, and keeps Degraded rules Degraded, so the rule must pass a new
preview. Rule Removal first moves the rule to Removing, which cannot synchronize, preview, change
policy, or enable; the rule is deleted once every mapping is deleted, detached, or left in place
because its ownership could not be verified, and a failed removal can be retried in either mode. Disconnecting an account moves affected Enabled and Previewed rules to Degraded,
preventing a previously validated rule from being enabled without authorization. A Degraded Rule
performs no writes until recovery or Plan Hold release; ordinary recovery needs a new preview;
re-enabling starts with both preserved incremental positions. A rule degraded only by Lapsed
Authorization, when its provider refuses a connected account's credentials, records that cause. Once
every account it uses is authorized again, by Reauthorization or a passing access check, it returns
to Enabled without a preview and continues from the same preserved positions (ADR 0027). A Material
Rule Change, a pause, a removal, disconnecting one of its accounts, or a later failure requiring
intervention while it is stopped clears that cause, so its recovery needs a preview again.
Plan Hold is the other self-resuming cause, described below; Reauthorization never releases it.

A rule counts toward its User's Plan (`counts_toward_plan`) when it is Enabled, when it is Degraded
only by Lapsed Authorization (`holdable`), or when it keeps a place (`keeps_place`, ADR 0038).
Only a Rule Replacement's new draft keeps a place: `take_place_of` gives it one when the previous
rule counted, in the transaction that begins the previous rule's removal, and only a Draft or
Previewed rule may keep one. Previewing it again and a Material Rule Change keep the place;
enabling it turns the place into an Enabled rule's count; a degrade, disconnecting one of its
accounts, a required recovery preview, and Rule Removal clear it. A rule that keeps a place may
always start, because its Start does not change how many rules count. Otherwise Draft, Previewed,
and Paused rules do not count, so a rule a provider failure stops, or a Material Rule Change
pauses, gives up its place, and its restart is checked like any Start.

`SyncRule` decides these itself, so use cases ask the rule instead of comparing states: whether it
synchronizes (only when Enabled), whether a preview may validate it (Draft, Paused, or Degraded),
whether it is stopped only by Lapsed Authorization, whether it counts toward its User's Plan, and
what disconnecting one of its accounts makes of it.

Permanent deletion is available only after a Connected Account is disconnected. Deletion removes
the account and every Directional Sync Rule that references it, including those rules' Event
Mappings, cursors, incidents, and audit activity. It does not issue provider writes: existing
Managed Projections remain in Google Calendar or Outlook but are no longer managed.
Deletion first waits for any run, provider write, or lifecycle change of each affected rule to
finish, as Rule Removal does, so no in-flight work outlives the records it depends on. The account
and its rules are then deleted in one transaction that also rechecks the account is disconnected,
so a reauthorization or a new rule for the account cannot interleave with it.

## Plan Hold stop cause

A Degraded Rule may instead have `held_by_plan`, exclusive with `awaiting_reauthorization`.
`stop_cause` distinguishes them; persistence writes code 2 for a hold and code 1 for a lapse in
`awaiting_reauthorization`. A held rule neither synchronizes nor counts toward its Plan. `hold()`
accepts Enabled or lapse-stopped rules and preserves mappings, projections, and cursors.
`release_hold(authorized)` returns Enabled when both accounts are authorized, otherwise
lapse-stopped. Previewing a held rule leaves it held; pause, required preview, disconnection,
Material Rule Change, removal, or a failure requiring intervention clears the hold. These are
additional self-resume transitions, not a new rule state (ADR 0039).

```text
Enabled or lapse-stopped -> Degraded (Plan Hold)
Degraded (Plan Hold) -- preview --> Degraded (Plan Hold)
Degraded (Plan Hold) -- release, authorized --> Enabled
Degraded (Plan Hold) -- release, unauthorized --> Degraded (Lapsed Authorization)
```

`PlanGrace` records a User's seven-day deadline, last settled limit, and admission counter.
`RuleStanding` ranks kept rules first, then creation order and identifier. Counted rules and
replacement drafts with a reserved place determine excess; held rules do not. Expiry holds only
counted excess rules and clears reserved excess places. `plan_kept` is saved independently of a
rule's other fields. A replacement that inherits a place inherits order and keep mark too.
Production settlement starts grace, applies holds at expiry, and releases into free places before
listing due rules. Your plan exposes the whole-set keep choice; saving can swap held and counted
rules immediately, while the scheduled pass never swaps.
