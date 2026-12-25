import json
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Thread
from typing import Any, cast
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from calendar_sync import __version__
from calendar_sync.application.operations.status import GetInstallationStatus
from calendar_sync.application.sync.account_ports import (
    AccountAccess,
    AuthorizedAccount,
    CalendarAccess,
    DiscoveredCalendar,
)
from calendar_sync.application.sync.errors import (
    AccountAccessCheckFailed,
    AuthorizationFailed,
    CalendarPermissionRequired,
    ConnectedAccountNotFound,
    ProviderFailure,
    RemovalInterrupted,
)
from calendar_sync.application.sync.locking import RuleLocks, RuleWork, RuleWorkKind
from calendar_sync.application.sync.ports import UnitOfWorkFactory
from calendar_sync.application.sync.preview import PreviewSyncRule
from calendar_sync.application.sync.provider_descriptors import (
    ProviderDescriptor,
    ProviderDirectory,
)
from calendar_sync.application.sync.provider_ports import CalendarProvider
from calendar_sync.application.sync.reconciliation import ReconcileNow, ReconcileSyncRule
from calendar_sync.application.sync.removal import RemoveSyncRule
from calendar_sync.application.sync.synchronization import ExecuteSyncRule, SyncRunResult
from calendar_sync.application.sync.watch_ports import PlanCadence
from calendar_sync.bootstrap.adapters import Adapters
from calendar_sync.bootstrap.config import Settings
from calendar_sync.bootstrap.container import (
    Container,
    build_adapters,
    build_container,
    compose,
)
from calendar_sync.bootstrap.shared import UserServices
from calendar_sync.domain.access import UserId
from calendar_sync.domain.accounts import ProviderKind
from calendar_sync.domain.audit import AuditAction, AuditEntry, AuditOutcome, RecordedEvent
from calendar_sync.domain.cadence import SCHEDULED_EVERY, SyncCadence
from calendar_sync.domain.incidents import IncidentCategory, IncidentReport
from calendar_sync.domain.model import (
    CalendarEndpoint,
    CalendarEvent,
    ConnectedAccountId,
    EventId,
    EventMapping,
    EventMappingId,
    EventRef,
    EventStatus,
    ManagedOrigin,
    ProjectionFingerprint,
    ProjectionHandling,
    ReconciliationReport,
    Recurrence,
    SyncReason,
    SyncRule,
    SyncRuleId,
    SyncRuleState,
    TimedInterval,
)
from calendar_sync.domain.providers import ProviderFailureKind
from calendar_sync.domain.runs import RuleRunOutcome, RunKind
from calendar_sync.domain.services import (
    EventProjector,
    ProjectionFingerprinter,
    ReconciliationService,
    SyncDecisionService,
)
from calendar_sync.infrastructure.google.guide import GOOGLE
from calendar_sync.infrastructure.google.oauth import GoogleOAuthService, discovered_calendar
from calendar_sync.infrastructure.identifiers import UuidRunIdGenerator
from calendar_sync.infrastructure.persistence import activity_queries
from calendar_sync.infrastructure.persistence.accounts import SqliteUserConnectedAccounts
from calendar_sync.infrastructure.persistence.authorization_states import SqliteAuthorizationStates
from calendar_sync.infrastructure.persistence.sqlite.unit_of_work import SqliteUnitOfWorkFactory
from calendar_sync.infrastructure.providers.routing import RoutingAccountCalendars
from calendar_sync.infrastructure.security import CredentialCipher
from calendar_sync.interfaces.api.app import create_app
from calendar_sync.interfaces.api.dependencies import SESSION_COOKIE
from tests.fake_calendar import FakeCalendars, FixedClock
from tests.helpers import (
    RecentSchedulerHeartbeat,
    all_day_event,
    endpoint,
    event,
    occurrence,
    rule,
    series,
    week_start,
)
from tests.identity_fakes import BrokenAllowances
from tests.plans import plans_on
from tests.users import (
    ADMIN_EMAIL,
    ADMIN_PASSWORD,
    OTHER_USER,
    RULE_ACCOUNTS,
    add_account,
    add_user,
    administrator,
    first_user,
    limited_user,
    session_for,
    sign_in,
)


def _google(adapters: Adapters) -> GoogleOAuthService:
    """The installation's Google OAuth service, for replacing its calls to Google."""
    descriptor = adapters.providers.of(ProviderKind.GOOGLE)
    assert descriptor is not None
    assert isinstance(descriptor.calendars, GoogleOAuthService)
    return descriptor.calendars


def _account_store(adapters: Adapters) -> SqliteUserConnectedAccounts:
    """The first User's accounts, for seeding them as authorizing them would."""
    assert adapters.accounts is not None
    accounts = adapters.accounts(administrator(adapters))
    assert isinstance(accounts, SqliteUserConnectedAccounts)
    return accounts


def test_first_run_admin_and_protected_dashboard(tmp_path: Path) -> None:
    app = create_app(build_container(Settings(tmp_path / "test.db")))

    with TestClient(app) as client:
        assert client.get("/api/v1/setup").json() == {
            "administrator_configured": False,
            "password_only_sign_in": False,
            "password_reset_available": False,
            "public_registration_available": False,
        }
        assert client.get("/api/v1/dashboard").status_code == 401

        response = client.post(
            "/api/v1/setup/admin", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
        )

        assert response.status_code == 200
        assert response.json()["authenticated"] is True
        dashboard = client.get("/api/v1/dashboard")
        assert dashboard.status_code == 200
        assert dashboard.json() == {
            "status": "setup",
            "needs_attention": False,
            "problems": [],
            "connected_accounts": 0,
            "disconnected_accounts": 0,
            "lapsed_accounts": 0,
            "sync_rules": 0,
            "enabled_rules": 0,
            "running_rules": 0,
            "stopped_rules": 0,
            "held_rules": 0,
            "open_incidents": 0,
            "last_synced_at": None,
            "blocked_events": 0,
            "blocked_entry_id": None,
            "blocked_rule_id": None,
            "next_pass_at": None,
        }


def test_create_cross_account_rule_through_api(tmp_path: Path) -> None:
    app = create_app(build_container(Settings(tmp_path / "test.db")))
    _connect_accounts(tmp_path / "test.db", "personal", "work")

    with TestClient(app) as client:
        sign_in(client)
        payload = {
            "source": {
                "connected_account_id": "personal",
                "calendar_id": "personal-calendar",
            },
            "destination": {
                "connected_account_id": "work",
                "calendar_id": "work-calendar",
            },
            "privacy_policy": "busy_only",
            "sync_all_day_events": False,
        }

        response = client.post("/api/v1/rules", json=payload)

        assert response.status_code == 201
        assert response.json()["source"]["connected_account_id"] == "personal"
        assert response.json()["destination"]["connected_account_id"] == "work"
        assert response.json()["sync_all_day_events"] is False
        # New rules mark Maybe events and treat unanswered invitations as Maybe.
        assert response.json()["tentative_events"] == "mark"
        assert response.json()["unanswered_invitations"] == "as_tentative"
        # New rules leave out the birthdays a provider keeps among calendar events.
        assert response.json()["sync_birthdays"] is False
        assert response.json()["include_guest_list"] is False


def test_activity_and_incidents_require_admin_and_return_operational_data(
    tmp_path: Path,
) -> None:
    database = tmp_path / "test.db"
    container, adapters = _installation(Settings(database))
    with _units(adapters)() as uow:
        uow.audit.append(
            AuditEntry(
                occurred_at=datetime(2026, 8, 30, tzinfo=UTC),
                rule_id=SyncRuleId("rule-1"),
                action=AuditAction.CREATE,
                outcome=AuditOutcome.COMPLETED,
                detail="source has no managed projection",
            )
        )
        uow.commit()
    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            INSERT INTO incidents (
                id, deduplication_key, rule_id, category, state,
                summary, opened_at, updated_at, user_id
            ) VALUES (?, ?, ?, ?, 'open', ?, ?, ?, (SELECT id FROM users ORDER BY rowid LIMIT 1))
            """,
            (
                "incident-1",
                "provider:rule-1",
                "rule-1",
                "authentication",
                "Google authorization expired",
                "2026-08-30T10:00:00+00:00",
                "2026-08-30T10:00:00+00:00",
            ),
        )
        connection.execute(
            """
            INSERT INTO incidents (
                id, deduplication_key, rule_id, category, state,
                summary, opened_at, updated_at, message_code, message_params, user_id
            ) VALUES (?, ?, ?, ?, 'open', ?, ?, ?, ?, ?,
                (SELECT id FROM users ORDER BY rowid LIMIT 1))
            """,
            (
                "incident-2",
                "provider:rule-2",
                "rule-1",
                "rate_limit",
                "Google Calendar is limiting requests",
                "2026-08-30T09:00:00+00:00",
                "2026-08-30T09:00:00+00:00",
                "provider_failure",
                '{"kind": "rate_limit", "provider": "google"}',
            ),
        )

    app = create_app(container)
    with TestClient(app) as client:
        assert client.get("/api/v1/audit-entries").status_code == 401
        sign_in(client)

        activity = client.get("/api/v1/audit-entries").json()
        incidents = client.get("/api/v1/incidents").json()
        by_id = {incident["id"]: incident for incident in incidents}

        assert activity[0]["action"] == "create"
        assert activity[0]["event"] is None
        assert incidents[0]["summary"] == "Google authorization expired"
        assert (incidents[0]["resolved_at"], incidents[0]["resolution"]) == (None, None)
        assert incidents[0]["account_id"] is None
        assert by_id["incident-1"]["message"] is None
        assert by_id["incident-2"]["message"] == {
            "code": "provider_failure",
            "params": {"kind": "rate_limit", "provider": "google"},
        }


@pytest.mark.parametrize(
    "stored",
    [
        datetime(2026, 8, 30, 10, tzinfo=UTC).isoformat(),
        datetime(2026, 8, 30, 10, 0, 0, 120000, tzinfo=UTC).isoformat(),
    ],
    ids=["whole seconds", "microseconds"],
)
def test_incident_times_come_back_exactly_as_calendar_ghost_stored_them(
    tmp_path: Path, stored: str
) -> None:
    # The adapters read stored times as datetimes; what Calendar Ghost writes must not change.
    database = tmp_path / "test.db"
    container, adapters = _installation(Settings(database))
    user = administrator(adapters)
    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            INSERT INTO incidents (
                id, deduplication_key, rule_id, category, state, summary,
                opened_at, updated_at, resolved_at, resolution, user_id
            ) VALUES ('incident-1', 'provider:rule-1', 'rule-1', 'temporary', 'resolved',
                'Google Calendar is temporarily unavailable', ?, ?, ?, 'sync_succeeded', ?)
            """,
            (stored, stored, stored, user.value),
        )

    with TestClient(create_app(container)) as client:
        sign_in(client)
        (incident,) = client.get("/api/v1/incidents").json()

    assert (incident["opened_at"], incident["updated_at"], incident["resolved_at"]) == (
        stored,
        stored,
        stored,
    )


def test_incidents_page_on_and_open_one_at_a_time_with_their_next_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(activity_queries, "INCIDENTS_READ", 1)
    database = tmp_path / "test.db"
    container, adapters = _installation(Settings(database))
    owner = administrator(adapters).value
    with sqlite3.connect(database) as connection:
        connection.executemany(
            """
            INSERT INTO incidents (
                id, deduplication_key, rule_id, category, state, summary, opened_at, updated_at,
                cause, user_id, provider
            ) VALUES (?, ?, NULL, ?, 'open', 'Synthetic', ?, ?, ?, ?, ?)
            """,
            [
                (
                    "waiting",
                    "k1",
                    "rate_limit",
                    "2026-09-02",
                    "2026-09-02",
                    "rate_limited",
                    owner,
                    "outlook",
                ),
                (
                    "revoked",
                    "k2",
                    "authentication",
                    "2026-09-01",
                    "2026-09-01",
                    "access_revoked",
                    owner,
                    "google",
                ),
            ],
        )

    with TestClient(create_app(container)) as client:
        sign_in(client)
        (first,) = client.get("/api/v1/incidents").json()
        (second,) = client.get("/api/v1/incidents", params={"before": first["cursor"]}).json()
        one = client.get("/api/v1/incidents/revoked")
        missing = client.get("/api/v1/incidents/missing")

    assert (first["id"], first["step"], first["provider"]) == ("waiting", "wait", "outlook")
    assert (second["id"], second["step"], second["provider"]) == (
        "revoked",
        "reauthorize",
        "google",
    )
    assert one.json()["step"] == "reauthorize"
    assert missing.status_code == 404
    assert missing.json()["code"] == "incident_not_found"


def test_logout_revokes_session_and_wrong_password_cannot_restore_it(tmp_path: Path) -> None:
    app = create_app(build_container(Settings(tmp_path / "test.db")))

    with TestClient(app) as client:
        sign_in(client)
        assert client.get("/api/v1/dashboard").status_code == 200

        assert client.delete("/api/v1/session").status_code == 204
        unauthorized = client.get("/api/v1/dashboard")
        wrong_password = client.post(
            "/api/v1/session", json={"email": ADMIN_EMAIL, "password": "this password is wrong"}
        )
        assert (
            client.post(
                "/api/v1/session", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
            ).status_code
            == 200
        )
        assert client.get("/api/v1/dashboard").status_code == 200

    assert unauthorized.status_code == 401
    assert unauthorized.json()["code"] == "session_required"
    assert wrong_password.status_code == 401
    assert wrong_password.json()["code"] == "incorrect_credentials"


def test_admin_setup_is_single_use_and_secure_cookie_setting_is_honored(tmp_path: Path) -> None:
    app = create_app(build_container(Settings(tmp_path / "test.db", secure_cookies=True)))

    with TestClient(app) as client:
        first = client.post(
            "/api/v1/setup/admin", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
        )
        second = client.post(
            "/api/v1/setup/admin",
            json={"email": "other@example.test", "password": "another correct battery staple"},
        )

        assert "Secure" in first.headers["set-cookie"]
        assert "HttpOnly" in first.headers["set-cookie"]
        assert "SameSite=lax" in first.headers["set-cookie"]
        assert second.status_code == 409


def test_rule_validation_rejects_unknown_policy_same_endpoint_and_duplicate(
    tmp_path: Path,
) -> None:
    app = create_app(build_container(Settings(tmp_path / "test.db")))
    _connect_accounts(tmp_path / "test.db", "personal", "work")
    base_payload = {
        "source": {"connected_account_id": "personal", "calendar_id": "calendar"},
        "destination": {"connected_account_id": "work", "calendar_id": "calendar"},
        "privacy_policy": "busy_only",
        "sync_all_day_events": True,
    }

    with TestClient(app) as client:
        sign_in(client)
        unknown = client.post("/api/v1/rules", json={**base_payload, "privacy_policy": "unknown"})
        same_endpoint = client.post(
            "/api/v1/rules",
            json={
                **base_payload,
                "destination": {
                    "connected_account_id": "personal",
                    "calendar_id": "calendar",
                },
            },
        )
        first = client.post("/api/v1/rules", json=base_payload)
        duplicate = client.post("/api/v1/rules", json=base_payload)

        assert unknown.status_code == 422
        assert same_endpoint.status_code == 422
        assert first.status_code == 201
        assert duplicate.status_code == 409
        assert duplicate.json()["code"] == "duplicate_relationship"


def test_rules_are_refused_for_accounts_this_installation_does_not_have(
    tmp_path: Path,
) -> None:
    app = create_app(build_container(Settings(tmp_path / "test.db")))
    _connect_accounts(tmp_path / "test.db", "personal")
    payload = {
        "source": {"connected_account_id": "personal", "calendar_id": "calendar"},
        "destination": {"connected_account_id": "deleted", "calendar_id": "calendar"},
        "privacy_policy": "busy_only",
        "sync_all_day_events": True,
    }

    with TestClient(app) as client:
        sign_in(client)
        refused = client.post("/api/v1/rules", json=payload)
        rules = client.get("/api/v1/rules").json()

    assert refused.status_code == 409
    assert refused.json()["detail"] == "connect both accounts before creating a rule"
    assert rules == []


def test_google_routes_report_unconfigured_installation(tmp_path: Path) -> None:
    app = create_app(build_container(Settings(tmp_path / "test.db")))

    with TestClient(app) as client:
        sign_in(client)

        assert client.get("/api/v1/google/configuration").json() == {
            "configured": False,
            "redirect_uri": None,
        }
        oauth_start = client.get("/api/v1/oauth/google/start")
        assert client.get("/api/v1/accounts").json() == []
        preview = client.post("/api/v1/rules/missing/preview")

    assert oauth_start.status_code == 503
    assert oauth_start.json()["code"] == "account_management_unavailable"
    assert preview.status_code == 503
    assert preview.json()["code"] == "rule_execution_unavailable"


def test_google_configuration_reports_redirect_uri_to_administrators(tmp_path: Path) -> None:
    settings = Settings(
        tmp_path / "test.db",
        master_key=CredentialCipher.generate_key(),
        google_client_id="synthetic-client",
        google_client_secret="synthetic-secret",
        google_redirect_uri="http://localhost:18000/api/v1/oauth/google/callback",
    )
    app = create_app(build_container(settings))

    with TestClient(app) as client:
        anonymous = client.get("/api/v1/google/configuration")
        sign_in(client)
        configuration = client.get("/api/v1/google/configuration")

    assert anonymous.status_code == 401
    assert configuration.json() == {
        "configured": True,
        "redirect_uri": "http://localhost:18000/api/v1/oauth/google/callback",
    }


def test_providers_lists_each_configured_provider_and_how_to_connect_it(tmp_path: Path) -> None:
    configured = Settings(
        tmp_path / "configured.db",
        master_key=CredentialCipher.generate_key(),
        google_client_id="synthetic-client",
        google_client_secret="synthetic-secret",
        google_redirect_uri="http://localhost:18000/api/v1/oauth/google/callback",
    )
    without_client = Settings(tmp_path / "plain.db", master_key=CredentialCipher.generate_key())

    with TestClient(create_app(build_container(configured))) as client:
        anonymous = client.get("/api/v1/providers")
        sign_in(client)
        providers = client.get("/api/v1/providers").json()
    with TestClient(create_app(build_container(without_client))) as client:
        sign_in(client)
        none = client.get("/api/v1/providers").json()

    assert anonymous.status_code == 401
    assert providers == [
        {
            "kind": "google",
            "display_name": "Google",
            "connect_url": "/api/v1/oauth/google/start",
            "redirect_uri": "http://localhost:18000/api/v1/oauth/google/callback",
            "cause_anchors": {
                "api_disabled": "the-google-calendar-api-is-turned-off",
                "quota_exceeded": "the-google-cloud-projects-daily-quota-is-used-up",
                "oauth_client_invalid": "google-no-longer-accepts-the-oauth-client",
                "access_revoked": "google-no-longer-accepts-your-google-account",
                "calendar_forbidden": "your-google-account-may-not-change-the-calendar",
                "calendar_not_found": "the-calendar-no-longer-exists",
                "rate_limited": "google-is-slowing-calendar-ghost-down",
                "temporary": "google-is-slowing-calendar-ghost-down",
                "unknown": "google-refused-for-a-reason-calendar-ghost-does-not-recognize",
            },
        }
    ]
    assert none == []


def test_without_microsoft_settings_no_microsoft_provider_is_listed(tmp_path: Path) -> None:
    settings = Settings(
        tmp_path / "test.db",
        master_key=CredentialCipher.generate_key(),
        google_client_id="synthetic-client",
        google_client_secret="synthetic-secret",
    )

    with TestClient(create_app(build_container(settings))) as client:
        sign_in(client)
        listed = client.get("/api/v1/providers").json()
        start = client.get("/api/v1/oauth/microsoft/start", follow_redirects=False)

    assert [provider["kind"] for provider in listed] == ["google"]
    assert (start.status_code, start.json()["code"]) == (503, "authorization_not_configured")


def test_a_connection_flow_no_provider_offers_is_not_found(tmp_path: Path) -> None:
    app = create_app(build_container(Settings(tmp_path / "test.db")))

    with TestClient(app) as client:
        sign_in(client)
        start = client.get("/api/v1/oauth/unknown/start", follow_redirects=False)
        callback = client.get(
            "/api/v1/oauth/unknown/callback?state=s&code=c", follow_redirects=False
        )

    assert (start.status_code, start.json()["code"]) == (404, "provider_not_found")
    assert (callback.status_code, callback.json()["code"]) == (404, "provider_not_found")


def test_starting_an_unconfigured_providers_flow_says_it_is_not_configured(
    tmp_path: Path,
) -> None:
    settings = Settings(tmp_path / "test.db", master_key=CredentialCipher.generate_key())
    app = create_app(build_container(settings))

    with TestClient(app) as client:
        sign_in(client)
        start = client.get("/api/v1/oauth/google/start", follow_redirects=False)

    assert (start.status_code, start.json()["code"]) == (503, "authorization_not_configured")


def test_connected_accounts_can_be_listed_and_disconnected(tmp_path: Path) -> None:
    database = tmp_path / "test.db"
    container, adapters = _installation(
        Settings(database, master_key=CredentialCipher.generate_key())
    )
    store = _account_store(adapters)
    account = store.save(
        "Personal",
        "person@example.test",
        '{"refresh_token":"synthetic-secret"}',
        avatar_url="https://lh3.googleusercontent.com/a/synthetic=s96-c",
        provider=ProviderKind.GOOGLE,
    )
    with _units(adapters, "other-account")() as uow:
        uow.rules.add(rule())
        uow.rules.add(
            SyncRule(
                id=SyncRuleId("paused-rule"),
                source=endpoint(account.id.value, "paused-calendar"),
                destination=endpoint("work-account", "paused-destination"),
                state=SyncRuleState.PAUSED,
            )
        )
        uow.rules.add(
            SyncRule(
                id=SyncRuleId("validated-rule"),
                source=endpoint(account.id.value, "validated-calendar"),
                destination=endpoint("work-account", "validated-destination"),
                state=SyncRuleState.PREVIEWED,
            )
        )
        uow.rules.add(
            SyncRule(
                id=SyncRuleId("unrelated-rule"),
                source=endpoint("other-account", "other-calendar"),
                destination=endpoint("work-account", "other-destination"),
                state=SyncRuleState.ENABLED,
            )
        )
        uow.rules.add(
            SyncRule(
                id=SyncRuleId("destination-rule"),
                source=endpoint("other-account", "destination-source"),
                destination=endpoint(account.id.value, "destination-calendar"),
                state=SyncRuleState.ENABLED,
            )
        )
        uow.cursors.save(SyncRuleId("rule-1"), "preserved-cursor")
        uow.commit()
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE sync_rules SET source_account_id = ? WHERE id = 'rule-1'",
            (account.id.value,),
        )
    app = create_app(container)

    with TestClient(app) as client:
        assert client.post(f"/api/v1/accounts/{account.id.value}/disconnect").status_code == 401
        assert client.delete(f"/api/v1/accounts/{account.id.value}").status_code == 401
        sign_in(client)

        listed = client.get("/api/v1/accounts")
        disconnected = client.post(f"/api/v1/accounts/{account.id.value}/disconnect")
        disconnected_calendars = client.get(f"/api/v1/accounts/{account.id.value}/calendars")
        disconnected_verification = client.post(f"/api/v1/accounts/{account.id.value}/verify")
        repeated = client.post(f"/api/v1/accounts/{account.id.value}/disconnect")
        missing = client.post("/api/v1/accounts/missing/disconnect")
        dashboard = client.get("/api/v1/dashboard")

    assert listed.status_code == 200
    assert account.authorized_at is not None
    # The other accounts are the synthetic ones the other rules use.
    assert [item for item in listed.json() if item["id"] == account.id.value] == [
        {
            "id": account.id.value,
            "display_name": "Personal",
            "email": "person@example.test",
            "provider": "google",
            "avatar_url": "https://lh3.googleusercontent.com/a/synthetic=s96-c",
            "state": "connected",
            "rule_count": 4,
            "authorized_at": account.authorized_at.isoformat(),
            "authorization_lapsed_at": None,
        }
    ]
    assert disconnected.status_code == 200
    assert disconnected.json()["state"] == "disconnected"
    assert disconnected.json()["rule_count"] == 4
    assert disconnected.json()["authorized_at"] is None
    assert disconnected_calendars.status_code == 409
    assert "reauthorize" in disconnected_calendars.json()["detail"]
    assert disconnected_calendars.json()["code"] == "account_disconnected"
    assert disconnected_verification.status_code == 409
    assert repeated.status_code == 200
    assert missing.status_code == 404
    assert missing.json()["code"] == "account_not_found"
    assert dashboard.json()["connected_accounts"] == 3
    assert dashboard.json()["disconnected_accounts"] == 1
    # rule-1, validated-rule, and destination-rule degrade; the paused rule stays paused.
    assert dashboard.json()["stopped_rules"] == 3
    assert dashboard.json()["status"] == "stopped"
    assert dashboard.json()["needs_attention"] is True
    assert {problem["rule_id"] for problem in dashboard.json()["problems"]} == {
        "destination-rule",
        "rule-1",
        "validated-rule",
    }
    with _units(adapters)() as uow:
        disconnected_rule = uow.rules.get(SyncRuleId("rule-1"))
    assert disconnected_rule is not None
    assert disconnected_rule.state is SyncRuleState.DEGRADED
    with _units(adapters)() as uow:
        paused_rule = uow.rules.get(SyncRuleId("paused-rule"))
        validated_rule = uow.rules.get(SyncRuleId("validated-rule"))
        unrelated_rule = uow.rules.get(SyncRuleId("unrelated-rule"))
        destination_rule = uow.rules.get(SyncRuleId("destination-rule"))
        cursor = uow.cursors.get(SyncRuleId("rule-1"))
    assert paused_rule is not None
    assert paused_rule.state is SyncRuleState.PAUSED
    assert validated_rule is not None
    assert validated_rule.state is SyncRuleState.DEGRADED
    assert unrelated_rule is not None
    assert unrelated_rule.state is SyncRuleState.ENABLED
    assert destination_rule is not None
    assert destination_rule.state is SyncRuleState.DEGRADED
    assert cursor == "preserved-cursor"


def test_disconnected_account_can_be_permanently_deleted_with_affected_rules(
    tmp_path: Path,
) -> None:
    database = tmp_path / "test.db"
    container, adapters = _installation(
        Settings(database, master_key=CredentialCipher.generate_key())
    )
    store = _account_store(adapters)
    account = store.save(
        "Personal",
        "person@example.test",
        '{"refresh_token":"synthetic-secret"}',
        provider=ProviderKind.GOOGLE,
    )
    unrelated_account = store.save(
        "Work",
        "work@example.test",
        '{"refresh_token":"synthetic-secret"}',
        provider=ProviderKind.GOOGLE,
    )
    affected_rule = SyncRule(
        id=SyncRuleId("delete-rule"),
        source=endpoint(account.id.value, "personal-calendar"),
        destination=endpoint(unrelated_account.id.value, "work-calendar"),
        state=SyncRuleState.ENABLED,
    )
    destination_affected_rule = SyncRule(
        id=SyncRuleId("delete-destination-rule"),
        source=endpoint("third-account", "third-calendar"),
        destination=endpoint(account.id.value, "personal-destination"),
        state=SyncRuleState.PAUSED,
    )
    unrelated_rule = SyncRule(
        id=SyncRuleId("keep-rule"),
        source=endpoint(unrelated_account.id.value, "work-calendar"),
        destination=endpoint("third-account", "third-calendar"),
        state=SyncRuleState.PAUSED,
    )
    with _units(adapters, "third-account")() as uow:
        uow.rules.add(affected_rule)
        uow.rules.add(destination_affected_rule)
        uow.rules.add(unrelated_rule)
        uow.cursors.save(affected_rule.id, "source-cursor")
        uow.destination_cursors.save(affected_rule.id, "destination-cursor")
        uow.commit()
    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            INSERT INTO event_mappings (
                id, rule_id, source_account_id, source_calendar_id, source_event_id,
                destination_account_id, destination_calendar_id, destination_event_id,
                source_revision, projection_fingerprint, user_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, (SELECT id FROM users ORDER BY rowid LIMIT 1))
            """,
            (
                "mapping-1",
                affected_rule.id.value,
                account.id.value,
                "personal-calendar",
                "source-event",
                unrelated_account.id.value,
                "work-calendar",
                "destination-event",
                "revision-1",
                "fingerprint-1",
            ),
        )
        connection.execute(
            """
            INSERT INTO audit_entries (occurred_at, rule_id, action, outcome, detail, user_id)
            VALUES (?, ?, ?, ?, ?, (SELECT id FROM users ORDER BY rowid LIMIT 1))
            """,
            (
                "2026-08-31T12:00:00+00:00",
                affected_rule.id.value,
                "create",
                "completed",
                "synthetic operational detail",
            ),
        )
        connection.execute(
            """
            INSERT INTO incidents (
                id, deduplication_key, rule_id, category, state,
                summary, opened_at, updated_at, user_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, (SELECT id FROM users ORDER BY rowid LIMIT 1))
            """,
            (
                "incident-1",
                "authentication:delete-rule",
                affected_rule.id.value,
                "authentication",
                "open",
                "Synthetic authorization incident",
                "2026-08-31T12:00:00+00:00",
                "2026-08-31T12:00:00+00:00",
            ),
        )
        connection.execute(
            """
            INSERT INTO rule_failures (
                rule_id, consecutive_failures, last_category, updated_at, user_id
            )
            VALUES (?, ?, ?, ?, (SELECT id FROM users ORDER BY rowid LIMIT 1))
            """,
            (affected_rule.id.value, 2, "authentication", "2026-08-31T12:00:00+00:00"),
        )
    app = create_app(container)

    with TestClient(app) as client:
        sign_in(client)
        connected_delete = client.delete(f"/api/v1/accounts/{account.id.value}")
        disconnected = client.post(f"/api/v1/accounts/{account.id.value}/disconnect")
        deleted = client.delete(f"/api/v1/accounts/{account.id.value}")
        repeated = client.delete(f"/api/v1/accounts/{account.id.value}")

    assert connected_delete.status_code == 409
    assert "disconnect" in connected_delete.json()["detail"]
    assert connected_delete.json()["code"] == "account_must_be_disconnected"
    assert disconnected.status_code == 200
    assert deleted.status_code == 204
    assert repeated.status_code == 404
    assert repeated.json()["code"] == "account_not_found"
    with sqlite3.connect(database) as connection:
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM connected_accounts WHERE id = ?", (account.id.value,)
            ).fetchone()[0]
            == 0
        )
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM connected_accounts WHERE id = ?",
                (unrelated_account.id.value,),
            ).fetchone()[0]
            == 1
        )
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM sync_rules WHERE id = ?", (affected_rule.id.value,)
            ).fetchone()[0]
            == 0
        )
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM sync_rules WHERE id = ?",
                (destination_affected_rule.id.value,),
            ).fetchone()[0]
            == 0
        )
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM sync_rules WHERE id = ?", (unrelated_rule.id.value,)
            ).fetchone()[0]
            == 1
        )
        for table in (
            "event_mappings",
            "sync_cursors",
            "destination_sync_cursors",
            "audit_entries",
            "incidents",
            "rule_failures",
        ):
            assert (
                connection.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE rule_id = ?", (affected_rule.id.value,)
                ).fetchone()[0]
                == 0
            )


def test_disconnected_account_without_rules_can_be_permanently_deleted(tmp_path: Path) -> None:
    database = tmp_path / "test.db"
    container, adapters = _installation(
        Settings(database, master_key=CredentialCipher.generate_key())
    )
    store = _account_store(adapters)
    account = store.save(
        "Unused",
        "unused@example.test",
        '{"refresh_token":"synthetic-secret"}',
        provider=ProviderKind.GOOGLE,
    )
    store.disconnect(account.id)
    app = create_app(container)

    with TestClient(app) as client:
        sign_in(client)
        deleted = client.delete(f"/api/v1/accounts/{account.id.value}")

    assert deleted.status_code == 204
    assert store.list() == ()


def test_account_deletion_waits_for_an_in_flight_run_of_an_affected_rule(tmp_path: Path) -> None:
    database = tmp_path / "test.db"
    container, adapters = _installation(
        Settings(database, master_key=CredentialCipher.generate_key())
    )
    store = _account_store(adapters)
    account = store.save(
        "Personal",
        "person@example.test",
        '{"refresh_token":"synthetic-secret"}',
        provider=ProviderKind.GOOGLE,
    )
    store.disconnect(account.id)
    with _units(adapters, "work")() as uow:
        uow.rules.add(
            SyncRule(
                rule().id,
                endpoint(account.id.value, "personal-calendar"),
                endpoint("work", "work-calendar"),
                state=SyncRuleState.DEGRADED,
            )
        )
        uow.commit()
    responses: list[int] = []

    with TestClient(create_app(container)) as client:
        sign_in(client)
        running = adapters.locks.for_rule(rule().id)
        running.acquire()
        worker = Thread(
            target=lambda: responses.append(
                client.delete(f"/api/v1/accounts/{account.id.value}").status_code
            )
        )
        worker.start()
        worker.join(0.2)
        blocked_while_running = worker.is_alive()
        with _units(adapters)() as uow:
            kept_while_running = uow.rules.get(rule().id) is not None
        running.release()
        worker.join(2)

    assert blocked_while_running
    assert kept_while_running
    assert responses == [204]
    with _units(adapters)() as uow:
        assert uow.rules.get(rule().id) is None


def test_connected_account_access_can_be_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    container, adapters = _installation(
        Settings(tmp_path / "test.db", master_key=CredentialCipher.generate_key())
    )
    google = _google(adapters)
    _connect_accounts(tmp_path / "test.db", "account-1")
    verify_access = Mock(return_value=AccountAccess(3, 2))
    monkeypatch.setattr(google, "verify_access", verify_access)
    app = create_app(container)

    with TestClient(app) as client:
        assert client.post("/api/v1/accounts/account-1/verify").status_code == 401
        sign_in(client)
        response = client.post("/api/v1/accounts/account-1/verify")

    assert response.status_code == 200
    assert response.json() == {
        "calendar_api": True,
        "calendar_list_access": True,
        "event_access": True,
        "calendars_visible": 3,
        "writable_calendars": 2,
        "rules_resumed": 0,
    }
    verify_access.assert_called_once_with(ConnectedAccountId("account-1"))


def test_an_access_check_google_refuses_lapses_the_account_and_one_it_passes_restores_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "test.db"
    container, adapters = _installation(
        Settings(database, master_key=CredentialCipher.generate_key())
    )
    _connect_accounts(database, "personal-account", "work-account")
    with _units(adapters)() as uow:
        uow.rules.add(rule().degrade(awaiting_reauthorization=True))
        uow.commit()
    refused = AccountAccessCheckFailed("expired", ProviderFailureKind.AUTHENTICATION)
    verify_access = Mock(side_effect=[refused, AccountAccess(3, 2)])
    monkeypatch.setattr(_google(adapters), "verify_access", verify_access)

    with TestClient(create_app(container)) as client:
        sign_in(client)
        failed = client.post("/api/v1/accounts/work-account/verify")
        lapsed = client.get("/api/v1/accounts").json()
        passed = client.post("/api/v1/accounts/work-account/verify")
        restored = client.get("/api/v1/accounts").json()
        rules = client.get("/api/v1/rules").json()

    assert failed.status_code == 424
    assert (failed.json()["code"], failed.json()["params"]) == (
        "account_access_check_failed",
        {"reason": "authentication", "provider": "google"},
    )
    assert [item["authorization_lapsed_at"] is not None for item in lapsed] == [False, True]
    assert passed.json()["rules_resumed"] == 1
    assert [item["authorization_lapsed_at"] for item in restored] == [None, None]
    assert [item["state"] for item in rules] == ["enabled"]


def test_rules_name_their_calendars_as_google_last_listed_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    container, adapters = _installation(
        Settings(tmp_path / "test.db", master_key=CredentialCipher.generate_key())
    )
    store = _account_store(adapters)
    google = _google(adapters)
    account = store.save("Personal", "person@example.test", "{}", provider=ProviderKind.GOOGLE)
    with _units(adapters)() as uow:
        uow.rules.add(
            SyncRule(
                id=SyncRuleId("rule-1"),
                source=endpoint(account.id.value, "family"),
                destination=endpoint(account.id.value, "work"),
            )
        )
        uow.commit()
    listed = Mock(
        return_value=[
            DiscoveredCalendar("family", "Family", access=CalendarAccess.OWNER, primary=False),
            DiscoveredCalendar("work", "Work", access=CalendarAccess.OWNER, primary=False),
        ]
    )
    monkeypatch.setattr(google, "calendars", listed)

    def names(response: Any) -> tuple[object, object]:
        body = response.json()
        rule_body = body[0] if isinstance(body, list) else body
        return (
            rule_body["source"]["calendar_name"],
            rule_body["destination"]["calendar_name"],
        )

    with TestClient(create_app(container)) as client:
        sign_in(client)
        before = names(client.get("/api/v1/rules"))
        discovered = client.get(f"/api/v1/accounts/{account.id.value}/calendars")
        after = names(client.get("/api/v1/rules"))
        # A renamed calendar is renamed; one Google no longer lists keeps its last name.
        listed.return_value = [
            DiscoveredCalendar("family", "Household", access=CalendarAccess.OWNER, primary=False)
        ]
        client.get(f"/api/v1/accounts/{account.id.value}/calendars")
        renamed = names(client.get("/api/v1/rules/rule-1"))

    assert before == (None, None)
    assert [calendar["summary"] for calendar in discovered.json()] == ["Family", "Work"]
    assert after == ("Family", "Work")
    assert renamed == ("Household", "Work")


def test_discovered_calendars_say_whether_rules_can_write_to_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    container, adapters = _installation(
        Settings(tmp_path / "test.db", master_key=CredentialCipher.generate_key())
    )
    store = _account_store(adapters)
    google = _google(adapters)
    account = store.save("Personal", "person@example.test", "{}", provider=ProviderKind.GOOGLE)
    listed = Mock(
        return_value=[
            DiscoveredCalendar("family", "Family", access=CalendarAccess.OWNER, primary=True),
            DiscoveredCalendar(
                "holidays", "Holidays", access=CalendarAccess.FREE_BUSY, primary=False
            ),
        ]
    )
    monkeypatch.setattr(google, "calendars", listed)

    with TestClient(create_app(container)) as client:
        sign_in(client)
        response = client.get(f"/api/v1/accounts/{account.id.value}/calendars")

    assert response.json() == [
        {
            "id": "family",
            "summary": "Family",
            "access_role": "owner",
            "writable": True,
            "primary": True,
        },
        {
            "id": "holidays",
            "summary": "Holidays",
            "access_role": "freeBusyReader",
            "writable": False,
            "primary": False,
        },
    ]


def test_discovered_calendars_report_googles_original_access_role(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every Google access role survives discovery as the exact legacy `access_role` string."""
    container, adapters = _installation(
        Settings(tmp_path / "test.db", master_key=CredentialCipher.generate_key())
    )
    store = _account_store(adapters)
    google = _google(adapters)
    account = store.save("Personal", "person@example.test", "{}", provider=ProviderKind.GOOGLE)
    listed = Mock(
        return_value=[
            discovered_calendar({"id": "owned", "summary": "Owned", "accessRole": "owner"}),
            discovered_calendar({"id": "shared", "summary": "Shared", "accessRole": "writer"}),
            discovered_calendar({"id": "viewed", "summary": "Viewed", "accessRole": "reader"}),
            discovered_calendar({"id": "busy", "summary": "Busy", "accessRole": "freeBusyReader"}),
        ]
    )
    monkeypatch.setattr(google, "calendars", listed)

    with TestClient(create_app(container)) as client:
        sign_in(client)
        response = client.get(f"/api/v1/accounts/{account.id.value}/calendars")

    assert response.json() == [
        {
            "id": "owned",
            "summary": "Owned",
            "access_role": "owner",
            "writable": True,
            "primary": False,
        },
        {
            "id": "shared",
            "summary": "Shared",
            "access_role": "writer",
            "writable": True,
            "primary": False,
        },
        {
            "id": "viewed",
            "summary": "Viewed",
            "access_role": "reader",
            "writable": False,
            "primary": False,
        },
        {
            "id": "busy",
            "summary": "Busy",
            "access_role": "freeBusyReader",
            "writable": False,
            "primary": False,
        },
    ]


def test_a_calendar_listing_the_provider_refuses_asks_to_reauthorize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    container, adapters = _installation(
        Settings(tmp_path / "test.db", master_key=CredentialCipher.generate_key())
    )
    google = _google(adapters)
    _connect_accounts(tmp_path / "test.db", "account-1")
    refused = AccountAccessCheckFailed(
        "Google authorization has expired; reauthorize this account",
        ProviderFailureKind.AUTHENTICATION,
    )
    monkeypatch.setattr(google, "calendars", Mock(side_effect=refused))

    with TestClient(create_app(container)) as client:
        sign_in(client)
        response = client.get("/api/v1/accounts/account-1/calendars")
        accounts = client.get("/api/v1/accounts").json()

    # Not a server error: the account lapses and the answer says to reauthorize it.
    assert response.status_code == 424
    assert response.json()["code"] == "account_access_check_failed"
    assert response.json()["params"] == {"reason": "authentication", "provider": "google"}
    assert [item["authorization_lapsed_at"] is not None for item in accounts] == [True]


@pytest.mark.parametrize(
    ("failure", "expected_status", "expected_code"),
    [
        (ConnectedAccountNotFound("missing account"), 404, "account_not_found"),
        (AccountAccessCheckFailed("provider unavailable"), 424, "account_access_check_failed"),
    ],
)
def test_connected_account_access_failures_are_mapped_to_recovery_statuses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
    expected_status: int,
    expected_code: str,
) -> None:
    container, adapters = _installation(
        Settings(tmp_path / "test.db", master_key=CredentialCipher.generate_key())
    )
    google = _google(adapters)
    _connect_accounts(tmp_path / "test.db", "account-1")
    monkeypatch.setattr(google, "verify_access", Mock(side_effect=failure))
    app = create_app(container)

    with TestClient(app) as client:
        sign_in(client)
        response = client.post("/api/v1/accounts/account-1/verify")

    assert response.status_code == expected_status
    assert response.json()["detail"] == str(failure)
    assert response.json()["code"] == expected_code


def test_google_oauth_callback_exchanges_code_without_forwarding_http_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    container, adapters = _installation(
        Settings(tmp_path / "test.db", master_key=CredentialCipher.generate_key())
    )
    google = _google(adapters)
    account = _account_store(adapters).save(
        "Personal", "person@example.test", "{}", provider=ProviderKind.GOOGLE
    )
    complete = Mock(return_value=AuthorizedAccount(administrator(adapters), account))
    monkeypatch.setattr(google, "complete", complete)
    app = create_app(container)

    with TestClient(app) as client:
        sign_in(client)
        response = client.get(
            "/api/v1/oauth/google/callback?state=synthetic-state&code=synthetic-code",
            follow_redirects=False,
        )

    assert response.status_code == 303
    assert response.headers["location"] == (
        f"/settings/connections?oauth=connected&provider=google&account={account.id.value}&resumed=0"
    )
    # The signed-in User completes only a flow they began.
    complete.assert_called_once_with("synthetic-state", "synthetic-code", administrator(adapters))


def _begin(tmp_path: Path, owner: UserId) -> None:
    """Begin a flow for `owner` under the state the callbacks below return with."""
    SqliteAuthorizationStates(tmp_path / "test.db").store(
        "synthetic-state", owner, ProviderKind.GOOGLE
    )


def _refuse_code_exchange(google: GoogleOAuthService, monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Fail the test if the callback asks Google to exchange the code."""
    flow = Mock(side_effect=AssertionError("the code must not be exchanged"))
    monkeypatch.setattr(google, "_flow", flow)
    return flow


CALLBACK = "/api/v1/oauth/google/callback?state=synthetic-state&code=synthetic-code"
AUTHORIZATION_FAILED = "/settings/connections?oauth=authorization_failed&provider=google"
PERMISSION_REQUIRED = "/settings/connections?oauth=calendar_permission_required&provider=google"


def test_google_oauth_callback_without_a_session_exchanges_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    container, adapters = _installation(
        Settings(tmp_path / "test.db", master_key=CredentialCipher.generate_key())
    )
    google = _google(adapters)
    owner = administrator(adapters)
    _begin(tmp_path, owner)
    flow = _refuse_code_exchange(google, monkeypatch)

    with TestClient(create_app(container)) as client:
        response = client.get(CALLBACK, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == AUTHORIZATION_FAILED
    flow.assert_not_called()
    assert _account_store(adapters).list() == ()


def test_google_oauth_callback_refuses_a_browser_signed_in_as_another_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A User who sends their consent link to someone cannot collect that person's account."""
    database = tmp_path / "test.db"
    container, adapters = _installation(
        Settings(database, master_key=CredentialCipher.generate_key())
    )
    google = _google(adapters)
    victim = administrator(adapters)
    attacker = add_user(database, OTHER_USER, role="user")
    _begin(tmp_path, attacker)
    flow = _refuse_code_exchange(google, monkeypatch)

    with TestClient(create_app(container)) as client:
        sign_in(client)
        response = client.get(CALLBACK, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == AUTHORIZATION_FAILED
    flow.assert_not_called()
    assert adapters.accounts is not None
    assert adapters.accounts(attacker).list() == ()
    assert adapters.accounts(victim).list() == ()
    # The state is used up, so its User cannot finish the flow with the code later.
    assert (
        SqliteAuthorizationStates(tmp_path / "test.db").consume(
            "synthetic-state", ProviderKind.GOOGLE
        )
        is None
    )


def test_google_oauth_callback_refuses_a_disabled_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "test.db"
    container, adapters = _installation(
        Settings(database, master_key=CredentialCipher.generate_key())
    )
    google = _google(adapters)
    administrator(adapters)
    owner = add_user(database, OTHER_USER, role="user")
    _begin(tmp_path, owner)
    session = session_for(database, owner)
    with sqlite3.connect(database) as connection:
        connection.execute("UPDATE users SET state = 'disabled' WHERE id = ?", (owner.value,))
    flow = _refuse_code_exchange(google, monkeypatch)

    with TestClient(create_app(container)) as client:
        client.cookies.set(SESSION_COOKIE, session)
        response = client.get(CALLBACK, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == AUTHORIZATION_FAILED
    flow.assert_not_called()
    assert adapters.accounts is not None
    assert adapters.accounts(owner).list() == ()


def test_reauthorizing_resumes_the_rules_lapsed_authorization_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "test.db"
    container, adapters = _installation(
        Settings(database, master_key=CredentialCipher.generate_key())
    )
    store = _account_store(adapters)
    work = store.save("Work", "work@example.test", "{}", provider=ProviderKind.GOOGLE)
    home = store.save("Home", "home@example.test", "{}", provider=ProviderKind.GOOGLE)
    stopped = replace(
        rule(),
        source=endpoint(home.id.value, "home"),
        destination=endpoint(work.id.value, "work"),
    ).degrade(awaiting_reauthorization=True)
    with _units(adapters, rule_accounts=False)() as uow:
        uow.rules.add(stopped)
        now = datetime.now(UTC)
        uow.accounts.lapse(work.id, attempted_at=now)
        uow.commit()
    # Completing consent saves the new credentials, as Google's callback does.
    reauthorize = Mock(
        side_effect=lambda *_: AuthorizedAccount(
            administrator(adapters),
            store.save("Work", "work@example.test", "{}", provider=ProviderKind.GOOGLE),
        )
    )
    monkeypatch.setattr(_google(adapters), "complete", reauthorize)

    with TestClient(create_app(container)) as client:
        sign_in(client)
        lapsed = client.get("/api/v1/accounts").json()
        response = client.get(
            "/api/v1/oauth/google/callback?state=synthetic-state&code=synthetic-code",
            follow_redirects=False,
        )
        restored = client.get("/api/v1/accounts").json()
        rules = client.get("/api/v1/rules").json()

    assert [item["authorization_lapsed_at"] is not None for item in lapsed] == [False, True]
    assert response.headers["location"].endswith(f"account={work.id.value}&resumed=1")
    assert [item["authorization_lapsed_at"] for item in restored] == [None, None]
    assert [item["state"] for item in rules] == ["enabled"]


def test_reauthorizing_starts_google_consent_with_the_accounts_email(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    container, adapters = _installation(
        Settings(tmp_path / "test.db", master_key=CredentialCipher.generate_key())
    )
    account = _account_store(adapters).save(
        "Work", "work@example.test", "{}", provider=ProviderKind.GOOGLE
    )
    authorization_url = Mock(return_value="https://accounts.example.test/consent")
    monkeypatch.setattr(_google(adapters), "authorization_url", authorization_url)

    with TestClient(create_app(container)) as client:
        sign_in(client)
        hinted = client.get(
            f"/api/v1/oauth/google/start?account={account.id.value}", follow_redirects=False
        )
        unknown = client.get("/api/v1/oauth/google/start?account=missing", follow_redirects=False)
        new = client.get("/api/v1/oauth/google/start", follow_redirects=False)

    assert [r.status_code for r in (hinted, unknown, new)] == [302, 302, 302]
    # Consent connects the account for the signed-in User.
    user = administrator(adapters)
    assert [call.args for call in authorization_url.call_args_list] == [
        (user, "work@example.test"),
        (user, None),
        (user, None),
    ]


def test_google_oauth_denial_returns_to_settings_and_consumes_state(tmp_path: Path) -> None:
    container, adapters = _installation(
        Settings(tmp_path / "test.db", master_key=CredentialCipher.generate_key())
    )
    _begin(tmp_path, administrator(adapters))
    app = create_app(container)

    with TestClient(app) as client:
        sign_in(client)
        response = client.get(
            "/api/v1/oauth/google/callback?state=synthetic-state&error=access_denied",
            follow_redirects=False,
        )
        repeated = client.get(
            "/api/v1/oauth/google/callback?state=synthetic-state&error=access_denied",
            follow_redirects=False,
        )

    assert response.status_code == 303
    assert (
        response.headers["location"]
        == "/settings/connections?oauth=calendar_permission_required&provider=google"
    )
    assert repeated.status_code == 400


def test_google_oauth_non_permission_error_returns_to_settings(tmp_path: Path) -> None:
    container, adapters = _installation(
        Settings(tmp_path / "test.db", master_key=CredentialCipher.generate_key())
    )
    _begin(tmp_path, administrator(adapters))
    app = create_app(container)

    with TestClient(app) as client:
        sign_in(client)
        response = client.get(
            "/api/v1/oauth/google/callback?state=synthetic-state&error=temporarily_unavailable",
            follow_redirects=False,
        )

    assert response.status_code == 303
    assert (
        response.headers["location"]
        == "/settings/connections?oauth=authorization_failed&provider=google"
    )


def test_google_oauth_callback_requires_an_authorization_result(tmp_path: Path) -> None:
    container = build_container(
        Settings(tmp_path / "test.db", master_key=CredentialCipher.generate_key())
    )
    app = create_app(container)

    with TestClient(app) as client:
        sign_in(client)
        response = client.get(
            "/api/v1/oauth/google/callback?state=synthetic-state",
            follow_redirects=False,
        )

    assert response.status_code == 400
    assert "authorization result" in response.json()["detail"]
    assert response.json()["code"] == "oauth_result_missing"


def test_google_oauth_missing_calendar_permission_returns_to_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    container, adapters = _installation(
        Settings(tmp_path / "test.db", master_key=CredentialCipher.generate_key())
    )
    google = _google(adapters)
    complete = Mock(side_effect=CalendarPermissionRequired("permission required"))
    monkeypatch.setattr(google, "complete", complete)
    app = create_app(container)

    with TestClient(app) as client:
        sign_in(client)
        response = client.get(
            "/api/v1/oauth/google/callback?state=synthetic-state&code=synthetic-code",
            follow_redirects=False,
        )

    assert response.status_code == 303
    assert (
        response.headers["location"]
        == "/settings/connections?oauth=calendar_permission_required&provider=google"
    )
    complete.assert_called_once_with("synthetic-state", "synthetic-code", administrator(adapters))


def test_google_oauth_completion_failure_returns_to_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    container, adapters = _installation(
        Settings(tmp_path / "test.db", master_key=CredentialCipher.generate_key())
    )
    google = _google(adapters)
    complete = Mock(side_effect=AuthorizationFailed("token exchange failed"))
    monkeypatch.setattr(google, "complete", complete)
    app = create_app(container)

    with TestClient(app) as client:
        sign_in(client)
        response = client.get(
            "/api/v1/oauth/google/callback?state=synthetic-state&code=synthetic-code",
            follow_redirects=False,
        )

    assert response.status_code == 303
    assert (
        response.headers["location"]
        == "/settings/connections?oauth=authorization_failed&provider=google"
    )
    complete.assert_called_once_with("synthetic-state", "synthetic-code", administrator(adapters))


def test_frontend_fallback_cannot_serve_files_outside_static_root(tmp_path: Path) -> None:
    app = create_app(build_container(Settings(tmp_path / "test.db")))

    with TestClient(app) as client:
        response = client.get("/%2e%2e/app.py")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "Calendar Ghost" in response.text
    assert "from __future__ import annotations" not in response.text


@pytest.mark.parametrize(
    "path",
    [
        "/overview",
        "/rules",
        "/rules/rule-1",
        "/activity",
        "/settings",
        "/settings/connections",
        "/settings/account",
        "/settings/administration",
        "/people",
        "/people/invitations",
        "/people/plans",
    ],
)
def test_frontend_fallback_serves_each_application_section(tmp_path: Path, path: str) -> None:
    app = create_app(build_container(Settings(tmp_path / "test.db")))

    with TestClient(app) as client:
        response = client.get(path)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "Calendar Ghost" in response.text


def test_openapi_title_is_the_product_name(tmp_path: Path) -> None:
    app = create_app(build_container(Settings(tmp_path / "test.db")))

    with TestClient(app) as client:
        response = client.get("/api/openapi.json")

    assert response.status_code == 200
    assert response.json()["info"]["title"] == "Calendar Ghost"


def test_backend_version_matches_the_web_package_version() -> None:
    package_json = Path(__file__).resolve().parents[2] / "web" / "package.json"
    web_version = json.loads(package_json.read_text())["version"]

    assert __version__ == web_version


def test_woff2_assets_are_served_with_the_font_woff2_media_type(tmp_path: Path) -> None:
    static_root = Path(__file__).resolve().parents[2] / "src/calendar_sync/interfaces/api/static"
    woff2_files = sorted((static_root / "assets").glob("*.woff2"))
    assert woff2_files, "expected at least one built .woff2 asset to check"

    app = create_app(build_container(Settings(tmp_path / "test.db")))

    with TestClient(app) as client:
        response = client.get(f"/assets/{woff2_files[0].name}")

    assert response.status_code == 200
    assert response.headers["content-type"] == "font/woff2"


def test_enabled_rule_can_be_paused_through_api(tmp_path: Path) -> None:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    with _units(adapters)() as uow:
        uow.rules.add(rule())
        uow.commit()
    app = create_app(container)

    with TestClient(app) as client:
        sign_in(client)
        paused = client.post("/api/v1/rules/rule-1/pause")
        repeated = client.post("/api/v1/rules/rule-1/pause")

    assert paused.status_code == 200
    assert paused.json()["state"] == "paused"
    assert repeated.status_code == 409


PASSWORD = {"password": "correct horse battery staple"}


def _reconcile_now(container: Container) -> ReconcileNow:
    reconcile_now = _services(container).reconcile_now
    assert reconcile_now is not None
    return reconcile_now


def _installation(settings: Settings, **substitutes: Any) -> tuple[Container, Adapters]:
    """The container under test, and the adapters it was composed from to arrange state.

    The scheduler never runs, so no test reaches Google in the background.
    """
    adapters = replace(build_adapters(settings), **substitutes)
    return replace(compose(settings, adapters), scheduler=None), adapters


def _services(container: Container) -> UserServices:
    """The first User's use cases, as their requests reach them."""
    identity = container.identity
    if identity.users.count() == 0:
        identity.set_up.execute(ADMIN_EMAIL, ADMIN_PASSWORD)
    return container.for_user(identity.users.list()[0].id)


def _with_services(container: Container, **changes: Any) -> Container:
    """`container`, with some of every User's use cases replaced."""
    return replace(
        container, user_services=lambda user: replace(container.user_services(user), **changes)
    )


def _units(adapters: Adapters, *accounts: str, rule_accounts: bool = True) -> UnitOfWorkFactory:
    """The first User's units of work, to arrange what that User's requests then read, with
    `accounts` recorded, and unless told otherwise the accounts `rule()` uses."""
    user = administrator(adapters)
    factory = adapters.unit_of_work.__self__  # type: ignore[attr-defined]
    assert isinstance(factory, SqliteUnitOfWorkFactory)
    for account in (*(RULE_ACCOUNTS if rule_accounts else ()), *accounts):
        add_account(factory.database_path, account, user)
    return adapters.unit_of_work(user)


def _ticking(container: Container, adapters: Adapters) -> Container:
    """`container`, but its Installation Status verdict reads a scheduler that just ran a pass.

    Without a master key, `compose` never builds a scheduler, so an installation with an enabled
    rule reads "stalled": correct for that case, but this helper is for tests about something
    else entirely (a stopped rule, a block), which should not be masked by "stalled".
    """
    return _with_services(
        container,
        get_installation_status=GetInstallationStatus(
            _services(container).list_sync_rules,
            adapters.operations(administrator(adapters)),
            adapters.clock,
            RecentSchedulerHeartbeat(adapters.clock),
        ),
    )


def _client_with_rule(tmp_path: Path, state: SyncRuleState = SyncRuleState.ENABLED) -> TestClient:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    _connect_accounts(tmp_path / "test.db", "personal-account", "work-account")
    with _units(adapters)() as uow:
        uow.rules.add(rule(state=state))
        uow.commit()
    return TestClient(create_app(container))


def _connect_accounts(database: Path, *account_ids: str) -> None:
    """The first User's Connected Account records, without credentials, for rules that name
    them."""
    first_user(database)
    with sqlite3.connect(database) as connection:
        connection.executemany(
            """
            INSERT INTO connected_accounts (
                id, provider, display_name, email, encrypted_credentials,
                state, created_at, updated_at, user_id
            ) VALUES (?, 'google', ?, ?, x'00', 'connected', '2026-09-01', '2026-09-01',
                (SELECT id FROM users ORDER BY rowid LIMIT 1))
            """,
            [(account, account, f"{account}@example.test") for account in account_ids],
        )


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/v1/rules/rule-1"),
        ("PATCH", "/api/v1/rules/rule-1"),
        ("DELETE", "/api/v1/rules/rule-1?projections=detach"),
        ("POST", "/api/v1/rules/rule-1/replace"),
    ],
)
def test_rule_management_routes_require_an_administrator(
    tmp_path: Path, method: str, path: str
) -> None:
    with _client_with_rule(tmp_path) as client:
        assert client.request(method, path, json={}).status_code == 401
        assert client.get("/api/v1/rules").status_code == 401


def test_rule_details_include_policy_state_mapping_count_and_outcomes(tmp_path: Path) -> None:
    with _client_with_rule(tmp_path) as client:
        sign_in(client)
        details = client.get("/api/v1/rules/rule-1")
        missing = client.get("/api/v1/rules/missing")

    assert details.status_code == 200
    assert details.json()["initial_lookback_days"] == 30
    assert details.json()["mapping_count"] == 0
    assert details.json()["reprojection_required"] is False
    assert details.json()["last_sync"] is None
    assert details.json()["last_reconciliation"] is None
    assert missing.status_code == 404
    assert missing.json()["code"] == "rule_not_found"


RESPONSES = {
    "tentative_events": "mark",
    "unanswered_invitations": "as_tentative",
    "sync_birthdays": False,
}
POLICY = {"privacy_policy": "busy_only", "sync_all_day_events": True, **RESPONSES}


def test_policy_edit_pauses_rule_and_blocks_enable_until_previewed(tmp_path: Path) -> None:
    with _client_with_rule(tmp_path) as client:
        sign_in(client)
        edited = client.patch(
            "/api/v1/rules/rule-1",
            json={
                "privacy_policy": "copy_details",
                "sync_all_day_events": True,
                "tentative_events": "skip",
                "unanswered_invitations": "wait",
                "sync_birthdays": True,
                "include_guest_list": True,
            },
        )
        enable = client.post("/api/v1/rules/rule-1/enable")
        unknown = client.patch(
            "/api/v1/rules/rule-1",
            json={"privacy_policy": "everything", "sync_all_day_events": True, **RESPONSES},
        )
        unknown_response = client.patch(
            "/api/v1/rules/rule-1",
            json={**POLICY, "tentative_events": "sometimes"},
        )
        omitted_responses = client.patch(
            "/api/v1/rules/rule-1",
            json={"privacy_policy": "busy_only", "sync_all_day_events": True},
        )
        missing = client.patch("/api/v1/rules/missing", json=POLICY)

    assert edited.status_code == 200
    assert edited.json()["state"] == "paused"
    assert edited.json()["privacy_policy"] == "copy_details"
    assert edited.json()["tentative_events"] == "skip"
    assert edited.json()["unanswered_invitations"] == "wait"
    assert edited.json()["sync_birthdays"] is True
    assert edited.json()["include_guest_list"] is True
    assert edited.json()["reprojection_required"] is True
    assert enable.status_code == 409
    assert enable.json()["code"] == "invalid_state_transition"
    assert unknown.status_code == 422
    assert unknown_response.status_code == 422
    # Omitting a choice must not quietly reset it to the default.
    assert omitted_responses.status_code == 422
    assert missing.status_code == 404
    assert missing.json()["code"] == "rule_not_found"


def test_policy_edit_is_rejected_while_removal_is_incomplete(tmp_path: Path) -> None:
    with _client_with_rule(tmp_path, SyncRuleState.REMOVING) as client:
        sign_in(client)
        response = client.patch(
            "/api/v1/rules/rule-1", json={**POLICY, "privacy_policy": "copy_details"}
        )

    assert response.status_code == 409


def test_rule_removal_requires_an_explicit_choice_and_detach_removes_the_rule(
    tmp_path: Path,
) -> None:
    with _client_with_rule(tmp_path) as client:
        sign_in(client)
        unspecified = client.delete("/api/v1/rules/rule-1")
        invalid = client.delete("/api/v1/rules/rule-1?projections=everything")
        delete_without_google = client.delete("/api/v1/rules/rule-1?projections=delete")
        detached = client.delete("/api/v1/rules/rule-1?projections=detach")
        after = client.get("/api/v1/rules/rule-1")
        missing = client.delete("/api/v1/rules/rule-1?projections=detach")

    assert unspecified.status_code == 422
    assert invalid.status_code == 422
    assert delete_without_google.status_code == 503
    assert delete_without_google.json()["code"] == "removal_requires_provider"
    assert detached.status_code == 200
    assert detached.json() == {"deleted": 0, "detached": 0, "conflicts": 0}
    assert after.status_code == 404
    assert after.json()["code"] == "rule_not_found"
    assert missing.status_code == 404
    assert missing.json()["code"] == "rule_not_found"


def test_delete_removal_is_blocked_for_a_disconnected_destination(tmp_path: Path) -> None:
    container, adapters = _installation(
        Settings(tmp_path / "test.db", master_key=CredentialCipher.generate_key())
    )
    store = _account_store(adapters)
    account = store.save(
        "Work",
        "work@example.test",
        '{"refresh_token":"synthetic-secret"}',
        provider=ProviderKind.GOOGLE,
    )
    store.disconnect(account.id)
    with _units(adapters, "personal")() as uow:
        uow.rules.add(
            SyncRule(
                SyncRuleId("rule-1"),
                endpoint("personal", "personal-calendar"),
                endpoint(account.id.value, "work-calendar"),
                state=SyncRuleState.PAUSED,
            )
        )
        uow.commit()

    with TestClient(create_app(container)) as client:
        sign_in(client)
        blocked = client.delete("/api/v1/rules/rule-1?projections=delete")
        state = client.get("/api/v1/rules/rule-1").json()["state"]

    assert blocked.status_code == 409
    assert state == "paused"


def test_rule_removal_reports_an_interrupted_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failure = ProviderFailure(ProviderFailureKind.RATE_LIMIT, "429", provider=ProviderKind.GOOGLE)

    def interrupted(
        self: RemoveSyncRule, rule_id: SyncRuleId, handling: ProjectionHandling
    ) -> None:
        raise RemovalInterrupted(2, 3, failure)

    monkeypatch.setattr(RemoveSyncRule, "execute", interrupted)

    with _client_with_rule(tmp_path) as client:
        sign_in(client)
        response = client.delete("/api/v1/rules/rule-1?projections=delete")

    assert response.status_code == 424
    body = response.json()
    assert body["code"] == "removal_interrupted"
    assert body["params"] == {
        "processed": 2,
        "remaining": 3,
        "total": 5,
        "provider": "google",
        "kind": "rate_limit",
    }


def test_replacement_creates_a_new_draft_and_rejects_invalid_calendars(tmp_path: Path) -> None:
    unchanged = {
        "source": {"connected_account_id": "personal-account", "calendar_id": "personal-calendar"},
        "destination": {"connected_account_id": "work-account", "calendar_id": "work-calendar"},
        "projections": "detach",
    }
    same_endpoint = {**unchanged, "destination": unchanged["source"]}
    changed = {
        **unchanged,
        "destination": {"connected_account_id": "work-account", "calendar_id": "team-calendar"},
    }
    with _client_with_rule(tmp_path) as client:
        sign_in(client)
        rejected = client.post("/api/v1/rules/rule-1/replace", json=unchanged)
        invalid = client.post("/api/v1/rules/rule-1/replace", json=same_endpoint)
        replaced = client.post("/api/v1/rules/rule-1/replace", json=changed)
        rules = client.get("/api/v1/rules").json()

    assert rejected.status_code == 422
    assert invalid.status_code == 422
    assert replaced.status_code == 201
    assert replaced.json()["rule"]["state"] == "draft"
    assert replaced.json()["rule"]["destination"]["calendar_id"] == "team-calendar"
    assert replaced.json()["detached"] == 0
    assert [item["id"] for item in rules] == [replaced.json()["rule"]["id"]]


def test_sync_and_reconcile_now_report_a_rule_that_is_not_enabled(tmp_path: Path) -> None:
    container, adapters = _installation(
        Settings(tmp_path / "test.db", master_key=CredentialCipher.generate_key())
    )
    with _units(adapters)() as uow:
        uow.rules.add(rule(state=SyncRuleState.PAUSED))
        uow.commit()

    with TestClient(create_app(container)) as client:
        sign_in(client)
        synced = client.post("/api/v1/rules/rule-1/sync")
        reconciled = client.post("/api/v1/rules/rule-1/reconcile")

    assert synced.status_code == 409
    assert reconciled.status_code == 409


def test_sync_and_reconcile_now_answer_a_failed_run_as_the_providers_failure(
    tmp_path: Path,
) -> None:
    container, adapters = _installation(
        Settings(tmp_path / "test.db", master_key=CredentialCipher.generate_key())
    )
    with _units(adapters)() as uow:
        uow.rules.add(rule(state=SyncRuleState.ENABLED))
        uow.commit()
    failure = ProviderFailure(
        ProviderFailureKind.TEMPORARY, "Outlook did not list the exceptions of a series"
    )

    def failed_run(
        rule_id: SyncRuleId, *, full: bool = False, work: object = None, origin: object = None
    ) -> None:
        raise failure

    container = _failing_now(container, failed_run)

    with TestClient(create_app(container)) as client:
        sign_in(client)
        synced = client.post("/api/v1/rules/rule-1/sync")
        reconciled = client.post("/api/v1/rules/rule-1/reconcile")

    for answer in (synced, reconciled):
        assert answer.status_code == 424
        assert answer.json()["code"] == "provider_failed"
        assert answer.json()["params"]["kind"] == "temporary"


@pytest.mark.parametrize("command", ["sync", "reconcile"])
def test_sync_and_reconcile_now_lapse_an_account_the_provider_refused(
    tmp_path: Path, command: str
) -> None:
    # Any request the provider refuses for authentication lapses the account and stops its rules
    # at once, as preview and the scheduler do, not at the next scheduled pass (ADR 0027).
    database = tmp_path / "test.db"
    container, adapters = _installation(
        Settings(database, master_key=CredentialCipher.generate_key())
    )
    _connect_accounts(database, "personal-account", "work-account")
    with _units(adapters)() as uow:
        uow.rules.add(rule(state=SyncRuleState.ENABLED))
        uow.commit()
    failure = ProviderFailure(
        ProviderFailureKind.AUTHENTICATION,
        "Microsoft refused the token request: invalid_grant",
        account_id=ConnectedAccountId("work-account"),
        # As the adapter records it: the refused request began after the account connected.
        attempted_at=datetime.now(UTC),
    )

    def failed_run(
        rule_id: SyncRuleId, *, full: bool = False, work: object = None, origin: object = None
    ) -> None:
        raise failure

    container = _failing_now(container, failed_run)

    with TestClient(create_app(container)) as client:
        sign_in(client)
        answer = client.post(f"/api/v1/rules/rule-1/{command}")
        accounts = {item["id"]: item for item in client.get("/api/v1/accounts").json()}
        rules = client.get("/api/v1/rules").json()

    assert answer.status_code == 424
    assert accounts["work-account"]["authorization_lapsed_at"] is not None
    assert accounts["personal-account"]["authorization_lapsed_at"] is None
    assert [item["state"] for item in rules] == ["degraded"]


def _failing_now(container: Container, failed_run: object) -> Container:
    """The container whose Sync Now and Reconcile Now runs fail as `failed_run` does."""
    services = _services(container)
    assert services.sync_now is not None
    return _with_services(
        container,
        sync_now=replace(
            services.sync_now, synchronize=cast(ExecuteSyncRule, Mock(execute=failed_run))
        ),
        reconcile_now=replace(
            _reconcile_now(container),
            synchronize=cast(ExecuteSyncRule, _sync_stand_in(failed_run)),
        ),
    )


def _sync_stand_in(execute: object) -> Mock:
    """A full pass for Reconcile Now, with the locks and clock it reports its work through."""
    return Mock(execute=execute, locks=RuleLocks(), clock=FixedClock())


def test_reconcile_now_counts_as_the_daily_check_for_blocked_events(tmp_path: Path) -> None:
    container, adapters = _installation(
        Settings(tmp_path / "test.db", master_key=CredentialCipher.generate_key())
    )
    with _units(adapters)() as uow:
        uow.rules.add(rule(state=SyncRuleState.ENABLED))
        uow.commit()
    _append_audit(adapters, _audit("conflict", "destination_occurrence_missing", run_id="run-1"))

    def full_pass(
        rule_id: SyncRuleId, *, full: bool = False, work: object = None, origin: object = None
    ) -> SyncRunResult:
        assert full
        # The pass decides the blocked event again and finds it still blocked.
        _append_audit(
            adapters, _audit("conflict", "destination_occurrence_missing", run_id="run-2")
        )
        return SyncRunResult(rule_id, conflicts=1, run_id="run-2", listed_in_full=True)

    container = _with_services(
        container,
        reconcile_now=replace(
            _reconcile_now(container),
            synchronize=cast(ExecuteSyncRule, _sync_stand_in(full_pass)),
            reconcile=cast(
                ReconcileSyncRule,
                Mock(execute=Mock(return_value=ReconciliationReport(SyncRuleId("rule-1"), 0, ()))),
            ),
        ),
    )

    with TestClient(create_app(container)) as client:
        sign_in(client)
        assert client.post("/api/v1/rules/rule-1/reconcile").status_code == 200
        incidents = client.get("/api/v1/incidents").json()

    assert [(item["rule_id"], item["state"]) for item in incidents] == [("rule-1", "open")]
    assert incidents[0]["summary"].startswith("1 event could not be synced")


def test_reconcile_now_reports_conflicts_apart_from_drift_and_lists_them_as_blocked(
    tmp_path: Path,
) -> None:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    with _units(adapters)() as uow:
        uow.rules.add(rule(state=SyncRuleState.ENABLED))
        uow.commit()
    calendars = FakeCalendars()
    calendars.put(event())
    fingerprinter = ProjectionFingerprinter()
    synchronize = ExecuteSyncRule(
        _units(adapters),
        calendars,
        SyncDecisionService(EventProjector(), fingerprinter),
        fingerprinter,
        FixedClock(),
        UuidRunIdGenerator(),
        locks=adapters.locks,
    )
    synchronize.execute(rule().id)
    # The source is gone for good, so the full pass blocks its projection; the check that
    # follows finds an unmapped projection only it can see.
    del calendars.events[event().reference]
    calendars.put(
        replace(
            event("orphan", calendar=rule().destination),
            managed_origin=ManagedOrigin(rule().id, EventRef(rule().source, EventId("gone"))),
        )
    )
    reconcile = ReconcileSyncRule(
        _units(adapters),
        calendars,
        EventProjector(),
        ReconciliationService(fingerprinter),
        FixedClock(),
        UuidRunIdGenerator(),
        locks=adapters.locks,
    )
    container = _with_services(container, reconcile_now=ReconcileNow(synchronize, reconcile))

    with TestClient(create_app(container)) as client:
        sign_in(client)
        body = client.post("/api/v1/rules/rule-1/reconcile").json()
        blocked = client.get(
            "/api/v1/audit-entries", params={"category": "blocked", "rule_id": "rule-1"}
        ).json()
        outcome = client.get("/api/v1/rules/rule-1").json()["last_reconciliation"]

    assert body == {
        "rule_id": "rule-1",
        "created": 0,
        "updated": 0,
        "deleted": 0,
        "ignored": 0,
        "conflicts": 1,
        "consistent": False,
        "checked_mappings": 1,
        "drift": [],
        "reconciliation_conflicts": [
            {"reason": "projection_unmapped", "detail": "managed provider event has no mapping"}
        ],
    }
    assert sorted((entry["reason"], entry["source_event_id"]) for entry in blocked) == [
        ("projection_unmapped", "gone"),
        ("source_unverifiable", "source-event"),
    ]
    assert len({entry["run_id"] for entry in blocked}) == 1
    assert (outcome["drift"], outcome["conflicts"]) == (0, 1)


@pytest.mark.parametrize("failing", ["audit_floor", "record_full_pass"])
def test_reconcile_now_is_not_aborted_by_block_health_bookkeeping(
    tmp_path: Path, failing: str
) -> None:
    container, adapters = _installation(
        Settings(tmp_path / "test.db", master_key=CredentialCipher.generate_key())
    )
    with _units(adapters)() as uow:
        uow.rules.add(rule(state=SyncRuleState.ENABLED))
        uow.commit()
    execute = Mock(return_value=SyncRunResult(SyncRuleId("rule-1"), run_id="run-1"))
    reconcile = Mock(return_value=ReconciliationReport(SyncRuleId("rule-1"), 0, ()))
    health = Mock(audit_floor=Mock(return_value=0), record_full_pass=Mock())
    getattr(health, failing).side_effect = sqlite3.OperationalError("database is locked")
    container = _with_services(
        container,
        reconcile_now=ReconcileNow(
            cast(ExecuteSyncRule, _sync_stand_in(execute)),
            cast(ReconcileSyncRule, Mock(execute=reconcile)),
            health,
        ),
    )

    with TestClient(create_app(container)) as client:
        sign_in(client)
        response = client.post("/api/v1/rules/rule-1/reconcile")

    # Incident bookkeeping is best-effort; the requested sync and reconciliation still run.
    assert response.status_code == 200
    assert execute.call_count == 1
    assert reconcile.call_count == 1


def test_reconcile_now_records_the_full_pass_even_when_reconciliation_fails(
    tmp_path: Path,
) -> None:
    container, adapters = _installation(
        Settings(tmp_path / "test.db", master_key=CredentialCipher.generate_key())
    )
    with _units(adapters)() as uow:
        uow.rules.add(rule(state=SyncRuleState.ENABLED))
        uow.commit()
    _append_audit(adapters, _audit("conflict", "destination_occurrence_missing", run_id="run-1"))

    def full_pass(
        rule_id: SyncRuleId, *, full: bool = False, work: object = None, origin: object = None
    ) -> SyncRunResult:
        _append_audit(
            adapters, _audit("conflict", "destination_occurrence_missing", run_id="run-2")
        )
        return SyncRunResult(rule_id, conflicts=1, run_id="run-2", listed_in_full=True)

    failure = ProviderFailure(ProviderFailureKind.TEMPORARY, "synthetic outage")
    container = _with_services(
        container,
        reconcile_now=replace(
            _reconcile_now(container),
            synchronize=cast(ExecuteSyncRule, _sync_stand_in(full_pass)),
            reconcile=cast(ReconcileSyncRule, Mock(execute=Mock(side_effect=failure))),
        ),
    )

    with TestClient(create_app(container)) as client:
        sign_in(client)
        # The provider's failure is answered as such, never as a server error.
        assert client.post("/api/v1/rules/rule-1/reconcile").status_code == 424
        incidents = client.get("/api/v1/incidents").json()

    assert [(item["rule_id"], item["state"]) for item in incidents] == [("rule-1", "open")]


def test_dashboard_and_rule_list_report_the_latest_successful_sync(tmp_path: Path) -> None:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    with _units(adapters)() as uow:
        uow.rules.add(rule(state=SyncRuleState.ENABLED))
        uow.rules.add(
            SyncRule(
                id=SyncRuleId("rule-2"),
                source=endpoint("personal-account", "second-calendar"),
                destination=endpoint("work-account", "second-destination"),
                state=SyncRuleState.ENABLED,
            )
        )
        uow.run_outcomes.record(
            RuleRunOutcome(
                SyncRuleId("rule-1"),
                RunKind.SYNC,
                datetime(2026, 9, 28, 9, 0, tzinfo=UTC),
                succeeded=True,
                created=2,
            )
        )
        uow.run_outcomes.record(
            RuleRunOutcome(
                SyncRuleId("rule-2"),
                RunKind.SYNC,
                datetime(2026, 9, 28, 10, 0, tzinfo=UTC),
                succeeded=False,
                failure_kind=ProviderFailureKind.RATE_LIMIT,
                failure_provider=ProviderKind.OUTLOOK,
            )
        )
        uow.commit()

    with TestClient(create_app(_ticking(container, adapters))) as client:
        sign_in(client)
        dashboard = client.get("/api/v1/dashboard").json()
        rules = {item["id"]: item for item in client.get("/api/v1/rules").json()}

    # A failed run is not evidence that calendars are current.
    assert dashboard["last_synced_at"] == "2026-09-28T09:00:00+00:00"
    assert rules["rule-1"]["last_sync"]["last_succeeded_at"] == "2026-09-28T09:00:00+00:00"
    assert rules["rule-2"]["last_sync"]["last_succeeded_at"] is None
    assert dashboard["enabled_rules"] == 2
    # A failed run alone does not need attention.
    assert dashboard["status"] == "healthy"
    assert dashboard["needs_attention"] is False
    assert rules["rule-1"]["last_sync"]["created"] == 2
    assert rules["rule-2"]["last_sync"]["failure_kind"] == "rate_limit"
    assert rules["rule-2"]["last_sync"]["failure_provider"] == "outlook"
    assert rules["rule-1"]["last_sync"]["failure_provider"] is None


def test_rules_report_work_running_for_them_so_a_reloaded_page_can_show_it(
    tmp_path: Path,
) -> None:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    with _units(adapters)() as uow:
        uow.rules.add(rule(state=SyncRuleState.REMOVING))
        uow.commit()
    started = datetime(2026, 9, 29, 9, 0, tzinfo=UTC)
    work = RuleWork(RuleWorkKind.REMOVAL, started, ProjectionHandling.DELETE, total=4, done=1)

    with TestClient(create_app(container)) as client:
        sign_in(client)
        with adapters.locks.working(SyncRuleId("rule-1"), work):
            (listed,) = client.get("/api/v1/rules").json()
            detail = client.get("/api/v1/rules/rule-1").json()
        (finished,) = client.get("/api/v1/rules").json()

    expected = {
        "kind": "removal",
        "started_at": "2026-09-29T09:00:00+00:00",
        "handling": "delete",
        "total": 4,
        "done": 1,
        "stage": None,
    }
    assert listed["running"] == expected
    assert detail["running"] == expected
    assert finished["running"] is None


def test_last_successful_sync_survives_a_later_failure(tmp_path: Path) -> None:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    with _units(adapters)() as uow:
        uow.rules.add(rule(state=SyncRuleState.ENABLED))
        succeeded = RuleRunOutcome(
            SyncRuleId("rule-1"), RunKind.SYNC, datetime(2026, 9, 28, 9, 0, tzinfo=UTC), True
        )
        uow.run_outcomes.record(succeeded)
        uow.run_outcomes.record(
            replace(
                succeeded,
                completed_at=datetime(2026, 9, 28, 10, 0, tzinfo=UTC),
                succeeded=False,
                failure_kind=ProviderFailureKind.RATE_LIMIT,
            )
        )
        uow.commit()

    with TestClient(create_app(container)) as client:
        sign_in(client)
        dashboard = client.get("/api/v1/dashboard").json()
        (listed,) = client.get("/api/v1/rules").json()

    assert dashboard["last_synced_at"] == "2026-09-28T09:00:00+00:00"
    assert listed["last_sync"]["succeeded"] is False
    assert listed["last_sync"]["last_succeeded_at"] == "2026-09-28T09:00:00+00:00"


def test_activity_searches_recorded_event_titles(tmp_path: Path) -> None:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    _append_audit(
        adapters,
        _audit(
            "create",
            "source_created",
            source_event_id="a",
            event=RecordedEvent.of(event(title="Dentist")),
        ),
        _audit(
            "create",
            "source_created",
            source_event_id="b",
            event=RecordedEvent.of(event(title="Team lunch")),
        ),
        _audit(
            "create",
            "source_created",
            source_event_id="c",
            event=RecordedEvent.of(event(title="100% focus")),
        ),
        _audit("update", "source_changed", source_event_id="d"),
        _audit(
            "create",
            "source_created",
            source_event_id="e",
            event=RecordedEvent.of(event(title="Reunión")),
        ),
    )

    with TestClient(create_app(container)) as client:
        sign_in(client)

        def found(query: str) -> list[str | None]:
            entries = client.get("/api/v1/audit-entries", params={"q": query}).json()
            return [entry["source_event_id"] for entry in entries]

        assert found("DENT") == ["a"]
        assert found("reunion") == found("REUNIÓN") == ["e"]
        assert found(" lunch ") == ["b"]
        # Wildcards are literal text, so they never match every title.
        assert found("%") == ["c"]
        assert found("_") == []
        assert found("  ") == ["e", "d", "c", "b", "a"]
        too_long = client.get("/api/v1/audit-entries", params={"q": "x" * 201})

    assert too_long.status_code == 422


def test_recent_changes_list_each_written_event_newest_first(tmp_path: Path) -> None:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    dentist = RecordedEvent.of(event(title="Dentist"))
    _append_audit(
        adapters,
        _audit("create", "source_created", run_id="run-1", event=dentist),
        _audit("ignore", "projection_current", run_id="run-2", event=dentist),
        _audit("update", "source_changed", run_id="run-3", source_event_id="b"),
        _audit("conflict", "mapping_inconsistent", run_id="run-4", source_event_id="c"),
        _audit("delete", "source_cancelled", run_id="run-5", source_event_id="d"),
    )

    with TestClient(create_app(container)) as client:
        assert client.get("/api/v1/recent-changes").status_code == 401
        sign_in(client)
        changes = client.get("/api/v1/recent-changes").json()
        limited = client.get("/api/v1/recent-changes", params={"limit": 1}).json()

    # No-change checks are quiet and blocks belong to the health strip, so neither is listed.
    assert [change["entry"]["reason"] for change in changes] == [
        "source_cancelled",
        "source_changed",
        "source_created",
    ]
    assert changes[2]["entry"]["event"]["title"] == "Dentist"
    assert [(change["repeats"], change["first_occurred_at"]) for change in changes] == [
        (1, "2026-09-28T15:18:00+00:00")
    ] * 3
    assert [change["entry"]["reason"] for change in limited] == ["source_cancelled"]


def test_recent_changes_collapse_an_identical_repeated_write(tmp_path: Path) -> None:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    weekly = RecordedEvent.of(
        replace(event(title="Stand-up"), recurrence=Recurrence(("RRULE:FREQ=WEEKLY",)))
    )
    moved = event(title="Stand-up")
    assert isinstance(moved.time, TimedInterval)
    moved = replace(
        moved,
        time=TimedInterval(
            moved.time.starts_at + timedelta(hours=1), moved.time.ends_at + timedelta(hours=1)
        ),
    )
    _append_audit(
        adapters,
        *(
            _audit("create", "projection_missing", run_id=f"loop-{index}", event=weekly)
            for index in range(3)
        ),
        _audit("update", "source_changed", run_id="edit-1", source_event_id="other"),
        # Two edits of the same event are changes of their own, even when their summaries match.
        _audit("update", "source_changed", run_id="edit-0", source_event_id="other"),
        _audit(
            "update",
            "source_changed",
            run_id="edit-2",
            source_event_id="other",
            event=RecordedEvent.of(moved),
        ),
    )
    with sqlite3.connect(tmp_path / "test.db") as connection:
        connection.execute(
            "UPDATE audit_entries SET occurred_at = '2026-09-29T14:00:00+00:00' WHERE id = 1"
        )

    with TestClient(create_app(container)) as client:
        sign_in(client)
        changes = client.get("/api/v1/recent-changes").json()

    assert [
        (change["entry"]["id"], change["repeats"], change["first_occurred_at"])
        for change in changes
    ] == [
        (6, 1, "2026-09-28T15:18:00+00:00"),
        (5, 1, "2026-09-28T15:18:00+00:00"),
        (4, 1, "2026-09-28T15:18:00+00:00"),
        (3, 3, "2026-09-29T14:00:00+00:00"),
    ]


def test_recent_changes_look_past_a_long_repeated_repair(tmp_path: Path) -> None:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    _append_audit(
        adapters,
        _audit("create", "source_created", run_id="older", source_event_id="dentist"),
        *(_audit("create", "projection_missing", run_id=f"loop-{index}") for index in range(1200)),
    )

    with TestClient(create_app(container)) as client:
        sign_in(client)
        changes = client.get("/api/v1/recent-changes").json()

    assert [(change["entry"]["reason"], change["repeats"]) for change in changes] == [
        ("projection_missing", 1200),
        ("source_created", 1),
    ]


def test_dashboard_reports_events_whose_latest_decision_was_blocked(tmp_path: Path) -> None:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    with _units(adapters)() as uow:
        uow.rules.add(rule())
        uow.commit()
    _append_audit(
        adapters,
        _audit("conflict", "destination_occurrence_missing", run_id="run-1", source_event_id="a"),
        _audit("conflict", "mapping_inconsistent", run_id="run-1", source_event_id="b"),
        _audit("update", "source_changed", run_id="run-2", source_event_id="b"),
        # Blocks of a removed rule and old recurring exclusions are not open blocks.
        _audit("conflict", "mapping_inconsistent", rule_id="removed", source_event_id="c"),
        _audit("conflict", "recurring_unsupported", source_event_id="d"),
        _audit("removal_conflict", None, source_event_id="e"),
    )

    with TestClient(create_app(container)) as client:
        sign_in(client)
        dashboard = client.get("/api/v1/dashboard").json()

    assert (dashboard["blocked_events"], dashboard["blocked_entry_id"]) == (1, 1)
    assert dashboard["blocked_rule_id"] == "rule-1"


def test_dashboard_names_no_rule_when_blocks_span_rules(tmp_path: Path) -> None:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    with _units(adapters, "other")() as uow:
        uow.rules.add(rule())
        uow.rules.add(
            replace(rule(), id=SyncRuleId("rule-2"), source=endpoint("other", "calendar"))
        )
        uow.commit()
    _append_audit(
        adapters,
        _audit("conflict", "mapping_inconsistent", source_event_id="a"),
        _audit("conflict", "mapping_inconsistent", rule_id="rule-2", source_event_id="b"),
    )

    with TestClient(create_app(_ticking(container, adapters))) as client:
        sign_in(client)
        dashboard = client.get("/api/v1/dashboard").json()

    assert (dashboard["blocked_events"], dashboard["blocked_entry_id"]) == (2, 2)
    assert dashboard["blocked_rule_id"] is None
    # Blocks spanning rules are one problem to review, not an incident.
    assert dashboard["status"] == "review"
    assert dashboard["open_incidents"] == 0


def _append_audit(adapters: Adapters, *entries: AuditEntry) -> None:
    with _units(adapters)() as uow:
        for entry in entries:
            uow.audit.append(entry)
        uow.commit()


def _audit(
    action: str,
    reason: str | None,
    *,
    rule_id: str = "rule-1",
    run_id: str | None = "run-1",
    source_event_id: str | None = "source-event",
    destination_event_id: str | None = None,
    event: RecordedEvent | None = None,
) -> AuditEntry:
    return AuditEntry(
        occurred_at=datetime(2026, 9, 28, 15, 18, tzinfo=UTC),
        rule_id=SyncRuleId(rule_id),
        action=AuditAction(action),
        outcome={"ignore": AuditOutcome.SKIPPED, "conflict": AuditOutcome.BLOCKED}.get(
            action, AuditOutcome.COMPLETED
        ),
        source_event_id=source_event_id,
        destination_event_id=destination_event_id,
        reason=SyncReason(reason) if reason is not None else None,
        run_id=run_id,
        event=event,
    )


def test_removal_conflicts_are_blocked_activity_scoped_by_rule(tmp_path: Path) -> None:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    _append_audit(
        adapters,
        _audit("remove_projection", None, run_id=None),
        _audit("removal_conflict", None, run_id=None),
        _audit("removal_conflict", None, rule_id="rule-2", run_id=None),
    )

    with TestClient(create_app(container)) as client:
        sign_in(client)
        everything = client.get("/api/v1/audit-entries").json()
        blocked = client.get(
            "/api/v1/audit-entries", params={"category": "blocked", "rule_id": "rule-1"}
        ).json()

    assert [entry["category"] for entry in everything] == ["blocked", "blocked", "changed"]
    assert [(entry["action"], entry["rule_id"]) for entry in blocked] == [
        ("removal_conflict", "rule-1")
    ]


def test_activity_exposes_reasons_categories_and_filters(tmp_path: Path) -> None:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    _append_audit(
        adapters,
        _audit("create", "source_created", destination_event_id="copy-1"),
        _audit("ignore", "projection_current"),
        _audit("ignore", "recurring_unsupported"),
        # Recorded before recurring exclusions became skips.
        _audit("conflict", "recurring_unsupported", run_id=None),
        _audit("conflict", "mapping_inconsistent"),
        _audit("update", "source_changed", rule_id="rule-2", run_id="run-2"),
    )

    with TestClient(create_app(container)) as client:
        sign_in(client)

        everything = client.get("/api/v1/audit-entries").json()

        def categories(**params: str | int) -> list[str | None]:
            response = client.get("/api/v1/audit-entries", params=params)
            assert response.status_code == 200
            return [entry["reason"] for entry in response.json()]

        assert [entry["category"] for entry in everything] == [
            "changed",
            "blocked",
            "skipped",
            "skipped",
            "unchanged",
            "changed",
        ]
        assert everything[-1]["run_id"] == "run-1"
        assert everything[-1]["source_event_id"] == "source-event"
        assert everything[-1]["destination_event_id"] == "copy-1"
        assert categories(category="skipped") == ["recurring_unsupported"] * 2
        assert categories(category="blocked") == ["mapping_inconsistent"]
        assert categories(category="unchanged") == ["projection_current"]
        assert categories(rule_id="rule-2") == ["source_changed"]
        assert categories(before=everything[1]["id"], limit=2) == [
            "recurring_unsupported",
            "recurring_unsupported",
        ]
        assert client.get("/api/v1/audit-entries", params={"category": "other"}).status_code == 422
        assert client.get("/api/v1/audit-entries", params={"limit": 500}).status_code == 422


class FakeInspectionProvider:
    def __init__(self, events: dict[str, CalendarEvent], failure: Exception | None = None) -> None:
        self.events = events
        self.failure = failure
        self.requested: list[EventRef] = []

    def get_event(self, reference: EventRef) -> CalendarEvent | None:
        self.requested.append(reference)
        if self.failure is not None:
            raise self.failure
        return self.events.get(reference.event_id.value)


def test_activity_event_is_read_live_without_persisting_content(tmp_path: Path) -> None:
    database = tmp_path / "test.db"
    source = replace(
        event(title="Dentist"),
        recurrence=Recurrence(("RRULE:FREQ=WEEKLY",)),
        web_link="https://calendar.google.com/event?eid=synthetic",
    )
    provider = FakeInspectionProvider({"source-event": source})
    container, adapters = _installation(
        Settings(database), calendar_provider=cast(CalendarProvider, provider)
    )
    with _units(adapters)() as uow:
        uow.rules.add(rule())
        uow.commit()
    _append_audit(adapters, _audit("delete", "source_cancelled", destination_event_id="gone"))

    with TestClient(create_app(container)) as client:
        assert client.get("/api/v1/audit-entries/1/event").status_code == 401
        sign_in(client)

        response = client.get("/api/v1/audit-entries/1/event")

        assert response.status_code == 200
        assert response.json() == {
            "source": {
                "found": True,
                "cancelled": False,
                "title": "Dentist",
                "all_day": False,
                "starts": "2026-08-30T10:00:00+00:00",
                "ends": "2026-08-30T11:00:00+00:00",
                "recurring": True,
                "web_link": "https://calendar.google.com/event?eid=synthetic",
            },
            "destination": {
                "found": False,
                "cancelled": False,
                "title": "",
                "all_day": False,
                "starts": None,
                "ends": None,
                "recurring": False,
                "web_link": None,
            },
        }
        assert provider.requested == [
            EventRef(rule().source, EventId("source-event")),
            EventRef(rule().destination, EventId("gone")),
        ]
        assert client.get("/api/v1/audit-entries/99/event").status_code == 404
    with sqlite3.connect(database) as connection:
        dump = "\n".join(connection.iterdump())
    assert "Dentist" not in dump


def test_activity_event_reports_unavailable_provider(tmp_path: Path) -> None:
    database = tmp_path / "test.db"
    failing = FakeInspectionProvider(
        {}, ProviderFailure(ProviderFailureKind.AUTHENTICATION, "token expired")
    )
    settings = Settings(database)
    container, adapters = _installation(settings)
    with _units(adapters)() as uow:
        uow.rules.add(rule())
        uow.commit()
    _append_audit(adapters, _audit("create", "source_created"))

    with TestClient(create_app(container)) as client:
        sign_in(client)
        unavailable = client.get("/api/v1/audit-entries/1/event")
        assert unavailable.status_code == 503
        assert unavailable.json()["code"] == "event_inspection_unavailable"

    with TestClient(
        create_app(
            compose(settings, replace(adapters, calendar_provider=cast(CalendarProvider, failing)))
        )
    ) as client:
        sign_in(client)
        response = client.get("/api/v1/audit-entries/1/event")
        assert response.status_code == 424
        assert "authentication" in response.json()["detail"]
        assert response.json()["code"] == "provider_failed"
        assert response.json()["params"] == {"provider": None, "kind": "authentication"}


def test_rule_management_entries_are_listed_as_changes(tmp_path: Path) -> None:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    _append_audit(
        adapters,
        _audit("policy_changed", None, run_id=None),
        _audit("remove_projection", None, run_id=None),
        _audit("detach_projection", None, run_id=None),
        _audit("rule_removed", None, run_id=None),
        _audit("ignore", "projection_current"),
    )

    with TestClient(create_app(container)) as client:
        sign_in(client)
        changed = client.get("/api/v1/audit-entries", params={"category": "changed"}).json()

    assert [entry["action"] for entry in changed] == [
        "rule_removed",
        "detach_projection",
        "remove_projection",
        "policy_changed",
    ]
    assert {entry["category"] for entry in changed} == {"changed"}


def test_activity_filters_combine_several_categories(tmp_path: Path) -> None:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    _append_audit(
        adapters,
        _audit("create", "source_created"),
        _audit("ignore", "projection_current"),
        _audit("ignore", "all_day_excluded"),
        _audit("conflict", "mapping_inconsistent"),
    )

    with TestClient(create_app(container)) as client:
        sign_in(client)
        response = client.get(
            "/api/v1/audit-entries",
            params=[("category", "changed"), ("category", "skipped"), ("category", "blocked")],
        )

    assert response.status_code == 200
    assert [entry["reason"] for entry in response.json()] == [
        "mapping_inconsistent",
        "all_day_excluded",
        "source_created",
    ]


def test_occurrences_that_already_match_are_listed_as_no_change(tmp_path: Path) -> None:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    _append_audit(
        adapters,
        _audit("ignore", "occurrence_current"),
        _audit("ignore", "occurrence_already_cancelled"),
        _audit("ignore", "series_not_synchronized"),
    )

    with TestClient(create_app(container)) as client:
        sign_in(client)
        everything = client.get("/api/v1/audit-entries").json()
        unchanged = client.get("/api/v1/audit-entries", params={"category": "unchanged"}).json()
        skipped = client.get("/api/v1/audit-entries", params={"category": "skipped"}).json()

    assert [entry["category"] for entry in everything] == ["skipped", "unchanged", "unchanged"]
    assert [entry["reason"] for entry in unchanged] == [
        "occurrence_already_cancelled",
        "occurrence_current",
    ]
    assert [entry["reason"] for entry in skipped] == ["series_not_synchronized"]


def test_single_activity_entry_can_be_opened_directly(tmp_path: Path) -> None:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    _append_audit(adapters, _audit("create", "source_created", destination_event_id="copy-1"))

    with TestClient(create_app(container)) as client:
        assert client.get("/api/v1/audit-entries/1").status_code == 401
        sign_in(client)
        response = client.get("/api/v1/audit-entries/1")
        missing = client.get("/api/v1/audit-entries/99")

    assert response.status_code == 200
    assert response.json()["reason"] == "source_created"
    assert response.json()["category"] == "changed"
    assert response.json()["destination_event_id"] == "copy-1"
    assert missing.status_code == 404
    assert missing.json()["code"] == "activity_entry_not_found"


def test_activity_names_each_event_as_its_run_recorded_it(tmp_path: Path) -> None:
    database = tmp_path / "test.db"
    # No provider is configured: Activity names events without asking Google.
    container, adapters = _installation(Settings(database))
    with _units(adapters)() as uow:
        uow.rules.add(rule())
        uow.commit()
    renamed = event(title="Dentist (moved)")
    _append_audit(
        adapters,
        _audit("create", "source_created", event=RecordedEvent.of(event(title="Dentist"))),
        _audit("ignore", "projection_current", event=RecordedEvent.of(event(title="Dentist"))),
        _audit("update", "source_changed", event=RecordedEvent.of(renamed)),
        # Google reports a deleted event without its title or time.
        _audit("delete", "source_cancelled", event=RecordedEvent(title="", cancelled=True)),
        # Removing a rule reads no event at all.
        _audit("remove_projection", None, run_id=None),
        _audit("create", "source_created", source_event_id="recorded-before-upgrade"),
        _audit("create", "source_created", source_event_id="all-day", event=_day_off()),
        _audit("policy_changed", None, source_event_id=None),
    )

    with TestClient(create_app(container)) as client:
        sign_in(client)
        entries = {
            entry["id"]: entry["event"] for entry in client.get("/api/v1/audit-entries").json()
        }
        opened = client.get("/api/v1/audit-entries/4").json()["event"]

    dentist = {
        "title": "Dentist",
        "all_day": False,
        "starts": "2026-08-30T10:00:00+00:00",
        "ends": "2026-08-30T11:00:00+00:00",
        "recurring": False,
        "cancelled": False,
        "renamed_from": None,
        "moved_from": None,
    }
    assert entries[1] == entries[2] == dentist
    assert entries[3] == dentist | {"title": "Dentist (moved)", "renamed_from": "Dentist"}
    assert entries[4] == opened == dentist | {"title": "Dentist (moved)", "cancelled": True}
    assert entries[5] == dentist | {"title": "Dentist (moved)"}
    assert entries[6] is None
    assert entries[7] == {
        "title": "Day off",
        "all_day": True,
        "starts": "2026-08-30",
        "ends": "2026-08-31",
        "recurring": False,
        "cancelled": False,
        "renamed_from": None,
        "moved_from": None,
    }
    assert entries[8] is None
    with sqlite3.connect(database) as connection:
        dump = "\n".join(connection.iterdump())
    assert "Sensitive" not in dump


def test_activity_shows_the_time_an_event_moved_from(tmp_path: Path) -> None:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    dentist = event(title="Dentist")
    assert isinstance(dentist.time, TimedInterval)
    moved_time = TimedInterval(
        dentist.time.starts_at + timedelta(hours=1), dentist.time.ends_at + timedelta(hours=1)
    )
    later = replace(dentist, time=moved_time)
    _append_audit(
        adapters,
        _audit("create", "source_created", event=RecordedEvent.of(dentist)),
        _audit("update", "source_changed", event=RecordedEvent.of(later)),
        _audit("update", "destination_drift_repaired", event=RecordedEvent.of(later)),
        # Only the end changed: a longer event, not a moved one.
        _audit(
            "update",
            "source_changed",
            event=RecordedEvent.of(
                replace(
                    later,
                    time=TimedInterval(
                        moved_time.starts_at, moved_time.ends_at + timedelta(hours=1)
                    ),
                )
            ),
        ),
        # Google reports a deleted event without its time; it did not move.
        _audit("delete", "source_cancelled", event=RecordedEvent(title="", cancelled=True)),
    )

    with TestClient(create_app(container)) as client:
        sign_in(client)
        moved = {
            entry["id"]: entry["event"]["moved_from"]
            for entry in client.get("/api/v1/audit-entries").json()
        }

    assert moved == {
        1: None,
        2: {
            "all_day": False,
            "starts": "2026-08-30T10:00:00+00:00",
            "ends": "2026-08-30T11:00:00+00:00",
        },
        3: None,
        4: None,
        5: None,
    }


def test_activity_marks_a_write_that_repeats_the_previous_run(tmp_path: Path) -> None:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    _append_audit(
        adapters,
        _audit("create", "projection_missing", run_id="run-1"),
        _audit("create", "projection_missing", run_id="run-2"),
        _audit("ignore", "projection_current", run_id="run-3"),
        _audit("ignore", "projection_current", run_id="run-4"),
        _audit("update", "source_changed", run_id="run-5"),
    )

    with TestClient(create_app(container)) as client:
        sign_in(client)
        repeated = {
            entry["id"]: entry["repeated"]
            for entry in client.get(
                "/api/v1/audit-entries", params={"category": ["changed", "unchanged"]}
            ).json()
        }

    # Checks repeat by design; only a write that redoes the previous run's write is marked.
    assert repeated == {1: False, 2: True, 3: False, 4: False, 5: False}


def test_activity_never_calls_a_source_change_a_repeat(tmp_path: Path) -> None:
    # A Details Projection's location can change while its recorded title and time stay the same,
    # so matching summaries do not prove a source change repeated the previous one.
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    _append_audit(
        adapters,
        _audit(
            "update", "source_changed", run_id="run-1", event=RecordedEvent.of(event(title="A"))
        ),
        _audit(
            "update", "source_changed", run_id="run-2", event=RecordedEvent.of(event(title="B"))
        ),
        _audit(
            "update", "source_changed", run_id="run-3", event=RecordedEvent.of(event(title="B"))
        ),
        # The same title and time, but the event became a series: a change of its own.
        _audit(
            "update",
            "source_changed",
            run_id="run-4",
            event=replace(RecordedEvent.of(event(title="B")), recurring=True),
        ),
    )

    with TestClient(create_app(container)) as client:
        sign_in(client)
        repeated = {
            entry["id"]: entry["repeated"] for entry in client.get("/api/v1/audit-entries").json()
        }

    assert repeated == {1: False, 2: False, 3: False, 4: False}


def test_activity_keeps_an_observed_empty_title_but_names_untitled_cancellations(
    tmp_path: Path,
) -> None:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    offsite = RecordedEvent.of(replace(event(title="Offsite"), recurrence=None))
    _append_audit(
        adapters,
        _audit("create", "source_created", event=RecordedEvent.of(event(title="Dentist"))),
        _audit("update", "source_changed", event=RecordedEvent.of(event(title=""))),
        _audit("ignore", "projection_current", event=RecordedEvent.of(event(title=""))),
        _audit("delete", "source_cancelled", event=RecordedEvent(title="", cancelled=True)),
        _audit("update", "source_changed", event=RecordedEvent.of(event(title="Dentist"))),
        _audit("update", "occurrence_changed", source_event_id="occurrence", event=offsite),
        _audit(
            "delete",
            "occurrence_removed_from_series",
            source_event_id="occurrence",
            event=RecordedEvent(title="", recurring=True, cancelled=True),
        ),
    )

    with TestClient(create_app(container)) as client:
        sign_in(client)
        entries = {
            entry["id"]: entry["event"] for entry in client.get("/api/v1/audit-entries").json()
        }

    names = {
        entry_id: (event["title"], event["renamed_from"], event["cancelled"])
        for entry_id, event in entries.items()
    }
    assert names == {
        1: ("Dentist", None, False),
        2: ("", "Dentist", False),
        3: ("", None, False),
        4: ("", None, True),
        5: ("Dentist", "", False),
        6: ("Offsite", None, False),
        7: ("Offsite", None, True),
    }
    assert entries[7]["starts"] == entries[6]["starts"]


def test_activity_shows_the_recurrence_each_entry_saw(tmp_path: Path) -> None:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    weekly = RecordedEvent.of(replace(event(), recurrence=Recurrence(("RRULE:FREQ=WEEKLY",))))
    _append_audit(
        adapters,
        _audit("create", "source_created", event=weekly),
        # The series became a single event under the same identifier.
        _audit("update", "source_changed", event=RecordedEvent.of(event())),
        _audit("create", "source_created", source_event_id="series", event=weekly),
        _audit("delete", "source_cancelled", source_event_id="series", event=_untitled_stub()),
    )

    with TestClient(create_app(container)) as client:
        sign_in(client)
        recurring = {
            entry["id"]: entry["event"]["recurring"]
            for entry in client.get("/api/v1/audit-entries").json()
        }

    assert recurring == {1: True, 2: False, 3: True, 4: True}


def _untitled_stub() -> RecordedEvent:
    return RecordedEvent(title="", cancelled=True)


def test_activity_does_not_carry_names_across_rules(tmp_path: Path) -> None:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    _append_audit(
        adapters,
        _audit("create", "source_created", event=RecordedEvent.of(event(title="Dentist"))),
        _audit("remove_projection", None, rule_id="rule-2"),
    )

    with TestClient(create_app(container)) as client:
        sign_in(client)
        entries = client.get("/api/v1/audit-entries").json()

    assert [entry["event"] and entry["event"]["title"] for entry in entries] == [None, "Dentist"]


def _day_off() -> RecordedEvent:
    return RecordedEvent.of(all_day_event())


def test_cancelled_source_events_keep_their_title_for_display(tmp_path: Path) -> None:
    cancelled = replace(event(title="Dentist"), status=EventStatus.CANCELLED)
    provider = FakeInspectionProvider({"source-event": cancelled})
    container, adapters = _installation(
        Settings(tmp_path / "test.db"), calendar_provider=cast(CalendarProvider, provider)
    )
    with _units(adapters)() as uow:
        uow.rules.add(rule())
        uow.commit()
    _append_audit(adapters, _audit("delete", "source_cancelled"))

    with TestClient(create_app(container)) as client:
        sign_in(client)
        response = client.get("/api/v1/audit-entries/1/event")

    assert response.json()["source"]["cancelled"] is True
    assert response.json()["source"]["title"] == "Dentist"


def test_sync_reconciliation_and_removal_share_one_rule_lock(tmp_path: Path) -> None:
    container, adapters = _installation(
        Settings(tmp_path / "test.db", master_key=CredentialCipher.generate_key())
    )

    services = _services(container)
    assert services.execute_sync_rule is not None
    assert services.reconcile_now is not None
    assert services.execute_sync_rule.locks is adapters.locks
    assert services.reconcile_now.reconcile.locks is adapters.locks
    assert services.remove_sync_rule.locks is adapters.locks


def test_pause_waits_for_an_in_flight_provider_write(tmp_path: Path) -> None:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    with _units(adapters)() as uow:
        uow.rules.add(rule())
        uow.commit()
    responses: list[int] = []

    with TestClient(create_app(container)) as client:
        sign_in(client)
        writing = adapters.locks.for_writes(rule().id)
        writing.acquire()
        worker = Thread(
            target=lambda: responses.append(client.post("/api/v1/rules/rule-1/pause").status_code)
        )
        worker.start()
        worker.join(0.2)
        blocked_while_writing = worker.is_alive()
        writing.release()
        worker.join(2)

    assert blocked_while_writing
    assert responses == [200]


def test_activity_event_of_a_removed_rule_reports_gone_without_provider_reads(
    tmp_path: Path,
) -> None:
    provider = FakeInspectionProvider({"source-event": event()})
    settings = Settings(tmp_path / "test.db")
    container, adapters = _installation(settings)
    _append_audit(adapters, _audit("detach_projection", None, run_id=None))

    for candidate in (
        container,
        compose(settings, replace(adapters, calendar_provider=cast(CalendarProvider, provider))),
    ):
        with TestClient(create_app(candidate)) as client:
            sign_in(client)
            response = client.get("/api/v1/audit-entries/1/event")
            assert response.status_code == 410
            assert "removed" in response.json()["detail"]
            assert response.json()["code"] == "activity_rule_removed"
    assert provider.requested == []


def _waits_for_rule_writes(
    container: Container, adapters: Adapters, request: Callable[[TestClient], int]
) -> int:
    responses: list[int] = []
    with TestClient(create_app(container)) as client:
        sign_in(client)
        writing = adapters.locks.for_writes(rule().id)
        writing.acquire()
        worker = Thread(target=lambda: responses.append(request(client)))
        worker.start()
        worker.join(0.2)
        blocked = worker.is_alive()
        writing.release()
        worker.join(2)
    assert blocked
    return responses[0]


def test_enable_waits_for_a_concurrent_rule_change(tmp_path: Path) -> None:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    with _units(adapters)() as uow:
        uow.rules.add(rule(state=SyncRuleState.PREVIEWED))
        uow.commit()

    status_code = _waits_for_rule_writes(
        container, adapters, lambda client: client.post("/api/v1/rules/rule-1/enable").status_code
    )

    assert status_code == 200


def test_disconnect_waits_for_a_concurrent_rule_change(tmp_path: Path) -> None:
    container, adapters = _installation(
        Settings(tmp_path / "test.db", master_key=CredentialCipher.generate_key())
    )
    store = _account_store(adapters)
    account = store.save(
        "Work",
        "work@example.test",
        '{"refresh_token":"synthetic-secret"}',
        provider=ProviderKind.GOOGLE,
    )
    with _units(adapters, "personal")() as uow:
        uow.rules.add(
            SyncRule(
                rule().id,
                endpoint("personal", "personal-calendar"),
                endpoint(account.id.value, "work-calendar"),
                state=SyncRuleState.ENABLED,
            )
        )
        uow.commit()

    status_code = _waits_for_rule_writes(
        container,
        adapters,
        lambda client: client.post(f"/api/v1/accounts/{account.id.value}/disconnect").status_code,
    )

    assert status_code == 200
    with _units(adapters)() as uow:
        degraded = uow.rules.get(rule().id)
    assert degraded is not None
    assert degraded.state is SyncRuleState.DEGRADED


def test_preview_reports_recurring_series_and_planned_actions(tmp_path: Path) -> None:
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    with _units(adapters)() as uow:
        uow.rules.add(rule(state=SyncRuleState.DRAFT))
        uow.commit()
    calendars = FakeCalendars()
    master = calendars.put(series(), starts=(week_start(0), week_start(1)))
    calendars.put(occurrence(master, 1, status=EventStatus.CANCELLED))
    fingerprinter = ProjectionFingerprinter()
    preview = PreviewSyncRule(
        _units(adapters),
        calendars,
        EventProjector(),
        FixedClock(),
        SyncDecisionService(EventProjector(), fingerprinter),
        locks=adapters.locks,
    )

    with TestClient(create_app(_with_services(container, preview_sync_rule=preview))) as client:
        sign_in(client)
        body = client.post("/api/v1/rules/rule-1/preview").json()

    assert body["eligible_events"] == 1
    assert body["excluded_events"] == 0
    assert body["recurring_series"] == 1
    assert body["occurrence_changes"] == 1
    assert master.recurrence is not None
    series_item, cancelled = body["items"]
    assert (series_item["kind"], series_item["planned_action"]) == ("series", "create")
    assert series_item["title"] == "Weekly private sync"
    assert series_item["starts_at"] == week_start(0).isoformat()
    assert series_item["recurrence"] == list(master.recurrence.lines)
    assert series_item["projection"] == {
        "title": "Busy",
        "carries_details": False,
        "recurrence": list(master.recurrence.lines),
    }
    # The run writes the series, then cancels this occurrence in it.
    assert (cancelled["kind"], cancelled["planned_action"]) == ("occurrence", "delete")
    assert (cancelled["reason"], cancelled["cancelled"]) == ("occurrence_cancelled", True)
    assert cancelled["series_event_id"] == master.reference.event_id.value
    assert cancelled["original_start"] == week_start(1).isoformat()
    assert cancelled["projection"] is None


class _ConnectedAccounts:
    def is_connected(self, account_id: ConnectedAccountId) -> bool:
        return True


def test_delete_removal_reports_events_left_because_ownership_was_not_proven(
    tmp_path: Path,
) -> None:
    calendars = FakeCalendars()
    calendars.put(event("native", calendar=rule().destination))
    container, adapters = _installation(Settings(tmp_path / "test.db"))
    container = _with_services(
        container,
        remove_sync_rule=RemoveSyncRule(
            _units(adapters),
            calendars,
            _ConnectedAccounts(),
            FixedClock(),
            adapters.locks,
        ),
    )
    with _units(adapters)() as uow:
        uow.rules.add(rule())
        uow.mappings.save(
            EventMapping(
                EventMappingId("mapping-1"),
                rule().id,
                event("source-event").reference,
                EventRef(rule().destination, EventId("native")),
                "revision-1",
                ProjectionFingerprint("fingerprint"),
            )
        )
        uow.commit()

    with TestClient(create_app(container)) as client:
        sign_in(client)
        removed = client.delete("/api/v1/rules/rule-1?projections=delete")
        after = client.get("/api/v1/rules/rule-1")

    assert removed.status_code == 200
    assert removed.json() == {"deleted": 0, "detached": 0, "conflicts": 1}
    assert after.status_code == 404
    assert calendars.writes == []


class DeniedAccountProvider:
    """Google rejects every request made with this account's credentials."""

    def __init__(self, account: str) -> None:
        self.account = ConnectedAccountId(account)

    def changes(self, source: CalendarEndpoint, *_args: object) -> None:
        raise ProviderFailure(
            ProviderFailureKind.AUTHENTICATION,
            "synthetic rejection",
            account_id=source.connected_account_id,
        )


def test_recovering_a_rule_lapses_the_account_still_unauthorized(
    tmp_path: Path,
) -> None:
    # The rule stopped when Google rejected the destination account, which was then
    # reauthorized; recovering it now meets the source account, which also lost access.
    database = tmp_path / "test.db"
    container, adapters = _installation(
        Settings(database, master_key=CredentialCipher.generate_key()),
        calendar_provider=cast(CalendarProvider, DeniedAccountProvider("personal-account")),
    )
    _connect_accounts(database, "personal-account", "work-account")
    with _units(adapters)() as uow:
        uow.rules.add(rule(state=SyncRuleState.DEGRADED))
        uow.commit()
    adapters.incidents(administrator(adapters)).open(
        IncidentReport(
            "provider:rule-1",
            SyncRuleId("rule-1"),
            IncidentCategory.AUTHENTICATION,
            "Google authorization expired",
            ConnectedAccountId("work-account"),
        ),
        datetime(2026, 9, 29, 9, 0, tzinfo=UTC),
    )

    with TestClient(create_app(container), raise_server_exceptions=False) as client:
        sign_in(client)
        preview = client.post("/api/v1/rules/rule-1/preview")
        incidents = client.get("/api/v1/incidents").json()
        accounts = client.get("/api/v1/accounts").json()

    assert preview.status_code == 424
    assert preview.json()["code"] == "provider_failed"
    assert {(item["rule_id"], item["account_id"]) for item in incidents} == {
        (None, "personal-account"),
        ("rule-1", "work-account"),
    }
    lapsed = {item["id"]: item["authorization_lapsed_at"] is not None for item in accounts}
    assert lapsed == {"personal-account": True, "work-account": False}


def test_calendars_of_a_provider_this_installation_has_not_configured_are_unavailable(
    tmp_path: Path,
) -> None:
    database = tmp_path / "test.db"
    settings = Settings(database, master_key=CredentialCipher.generate_key())
    _, adapters = _installation(settings)
    store = _account_store(adapters)
    # The provider's descriptor names it, though it offers no adapters.
    unconfigured = replace(
        adapters,
        account_calendars=RoutingAccountCalendars.of(
            store, ProviderDirectory((ProviderDescriptor(GOOGLE),))
        ),
    )
    container = replace(compose(settings, unconfigured), scheduler=None)
    _connect_accounts(database, "account-1")

    with TestClient(create_app(container)) as client:
        sign_in(client)
        listed = client.get("/api/v1/accounts/account-1/calendars")
        verified = client.post("/api/v1/accounts/account-1/verify")

    assert (listed.status_code, verified.status_code) == (503, 503)
    assert listed.json()["detail"] == "Google Calendar is not configured on this installation"
    assert listed.json()["code"] == "authorization_not_configured"


def test_a_plans_fault_never_breaks_sign_in_or_the_rules_api(tmp_path: Path) -> None:
    container, adapters = _installation(
        Settings(tmp_path / "test.db"), sync_cadence=PlanCadence(BrokenAllowances())
    )
    with _units(adapters)() as uow:
        uow.rules.add(rule())
        uow.commit()

    with TestClient(create_app(container)) as client:
        sign_in(client)
        session = client.get("/api/v1/session")
        listed = client.get("/api/v1/rules")
        detail = client.get(f"/api/v1/rules/{rule().id.value}")

    # Each answer reads the default cadence; without a master key there is no public address.
    assert (session.status_code, listed.status_code, detail.status_code) == (200, 200, 200)
    assert session.json()["user"]["instant_sync_availability"] == "no_public_address"
    assert [item["poll_every_minutes"] for item in listed.json()] == [5]
    assert (detail.json()["effective_cadence"], detail.json()["poll_every_minutes"]) == (
        "no_public_address",
        5,
    )


def test_the_installation_reads_each_users_cadence_from_their_plan(tmp_path: Path) -> None:
    database = tmp_path / "test.db"
    adapters = build_adapters(Settings(database))
    member = limited_user(database)
    plans_on(adapters.plan_catalog)

    cadence = adapters.sync_cadence

    assert isinstance(cadence, PlanCadence)
    assert cadence.allowances is adapters.allowances
    # FREE, the Default Plan, syncs every 5 minutes without Instant Sync.
    assert cadence.cadence(member) == SyncCadence(instant=False, poll_every=SCHEDULED_EVERY)


def test_the_scheduler_lists_rules_by_each_users_plan_every_five_minutes(tmp_path: Path) -> None:
    settings = Settings(tmp_path / "test.db", master_key=CredentialCipher.generate_key())
    adapters = build_adapters(settings)

    scheduler = compose(settings, adapters).scheduler

    assert scheduler is not None
    assert scheduler._pass.cadence is adapters.sync_cadence
    assert scheduler._interval_seconds == SCHEDULED_EVERY.total_seconds()
