"""Where a problem happened and what to do about it, as monitors read them."""

from __future__ import annotations

from dataclasses import replace

import pytest

from calendar_sync.application.operations.ports import IncidentSummary, OpenBlock
from calendar_sync.application.operations.problem_actions import recommended_action
from calendar_sync.application.operations.status import Problem, ProblemKind, RuleSide
from calendar_sync.domain.accounts import ConnectedAccountState
from calendar_sync.domain.causes import Cause
from calendar_sync.domain.incidents import IncidentStep
from calendar_sync.domain.model import SyncRule, SyncRuleState
from tests.application.test_status import (
    CONNECTED,
    LAPSED,
    _assess,
    _incident,
    _overview,
    _rule,
    _summary,
)
from tests.helpers import endpoint


def _failure(category: str, cause: Cause | None, account_id: str | None) -> IncidentSummary:
    return replace(
        _incident("rule-1", category), cause=cause, account_id=account_id, rule_exists=True
    )


def _only_problem(incident: IncidentSummary, rule: SyncRule | None = None) -> Problem:
    status = _assess([_summary(rule or _rule(state=SyncRuleState.DEGRADED))], incidents=(incident,))
    (problem,) = status.problems
    return problem


@pytest.mark.parametrize(
    ("account_id", "side", "calendar"),
    [
        ("personal-account", RuleSide.SOURCE, "Personal"),
        ("work-account", RuleSide.DESTINATION, "Work"),
        (None, None, None),
        ("an-account-the-rule-no-longer-uses", None, None),
    ],
)
def test_the_failing_account_tells_which_calendar_failed(
    account_id: str | None, side: RuleSide | None, calendar: str | None
) -> None:
    problem = _only_problem(_failure("permanent", Cause.UNKNOWN, account_id))
    assert (problem.rule_name, problem.side, problem.calendar) == (
        "Personal → Work",
        side,
        calendar,
    )


def test_a_rule_within_one_account_does_not_guess_the_side() -> None:
    rule = replace(
        _rule(state=SyncRuleState.DEGRADED), destination=endpoint("personal-account", "other")
    )
    problem = _only_problem(_failure("permanent", Cause.UNKNOWN, "personal-account"), rule)
    assert (problem.side, problem.calendar) == (None, None)


@pytest.mark.parametrize(
    ("category", "cause", "step", "says"),
    [
        ("permanent", Cause.CALENDAR_FORBIDDEN, IncidentStep.REVIEW_RULE, "may not use"),
        ("permanent", Cause.CALENDAR_NOT_FOUND, IncidentStep.REVIEW_RULE, "does not find"),
        ("permanent", Cause.UNKNOWN, IncidentStep.REVIEW_RULE, "The reason is not known"),
        ("infrastructure", None, IncidentStep.REVIEW_RULE, "see its last run"),
        ("rate_limit", Cause.RATE_LIMITED, IncidentStep.WAIT, "tries again by itself"),
        ("temporary", Cause.TEMPORARY, IncidentStep.WAIT, "tries again by itself"),
        ("authentication", Cause.ACCESS_REVOKED, IncidentStep.REAUTHORIZE, "Reauthorize"),
    ],
)
def test_each_failure_recommends_its_own_action(
    category: str, cause: Cause | None, step: IncidentStep, says: str
) -> None:
    problem = _only_problem(_failure(category, cause, "work-account"))
    assert problem.step is step
    assert says in recommended_action(problem)


def test_an_administrators_cause_never_tells_the_user_who_fixes_it() -> None:
    problem = _only_problem(_failure("authorization", Cause.API_DISABLED, "work-account"))
    assert problem.step is IncidentStep.ADMINISTRATOR
    assert "temporarily unavailable" in recommended_action(problem)
    assert "administrator" not in recommended_action(problem)


def test_a_lapsed_account_names_its_side_and_asks_to_reauthorize() -> None:
    status = _assess([_summary(_rule(state=SyncRuleState.DEGRADED))], _overview(accounts=LAPSED))
    (problem,) = status.problems
    lapsed = next(account.id for account in LAPSED if account.lapsed)
    side = RuleSide.SOURCE if lapsed == "personal-account" else RuleSide.DESTINATION
    assert (problem.side, problem.step) == (side, IncidentStep.REAUTHORIZE)


def test_two_disconnected_accounts_blame_neither_side() -> None:
    accounts = tuple(replace(a, state=ConnectedAccountState.DISCONNECTED) for a in CONNECTED)
    (problem,) = _assess([_summary(_rule())], _overview(accounts=accounts)).problems
    assert (problem.side, problem.step) == (None, IncidentStep.REAUTHORIZE)


def test_problems_no_incident_explains_still_recommend_an_action() -> None:
    (stalled,) = _assess([_summary(_rule())], scheduler=None).problems
    assert (stalled.rule_name, stalled.step) == (None, None)
    assert "restart Calendar Ghost" in recommended_action(stalled)

    blocks = _overview(blocks=(OpenBlock(42, "rule-1"),))
    (blocked,) = _assess([_summary(_rule())], blocks).problems
    assert (blocked.rule_name, blocked.step) == ("Personal → Work", IncidentStep.SEE_BLOCKED)
    assert "Activity" in recommended_action(blocked)

    (interrupted,) = _assess([_summary(_rule(state=SyncRuleState.REMOVING))]).problems
    assert interrupted.step is IncidentStep.REVIEW_RULE


def test_a_problem_without_a_step_still_says_where_to_look() -> None:
    assert "Open Calendar Ghost" in recommended_action(Problem(ProblemKind.REVIEW, None, "x"))


def test_the_summary_never_doubles_the_incidents_own_period() -> None:
    incident = replace(_failure("conflict", None, None), summary="1 event was still blocked.")
    status = _assess([_summary(_rule())], incidents=(incident,))
    assert status.summary == "Personal → Work: 1 event was still blocked."
