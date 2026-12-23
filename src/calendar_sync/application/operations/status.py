"""Installation Status: one health verdict for the Overview, the status API, and MCP."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum

from calendar_sync.application.operations.activity import OperationsQueries
from calendar_sync.application.operations.ports import (
    IncidentSummary,
    OperationsOverview,
    SchedulerHeartbeat,
    SchedulerProgress,
)
from calendar_sync.application.shared.ports import Clock
from calendar_sync.application.sync.locking import RuleWorkKind
from calendar_sync.application.sync.rules import ListSyncRules, SyncRuleSummary
from calendar_sync.domain.accounts import ConnectedAccountState, ProviderKind
from calendar_sync.domain.causes import Cause
from calendar_sync.domain.incidents import IncidentCategory, IncidentMessage, IncidentStep
from calendar_sync.domain.model import CalendarEndpoint, SyncRuleState

STALL_AFTER = timedelta(minutes=15)
"""Three scheduler intervals without a completed pass."""
PASS_LIMIT = timedelta(hours=3)
"""Far beyond the 40-minute full pass seen on a Raspberry Pi."""
OVERDUE_AFTER = timedelta(hours=24)
WAITING_LIMIT = timedelta(hours=24)

# Provider conditions that retry by themselves; nothing to do unless they last.
WAITING_CATEGORIES = frozenset({IncidentCategory.RATE_LIMIT, IncidentCategory.TEMPORARY})
# Blocked-event incidents; the open blocks already describe them.
BLOCKED_CATEGORY = IncidentCategory.CONFLICT
UNNAMED_CALENDAR = "Unnamed calendar"


class StatusVerdict(StrEnum):
    STALLED = "stalled"
    STOPPED = "stopped"
    REVIEW = "review"
    WAITING = "waiting"
    PAUSED = "paused"
    SETUP = "setup"
    HEALTHY = "healthy"


NEEDS_ATTENTION = frozenset({StatusVerdict.STALLED, StatusVerdict.STOPPED, StatusVerdict.REVIEW})


class ProblemKind(StrEnum):
    STALLED = "stalled"
    STOPPED = "stopped"
    REVIEW = "review"
    OVERDUE = "overdue"
    BLOCKED = "blocked"
    WAITING = "waiting"


class RuleSide(StrEnum):
    """Which of a rule's two calendars a failure concerns."""

    SOURCE = "source"
    DESTINATION = "destination"


_HEALTH_OF = {
    ProblemKind.STALLED: StatusVerdict.STALLED,
    ProblemKind.STOPPED: StatusVerdict.STOPPED,
    ProblemKind.REVIEW: StatusVerdict.REVIEW,
    ProblemKind.OVERDUE: StatusVerdict.REVIEW,
    ProblemKind.BLOCKED: StatusVerdict.REVIEW,
    ProblemKind.WAITING: StatusVerdict.WAITING,
}


@dataclass(frozen=True, slots=True)
class Problem:
    kind: ProblemKind
    rule_id: str | None
    summary: str
    """Operational wording only; never event content."""
    since: datetime | None = None
    message: IncidentMessage | None = None
    """The message of the Incident behind this problem, for the Web UI to translate (ADR 0026)."""
    cause: Cause | None = None
    """Why the provider failure behind it happened, so its owner is told (ADR 0031); None when
    no provider failure explains it."""
    last_tried_at: datetime | None = None
    """When the failure behind it last happened, which is when the rule was last tried."""
    provider: ProviderKind | None = None
    """The provider whose failure explains it, so the Web UI names it and its troubleshooting
    section; None when no provider failure does."""
    step: IncidentStep | None = None
    """The one next step it offers; None for a stalled scheduler, or when nothing fits."""
    account_id: str | None = None
    """The one Connected Account behind it, when known. Never shown: it only tells the side."""
    rule_name: str | None = None
    """Its rule, named by its calendars as every status names it."""
    side: RuleSide | None = None
    """The calendar that failed; None when that is not known, as when both of the rule's calendars
    belong to the failing account."""
    calendar: str | None = None
    """The name of the calendar on that side."""


@dataclass(frozen=True, slots=True)
class RuleStatus:
    summary: SyncRuleSummary
    name: str
    problem: Problem | None


@dataclass(frozen=True, slots=True)
class RuleCounts:
    """How many rules run, stopped, are paused, held, and overdue: the one count the Overview, the
    status API, MCP, and the Operator Overview share.

    A rule has stopped when it does not synchronize until someone acts, so it has a Stopped
    problem: a degraded rule without a Plan Hold, an interrupted Rule Removal, and an enabled rule
    whose account was disconnected or whose authorization lapsed. A rule whose removal is running
    is not counted at all. A Plan Hold is counted separately and has no Stopped problem. Running
    rules are the enabled rules that have not stopped.
    """

    rules: int
    running: int
    stopped: int
    paused: int
    overdue: int
    held: int

    @classmethod
    def of(cls, rules: Sequence[RuleStatus], problems: Sequence[Problem]) -> RuleCounts:
        stopped = {p.rule_id for p in problems if p.kind is ProblemKind.STOPPED and p.rule_id}
        states = [rule.summary.rule.state for rule in rules]
        return cls(
            rules=len(rules),
            running=sum(
                rule.summary.rule.state is SyncRuleState.ENABLED
                and rule.summary.rule.id.value not in stopped
                for rule in rules
            ),
            stopped=len(stopped),
            paused=states.count(SyncRuleState.PAUSED),
            overdue=sum(problem.kind is ProblemKind.OVERDUE for problem in problems),
            held=sum(rule.summary.rule.stopped_by_plan_hold for rule in rules),
        )


@dataclass(frozen=True, slots=True)
class InstallationStatus:
    health: StatusVerdict
    problems: tuple[Problem, ...]
    rules: tuple[RuleStatus, ...]
    open_incidents: tuple[IncidentSummary, ...]
    overview: OperationsOverview
    scheduler: SchedulerProgress | None
    checked_at: datetime
    providers: Mapping[str, ProviderKind] = field(default_factory=dict)
    """Each Connected Account's Provider Kind, by account id."""
    calendar_numbers: Mapping[CalendarEndpoint, int] = field(default_factory=dict)
    """In the Operator Overview, the number each calendar's neutral label carries; empty when
    calendars are named."""

    @property
    def needs_attention(self) -> bool:
        return self.health in NEEDS_ATTENTION

    @property
    def counts(self) -> RuleCounts:
        return RuleCounts.of(self.rules, self.problems)

    @property
    def summary(self) -> str:
        if self.problems:
            first = self.problems[0]
            text = f"{first.summary.removesuffix('.')}."
            return f"{first.rule_name}: {text}" if first.rule_name else text
        running = self.counts.running
        if self.health is StatusVerdict.HEALTHY:
            return f"{running} {'rule' if running == 1 else 'rules'} running."
        if self.health is StatusVerdict.PAUSED:
            return "Synchronization is paused."
        return "Setup is not finished."


@dataclass(frozen=True, slots=True)
class Dashboard:
    """The Overview's counts, from the same Installation Status its verdict comes from."""

    rules: RuleCounts
    enabled_rules: int
    """Enabled rules, running or stopped, so the Overview knows a rule was ever turned on."""
    connected_accounts: int
    disconnected_accounts: int
    lapsed_accounts: int
    open_incidents: int
    last_synced_at: datetime | None
    blocked_events: int
    blocked_entry_id: int | None
    """The newest open block, which the dashboard links to."""
    blocked_rule_id: str | None
    """The rule every open block belongs to, when they all belong to one."""

    @classmethod
    def of(cls, status: InstallationStatus) -> Dashboard:
        overview = status.overview
        held = _held_rule_ids([rule.summary for rule in status.rules])
        blocks = tuple(block for block in overview.open_blocks if block.rule_id not in held)
        return cls(
            rules=status.counts,
            enabled_rules=sum(
                rule.summary.rule.state is SyncRuleState.ENABLED for rule in status.rules
            ),
            connected_accounts=overview.connected_accounts,
            disconnected_accounts=overview.disconnected_accounts,
            lapsed_accounts=overview.lapsed_accounts,
            open_incidents=overview.open_incidents - overview.held_open_incidents,
            last_synced_at=overview.last_synced_at,
            blocked_events=len(blocks),
            blocked_entry_id=blocks[0].entry_id if blocks else None,
            blocked_rule_id=(
                blocks[0].rule_id if len({block.rule_id for block in blocks}) == 1 else None
            ),
        )


def calendar_display_name(endpoint: CalendarEndpoint, names: Mapping[CalendarEndpoint, str]) -> str:
    """The calendar's last known name, except when showing it would leak an account email or a
    bare calendar id: a calendar named after its account looks like an email, and earlier
    releases recorded an unnamed calendar's identifier as its name. Adapters report a calendar
    without a name of its own, which is remembered without one."""
    name = names.get(endpoint)
    if not name or name == endpoint.calendar_id.value or "@" in name:
        return UNNAMED_CALENDAR
    return name


def rule_name(summary: SyncRuleSummary) -> str:
    source = calendar_display_name(summary.rule.source, summary.names)
    destination = calendar_display_name(summary.rule.destination, summary.names)
    return f"{source} → {destination}"


def assess_installation(
    rules: Sequence[SyncRuleSummary],
    overview: OperationsOverview,
    incidents: Sequence[IncidentSummary],
    scheduler: SchedulerProgress | None,
    now: datetime,
) -> InstallationStatus:
    """The verdict, most urgent problem first, from what the installation recorded."""
    visible = [summary for summary in rules if not _removal_running(summary)]
    held = _held_rule_ids(visible)
    eligible = [summary for summary in visible if summary.rule.id.value not in held]
    enabled = [s for s in eligible if s.rule.state is SyncRuleState.ENABLED]
    assessment = replace(
        overview,
        open_incidents=overview.open_incidents - overview.held_open_incidents,
        open_blocks=tuple(block for block in overview.open_blocks if block.rule_id not in held),
    )
    open_incidents = tuple(incident for incident in incidents if incident.state == "open")
    stalled = bool(enabled or held) and _stalled(scheduler, now)
    problems = _problems(
        eligible,
        assessment,
        [incident for incident in open_incidents if incident.rule_id not in held],
        scheduler,
        now,
        stalled=stalled,
    )
    problems = _located(problems, visible)

    first_by_rule: dict[str, Problem] = {}
    for problem in problems:
        if problem.rule_id is not None:
            first_by_rule.setdefault(problem.rule_id, problem)
    return InstallationStatus(
        health=_health(problems, visible, enabled, assessment, stalled),
        problems=tuple(problems),
        rules=tuple(
            RuleStatus(s, rule_name(s), first_by_rule.get(s.rule.id.value)) for s in visible
        ),
        open_incidents=open_incidents,
        overview=overview,
        scheduler=scheduler,
        checked_at=now,
        providers={account.id: account.provider for account in overview.accounts},
    )


def _located(problems: Sequence[Problem], rules: Sequence[SyncRuleSummary]) -> list[Problem]:
    """The problems with their rule's name and, when the failing account tells, which calendar."""
    by_id = {summary.rule.id.value: summary for summary in rules}
    located = []
    for problem in problems:
        summary = by_id.get(problem.rule_id) if problem.rule_id is not None else None
        if summary is None:
            located.append(problem)
            continue
        side = _failing_side(summary, problem.account_id)
        on_source = side is RuleSide.SOURCE
        endpoint = summary.rule.source if on_source else summary.rule.destination
        located.append(
            replace(
                problem,
                rule_name=rule_name(summary),
                side=side,
                calendar=calendar_display_name(endpoint, summary.names) if side else None,
            )
        )
    return located


def _failing_side(summary: SyncRuleSummary, account_id: str | None) -> RuleSide | None:
    """The side the failing account is on; None when it is on both, or on neither any more."""
    source = summary.rule.source.connected_account_id.value == account_id
    destination = summary.rule.destination.connected_account_id.value == account_id
    if source == destination:
        return None
    return RuleSide.SOURCE if source else RuleSide.DESTINATION


def _only(accounts: set[str]) -> str | None:
    """The one account, or None when several share the problem and naming one would mislead."""
    return next(iter(accounts)) if len(accounts) == 1 else None


def _held_rule_ids(rules: Sequence[SyncRuleSummary]) -> set[str]:
    return {summary.rule.id.value for summary in rules if summary.rule.stopped_by_plan_hold}


def _problems(
    visible: Sequence[SyncRuleSummary],
    overview: OperationsOverview,
    open_incidents: Sequence[IncidentSummary],
    scheduler: SchedulerProgress | None,
    now: datetime,
    *,
    stalled: bool,
) -> list[Problem]:
    disconnected = {
        a.id for a in overview.accounts if a.state is ConnectedAccountState.DISCONNECTED
    }
    lapsed = {a.id: a.provider for a in overview.accounts if a.lapsed}
    block_rule_ids = {block.rule_id for block in overview.open_blocks}

    problems: list[Problem] = []
    if stalled:
        problems.append(
            Problem(ProblemKind.STALLED, None, "Scheduled synchronization stopped running")
        )
    lapses = {
        incident.account_id: incident
        for incident in open_incidents
        if incident.rule_id is None and incident.account_id is not None
    }
    stopped = _stopped(visible, open_incidents, disconnected, lapsed, lapses, now)
    problems.extend(stopped)
    named: set[str | None] = {problem.rule_id for problem in problems if problem.rule_id}
    # A lapsed account's Incident is covered by the Stopped problems of the rules it stopped.
    covered = _accounts_of(visible, named) & lapsed.keys()
    reviews, waits = _incident_problems(
        [i for i in open_incidents if i.rule_id is not None or i.account_id not in covered],
        named,
        block_rule_ids,
        now,
    )
    problems.extend(reviews)
    named |= {problem.rule_id for problem in reviews if problem.rule_id}
    # A rule already waiting on its own incident is not also overdue: the incident already
    # explains why it hasn't synced.
    overdue_excluded = named | {problem.rule_id for problem in waits if problem.rule_id}
    if not stalled and scheduler is not None:
        problems.extend(
            _overdue(
                [s for s in visible if s.rule.state is SyncRuleState.ENABLED],
                overdue_excluded,
                scheduler.last_pass_rule_ids,
                now,
            )
        )
    if overview.open_blocks:
        problems.append(_blocked(overview))
    # Every open incident is now covered: by its rule's Stopped problem, by the open blocks, or
    # by a review or waiting problem of its own. So open incidents never leave this list empty.
    problems.extend(problem for problem in waits if problem.rule_id not in named)

    return problems


def _removal_running(summary: SyncRuleSummary) -> bool:
    return (
        summary.rule.state is SyncRuleState.REMOVING
        and summary.running is not None
        and summary.running.kind is RuleWorkKind.REMOVAL
    )


def _stalled(scheduler: SchedulerProgress | None, now: datetime) -> bool:
    return scheduler is None or stalled_since(scheduler, now) is not None


def stalled_since(scheduler: SchedulerProgress, now: datetime) -> datetime | None:
    """Since when a scheduler stopped doing its job; None while it does it (ADR 0024).

    A pass running for longer than PASS_LIMIT has stalled since it started; otherwise the
    scheduler has stalled since its last completed pass, or its start, once that is longer ago
    than STALL_AFTER.
    """
    if scheduler.pass_started_at is not None:
        started = scheduler.pass_started_at
        return started if now - started > PASS_LIMIT else None
    baseline = scheduler.last_completed_at or scheduler.running_since
    return baseline if now - baseline > STALL_AFTER else None


def _accounts_of(visible: Sequence[SyncRuleSummary], rule_ids: set[str | None]) -> set[str]:
    return {
        account
        for summary in visible
        if summary.rule.id.value in rule_ids
        for account in _rule_accounts(summary)
    }


def _rule_accounts(summary: SyncRuleSummary) -> set[str]:
    rule = summary.rule
    return {rule.source.connected_account_id.value, rule.destination.connected_account_id.value}


def _stopped(
    visible: Sequence[SyncRuleSummary],
    incidents: Sequence[IncidentSummary],
    disconnected: set[str],
    lapsed: Mapping[str, ProviderKind],
    lapses: Mapping[str, IncidentSummary],
    now: datetime,
) -> list[Problem]:
    problems = []
    for summary in visible:
        rule = summary.rule
        lapse = _lapse_problem(summary, lapsed, lapses)
        if lapse is not None:
            problems.append(lapse)
            continue
        lost = _rule_accounts(summary) & disconnected
        lost_account = rule.state is SyncRuleState.ENABLED and bool(lost)
        if rule.state not in {SyncRuleState.DEGRADED, SyncRuleState.REMOVING} and not lost_account:
            continue
        candidates = [
            item
            for item in incidents
            if item.rule_id == rule.id.value and item.category != BLOCKED_CATEGORY
        ]
        incident = _primary_incident(candidates, now) if candidates else None
        if incident is not None:
            problems.append(_incident_problem(ProblemKind.STOPPED, incident, rule.id.value))
        elif lost_account:
            problems.append(
                Problem(
                    ProblemKind.STOPPED,
                    rule.id.value,
                    "A calendar account needs reauthorization",
                    step=IncidentStep.REAUTHORIZE,
                    account_id=_only(lost),
                )
            )
        else:
            problems.append(
                Problem(
                    ProblemKind.STOPPED,
                    rule.id.value,
                    "Stopped syncing",
                    step=IncidentStep.REVIEW_RULE,
                )
            )
    return problems


def _lapse_problem(
    summary: SyncRuleSummary,
    lapsed: Mapping[str, ProviderKind],
    lapses: Mapping[str, IncidentSummary],
) -> Problem | None:
    """A running or stopped rule an account's Lapsed Authorization stops, naming no account, with
    why the provider refused from the account's Incident."""
    if summary.rule.state not in {SyncRuleState.ENABLED, SyncRuleState.DEGRADED}:
        return None
    account = next((a for a in sorted(_rule_accounts(summary)) if a in lapsed), None)
    if account is None:
        return None
    incident = lapses.get(account)
    return Problem(
        ProblemKind.STOPPED,
        summary.rule.id.value,
        "A calendar account needs reauthorization",
        message=IncidentMessage("authorization_lapsed", {"provider": lapsed[account].value}),
        cause=incident.cause if incident is not None else Cause.UNKNOWN,
        last_tried_at=incident.updated_at if incident else None,
        provider=lapsed[account],
        step=(incident.step if incident else None) or IncidentStep.REAUTHORIZE,
        account_id=_only(_rule_accounts(summary) & lapsed.keys()),
    )


def _incident_problem(kind: ProblemKind, incident: IncidentSummary, rule_id: str | None) -> Problem:
    """A problem an Incident explains: its message, its Cause, and when it last failed."""
    return Problem(
        kind,
        rule_id,
        incident.summary,
        incident.opened_at,
        incident.message,
        incident.cause,
        incident.updated_at,
        incident.provider,
        incident.step,
        incident.account_id,
    )


def _is_waiting(incident: IncidentSummary, now: datetime) -> bool:
    """Whether a provider condition that retries by itself still has time left to do so."""
    return incident.category in WAITING_CATEGORIES and now - incident.opened_at <= WAITING_LIMIT


def _primary_incident(incidents: Sequence[IncidentSummary], now: datetime) -> IncidentSummary:
    """A rule's most urgent open incident: one still worth reviewing before one merely waiting."""
    return min(incidents, key=lambda incident: _is_waiting(incident, now))


def _group_incidents(
    incidents: Sequence[IncidentSummary], named: set[str | None], block_rule_ids: set[str]
) -> list[list[IncidentSummary]]:
    """Open incidents eligible for a Problem, grouped by rule; each unnamed incident alone.

    A rule already named, such as one with a Stopped problem, is skipped here: that problem
    already covers it. A conflict incident is skipped too, but only when an open block for the
    same rule already describes it; an uncovered one is grouped like any other.
    """
    groups: dict[object, list[IncidentSummary]] = {}
    for incident in incidents:
        if incident.rule_id is not None and incident.rule_id in named:
            continue
        if incident.category == BLOCKED_CATEGORY and incident.rule_id in block_rule_ids:
            continue
        key: object = incident.rule_id if incident.rule_id is not None else incident
        groups.setdefault(key, []).append(incident)
    return list(groups.values())


def _incident_problems(
    incidents: Sequence[IncidentSummary],
    named: set[str | None],
    block_rule_ids: set[str],
    now: datetime,
) -> tuple[list[Problem], list[Problem]]:
    """Open incidents on rules not already named: those to review, then those still waiting.

    Several open incidents on the same rule yield one Problem: whichever is still worth
    reviewing, not merely waiting, regardless of which one happens first in the given order.
    """
    reviews: list[Problem] = []
    waits: list[Problem] = []
    for group in _group_incidents(incidents, named, block_rule_ids):
        incident = _primary_incident(group, now)
        waiting = _is_waiting(incident, now)
        kind = ProblemKind.WAITING if waiting else ProblemKind.REVIEW
        problem = _incident_problem(kind, incident, incident.rule_id)
        if waiting:
            waits.append(problem)
        else:
            reviews.append(problem)
    return reviews, waits


def _overdue(
    enabled: Sequence[SyncRuleSummary],
    named: set[str | None],
    listed: frozenset[str],
    now: datetime,
) -> list[Problem]:
    """Enabled rules the last completed pass listed that still have not succeeded in a day.

    A rule that pass did not list, such as one resumed or reauthorized since, keeps its old last
    success until the next pass reaches it; that alone is not a reason to look.
    """
    problems = []
    for summary in enabled:
        succeeded = summary.last_sync.last_succeeded_at if summary.last_sync else None
        if (
            succeeded is None
            or summary.running is not None
            or summary.rule.id.value in named
            or summary.rule.id.value not in listed
            or now - succeeded <= OVERDUE_AFTER
        ):
            continue
        problems.append(
            Problem(
                ProblemKind.OVERDUE,
                summary.rule.id.value,
                "Not synced in over a day",
                succeeded,
                step=IncidentStep.REVIEW_RULE,
            )
        )
    return problems


def _blocked(overview: OperationsOverview) -> Problem:
    count = len(overview.open_blocks)
    rules = {block.rule_id for block in overview.open_blocks}
    return Problem(
        ProblemKind.BLOCKED,
        rules.pop() if len(rules) == 1 else None,
        f"{count} {'event' if count == 1 else 'events'} couldn't be synced",
        step=IncidentStep.SEE_BLOCKED,
    )


def _health(
    problems: Sequence[Problem],
    visible: Sequence[SyncRuleSummary],
    enabled: Sequence[SyncRuleSummary],
    overview: OperationsOverview,
    stalled: bool,
) -> StatusVerdict:
    if stalled:
        return StatusVerdict.STALLED
    stopped = any(problem.kind is ProblemKind.STOPPED for problem in problems)
    if not overview.accounts:
        return StatusVerdict.SETUP
    if overview.connected_accounts == 0 and not stopped and overview.open_incidents == 0:
        return StatusVerdict.SETUP
    if problems:
        return _HEALTH_OF[problems[0].kind]
    if not visible:
        return StatusVerdict.SETUP
    if not enabled:
        return StatusVerdict.PAUSED if overview.last_synced_at else StatusVerdict.SETUP
    return StatusVerdict.HEALTHY


@dataclass(slots=True)
class GetInstallationStatus:
    rules: ListSyncRules
    operations: OperationsQueries
    clock: Clock
    scheduler: SchedulerHeartbeat | None

    def execute(self) -> InstallationStatus:
        status = assess_installation(
            self.rules.execute(),
            self.operations.overview(),
            self.operations.assessment_incidents(),
            self.scheduler.progress() if self.scheduler is not None else None,
            self.clock.now(),
        )
        return replace(
            status,
            open_incidents=tuple(i for i in self.operations.incidents() if i.state == "open"),
        )
