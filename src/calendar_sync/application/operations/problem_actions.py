"""What to do about a problem, in one or two sentences, for monitors and agents (ADR 0024).

Like a problem's summary this is English and operational: it names no person, account, or event.
A reader that translates uses the problem's `kind`, `step`, `cause`, and `side` instead.
"""

from __future__ import annotations

from calendar_sync.application.operations.status import Problem, ProblemKind
from calendar_sync.domain.causes import Cause
from calendar_sync.domain.incidents import IncidentStep

_REVIEW_FOR_CAUSE = {
    Cause.CALENDAR_FORBIDDEN: (
        "The account may not use this calendar. Open the rule and choose another calendar, or "
        "restore the account's access to it."
    ),
    Cause.CALENDAR_NOT_FOUND: (
        "The provider does not find this calendar. Open the rule and choose another calendar, or "
        "remove the rule."
    ),
    Cause.UNKNOWN: (
        "The reason is not known. Open the rule and preview it to restart; if it stops again, "
        "check the service logs."
    ),
}
_FOR_STEP = {
    IncidentStep.REAUTHORIZE: "Reauthorize the calendar account in Settings, under Connections.",
    IncidentStep.RECOVER_RULE: "Access is renewed. Open the rule and preview it to restart.",
    IncidentStep.REVIEW_RULE: "Open the rule to see its last run.",
    IncidentStep.SEE_BLOCKED: "Open Activity to see the blocked events.",
    IncidentStep.WAIT: "Nothing to do now: Calendar Ghost tries again by itself.",
    # A User is never told that an administrator fixes it (ADR 0031); `step` and `cause` say so.
    IncidentStep.ADMINISTRATOR: (
        "Nothing to change in the rule: the calendar service is temporarily unavailable."
    ),
}
_FALLBACK = "Open Calendar Ghost to see what happened."


def recommended_action(problem: Problem) -> str:
    if problem.kind is ProblemKind.STALLED:
        return "Check the service logs, then restart Calendar Ghost."
    if problem.step is None:
        return _FALLBACK
    if problem.step is IncidentStep.REVIEW_RULE and problem.cause in _REVIEW_FOR_CAUSE:
        return _REVIEW_FOR_CAUSE[problem.cause]
    return _FOR_STEP.get(problem.step, _FALLBACK)
