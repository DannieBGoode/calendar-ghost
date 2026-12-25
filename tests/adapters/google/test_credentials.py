import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httplib2  # type: ignore[import-untyped]
import pytest
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from google_auth_httplib2 import AuthorizedHttp  # type: ignore[import-untyped]

from calendar_sync.application.sync.errors import (
    AccountAccessCheckFailed,
    ConnectedAccountDisconnected,
    ProviderFailure,
)
from calendar_sync.domain.accounts import ProviderKind
from calendar_sync.domain.causes import Cause
from calendar_sync.domain.model import CalendarEndpoint, CalendarId
from calendar_sync.domain.providers import ProviderFailureKind
from calendar_sync.infrastructure.google.oauth import GoogleOAuthService
from calendar_sync.infrastructure.google.provider import GoogleCalendarProvider
from calendar_sync.infrastructure.oauth import OAuthClientConfig
from calendar_sync.infrastructure.persistence.accounts import SqliteConnectedAccountStore
from calendar_sync.infrastructure.persistence.authorization_states import SqliteAuthorizationStates
from calendar_sync.infrastructure.persistence.migrations import initialize_database
from calendar_sync.infrastructure.provider_calls import ContextProviderCallStats
from calendar_sync.infrastructure.security import CredentialCipher
from tests.users import USER, add_user

CLIENT = OAuthClientConfig(
    "synthetic-client", "synthetic-secret", "http://localhost:8000/api/v1/oauth/google/callback"
)


def _stored(token: str, expiry: datetime) -> str:
    return json.dumps(
        {
            "token": token,
            "refresh_token": "synthetic-refresh-token",
            "client_id": "synthetic-client",
            "client_secret": "synthetic-secret",
            "token_uri": "https://oauth2.googleapis.com/token",
            # google-auth keeps expiry as naive UTC.
            "expiry": expiry.astimezone(UTC).replace(tzinfo=None).isoformat() + "Z",
        }
    )


def _store(tmp_path: Path) -> SqliteConnectedAccountStore:
    database = tmp_path / "test.db"
    initialize_database(database)
    add_user(database)
    return SqliteConnectedAccountStore(database, CredentialCipher(CredentialCipher.generate_key()))


def _oauth(tmp_path: Path, store: SqliteConnectedAccountStore) -> GoogleOAuthService:
    return GoogleOAuthService(
        CLIENT, store, SqliteAuthorizationStates(tmp_path / "test.db"), "synthetic-master-key"
    )


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> list[Credentials]:
    """The credentials each built Calendar service was given."""
    given: list[Credentials] = []

    def build(*_: Any, credentials: Credentials, **__: Any) -> object:
        given.append(credentials)
        return object()

    monkeypatch.setattr("calendar_sync.infrastructure.google.oauth.build", build)
    return given


@pytest.fixture
def refreshes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each token refresh, answered by Google with a new access token valid for an hour."""
    issued: list[str] = []

    def refresh(self: Credentials, _request: object) -> None:
        issued.append(f"refreshed-token-{len(issued) + 1}")
        self.token = issued[-1]
        self.expiry = (datetime.now(UTC) + timedelta(hours=1)).replace(tzinfo=None)

    monkeypatch.setattr(Credentials, "refresh", refresh)
    return issued


def test_a_valid_stored_token_is_used_without_refreshing(
    tmp_path: Path, built: list[Credentials], refreshes: list[str]
) -> None:
    store = _store(tmp_path)
    account = store.for_user(USER).save(
        "Work",
        "work@example.test",
        _stored("valid-token", datetime.now(UTC) + timedelta(hours=1)),
        provider=ProviderKind.GOOGLE,
    )

    _oauth(tmp_path, store).service_for(account.id)

    assert refreshes == []
    assert built[0].token == "valid-token"


def test_an_expired_token_is_refreshed_once_and_kept_for_later_requests(
    tmp_path: Path, built: list[Credentials], refreshes: list[str]
) -> None:
    store = _store(tmp_path)
    account = store.for_user(USER).save(
        "Work",
        "work@example.test",
        _stored("old-token", datetime.now(UTC) - timedelta(hours=2)),
        provider=ProviderKind.GOOGLE,
    )
    oauth = _oauth(tmp_path, store)

    oauth.service_for(account.id)
    oauth.service_for(account.id)

    assert refreshes == ["refreshed-token-1"]
    assert [item.token for item in built] == ["refreshed-token-1", "refreshed-token-1"]
    stored = json.loads(store.credential_json(account.id))
    assert stored["token"] == "refreshed-token-1"
    assert stored["refresh_token"] == "synthetic-refresh-token"
    # A restart reads the kept token too, instead of refreshing again.
    _oauth(tmp_path, store).service_for(account.id)
    assert refreshes == ["refreshed-token-1"]


def test_a_failed_refresh_keeps_the_stored_credentials(
    tmp_path: Path, built: list[Credentials], monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    expired = _stored("old-token", datetime.now(UTC) - timedelta(hours=2))
    account = store.for_user(USER).save(
        "Work", "work@example.test", expired, provider=ProviderKind.GOOGLE
    )

    def refresh(self: Credentials, _request: object) -> None:
        raise RefreshError("invalid_grant")  # type: ignore[no-untyped-call]

    monkeypatch.setattr(Credentials, "refresh", refresh)

    with pytest.raises(RefreshError):
        _oauth(tmp_path, store).service_for(account.id)

    assert store.credential_json(account.id) == expired
    assert built == []


def test_kept_credentials_never_replace_a_newer_authorization(tmp_path: Path) -> None:
    store = _store(tmp_path)
    first = _stored("old-token", datetime.now(UTC) - timedelta(hours=2))
    account = store.for_user(USER).save(
        "Work", "work@example.test", first, provider=ProviderKind.GOOGLE
    )
    reauthorized = _stored("reauthorized-token", datetime.now(UTC) + timedelta(hours=1))
    store.for_user(USER).save(
        "Work", "work@example.test", reauthorized, provider=ProviderKind.GOOGLE
    )

    kept = store.replace_credentials(account.id, first, '{"token": "refreshed"}')

    assert kept is False
    assert store.credential_json(account.id) == reauthorized


def test_kept_credentials_do_not_reconnect_a_disconnected_account(tmp_path: Path) -> None:
    store = _store(tmp_path)
    first = _stored("old-token", datetime.now(UTC) - timedelta(hours=2))
    account = store.for_user(USER).save(
        "Work", "work@example.test", first, provider=ProviderKind.GOOGLE
    )
    store.for_user(USER).disconnect(account.id)

    assert store.replace_credentials(account.id, "{}", '{"token": "refreshed"}') is False
    assert store.replace_credentials(account.id, first, '{"token": "refreshed"}') is False
    assert store.for_user(USER).is_connected(account.id) is False


def test_keeping_a_refreshed_token_is_not_a_reauthorization(tmp_path: Path) -> None:
    # Activity offers rule recovery only once access was renewed by the person, so a routine
    # refresh must not move the account's authorization time.
    store = _store(tmp_path)
    first = _stored("old-token", datetime.now(UTC) - timedelta(hours=2))
    account = store.for_user(USER).save(
        "Work", "work@example.test", first, provider=ProviderKind.GOOGLE
    )

    assert store.replace_credentials(account.id, first, '{"token": "refreshed"}') is True

    kept = store.for_user(USER).get(account.id)
    assert kept is not None
    assert kept.authorized_at == account.authorized_at
    assert store.credential_json(account.id) == '{"token": "refreshed"}'


def test_a_token_refresh_is_counted_toward_the_run_and_logged_without_the_token(
    tmp_path: Path,
    built: list[Credentials],
    refreshes: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = _store(tmp_path)
    account = store.for_user(USER).save(
        "Work",
        "work@example.test",
        _stored("old-token", datetime.now(UTC) - timedelta(hours=2)),
        provider=ProviderKind.GOOGLE,
    )
    oauth = _oauth(tmp_path, store)

    with (
        caplog.at_level("INFO", logger="calendar_sync"),
        ContextProviderCallStats().measure() as tally,
    ):
        oauth.service_for(account.id)
        oauth.service_for(account.id)

    assert tally.token_refreshes == 1
    assert f"account={account.id.value}" in caplog.text
    assert "token" not in caplog.text.replace("access token", "")
    assert "work@example.test" not in caplog.text


# Listing calendars is refused as an access check is (ADR 0027).
@pytest.mark.parametrize("check", ["verify_access", "calendars"])
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            RefreshError("invalid_grant"),  # type: ignore[no-untyped-call]
            "Google authorization has expired; reauthorize this account",
        ),
        (
            RefreshError("token endpoint returned 503", retryable=True),  # type: ignore[no-untyped-call]
            "Google Calendar access could not be verified; try again",
        ),
    ],
)
def test_an_access_check_whose_token_refresh_fails_explains_what_to_do(
    check: str,
    tmp_path: Path,
    built: list[Credentials],
    monkeypatch: pytest.MonkeyPatch,
    error: RefreshError,
    expected: str,
) -> None:
    store = _store(tmp_path)
    account = store.for_user(USER).save(
        "Work",
        "work@example.test",
        _stored("old-token", datetime.now(UTC) - timedelta(hours=2)),
        provider=ProviderKind.GOOGLE,
    )

    def refresh(self: Credentials, _request: object) -> None:
        raise error

    monkeypatch.setattr(Credentials, "refresh", refresh)

    with pytest.raises(AccountAccessCheckFailed, match=expected):
        getattr(_oauth(tmp_path, store), check)(account.id)
    assert built == []


REFUSED = (ProviderFailureKind.AUTHENTICATION, Cause.ACCESS_REVOKED)
TRY_AGAIN = (ProviderFailureKind.TEMPORARY, Cause.TEMPORARY)


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (400, b'{"error": "invalid_grant"}', REFUSED),
        # A Workspace's session policy ended the grant.
        (400, b'{"error": "invalid_grant", "error_subtype": "invalid_rapt"}', REFUSED),
        # Google's front end answers for a token endpoint that is down.
        (502, b"<html>Bad gateway</html>", TRY_AGAIN),
        (502, b"", TRY_AGAIN),
        # Text whose first word could be taken for a code.
        (502, b"Error: Server Error", TRY_AGAIN),
        (403, b"Forbidden", TRY_AGAIN),
        (502, b'{"error": {"code": 502, "status": "UNAVAILABLE"}}', TRY_AGAIN),
        (200, b"<html>Sign in to the network</html>", TRY_AGAIN),
        (200, b"[]", TRY_AGAIN),
        (200, b"{}", TRY_AGAIN),
    ],
)
def test_only_an_oauth_error_from_the_token_endpoint_ends_an_accounts_access(
    tmp_path: Path,
    built: list[Credentials],
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    body: bytes,
    expected: tuple[ProviderFailureKind, Cause],
) -> None:
    """The real google-auth reads each answer. Taking an outage for a refusal would stop every rule
    of the account and ask its owner to reauthorize."""
    store = _store(tmp_path)
    account = store.for_user(USER).save(
        "Work",
        "work@example.test",
        _stored("old-token", datetime.now(UTC) - timedelta(hours=2)),
        provider=ProviderKind.GOOGLE,
    )
    answer = SimpleNamespace(status=status, headers={}, data=body)
    monkeypatch.setattr(
        "calendar_sync.infrastructure.google.oauth.Request", lambda: lambda **_: answer
    )
    oauth = _oauth(tmp_path, store)

    with pytest.raises(AccountAccessCheckFailed) as checked:
        oauth.verify_access(account.id)
    with pytest.raises(ProviderFailure) as synchronized:
        GoogleCalendarProvider(oauth.service_for).find_projection(
            CalendarEndpoint(account.id, CalendarId("work-calendar")), "operation-key"
        )

    assert (checked.value.kind, checked.value.cause) == expected
    assert (synchronized.value.kind, synchronized.value.cause) == expected
    assert built == []


def test_a_refresh_googleapiclient_starts_itself_fails_like_any_other(
    tmp_path: Path, built: list[Credentials]
) -> None:
    """It refreshes a token that has not expired when Google answers a request with 401."""
    store = _store(tmp_path)
    account = store.for_user(USER).save(
        "Work",
        "work@example.test",
        _stored("current-token", datetime.now(UTC) + timedelta(hours=1)),
        provider=ProviderKind.GOOGLE,
    )
    _oauth(tmp_path, store).service_for(account.id)
    page = SimpleNamespace(status=200, headers={}, data=b"<html>Sign in to the network</html>")
    http = AuthorizedHttp(
        built[0],
        http=SimpleNamespace(request=lambda *_, **__: (httplib2.Response({"status": 401}), b"")),
    )
    # The token endpoint's answer to the refresh the client starts.
    http._request = lambda *_, **__: page

    def list_events(**_: object) -> object:
        return SimpleNamespace(execute=lambda: http.request("https://www.googleapis.com/"))

    client = SimpleNamespace(events=lambda: SimpleNamespace(list=list_events))
    with pytest.raises(ProviderFailure) as failed:
        GoogleCalendarProvider(lambda _account: client).find_projection(
            CalendarEndpoint(account.id, CalendarId("work-calendar")), "operation-key"
        )

    assert (failed.value.kind, failed.value.cause) == TRY_AGAIN


def test_an_access_check_of_a_disconnected_account_still_says_it_is_disconnected(
    tmp_path: Path, built: list[Credentials]
) -> None:
    store = _store(tmp_path)
    account = store.for_user(USER).save(
        "Work",
        "work@example.test",
        _stored("token", datetime.now(UTC) + timedelta(hours=1)),
        provider=ProviderKind.GOOGLE,
    )
    store.for_user(USER).disconnect(account.id)

    with pytest.raises(ConnectedAccountDisconnected):
        _oauth(tmp_path, store).verify_access(account.id)
