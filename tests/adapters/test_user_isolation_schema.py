"""The schema and the code keep every User's records apart (ADR 0029)."""

import ast
import sqlite3
from pathlib import Path

from calendar_sync.infrastructure.persistence.migrations import initialize_database

# Tables that hold no User's records: the migration ledger, the Users themselves, the
# installation's settings, Invitations, which belong to nobody until they are used, Delivery
# Evidence, which says whether providers reach the installation's own address, and the Plans an
# Installation Administrator defines, which a User names through their own row (ADR 0038).
INSTALLATION_TABLES = {
    # Identity email readiness proves installation SMTP, independent of any User.
    "identity_email_readiness",
    # Provider enablement is installation configuration, not an identity binding.
    "provider_sign_in_settings",
    # Anonymous OIDC proof records name no target User before password proof.
    "provider_flows",
    "provider_pending_links",
    # Anonymous, purpose-separated network and installation counters.
    "provider_sign_in_attempts",
    # Reset admission is anonymous, with no User or eligibility outcome.
    "reset_request_attempts",
    "registration_request_attempts",
    "registration_proofs",
    # Anonymous network counters are installation-level; issuance counters remain owned.
    "email_change_network_attempts",
    "schema_migrations",
    "users",
    "installation_settings",
    "invitations",
    "delivery_evidence",
    "plans",
}
SOURCE = Path(__file__).resolve().parents[2] / "src" / "calendar_sync"
# Only these may receive the installation-wide unit of work: the ports that declare it, the
# adapters that implement it and run migrations, the scheduled pass, Instant Sync's upkeep and
# dispatch, which run beside it (ADR 0036), the Operator Overview, and the composition root that
# hands it to them.
INSTALLATION_UNIT_RECEIVERS = {
    "application/operations/instant_sync.py",
    "application/operations/operator_overview.py",
    "application/operations/ports.py",
    "application/operations/scheduled_pass.py",
    "bootstrap/adapters.py",
    "bootstrap/container.py",
    "infrastructure/persistence/installation.py",
    "infrastructure/persistence/memory_installation.py",
}


def _owned_tables(connection: sqlite3.Connection) -> list[str]:
    return [
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
        if row[0] not in INSTALLATION_TABLES
    ]


def _references(connection: sqlite3.Connection, table: str) -> dict[str, dict[str, str]]:
    """Each foreign key of `table`: the table it refers to, and column pairs, local to remote."""
    references: dict[int, tuple[str, dict[str, str]]] = {}
    for row in connection.execute(f"PRAGMA foreign_key_list({table})"):
        key, parent, local, remote = int(row[0]), str(row[2]), str(row[3]), str(row[4])
        references.setdefault(key, (parent, {}))[1][local] = remote
    return dict(references.values())


def test_every_owned_table_carries_its_user_and_a_reference_through_it(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)

    with sqlite3.connect(database) as connection:
        tables = _owned_tables(connection)
        assert len(tables) >= 15
        for table in tables:
            columns = {
                str(row[1]): bool(row[3])
                for row in connection.execute(f"PRAGMA table_info({table})")
            }
            assert columns.get("user_id") is True, f"{table}.user_id must be NOT NULL"
            references = _references(connection, table)
            # A root refers to its User; a child to its parent by identifier and User together.
            assert any(
                pairs.get("user_id") == ("id" if parent == "users" else "user_id")
                for parent, pairs in references.items()
            ), f"{table} has no reference through its User"
            for parent, pairs in references.items():
                if parent != "users":
                    assert pairs.get("user_id") == "user_id", (
                        f"{table} refers to {parent} without its User"
                    )


def test_only_the_scheduler_overview_and_migrations_get_the_installation_unit() -> None:
    receivers = set()
    for module in SOURCE.rglob("*.py"):
        tree = ast.parse(module.read_text(encoding="utf-8"))
        names = {
            name
            for node in ast.walk(tree)
            for name in (
                [node.id]
                if isinstance(node, ast.Name)
                else [node.attr]
                if isinstance(node, ast.Attribute)
                else [alias.name for alias in node.names]
                if isinstance(node, ast.ImportFrom)
                else []
            )
        }
        if {"InstallationUnitOfWork", "InstallationUnitOfWorkFactory"} & names:
            receivers.add(module.relative_to(SOURCE).as_posix())

    assert receivers <= INSTALLATION_UNIT_RECEIVERS, receivers - INSTALLATION_UNIT_RECEIVERS
    assert "application/operations/scheduled_pass.py" in receivers
    assert "application/operations/operator_overview.py" in receivers
