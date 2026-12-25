"""Reading the one rule a use case was asked for."""

from __future__ import annotations

from calendar_sync.application.sync.errors import RuleNotFound
from calendar_sync.application.sync.ports import UnitOfWork
from calendar_sync.domain.model import SyncRule, SyncRuleId


def existing_rule(uow: UnitOfWork, rule_id: SyncRuleId) -> SyncRule:
    """The User's rule `rule_id` names; raises RuleNotFound when they have none."""
    rule = uow.rules.get(rule_id)
    if rule is None:
        raise RuleNotFound(f"sync rule {rule_id.value} does not exist")
    return rule
