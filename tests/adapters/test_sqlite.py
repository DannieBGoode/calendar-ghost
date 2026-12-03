import sqlite3
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from importlib.resources import files
from pathlib import Path
from threading import Barrier, Thread

import pytest

from calendar_sync.application.operations.ports import CauseSighting
from calendar_sync.application.sync.account_ports import CalendarAccess, DiscoveredCalendar
from calendar_sync.application.sync.errors import (
    ConnectedAccountRequired,
    DuplicateDirectionalRelationship,
)
from calendar_sync.application.sync.record_ports import RulePreviewSummary
from calendar_sync.application.sync.rules import CreateSyncRule
from calendar_sync.domain.access import UserId
from calendar_sync.domain.accounts import ConnectedAccountState, ProviderKind
from calendar_sync.domain.audit import (
    AuditAction,
    AuditEntry,
    AuditOutcome,
    FoundBy,
    RunReason,
)
from calendar_sync.domain.causes import Cause
from calendar_sync.domain.changes import ComparisonKind
from calendar_sync.domain.incidents import IncidentCategory, IncidentReport, IncidentResolution
from calendar_sync.domain.model import (
    BirthdayPolicy,
    CalendarEndpoint,
    CalendarId,
    ConnectedAccountId,
    EventId,
    EventMapping,
    EventMappingId,
    EventRef,
    OccurrenceIdentity,
    OccurrenceMapping,
    OccurrenceMappingId,
    OccurrenceState,
    ProjectionContent,
    ProjectionFingerprint,
    SyncReason,
    SyncRule,
    SyncRuleId,
    SyncRuleState,
    TentativeEventPolicy,
    TransformationPolicy,
    UnansweredInvitationPolicy,
)
from calendar_sync.domain.providers import ProviderFailureKind
from calendar_sync.domain.runs import RuleRunOutcome, RunKind
from calendar_sync.infrastructure.persistence.accounts import SqliteConnectedAccountStore
from calendar_sync.infrastructure.persistence.activity_queries import SqliteOperationsQueries
from calendar_sync.infrastructure.persistence.health import (
    SqliteIncidentRepository,
    SqliteRuleHealthRecords,
)
from calendar_sync.infrastructure.persistence.installation import (
    SqliteInstallationUnitOfWorkFactory,
)
from calendar_sync.infrastructure.persistence.migrations import initialize_database
from calendar_sync.infrastructure.persistence.sqlite.sync.records import SqliteAuditRepository
from calendar_sync.infrastructure.security import CredentialCipher
from tests.adapters.test_user_migration import LATEST_VERSION, database_at_version
from tests.helpers import NOW, endpoint, event, rule, week_start
from tests.users import OTHER_USER, RULE_ACCOUNTS, USER, add_user, memory_units, sqlite_units


def test_sqlite_rule_repository_round_trip(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    factory = sqlite_units(database)

    with factory() as uow:
        uow.rules.add(rule())
        uow.commit()

    with factory() as uow:
        restored = uow.rules.get(rule().id)

    assert restored == rule()


def test_sqlite_rule_repository_keeps_the_invitation_response_policies(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    factory = sqlite_units(database)
    waiting = replace(
        rule(),
        transformation=TransformationPolicy(
            tentative=TentativeEventPolicy.SKIP,
            unanswered=UnansweredInvitationPolicy.WAIT,
            birthdays=BirthdayPolicy.INCLUDE,
        ),
    )

    with factory() as uow:
        uow.rules.add(waiting)
        uow.commit()
    with factory() as uow:
        uow.rules.save(replace(waiting, transformation=TransformationPolicy()))
        uow.commit()
    with factory() as uow:
        restored = uow.rules.get(rule().id)

    assert restored == replace(waiting, transformation=TransformationPolicy())


def test_guest_list_policy_defaults_off_on_upgrade_and_round_trips(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    factory = sqlite_units(database)
    existing = replace(
        rule(), transformation=TransformationPolicy(content=ProjectionContent.DETAILS)
    )
    with factory() as uow:
        uow.rules.add(existing)
        uow.commit()
    with sqlite3.connect(database) as connection:
        connection.execute("ALTER TABLE sync_rules DROP COLUMN include_guest_list")
        connection.execute("DELETE FROM schema_migrations WHERE version = 40")

    initialize_database(database)

    opted_in = replace(
        existing, transformation=replace(existing.transformation, include_guest_list=True)
    )
    with factory() as uow:
        assert uow.rules.get(existing.id) == existing
        uow.rules.save(opted_in)
        uow.commit()
    with factory() as uow:
        assert uow.rules.get(existing.id) == opted_in


def test_migration_15_gives_existing_rules_the_defaults_and_reprojects_them(
    tmp_path: Path,
) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    with sqlite_units(database)() as uow:
        uow.rules.add(rule())
        uow.commit()
    with sqlite3.connect(database) as connection:
        connection.execute("ALTER TABLE sync_rules DROP COLUMN tentative_policy")
        connection.execute("ALTER TABLE sync_rules DROP COLUMN unanswered_policy")
        connection.execute("DELETE FROM schema_migrations WHERE version = 15")

    initialize_database(database)
    initialize_database(database)

    with sqlite_units(database)() as uow:
        restored = uow.rules.get(rule().id)
    assert restored == replace(rule(), reprojection_required=True)


def test_migration_30_leaves_birthdays_out_and_reprojects_existing_rules(
    tmp_path: Path,
) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    with sqlite_units(database)() as uow:
        uow.rules.add(rule())
        uow.commit()
    with sqlite3.connect(database) as connection:
        connection.execute("ALTER TABLE sync_rules DROP COLUMN birthday_policy")
        connection.execute("DELETE FROM schema_migrations WHERE version = 30")

    initialize_database(database)
    initialize_database(database)

    with sqlite_units(database)() as uow:
        restored = uow.rules.get(rule().id)
    assert restored is not None
    assert restored == replace(rule(), reprojection_required=True)
    assert restored.transformation.birthdays is BirthdayPolicy.EXCLUDE


def test_migration_32_keeps_earlier_audit_entries_without_provenance(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    user = add_user(database)
    with sqlite3.connect(database) as connection:
        for column in ("run_reason", "found_by", "source_comparison"):
            connection.execute(f"ALTER TABLE audit_entries DROP COLUMN {column}")
        connection.execute("DELETE FROM schema_migrations WHERE version = 32")
        connection.execute(
            """
            INSERT INTO audit_entries (
                occurred_at, rule_id, action, outcome, source_event_id, detail, user_id
            ) VALUES (?, 'rule-1', 'ignore', 'skipped', 'weekly', 'kept', ?)
            """,
            (NOW.isoformat(), user.value),
        )

    initialize_database(database)
    initialize_database(database)

    with sqlite3.connect(database) as connection:
        versions = [row[0] for row in connection.execute("SELECT version FROM schema_migrations")]
        rows = connection.execute(
            "SELECT detail, run_reason, found_by, source_comparison FROM audit_entries"
        ).fetchall()
    # An earlier release never recorded why a run read the calendars or what it compared.
    assert versions.count(32) == 1
    assert rows == [("kept", None, None, None)]


def test_database_migration_is_idempotent(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"

    initialize_database(database)
    initialize_database(database)

    with sqlite_units(database)() as uow:
        assert uow.rules.list() == ()


def test_recreated_projection_updates_existing_mapping_and_destination_cursor(
    tmp_path: Path,
) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    factory = sqlite_units(database)
    source = event().reference
    first_destination = EventRef(endpoint("work-account", "work-calendar"), EventId("first"))
    restored_destination = EventRef(endpoint("work-account", "work-calendar"), EventId("restored"))
    original = EventMapping(
        EventMappingId("stable-mapping"),
        rule().id,
        source,
        first_destination,
        "revision-1",
        ProjectionFingerprint("fingerprint-1"),
    )
    restored = EventMapping(
        original.id,
        original.rule_id,
        original.source,
        restored_destination,
        "revision-2",
        ProjectionFingerprint("fingerprint-2"),
    )

    with factory() as uow:
        uow.rules.add(rule())
        uow.mappings.save(original)
        uow.destination_cursors.save(rule().id, "destination-cursor")
        uow.commit()
    with factory() as uow:
        uow.mappings.save(restored)
        uow.commit()
    with factory() as uow:
        assert uow.mappings.for_source(rule().id, source) == restored
        assert uow.mappings.for_destination(rule().id, restored_destination) == restored
        assert uow.destination_cursors.get(rule().id) == "destination-cursor"


def test_a_lone_occurrences_mapping_keeps_its_occurrence_and_is_found_by_its_series(
    tmp_path: Path,
) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    factory = sqlite_units(database)
    source = rule().source
    lone = EventMapping(
        EventMappingId("lone-mapping"),
        rule().id,
        EventRef(source, EventId("their-series_20260915T080000Z")),
        EventRef(rule().destination, EventId("single")),
        "revision-1",
        ProjectionFingerprint("fingerprint-1"),
        OccurrenceIdentity(EventId("their-series"), week_start(2)),
    )
    other = replace(
        lone,
        id=EventMappingId("other-mapping"),
        source=EventRef(source, EventId("other")),
        destination=EventRef(rule().destination, EventId("other-single")),
        occurrence=OccurrenceIdentity(EventId("other-series"), date(2026, 9, 15)),
    )
    with factory() as uow:
        uow.rules.add(rule())
        uow.mappings.save(lone)
        uow.mappings.save(other)
        uow.mappings.save(replace(lone, occurrence=None, source_revision="revision-2"))
        uow.commit()

    with factory() as uow:
        # The occurrence a mapping projects is fixed when it is created, as its source is.
        assert uow.mappings.for_source(rule().id, lone.source) == replace(
            lone, source_revision="revision-2"
        )
        assert uow.mappings.lone_occurrences(
            rule().id, EventRef(source, EventId("their-series"))
        ) == (replace(lone, source_revision="revision-2"),)
        assert uow.mappings.for_source(rule().id, other.source) == other


def test_sqlite_unique_relationship_is_translated_to_application_error(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    factory = sqlite_units(database)
    duplicate = rule()
    second_id = type(duplicate)(
        id=SyncRuleId("rule-2"),
        source=duplicate.source,
        destination=duplicate.destination,
        transformation=duplicate.transformation,
        initial_lookback_days=duplicate.initial_lookback_days,
        state=duplicate.state,
    )

    with factory() as uow:
        uow.rules.add(duplicate)
        uow.commit()
    with pytest.raises(DuplicateDirectionalRelationship), factory() as uow:
        uow.rules.add(second_id)


def test_version_one_database_upgrades_audit_entries_with_reason_codes(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initial = (
        files("calendar_sync.infrastructure.persistence").joinpath("0001_initial.sql").read_text()
    )
    with sqlite3.connect(database) as connection:
        connection.executescript(initial)
        connection.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (1, '2026-09-01')"
        )
        connection.execute(
            "INSERT INTO installation_admin VALUES (1, 'scrypt$synthetic', '2026-09-01')"
        )
        connection.executemany(
            """
            INSERT INTO audit_entries (occurred_at, rule_id, action, outcome, detail)
            VALUES ('2026-09-01T10:00:00+00:00', 'rule-1', ?, ?, ?)
            """,
            [
                (
                    "conflict",
                    "blocked",
                    "recurring series and occurrence exceptions are not supported yet",
                ),
                ("create", "completed", "source has no managed projection"),
                ("ignore", "completed", "excluded event has no managed projection"),
            ],
        )

    initialize_database(database)
    initialize_database(database)

    with sqlite3.connect(database) as connection:
        versions = [row[0] for row in connection.execute("SELECT version FROM schema_migrations")]
        rows = connection.execute(
            "SELECT action, outcome, reason, run_id FROM audit_entries ORDER BY id"
        ).fetchall()
        titles = connection.execute("SELECT DISTINCT event_title FROM audit_entries").fetchall()
    assert versions == list(range(1, LATEST_VERSION + 1))
    assert rows == [
        ("conflict", "blocked", "recurring_unsupported", None),
        ("create", "completed", "source_created", None),
        ("ignore", "completed", None, None),
    ]
    # Earlier entries are not backfilled with event names (ADR 0014).
    assert titles == [(None,)]


def test_audit_entries_persist_reason_and_run(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)

    with sqlite_units(database)() as uow:
        uow.audit.append(
            AuditEntry(
                occurred_at=NOW,
                rule_id=rule().id,
                action=AuditAction.IGNORE,
                outcome=AuditOutcome.SKIPPED,
                source_event_id="weekly",
                reason=SyncReason.RECURRING_UNSUPPORTED,
                run_id="run-1",
            )
        )
        uow.commit()

    with sqlite3.connect(database) as connection:
        stored = connection.execute(
            "SELECT reason, run_id, source_event_id, detail FROM audit_entries"
        ).fetchone()
    assert stored == ("recurring_unsupported", "run-1", "weekly", "")


def _provenance_entry(event_id: str = "weekly") -> AuditEntry:
    return AuditEntry(
        occurred_at=NOW,
        rule_id=rule().id,
        action=AuditAction.IGNORE,
        outcome=AuditOutcome.SKIPPED,
        source_event_id=event_id,
        reason=SyncReason.RECURRING_UNSUPPORTED,
        run_reason=RunReason.RELISTED,
        found_by=FoundBy.PENDING_REPLAY,
        source_comparison=ComparisonKind.SAME_REVISION,
    )


def test_provenance_round_trips_through_the_columns(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)

    with sqlite_units(database)() as uow:
        uow.audit.append(_provenance_entry())
        uow.commit()

    with sqlite3.connect(database) as connection:
        stored = connection.execute(
            "SELECT run_reason, found_by, source_comparison FROM audit_entries"
        ).fetchone()
    assert stored == ("relisted", "pending_replay", "same_revision")


def test_the_previous_decision_lookup_uses_the_event_index(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)

    with sqlite3.connect(database) as connection:
        plan = connection.execute(
            "EXPLAIN QUERY PLAN " + SqliteAuditRepository.LATEST_FOR_SQL,
            ("rule", "event", "user"),
        ).fetchall()
    assert any("audit_entries_source_event" in str(row) for row in plan)


def test_an_unknown_stored_reason_reads_as_no_previous_decision(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    with sqlite_units(database)() as uow:
        uow.rules.add(rule())
        uow.commit()
    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            INSERT INTO audit_entries (
                occurred_at, rule_id, action, outcome, source_event_id, detail, reason, user_id
            ) VALUES (?, ?, 'ignore', 'skipped', 'weekly', '', 'retired_reason', ?)
            """,
            (NOW.isoformat(), rule().id.value, USER.value),
        )

    with sqlite_units(database)() as uow:
        assert uow.audit.latest_for(rule().id, "weekly") is None


def test_an_unreadable_stored_time_reads_as_no_previous_decision(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    with sqlite_units(database)() as uow:
        uow.rules.add(rule())
        uow.commit()
    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            INSERT INTO audit_entries (
                occurred_at, rule_id, action, outcome, source_event_id, detail, reason,
                event_title, event_starts, event_ends, user_id
            ) VALUES (?, ?, 'ignore', 'skipped', 'weekly', '', 'recurring_unsupported',
                'Weekly', 'not-a-time', 'not-a-time', ?)
            """,
            (NOW.isoformat(), rule().id.value, USER.value),
        )

    with sqlite_units(database)() as uow:
        assert uow.audit.latest_for(rule().id, "weekly") is None


def test_another_users_entry_is_never_the_previous_decision(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    with sqlite_units(database)() as uow:
        uow.rules.add(rule())
        uow.audit.append(_provenance_entry())
        uow.commit()

    with sqlite_units(database, user=OTHER_USER)() as theirs:
        assert theirs.audit.latest_for(rule().id, "weekly") is None


def _mapping(event_id: str = "source-event") -> EventMapping:
    return EventMapping(
        EventMappingId(f"mapping-{event_id}"),
        rule().id,
        EventRef(rule().source, EventId(event_id)),
        EventRef(rule().destination, EventId(f"destination-{event_id}")),
        "revision-1",
        ProjectionFingerprint("fingerprint"),
    )


def test_migration_4_upgrades_a_version_3_installation_with_rules(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    with sqlite_units(database)() as uow:
        uow.rules.add(rule())
        uow.commit()
    with sqlite3.connect(database) as connection:
        connection.execute("DROP TABLE rule_run_outcomes")
        connection.execute("ALTER TABLE sync_rules DROP COLUMN reprojection_required")
        connection.execute("DELETE FROM schema_migrations WHERE version = 4")

    initialize_database(database)
    initialize_database(database)

    with sqlite_units(database)() as uow:
        restored = uow.rules.get(rule().id)
    with sqlite3.connect(database) as connection:
        versions = [row[0] for row in connection.execute("SELECT version FROM schema_migrations")]
    assert restored is not None
    assert restored.reprojection_required is False
    assert versions.count(4) == 1


def test_migration_6_backfills_the_last_successful_run(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    with sqlite_units(database)() as uow:
        uow.rules.add(rule())
        uow.run_outcomes.record(
            RuleRunOutcome(rule().id, RunKind.SYNC, datetime(2026, 9, 1, tzinfo=UTC), True)
        )
        uow.run_outcomes.record(
            RuleRunOutcome(
                rule().id, RunKind.RECONCILIATION, datetime(2026, 9, 2, tzinfo=UTC), False
            )
        )
        uow.commit()
    with sqlite3.connect(database) as connection:
        connection.execute("DROP TABLE rule_previews")
        connection.execute("ALTER TABLE rule_run_outcomes DROP COLUMN last_succeeded_at")
        connection.execute("DELETE FROM schema_migrations WHERE version = 6")

    initialize_database(database)

    with sqlite_units(database)() as uow:
        sync = uow.run_outcomes.latest(rule().id, RunKind.SYNC)
        reconciliation = uow.run_outcomes.latest(rule().id, RunKind.RECONCILIATION)
    assert sync is not None
    assert sync.last_succeeded_at == datetime(2026, 9, 1, tzinfo=UTC)
    # A failure-only history stays empty rather than inventing a success.
    assert reconciliation is not None
    assert reconciliation.last_succeeded_at is None


def test_reprojection_flag_round_trips(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    factory = sqlite_units(database)
    changed = rule().change_policy(TransformationPolicy(content=ProjectionContent.DETAILS))
    with factory() as uow:
        uow.rules.add(rule())
        uow.rules.save(changed)
        uow.commit()

    with factory() as uow:
        assert uow.rules.get(rule().id) == changed


def test_run_outcomes_keep_the_latest_per_kind(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    factory = sqlite_units(database)
    first = RuleRunOutcome(
        rule().id, RunKind.SYNC, datetime(2026, 9, 1, tzinfo=UTC), True, created=2
    )
    second = replace(
        first,
        completed_at=datetime(2026, 9, 2, tzinfo=UTC),
        succeeded=False,
        created=0,
        failure_kind=ProviderFailureKind.RATE_LIMIT,
    )
    with factory() as uow:
        uow.rules.add(rule())
        uow.run_outcomes.record(first)
        uow.run_outcomes.record(second)
        uow.commit()

    with factory() as uow:
        latest = uow.run_outcomes.latest(rule().id, RunKind.SYNC)
        assert latest == replace(second, last_succeeded_at=first.completed_at)
        assert uow.run_outcomes.latest(rule().id, RunKind.RECONCILIATION) is None


def test_a_later_success_replaces_the_last_successful_run(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    factory = sqlite_units(database)
    failed = RuleRunOutcome(rule().id, RunKind.SYNC, datetime(2026, 9, 1, tzinfo=UTC), False)
    succeeded = replace(failed, completed_at=datetime(2026, 9, 2, tzinfo=UTC), succeeded=True)
    with factory() as uow:
        uow.rules.add(rule())
        uow.run_outcomes.record(failed)
        uow.commit()
    with factory() as uow:
        # A rule that has only ever failed has no successful run to report.
        latest = uow.run_outcomes.latest(rule().id, RunKind.SYNC)
        assert latest is not None
        assert latest.last_succeeded_at is None
        uow.run_outcomes.record(succeeded)
        uow.commit()
    with factory() as uow:
        latest = uow.run_outcomes.latest(rule().id, RunKind.SYNC)
        assert latest is not None
        assert latest.last_succeeded_at == succeeded.completed_at


def test_rule_previews_keep_the_latest_counts_and_cascade_with_the_rule(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    factory = sqlite_units(database)
    first = RulePreviewSummary(rule().id, datetime(2026, 9, 1, tzinfo=UTC), 3, 1)
    second = replace(first, completed_at=datetime(2026, 9, 2, tzinfo=UTC), eligible_events=7)
    with factory() as uow:
        uow.rules.add(rule())
        uow.previews.record(first)
        uow.previews.record(second)
        uow.commit()

    with factory() as uow:
        assert uow.previews.latest(rule().id) == second
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("DELETE FROM sync_rules WHERE id = ?", (rule().id.value,))
        assert connection.execute("SELECT COUNT(*) FROM rule_previews").fetchone()[0] == 0


def test_rule_removal_cascades_resolves_incidents_and_keeps_audit(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    factory = sqlite_units(database)
    with factory() as uow:
        uow.rules.add(rule())
        uow.mappings.save(_mapping())
        uow.cursors.save(rule().id, "cursor")
        uow.run_outcomes.record(
            RuleRunOutcome(rule().id, RunKind.SYNC, datetime(2026, 9, 1, tzinfo=UTC), True)
        )
        uow.audit.append(
            AuditEntry(
                datetime(2026, 9, 1, tzinfo=UTC),
                rule().id,
                AuditAction.CREATE,
                AuditOutcome.COMPLETED,
            )
        )
        uow.commit()
    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            INSERT INTO incidents (id, deduplication_key, rule_id, category, state,
                summary, opened_at, updated_at, user_id)
            VALUES ('i-1', 'provider:rule-1', 'rule-1', 'temporary', 'open', 's', 't', 't',
                (SELECT id FROM users ORDER BY rowid LIMIT 1))
            """
        )

    with factory() as uow:
        assert uow.mappings.count_for_rule(rule().id) == 1
        uow.rules.remove(rule().id)
        uow.commit()

    with factory() as uow:
        assert uow.rules.get(rule().id) is None
        assert uow.mappings.count_for_rule(rule().id) == 0
        assert uow.cursors.get(rule().id) is None
        assert uow.run_outcomes.latest(rule().id, RunKind.SYNC) is None
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT state, resolution FROM incidents").fetchone() == (
            "resolved",
            "rule_removed",
        )
        assert connection.execute("SELECT COUNT(*) FROM audit_entries").fetchone()[0] == 1


def test_rule_purge_deletes_its_audit_entries_and_incidents_but_no_other_rules(
    tmp_path: Path,
) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    factory = sqlite_units(database, accounts=(*RULE_ACCOUNTS, "other"))
    other = replace(rule(), id=SyncRuleId("rule-2"), source=endpoint("other", "calendar"))
    with factory() as uow:
        for kept_or_purged in (rule(), other):
            uow.rules.add(kept_or_purged)
            uow.audit.append(
                AuditEntry(
                    datetime(2026, 9, 1, tzinfo=UTC),
                    kept_or_purged.id,
                    AuditAction.CREATE,
                    AuditOutcome.COMPLETED,
                )
            )
        uow.mappings.save(_mapping())
        uow.commit()
    with sqlite3.connect(database) as connection:
        connection.executemany(
            """
            INSERT INTO incidents (id, deduplication_key, rule_id, category, state,
                summary, opened_at, updated_at, user_id)
            VALUES (?, ?, ?, 'temporary', 'open', 's', 't', 't',
                (SELECT id FROM users ORDER BY rowid LIMIT 1))
            """,
            [("i-1", "provider:rule-1", "rule-1"), ("i-2", "provider:rule-2", "rule-2")],
        )

    with factory() as uow:
        uow.rules.purge(rule().id)
        uow.commit()

    with factory() as uow:
        assert [kept.id for kept in uow.rules.list()] == [other.id]
        assert uow.mappings.count_for_rule(rule().id) == 0
    with sqlite3.connect(database) as connection:
        for table in ("audit_entries", "incidents"):
            assert connection.execute(f"SELECT rule_id FROM {table}").fetchall() == [("rule-2",)]


def test_account_deletion_holds_the_write_lock_so_reauthorization_waits_for_it(
    tmp_path: Path,
) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    store = SqliteConnectedAccountStore(database, CredentialCipher(CredentialCipher.generate_key()))
    add_user(database)
    disconnected = store.for_user(USER).save(
        "Personal", "person@example.test", "{}", provider=ProviderKind.GOOGLE
    )
    store.for_user(USER).disconnect(disconnected.id)
    connected = store.for_user(USER).save(
        "Work", "work@example.test", "{}", provider=ProviderKind.GOOGLE
    )
    factory = sqlite_units(database)
    reauthorize = Thread(
        target=store.for_user(USER).save,
        args=("Personal", "person@example.test", "{}"),
        kwargs={"provider": ProviderKind.GOOGLE},
    )

    with factory() as uow:
        assert uow.accounts.delete_disconnected(connected.id) is False
        assert uow.accounts.delete_disconnected(disconnected.id) is True
        reauthorize.start()
        reauthorize.join(0.2)
        waited_for_deletion = reauthorize.is_alive()
        uow.commit()
    reauthorize.join(2)

    assert waited_for_deletion
    # Reauthorizing after the deletion connects the identity afresh.
    assert {account.email: account.id for account in store.for_user(USER).list()}[
        "work@example.test"
    ] == (connected.id)
    assert store.for_user(USER).get(disconnected.id) is None


def test_a_rule_creation_waiting_behind_account_deletion_is_refused_afterwards(
    tmp_path: Path,
) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    store = SqliteConnectedAccountStore(database, CredentialCipher(CredentialCipher.generate_key()))
    add_user(database)
    deleted = store.for_user(USER).save(
        "Personal", "person@example.test", "{}", provider=ProviderKind.GOOGLE
    )
    store.for_user(USER).disconnect(deleted.id)
    kept = store.for_user(USER).save(
        "Work", "work@example.test", "{}", provider=ProviderKind.GOOGLE
    )
    factory = sqlite_units(database)
    late_rule = SyncRule(
        SyncRuleId("late"),
        endpoint(deleted.id.value, "personal-calendar"),
        endpoint(kept.id.value, "work-calendar"),
    )
    refused: list[Exception] = []

    def create() -> None:
        try:
            CreateSyncRule(factory).execute(late_rule)
        except ConnectedAccountRequired as error:
            refused.append(error)

    creating = Thread(target=create)
    with factory() as uow:
        assert uow.accounts.delete_disconnected(deleted.id)
        creating.start()
        creating.join(0.2)
        waited_for_deletion = creating.is_alive()
        uow.commit()
    creating.join(2)

    assert waited_for_deletion
    assert len(refused) == 1
    with factory() as uow:
        assert uow.rules.list() == ()


def test_account_records_report_state_inside_the_unit_of_work(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    store = SqliteConnectedAccountStore(database, CredentialCipher(CredentialCipher.generate_key()))
    add_user(database)
    account = store.for_user(USER).save(
        "Work", "work@example.test", "{}", provider=ProviderKind.GOOGLE
    )

    with sqlite_units(database)() as uow:
        assert uow.accounts.state(account.id) is ConnectedAccountState.CONNECTED
        assert uow.accounts.state(ConnectedAccountId("missing")) is None


class _MovableClock:
    def __init__(self, now: datetime) -> None:
        self.moment = now

    def now(self) -> datetime:
        return self.moment


def _calendar(calendar_id: str, name: str) -> DiscoveredCalendar:
    return DiscoveredCalendar(calendar_id, name, access=CalendarAccess.OWNER, primary=False)


def test_calendar_names_record_only_changes_and_go_with_their_account(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    store = SqliteConnectedAccountStore(database, CredentialCipher(CredentialCipher.generate_key()))
    add_user(database)
    account = store.for_user(USER).save(
        "Personal", "person@example.test", "{}", provider=ProviderKind.GOOGLE
    )
    clock = _MovableClock(datetime(2026, 9, 1, tzinfo=UTC))
    factory = sqlite_units(database, clock)
    family = CalendarEndpoint(account.id, CalendarId("family"))
    work = CalendarEndpoint(account.id, CalendarId("work"))
    with factory() as uow:
        uow.calendar_names.remember(
            account.id, [_calendar("family", "Family"), _calendar("work", "Work")]
        )
        uow.calendar_names.remember(ConnectedAccountId("missing"), [_calendar("other", "Other")])
        uow.commit()
    clock.moment = datetime(2026, 9, 2, tzinfo=UTC)
    # Work is no longer listed, and Family's name is unchanged, so only Family's rename writes.
    with factory() as uow:
        uow.calendar_names.remember(account.id, [_calendar("family", "Household")])
        uow.commit()
    clock.moment = datetime(2026, 9, 3, tzinfo=UTC)
    with factory() as uow:
        uow.calendar_names.remember(account.id, [_calendar("family", "Household")])
        uow.commit()

    with factory() as uow:
        assert uow.calendar_names.names([family, work]) == {family: "Household", work: "Work"}
        assert uow.calendar_names.names([family]) == {family: "Household"}
        assert uow.calendar_names.names([]) == {}
    with sqlite3.connect(database) as connection:
        updated = dict(
            connection.execute("SELECT calendar_id, updated_at FROM calendar_names").fetchall()
        )
        assert updated == {
            "family": "2026-09-02T00:00:00+00:00",
            "work": "2026-09-01T00:00:00+00:00",
        }
    store.for_user(USER).disconnect(account.id)
    with factory() as uow:
        assert uow.accounts.delete_disconnected(account.id)
        uow.commit()
    with factory() as uow:
        assert uow.calendar_names.names([family, work]) == {}


def test_memory_adapter_keeps_calendar_names_of_existing_accounts() -> None:
    factory = memory_units()
    account = ConnectedAccountId("account-1")
    factory.state.accounts[account] = ConnectedAccountState.DISCONNECTED
    family = CalendarEndpoint(account, CalendarId("family"))
    with factory() as uow:
        uow.calendar_names.remember(account, [_calendar("family", "Family")])
        uow.calendar_names.remember(ConnectedAccountId("missing"), [_calendar("other", "Other")])
        uow.commit()
    with factory() as uow:
        assert uow.calendar_names.names([family]) == {family: "Family"}
        assert uow.accounts.delete_disconnected(account)
        uow.commit()
    assert factory.state.calendar_names == {}


def test_memory_adapter_purges_a_rule_with_its_audit_entries() -> None:
    factory = memory_units()
    # Another direction, since SQLite refuses a second rule for one source and destination.
    other = replace(
        rule(), id=SyncRuleId("rule-2"), destination=endpoint("work-account", "other-calendar")
    )
    with factory() as uow:
        for kept_or_purged in (rule(), other):
            uow.rules.add(kept_or_purged)
            uow.audit.append(
                AuditEntry(
                    datetime(2026, 9, 1, tzinfo=UTC),
                    kept_or_purged.id,
                    AuditAction.CREATE,
                    AuditOutcome.COMPLETED,
                )
            )
        uow.mappings.save(_mapping())
        uow.commit()

    with factory() as uow:
        uow.rules.purge(rule().id)
        uow.commit()

    assert list(factory.state.rules) == [other.id]
    assert factory.state.mappings == {}
    assert [entry.rule_id for entry in factory.state.audit] == [other.id]


def test_memory_adapter_supports_removal_counts_and_outcomes() -> None:
    factory = memory_units()
    with factory() as uow:
        uow.rules.add(rule(state=SyncRuleState.PAUSED))
        uow.mappings.save(_mapping())
        uow.run_outcomes.record(
            RuleRunOutcome(rule().id, RunKind.SYNC, datetime(2026, 9, 1, tzinfo=UTC), True)
        )
        uow.commit()
    with factory() as uow:
        assert uow.mappings.count_for_rule(rule().id) == 1
        assert uow.run_outcomes.latest(rule().id, RunKind.SYNC) is not None
        uow.rules.remove(rule().id)
        uow.commit()
    assert factory.state.rules == {}
    assert factory.state.mappings == {}
    assert factory.state.outcomes == {}


def _series_mapping() -> EventMapping:
    return EventMapping(
        EventMappingId("series-mapping"),
        rule().id,
        EventRef(rule().source, EventId("source-series")),
        EventRef(rule().destination, EventId("projection-1")),
        "r-1",
        ProjectionFingerprint("f"),
    )


def _occurrence(
    start: datetime | date, state: OccurrenceState = OccurrenceState.MODIFIED
) -> OccurrenceMapping:
    return OccurrenceMapping(
        OccurrenceMappingId(f"o-{start}"),
        EventMappingId("series-mapping"),
        start,
        EventRef(rule().source, EventId(f"source-series_{start}")),
        EventRef(rule().destination, EventId(f"projection-1_{start}")),
        state,
        "r-1",
        ProjectionFingerprint("f") if state is OccurrenceState.MODIFIED else None,
    )


def test_occurrence_mappings_round_trip_timed_and_all_day_starts(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    factory = sqlite_units(database)
    timed = _occurrence(week_start(1))
    all_day = _occurrence(date(2026, 9, 15), OccurrenceState.CANCELLED)
    with factory() as uow:
        uow.rules.add(rule())
        uow.mappings.save(_series_mapping())
        uow.occurrences.save(timed)
        uow.occurrences.save(all_day)
        uow.occurrences.save(
            replace(timed, state=OccurrenceState.CANCELLED, projection_fingerprint=None)
        )
        uow.commit()

    with factory() as uow:
        stored = uow.occurrences.get(EventMappingId("series-mapping"), week_start(1))
        assert stored == replace(
            timed, state=OccurrenceState.CANCELLED, projection_fingerprint=None
        )
        assert uow.occurrences.get(EventMappingId("series-mapping"), date(2026, 9, 15)) == all_day
        assert len(uow.occurrences.for_series(EventMappingId("series-mapping"))) == 2


def test_occurrence_mappings_cascade_with_their_series_mapping_and_rule(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    factory = sqlite_units(database)
    with factory() as uow:
        uow.rules.add(rule())
        uow.mappings.save(_series_mapping())
        uow.occurrences.save(_occurrence(week_start(1)))
        uow.commit()
    with factory() as uow:
        uow.mappings.delete(_series_mapping())
        uow.commit()
    with factory() as uow:
        assert uow.occurrences.for_series(EventMappingId("series-mapping")) == ()
        uow.mappings.save(_series_mapping())
        uow.occurrences.save(_occurrence(week_start(1)))
        uow.commit()
    with factory() as uow:
        uow.rules.remove(rule().id)
        uow.commit()
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM occurrence_mappings").fetchone()[0] == 0


def test_migration_5_upgrades_a_version_4_installation_and_resets_cursors(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    database_at_version(database, 4)
    with sqlite3.connect(database) as connection:
        connection.executescript(
            """
            INSERT INTO installation_admin VALUES (1, 'scrypt$synthetic', '2026-09-01');
            INSERT INTO connected_accounts (id, provider, display_name, email,
                encrypted_credentials, state, created_at, updated_at)
            VALUES
                ('personal-account', 'google', 'P', 'p@example.test', x'', 'connected', 't', 't'),
                ('work-account', 'google', 'W', 'w@example.test', x'', 'connected', 't', 't');
            INSERT INTO sync_rules (id, source_account_id, source_calendar_id,
                destination_account_id, destination_calendar_id, privacy_policy,
                all_day_policy, busy_title, initial_lookback_days, state)
            VALUES ('rule-1', 'personal-account', 'personal-calendar', 'work-account',
                'work-calendar', 'busy_only', 'include', 'Busy', 30, 'enabled');
            INSERT INTO event_mappings VALUES ('series-mapping', 'rule-1', 'personal-account',
                'personal-calendar', 'source-series', 'work-account', 'work-calendar',
                'destination-series', 'r1', 'fingerprint');
            INSERT INTO sync_cursors VALUES ('rule-1', 'source-cursor');
            INSERT INTO destination_sync_cursors VALUES ('rule-1', 'destination-cursor');
            """
        )

    initialize_database(database)
    initialize_database(database)

    with sqlite3.connect(database) as connection:
        owner = UserId(str(connection.execute("SELECT id FROM users").fetchone()[0]))
        versions = [row[0] for row in connection.execute("SELECT version FROM schema_migrations")]
    with sqlite_units(database, user=owner, accounts=())() as uow:
        assert uow.cursors.get(rule().id) is None
        assert uow.destination_cursors.get(rule().id) is None
        assert uow.mappings.count_for_rule(rule().id) == 1
        assert uow.occurrences.for_series(EventMappingId("series-mapping")) == ()
    assert versions.count(5) == 1


def test_migration_7_indexes_audit_entries_by_run(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    with sqlite3.connect(database) as connection:
        connection.execute("DROP INDEX audit_entries_run_id")
        connection.execute("DELETE FROM schema_migrations WHERE version = 7")

    initialize_database(database)
    initialize_database(database)

    with sqlite3.connect(database) as connection:
        versions = [row[0] for row in connection.execute("SELECT version FROM schema_migrations")]
        plan = " ".join(
            str(row[3])
            for row in connection.execute(
                "EXPLAIN QUERY PLAN SELECT id FROM audit_entries WHERE run_id = ? ORDER BY id DESC",
                ("run-1",),
            )
        )
    assert versions.count(7) == 1
    assert "audit_entries_run_id" in plan


def test_migration_12_keeps_earlier_resolutions_unknown(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    add_user(database)
    with sqlite3.connect(database) as connection:
        connection.execute("ALTER TABLE incidents DROP COLUMN resolution")
        connection.execute("DELETE FROM schema_migrations WHERE version = 12")
        connection.execute(
            """
            INSERT INTO incidents (id, deduplication_key, rule_id, category, state,
                summary, opened_at, updated_at, resolved_at, user_id)
            VALUES ('i-1', 'provider:rule-1', 'rule-1', 'temporary', 'resolved', 's', 't', 't', 't',
                (SELECT id FROM users ORDER BY rowid LIMIT 1))
            """
        )

    initialize_database(database)
    initialize_database(database)

    with sqlite3.connect(database) as connection:
        versions = [row[0] for row in connection.execute("SELECT version FROM schema_migrations")]
        resolution = connection.execute("SELECT resolution FROM incidents").fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE incidents SET resolution = 'fixed'")
    # The reason an earlier release resolved an Incident was never recorded.
    assert versions.count(12) == 1
    assert resolution is None


def test_migration_13_keeps_earlier_incident_accounts_unknown(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    add_user(database)
    with sqlite3.connect(database) as connection:
        connection.execute("ALTER TABLE incidents DROP COLUMN account_id")
        connection.execute("DELETE FROM schema_migrations WHERE version = 13")
        connection.execute(
            """
            INSERT INTO incidents (id, deduplication_key, rule_id, category, state,
                summary, opened_at, updated_at, user_id)
            VALUES ('i-1', 'provider:rule-1', 'rule-1', 'authentication', 'open', 's', 't', 't',
                (SELECT id FROM users ORDER BY rowid LIMIT 1))
            """
        )

    initialize_database(database)
    initialize_database(database)

    with sqlite3.connect(database) as connection:
        versions = [row[0] for row in connection.execute("SELECT version FROM schema_migrations")]
        account = connection.execute("SELECT account_id FROM incidents").fetchone()[0]
    # Which account an earlier release's failure came from was never recorded.
    assert versions.count(13) == 1
    assert account is None


def test_migration_19_keeps_earlier_incidents_without_a_message(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    add_user(database)
    with sqlite3.connect(database) as connection:
        connection.execute("ALTER TABLE incidents DROP COLUMN message_code")
        connection.execute("ALTER TABLE incidents DROP COLUMN message_params")
        connection.execute("DELETE FROM schema_migrations WHERE version = 19")
        connection.execute(
            """
            INSERT INTO incidents (id, deduplication_key, rule_id, category, state,
                summary, opened_at, updated_at, user_id)
            VALUES ('i-1', 'provider:rule-1', 'rule-1', 'temporary', 'open', 's', 't', 't',
                (SELECT id FROM users ORDER BY rowid LIMIT 1))
            """
        )

    initialize_database(database)
    initialize_database(database)

    with sqlite3.connect(database) as connection:
        versions = [row[0] for row in connection.execute("SELECT version FROM schema_migrations")]
        message = connection.execute(
            "SELECT message_code, message_params FROM incidents"
        ).fetchone()
    # An earlier release recorded only the English summary, which the Web UI keeps showing.
    assert versions.count(19) == 1
    assert message == (None, None)


def test_migration_20_lapses_accounts_an_open_authorization_incident_names(
    tmp_path: Path,
) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    store = SqliteConnectedAccountStore(database, CredentialCipher(CredentialCipher.generate_key()))
    add_user(database)
    work = store.for_user(USER).save(
        "Work", "work@example.test", "{}", provider=ProviderKind.GOOGLE
    )
    renewed = store.for_user(USER).save(
        "Home", "home@example.test", "{}", provider=ProviderKind.GOOGLE
    )
    degraded = rule(state=SyncRuleState.DEGRADED)
    stopped = replace(degraded, id=SyncRuleId("stopped"), source=endpoint(work.id.value, "work"))
    other = replace(degraded, id=SyncRuleId("other"), source=endpoint(renewed.id.value, "home"))
    with sqlite_units(database)() as uow:
        uow.rules.add(stopped)
        uow.rules.add(other)
        uow.commit()
    with sqlite3.connect(database) as connection:
        connection.execute("ALTER TABLE connected_accounts DROP COLUMN authorization_lapsed_at")
        connection.execute("ALTER TABLE sync_rules DROP COLUMN awaiting_reauthorization")
        connection.execute("DELETE FROM schema_migrations WHERE version = 20")
        # The work account failed after it was last authorized; the home account was
        # reauthorized after its failure, and its rule failed for another reason.
        connection.executemany(
            """
            INSERT INTO incidents (id, deduplication_key, rule_id, account_id, category, state,
                summary, opened_at, updated_at, user_id)
            VALUES (?, ?, ?, ?, ?, 'open', 's', ?, ?, (SELECT id FROM users ORDER BY rowid LIMIT 1))
            """,
            [
                (
                    "i-1",
                    "provider:stopped",
                    "stopped",
                    work.id.value,
                    "authentication",
                    "9999-01-01T00:00:00+00:00",
                    "9999-01-01T00:00:00+00:00",
                ),
                (
                    "i-2",
                    "provider:other",
                    "other",
                    renewed.id.value,
                    "permanent",
                    "2000-01-01T00:00:00+00:00",
                    "2000-01-01T00:00:00+00:00",
                ),
                (
                    "i-3",
                    "removal:other",
                    "other",
                    renewed.id.value,
                    "authorization",
                    "2000-01-01T00:00:00+00:00",
                    "2000-01-01T00:00:00+00:00",
                ),
            ],
        )
        connection.execute(
            """
            INSERT INTO incidents (id, deduplication_key, rule_id, category, state,
                summary, opened_at, updated_at, resolved_at, resolution, user_id)
            VALUES ('i-4', 'blocked:other', 'other', 'conflict', 'resolved', 's', 't', 't', 't',
                'rule_removed', (SELECT id FROM users ORDER BY rowid LIMIT 1))
            """
        )

    initialize_database(database)
    initialize_database(database)

    lapsed = {
        account.id: account.authorization_lapsed_at
        for account in store.for_user(USER).list()
        if account.id in {work.id, renewed.id}
    }
    assert lapsed == {work.id: datetime(9999, 1, 1, tzinfo=UTC), renewed.id: None}
    with sqlite_units(database)() as uow:
        awaiting = {rule.id: rule.awaiting_reauthorization for rule in uow.rules.list()}
    assert awaiting == {stopped.id: True, other.id: False}
    with sqlite3.connect(database) as connection:
        # Earlier resolutions are kept, and the new one is accepted.
        resolution = "SELECT resolution FROM incidents WHERE id = 'i-4'"
        assert connection.execute(resolution).fetchone() == ("rule_removed",)
        connection.execute("UPDATE incidents SET resolution = 'access_restored' WHERE id = 'i-4'")


def test_migration_20_leaves_rules_that_need_a_preview_for_other_reasons(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    store = SqliteConnectedAccountStore(database, CredentialCipher(CredentialCipher.generate_key()))
    add_user(database)
    work = store.for_user(USER).save(
        "Work", "work@example.test", "{}", provider=ProviderKind.GOOGLE
    )
    gone = store.for_user(USER).save("Old", "old@example.test", "{}", provider=ProviderKind.GOOGLE)
    store.for_user(USER).disconnect(gone.id)
    degraded = rule(state=SyncRuleState.DEGRADED)
    # Changed materially after authorization stopped it, and one using a disconnected account.
    changed = replace(
        degraded,
        id=SyncRuleId("changed"),
        source=endpoint(work.id.value, "work"),
        reprojection_required=True,
    )
    orphaned = replace(
        degraded,
        id=SyncRuleId("orphaned"),
        source=endpoint(work.id.value, "work"),
        destination=endpoint(gone.id.value, "old"),
    )
    with sqlite_units(database)() as uow:
        uow.rules.add(changed)
        uow.rules.add(orphaned)
        uow.commit()
    with sqlite3.connect(database) as connection:
        connection.execute("ALTER TABLE connected_accounts DROP COLUMN authorization_lapsed_at")
        connection.execute("ALTER TABLE sync_rules DROP COLUMN awaiting_reauthorization")
        connection.execute("DELETE FROM schema_migrations WHERE version = 20")
        connection.executemany(
            """
            INSERT INTO incidents (id, deduplication_key, rule_id, account_id, category, state,
                summary, opened_at, updated_at, user_id)
            VALUES (?, ?, ?, ?, 'authentication', 'open', 's', ?, ?,
                (SELECT id FROM users ORDER BY rowid LIMIT 1))
            """,
            [
                (f"i-{name}", f"provider:{name}", name, work.id.value, "9999", "9999")
                for name in ("changed", "orphaned")
            ],
        )

    initialize_database(database)

    with sqlite_units(database)() as uow:
        assert not any(rule.awaiting_reauthorization for rule in uow.rules.list())


def test_deleting_a_disconnected_account_deletes_its_own_incidents(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    store = SqliteConnectedAccountStore(database, CredentialCipher(CredentialCipher.generate_key()))
    add_user(database)
    lapsed = store.for_user(USER).save(
        "Work", "work@example.test", "{}", provider=ProviderKind.GOOGLE
    )
    other = store.for_user(USER).save(
        "Home", "home@example.test", "{}", provider=ProviderKind.GOOGLE
    )
    with sqlite3.connect(database) as connection:
        connection.executemany(
            """
            INSERT INTO incidents (id, deduplication_key, rule_id, account_id, category, state,
                summary, opened_at, updated_at, user_id)
            VALUES (?, ?, NULL, ?, 'authentication', 'open', 's', 't', 't',
                (SELECT id FROM users ORDER BY rowid LIMIT 1))
            """,
            [
                (f"i-{account.id.value}", f"authorization:{account.id.value}", account.id.value)
                for account in (lapsed, other)
            ],
        )
    store.for_user(USER).disconnect(lapsed.id)

    with sqlite_units(database)() as uow:
        assert uow.accounts.delete_disconnected(lapsed.id)
        uow.commit()

    with sqlite3.connect(database) as connection:
        kept = connection.execute("SELECT account_id FROM incidents").fetchall()
    assert kept == [(other.id.value,)]


def test_an_account_incident_is_not_opened_once_its_account_is_deleted(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    store = SqliteConnectedAccountStore(database, CredentialCipher(CredentialCipher.generate_key()))
    add_user(database)
    kept = store.for_user(USER).save(
        "Work", "work@example.test", "{}", provider=ProviderKind.GOOGLE
    )
    _lapse(database, kept.id)
    incidents = SqliteIncidentRepository(database, add_user(database))

    def lapse(account_id: str) -> IncidentReport:
        return IncidentReport(
            f"authorization:{account_id}",
            None,
            IncidentCategory.AUTHENTICATION,
            "Authorization for Google Calendar expired",
            account_id=ConnectedAccountId(account_id),
        )

    # The deletion ran between recording the lapse and opening its Incident.
    assert not incidents.open(lapse("deleted"), NOW)
    assert incidents.open(lapse(kept.id.value), NOW)

    with sqlite3.connect(database) as connection:
        opened = connection.execute("SELECT account_id FROM incidents").fetchall()
    assert opened == [(kept.id.value,)]


def test_restoring_keeps_open_the_incident_of_a_newer_lapse(tmp_path: Path) -> None:
    # A refusal after restoration cleared the lapse records a new one and reopens the Incident
    # before restoration resolves it; the Incident must stay open for the current lapse.
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    store = SqliteConnectedAccountStore(database, CredentialCipher(CredentialCipher.generate_key()))
    add_user(database)
    work = store.for_user(USER).save(
        "Work", "work@example.test", "{}", provider=ProviderKind.GOOGLE
    )
    incidents = SqliteIncidentRepository(database, add_user(database))
    key = f"authorization:{work.id.value}"
    unit_of_work = sqlite_units(database)
    _lapse(database, work.id)
    incidents.open(
        IncidentReport(key, None, IncidentCategory.AUTHENTICATION, "expired", account_id=work.id),
        NOW,
    )

    restored = IncidentResolution.ACCESS_RESTORED
    incidents.resolve(key, NOW, restored, while_authorized=work.id)
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT state FROM incidents").fetchone() == ("open",)

    with unit_of_work() as uow:
        assert uow.accounts.clear_lapse(work.id, requested_before=datetime.now(UTC))
        uow.commit()
    incidents.resolve(key, NOW, restored, while_authorized=work.id)
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT state FROM incidents").fetchone() == ("resolved",)


def test_restoring_before_a_lapse_opens_its_incident_leaves_none_open(tmp_path: Path) -> None:
    # Restoration cleared the lapse after it was recorded but before its Incident opened.
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    store = SqliteConnectedAccountStore(database, CredentialCipher(CredentialCipher.generate_key()))
    add_user(database)
    work = store.for_user(USER).save(
        "Work", "work@example.test", "{}", provider=ProviderKind.GOOGLE
    )
    _lapse(database, work.id)
    with sqlite_units(database)() as uow:
        assert uow.accounts.clear_lapse(work.id, requested_before=datetime.now(UTC))
        uow.commit()

    report = IncidentReport(
        f"authorization:{work.id.value}",
        None,
        IncidentCategory.AUTHENTICATION,
        "expired",
        account_id=work.id,
    )
    assert not SqliteIncidentRepository(database, add_user(database)).open(report, NOW)

    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM incidents").fetchone() == (0,)


def _lapse(database: Path, account_id: ConnectedAccountId) -> None:
    with sqlite_units(database)() as uow:
        now = datetime.now(UTC)
        assert uow.accounts.lapse(account_id, attempted_at=now)
        uow.commit()


def test_migration_8_backfills_the_last_full_run(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    completed = datetime(2026, 9, 1, tzinfo=UTC)
    with sqlite_units(database)() as uow:
        uow.rules.add(rule())
        uow.run_outcomes.record(RuleRunOutcome(rule().id, RunKind.SYNC, completed, True, True))
        uow.commit()
    with sqlite3.connect(database) as connection:
        connection.execute("ALTER TABLE rule_run_outcomes DROP COLUMN last_full_succeeded_at")
        connection.execute("DELETE FROM schema_migrations WHERE version = 8")

    initialize_database(database)
    initialize_database(database)

    with sqlite_units(database)() as uow:
        latest = uow.run_outcomes.latest(rule().id, RunKind.SYNC)
    assert latest is not None
    assert latest.last_full_succeeded_at == completed


def test_concurrent_reports_of_one_incident_open_it_once(tmp_path: Path) -> None:
    # Each report notifies only when it opened the Incident, so exactly one may say it did.
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    incidents = SqliteIncidentRepository(database, add_user(database))
    for attempt in range(10):
        report = IncidentReport(
            f"provider:rule-{attempt}",
            SyncRuleId("rule-1"),
            IncidentCategory.AUTHENTICATION,
            "expired",
        )
        start = Barrier(4)
        opened: list[bool] = []

        def report_it(
            report: IncidentReport = report, start: Barrier = start, opened: list[bool] = opened
        ) -> None:
            start.wait()
            opened.append(incidents.open(report, NOW))

        threads = [Thread(target=report_it) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert opened.count(True) == 1


def test_the_installation_unit_lists_every_users_enabled_rules_and_holds_disabled_users(
    tmp_path: Path,
) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    mine = sqlite_units(database)
    theirs = sqlite_units(database, user=OTHER_USER, accounts=("their-account",))
    held = sqlite_units(database, user=UserId("user-3"), accounts=("held-account",))
    with mine() as uow:
        uow.rules.add(rule())
        uow.rules.add(
            replace(
                rule(state=SyncRuleState.PAUSED),
                id=SyncRuleId("paused"),
                destination=endpoint("work-account", "paused"),
            )
        )
        uow.run_outcomes.record(RuleRunOutcome(rule().id, RunKind.SYNC, NOW, True, full_run=True))
        uow.commit()
    for units, account, rule_id in (
        (theirs, "their-account", "theirs"),
        (held, "held-account", "held"),
    ):
        with units() as uow:
            uow.rules.add(
                SyncRule(
                    SyncRuleId(rule_id),
                    endpoint(account, "calendar"),
                    endpoint(account, "other"),
                    state=SyncRuleState.ENABLED,
                )
            )
            uow.commit()
    with sqlite3.connect(database) as connection:
        connection.execute("UPDATE users SET state = 'disabled' WHERE id = 'user-3'")

    with SqliteInstallationUnitOfWorkFactory(database)() as installation:
        scheduled = installation.scheduled_rules()

    assert [
        (item.owner, item.rule.id.value, item.last_full_succeeded_at) for item in scheduled
    ] == [
        (USER, "rule-1", NOW),
        (OTHER_USER, "theirs", None),
    ]


def test_a_rule_with_a_failure_row_stays_failing_after_a_successful_manual_run(
    tmp_path: Path,
) -> None:
    """Sync Now and Reconcile Now never clear a failure streak; only a scheduled or instant
    success does, so the scheduler keeps listing the rule until one of those succeeds."""
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    units = sqlite_units(database)
    failures = SqliteRuleHealthRecords(database, USER)
    with units() as uow:
        uow.rules.add(rule())
        uow.commit()
    failures.record_failure(rule().id, ProviderFailureKind.TEMPORARY, NOW)
    with units() as uow:
        uow.run_outcomes.record(
            RuleRunOutcome(rule().id, RunKind.SYNC, NOW + timedelta(minutes=1), True)
        )
        uow.commit()

    with SqliteInstallationUnitOfWorkFactory(database)() as installation:
        (after_sync_now,) = installation.scheduled_rules()
    failures.clear_failures(rule().id)
    with SqliteInstallationUnitOfWorkFactory(database)() as installation:
        (after_scheduled_success,) = installation.scheduled_rules()

    assert after_sync_now.last_run_at == NOW + timedelta(minutes=1)
    assert after_sync_now.failing
    assert after_sync_now.always_due
    assert not after_scheduled_success.failing
    assert not after_scheduled_success.always_due


def test_migration_24_numbers_existing_rules_in_the_order_the_database_holds_them(
    tmp_path: Path,
) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    sqlite_units(database)
    with sqlite3.connect(database) as connection:
        connection.execute("ALTER TABLE sync_rules DROP COLUMN creation_order")
        connection.execute("DELETE FROM schema_migrations WHERE version = 24")
        # Added before identifiers would sort them, so the order is the database's own.
        for rule_id, calendar in (("rule-b", "first"), ("rule-a", "second")):
            connection.execute(
                """
                INSERT INTO sync_rules (id, user_id, source_account_id, source_calendar_id,
                    destination_account_id, destination_calendar_id, privacy_policy,
                    all_day_policy, busy_title, initial_lookback_days, state)
                VALUES (?, ?, 'personal-account', ?, 'work-account', 'work-calendar',
                    'busy_only', 'include', 'Busy', 30, 'enabled')
                """,
                (rule_id, USER.value, calendar),
            )

    initialize_database(database)
    with sqlite_units(database)() as uow:
        uow.rules.add(replace(rule(), id=SyncRuleId("rule-0")))
        uow.commit()
    with SqliteInstallationUnitOfWorkFactory(database)() as installation:
        records = installation.status_records([USER])[USER]

    assert [recorded.rule.id.value for recorded in records.rules] == ["rule-b", "rule-a", "rule-0"]


def test_an_incident_keeps_the_cause_of_its_latest_failure(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    user = add_user(database)
    incidents = SqliteIncidentRepository(database, user)
    report = IncidentReport(
        "provider:rule-1",
        SyncRuleId("rule-1"),
        IncidentCategory.AUTHORIZATION,
        "denied",
        cause=Cause.CALENDAR_FORBIDDEN,
    )
    blocked = IncidentReport(
        "blocked:rule-1", SyncRuleId("rule-1"), IncidentCategory.CONFLICT, "blocked"
    )

    incidents.open(report, NOW)
    incidents.open(blocked, NOW)
    first = {i.category: i.cause for i in SqliteOperationsQueries(database, user).incidents()}
    incidents.open(replace(report, cause=Cause.API_DISABLED), NOW)
    refreshed = SqliteOperationsQueries(database, user).incidents()

    assert first == {"authorization": Cause.CALENDAR_FORBIDDEN, "conflict": None}
    assert {i.category: i.cause for i in refreshed}[
        IncidentCategory.AUTHORIZATION
    ] is Cause.API_DISABLED


def test_an_incident_keeps_the_provider_of_its_latest_failure(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    user = add_user(database)
    incidents = SqliteIncidentRepository(database, user)
    report = IncidentReport(
        "provider:rule-1",
        SyncRuleId("rule-1"),
        IncidentCategory.TEMPORARY,
        "unavailable",
        cause=Cause.TEMPORARY,
        provider=ProviderKind.GOOGLE,
    )

    incidents.open(report, NOW)
    incidents.open(
        IncidentReport("blocked:rule-1", SyncRuleId("rule-1"), IncidentCategory.CONFLICT, "b"), NOW
    )

    providers = {
        i.category: i.provider for i in SqliteOperationsQueries(database, user).incidents()
    }
    assert providers == {"temporary": ProviderKind.GOOGLE, "conflict": None}


def test_a_failed_runs_provider_is_kept_with_its_cause(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    add_user(database)
    failed = RuleRunOutcome(
        rule().id,
        RunKind.SYNC,
        NOW,
        False,
        failure_kind=ProviderFailureKind.TEMPORARY,
        failure_cause=Cause.TEMPORARY,
        failure_provider=ProviderKind.GOOGLE,
    )
    with sqlite_units(database)() as uow:
        uow.rules.add(rule())
        uow.run_outcomes.record(failed)
        uow.commit()
    with sqlite_units(database)() as uow:
        outcome = uow.run_outcomes.latest(rule().id, RunKind.SYNC)
        uow.run_outcomes.record(replace(failed, succeeded=True, failure_kind=None))
        uow.commit()
    with sqlite_units(database)() as uow:
        succeeded = uow.run_outcomes.latest(rule().id, RunKind.SYNC)

    assert outcome is not None
    assert outcome.failure_provider is ProviderKind.GOOGLE
    # A success has no Cause, so no provider gave one.
    assert succeeded is not None
    assert succeeded.failure_provider is None


def test_migration_27_names_google_for_every_earlier_providers_cause(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    user = add_user(database)
    with sqlite_units(database)() as uow:
        uow.rules.add(rule())
        uow.commit()
    with sqlite3.connect(database) as connection:
        connection.execute("ALTER TABLE incidents DROP COLUMN provider")
        connection.execute("ALTER TABLE rule_run_outcomes DROP COLUMN failure_provider")
        connection.execute("DELETE FROM schema_migrations WHERE version = 27")
        connection.executemany(
            """
            INSERT INTO incidents (id, deduplication_key, rule_id, category, state,
                summary, opened_at, updated_at, user_id, cause)
            VALUES (?, ?, 'rule-1', ?, 'open', 's', ?, ?, ?, ?)
            """,
            [
                (
                    key,
                    f"{kind}:rule-1",
                    category,
                    NOW.isoformat(),
                    NOW.isoformat(),
                    user.value,
                    cause,
                )
                for key, kind, category, cause in (
                    ("i-1", "provider", "authorization", "api_disabled"),
                    ("i-2", "blocked", "conflict", "none"),
                    ("i-3", "removal", "authorization", None),
                )
            ],
        )
        connection.execute(
            """
            INSERT INTO rule_run_outcomes (rule_id, kind, completed_at, succeeded, failure_kind,
                failure_cause, user_id)
            VALUES ('rule-1', 'sync', ?, 0, 'authorization', 'api_disabled', ?)
            """,
            (NOW.isoformat(), user.value),
        )

    initialize_database(database)
    initialize_database(database)

    with sqlite3.connect(database) as connection:
        versions = [row[0] for row in connection.execute("SELECT version FROM schema_migrations")]
    providers = {i.id: i.provider for i in SqliteOperationsQueries(database, user).incidents()}
    with sqlite_units(database)() as uow:
        outcome = uow.run_outcomes.latest(rule().id, RunKind.SYNC)
    # Google was the only provider before; a failure without a Cause names none.
    assert versions.count(27) == 1
    assert providers == {"i-1": ProviderKind.GOOGLE, "i-2": None, "i-3": None}
    assert outcome is not None
    assert outcome.failure_provider is ProviderKind.GOOGLE


def test_migration_26_reads_earlier_failures_as_unknown(tmp_path: Path) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    user = add_user(database)
    with sqlite_units(database)() as uow:
        uow.rules.add(rule())
        uow.commit()
    with sqlite3.connect(database) as connection:
        connection.execute("ALTER TABLE incidents DROP COLUMN cause")
        connection.execute("ALTER TABLE rule_run_outcomes DROP COLUMN failure_cause")
        connection.execute("DELETE FROM schema_migrations WHERE version = 26")
        connection.executemany(
            """
            INSERT INTO incidents (id, deduplication_key, rule_id, category, state,
                summary, opened_at, updated_at, user_id)
            VALUES (?, ?, 'rule-1', ?, 'open', 's', '2026-10-01T00:00:00+00:00',
                '2026-10-01T00:00:00+00:00', ?)
            """,
            [
                ("i-1", "provider:rule-1", "authorization", user.value),
                ("i-2", "blocked:rule-1", "conflict", user.value),
            ],
        )
        connection.execute(
            """
            INSERT INTO rule_run_outcomes (rule_id, kind, completed_at, succeeded, failure_kind,
                user_id)
            VALUES ('rule-1', 'sync', ?, 0, 'authorization', ?)
            """,
            (NOW.isoformat(), user.value),
        )

    initialize_database(database)
    initialize_database(database)

    with sqlite3.connect(database) as connection:
        versions = [row[0] for row in connection.execute("SELECT version FROM schema_migrations")]
    causes = {i.category: i.cause for i in SqliteOperationsQueries(database, user).incidents()}
    with sqlite_units(database)() as uow:
        outcome = uow.run_outcomes.latest(rule().id, RunKind.SYNC)
    # Why an earlier release's failure happened was never recorded.
    assert versions.count(26) == 1
    assert causes == {"authorization": Cause.UNKNOWN, "conflict": None}
    assert outcome is not None
    assert outcome.failure_cause is Cause.UNKNOWN


def test_failure_causes_read_incidents_open_or_recent_and_how_long_a_lapsed_grant_lived(
    tmp_path: Path,
) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    store = SqliteConnectedAccountStore(database, CredentialCipher(CredentialCipher.generate_key()))
    user = add_user(database)
    work = store.for_user(user).save(
        "Work", "work@example.test", "{}", provider=ProviderKind.GOOGLE
    )
    _lapse(database, work.id)
    authorized = NOW - timedelta(days=9)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE connected_accounts SET updated_at = ? WHERE id = ?",
            (authorized.isoformat(), work.id.value),
        )
    incidents = SqliteIncidentRepository(database, user)
    lapse = IncidentReport(
        f"authorization:{work.id.value}",
        None,
        IncidentCategory.AUTHENTICATION,
        "expired",
        account_id=work.id,
        cause=Cause.ACCESS_REVOKED,
        provider=ProviderKind.GOOGLE,
    )
    incidents.open(lapse, NOW - timedelta(days=2))
    old = IncidentReport(
        "provider:rule-1",
        SyncRuleId("rule-1"),
        IncidentCategory.AUTHORIZATION,
        "denied",
        cause=Cause.API_DISABLED,
    )
    incidents.open(old, NOW - timedelta(days=3))
    incidents.resolve("provider:rule-1", NOW - timedelta(days=3), IncidentResolution.SYNC_SUCCEEDED)
    incidents.open(
        IncidentReport("blocked:rule-1", SyncRuleId("rule-1"), IncidentCategory.CONFLICT, "b"), NOW
    )

    with SqliteInstallationUnitOfWorkFactory(database)() as installation:
        seen = list(installation.failure_causes(NOW - timedelta(days=1)))

    # The lapse is still open, so it counts however old; the resolved one is too old, and
    # blocked events have no Cause. The lapse came 7 days after the account was authorized.
    assert seen == [
        CauseSighting(
            user,
            Cause.ACCESS_REVOKED,
            NOW - timedelta(days=2),
            True,
            timedelta(days=7),
            provider=ProviderKind.GOOGLE,
        )
    ]


def test_a_local_failures_incident_has_no_cause_even_from_an_earlier_release(
    tmp_path: Path,
) -> None:
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    user = add_user(database)
    incidents = SqliteIncidentRepository(database, user)
    incidents.open(
        IncidentReport(
            "provider:rule-1", SyncRuleId("rule-1"), IncidentCategory.INFRASTRUCTURE, "failed"
        ),
        NOW,
    )
    with sqlite3.connect(database) as connection:
        # As an earlier release, or a write that went wrong, might have left it.
        connection.execute("UPDATE incidents SET cause = 'unknown'")

    (incident,) = SqliteOperationsQueries(database, user).incidents()
    with SqliteInstallationUnitOfWorkFactory(database)() as installation:
        seen = list(installation.failure_causes(NOW - timedelta(days=1)))

    assert incident.cause is None
    assert seen == []


def test_an_incident_recorded_with_no_cause_has_none(tmp_path: Path) -> None:
    # A failure the adapter raised itself names no provider reason; one recorded before Causes,
    # with nothing stored, is unknown instead (see migration 26).
    database = tmp_path / "calendar-sync.db"
    initialize_database(database)
    user = add_user(database)
    SqliteIncidentRepository(database, user).open(
        IncidentReport(
            "provider:rule-1", SyncRuleId("rule-1"), IncidentCategory.PERMANENT, "rejected"
        ),
        NOW,
    )

    (incident,) = SqliteOperationsQueries(database, user).incidents()
    with SqliteInstallationUnitOfWorkFactory(database)() as installation:
        seen = list(installation.failure_causes(NOW - timedelta(days=1)))

    assert incident.cause is None
    assert seen == []
