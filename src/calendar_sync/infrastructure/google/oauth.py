from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from urllib.parse import urlparse

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow  # type: ignore[import-untyped]
from googleapiclient.discovery import build  # type: ignore[import-untyped]

from calendar_sync.application.sync.account_ports import (
    AccountAccess,
    AuthorizedAccount,
    CalendarAccess,
    DiscoveredCalendar,
)
from calendar_sync.application.sync.errors import (
    AccountAccessCheckFailed,
    AuthorizationFailed,
    AuthorizationNotConfigured,
    CalendarPermissionRequired,
    ConnectedAccountDisconnected,
    ConnectedAccountNotFound,
)
from calendar_sync.domain.access import UserId
from calendar_sync.domain.accounts import ProviderKind
from calendar_sync.domain.causes import Cause
from calendar_sync.domain.model import ConnectedAccountId
from calendar_sync.domain.providers import ProviderFailureKind
from calendar_sync.infrastructure.google.causes import (
    UnusableAnswer,
    cause_of,
    grant_refused,
    json_answer,
    status_code,
)
from calendar_sync.infrastructure.google.client import CalendarClient
from calendar_sync.infrastructure.oauth import (
    OAuthClientConfig,
    OAuthStates,
    RefreshLocks,
    connect_account,
    id_token_claims,
    pkce_verifier,
)
from calendar_sync.infrastructure.persistence.accounts import SqliteConnectedAccountStore
from calendar_sync.infrastructure.persistence.authorization_states import SqliteAuthorizationStates
from calendar_sync.infrastructure.provider_calls import record_token_refresh

CALENDAR_SCOPES = (
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
)
# Basic profile identifies each Connected Account by name and photo. It is optional: a grant
# without it still connects, and the account falls back to initials.
PROFILE_SCOPES = ("openid", "https://www.googleapis.com/auth/userinfo.profile")
OAUTH_SCOPES = CALENDAR_SCOPES + PROFILE_SCOPES
GOOGLE_ACCESS_ROLES: Mapping[str, CalendarAccess] = {
    "owner": CalendarAccess.OWNER,
    "writer": CalendarAccess.WRITER,
    "reader": CalendarAccess.READER,
    "freeBusyReader": CalendarAccess.FREE_BUSY,
}
"""Google's `accessRole` values, translated to provider-neutral access.

A missing or unknown role maps to `READER`: conservative, because it is never writable.
"""
# Google may grant fewer scopes than requested (a declined profile) or more (previously granted
# scopes). oauthlib rejects any difference unless relaxed; complete() enforces Calendar scopes.
os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")

# What each flow's PKCE verifier is derived for; it never changes, so a flow begun before an
# upgrade still completes after it.
PKCE_PURPOSE = b"google-calendar-sync/oauth-pkce/v1"

# Google also answers 403 for these. A spent quota or an API the administrator left disabled is no
# permission the connecting person refused.
_NOT_THE_PERSON = frozenset({Cause.RATE_LIMITED, Cause.QUOTA_EXCEEDED, Cause.API_DISABLED})
# Renewing an account's access changes neither a spent quota nor who may read one calendar.
_KEEPS_ACCESS = frozenset({Cause.RATE_LIMITED, Cause.QUOTA_EXCEEDED, Cause.CALENDAR_FORBIDDEN})

logger = logging.getLogger(__name__)


class GoogleOAuthService:
    """Google's state-protected OAuth flow, with PKCE, for least-privilege Calendar scopes."""

    def __init__(
        self,
        client: OAuthClientConfig,
        accounts: SqliteConnectedAccountStore,
        states: SqliteAuthorizationStates,
        verifier_key: str,
    ) -> None:
        self._client = client
        self._accounts = accounts
        self._states = OAuthStates(states, ProviderKind.GOOGLE)
        # The Installation Master Key, from which each state's PKCE verifier is derived.
        self._verifier_key = verifier_key
        self._refresh_locks = RefreshLocks()

    def authorization_url(self, owner: UserId, login_hint: str | None = None) -> str:
        self._require_client_configuration()
        state = self._states.begin(owner)
        flow = self._flow(state)
        hint = {"login_hint": login_hint} if login_hint else {}
        url, _ = flow.authorization_url(
            access_type="offline",
            include_granted_scopes="true",
            prompt="consent",
            **hint,
        )
        return str(url)

    def complete(self, state: str, code: str, user: UserId) -> AuthorizedAccount:
        # Someone else's consent link uses the state up before the code is ever exchanged.
        owner = self._states.claim(state, user)
        flow = self._flow(state)
        try:
            flow.fetch_token(code=code)
            credentials = flow.credentials
        except Exception as error:
            raise AuthorizationFailed("Google authorization could not be completed") from error
        granted_scopes = set(credentials.granted_scopes or ())
        if not set(CALENDAR_SCOPES).issubset(granted_scopes):
            raise CalendarPermissionRequired(
                "Google Calendar permission is required to connect this account"
            )
        try:
            service = _calendar_client(credentials)
            calendars = self._calendar_items(service)
        except Exception as error:
            status = status_code(error)
            cause = cause_of(error, status)
            # The person cannot fix every Cause, so whoever runs the installation finds it here.
            logger.warning("account could not be connected provider=google cause=%s", cause.value)
            if status in {401, 403} and cause not in _NOT_THE_PERSON:
                raise CalendarPermissionRequired(
                    "Google Calendar permission is required to connect this account"
                ) from error
            raise AuthorizationFailed(
                "Google Calendar authorization could not be verified"
            ) from error
        primary = next((calendar for calendar in calendars if calendar.get("primary")), None)
        if primary is None:
            raise AuthorizationFailed("Google account did not expose a primary calendar")
        email = str(primary.get("id") or "")
        if not email:
            raise AuthorizationFailed("Google primary calendar did not expose an identity")
        profile = id_token_claims(credentials.id_token)
        display_name = _optional_text(profile.get("name")) or str(primary.get("summary") or email)
        return connect_account(
            self._accounts,
            owner,
            display_name=display_name,
            email=email,
            credentials=credentials.to_json(),
            provider=ProviderKind.GOOGLE,
            avatar_url=_https_url(profile.get("picture")),
        )

    def cancel(self, state: str) -> None:
        self._states.cancel(state)

    def calendars(self, account_id: ConnectedAccountId) -> tuple[DiscoveredCalendar, ...]:
        try:
            items = self._calendar_items(self.service_for(account_id))
        except (ConnectedAccountDisconnected, ConnectedAccountNotFound):
            raise
        except Exception as error:
            raise _refused_access(error) from error
        return tuple(discovered_calendar(item) for item in items if isinstance(item.get("id"), str))

    def verify_access(self, account_id: ConnectedAccountId) -> AccountAccess:
        try:
            # Inside the check: an expired token is refreshed here, and a rejected refresh is the
            # most common reason access fails.
            service = self.service_for(account_id)
            calendars = self._calendar_items(service)
            calendar_id = next(
                (
                    str(item["id"])
                    for item in calendars
                    if item.get("primary") and isinstance(item.get("id"), str)
                ),
                next(
                    (str(item["id"]) for item in calendars if isinstance(item.get("id"), str)),
                    None,
                ),
            )
            if calendar_id is None:
                raise AccountAccessCheckFailed(
                    "Google Calendar did not expose a calendar for permission verification"
                )
            json_answer(
                service.events()
                .list(
                    calendarId=calendar_id,
                    maxResults=1,
                    showDeleted=False,
                    singleEvents=False,
                    fields="items(id)",
                )
                .execute()
            )
        except (AccountAccessCheckFailed, ConnectedAccountDisconnected, ConnectedAccountNotFound):
            raise
        except Exception as error:
            raise _refused_access(error) from error
        return AccountAccess(
            calendars_visible=len(calendars),
            writable_calendars=sum(
                1 for item in calendars if _google_access(item.get("accessRole")).writable
            ),
        )

    def service_for(self, account_id: ConnectedAccountId) -> CalendarClient:
        return _calendar_client(self._credentials(account_id))

    def _credentials(self, account_id: ConnectedAccountId) -> Credentials:
        """Usable credentials, refreshing an expired access token once and keeping the new one.

        Without keeping it, every request after the first hour would refresh again first.
        """
        with self._refresh_locks.of(account_id):
            stored = self._accounts.credential_json(account_id)
            credentials: Credentials = _Credentials.from_authorized_user_info(  # type: ignore[no-untyped-call]
                json.loads(stored), scopes=CALENDAR_SCOPES
            )
            if not credentials.valid:
                credentials.refresh(Request())  # type: ignore[no-untyped-call]
                record_token_refresh()
                refreshed = credentials.to_json()  # type: ignore[no-untyped-call]
                kept = self._accounts.replace_credentials(account_id, stored, refreshed)
                logger.info(
                    "refreshed access token account=%s kept=%s",
                    account_id.value,
                    "yes" if kept else "no",
                )
            return credentials

    def _flow(self, state: str) -> Flow:
        client_config = {
            "web": {
                "client_id": self._client.client_id,
                "client_secret": self._client.client_secret,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "redirect_uris": [self._client.redirect_uri],
            }
        }
        return Flow.from_client_config(
            client_config,
            scopes=OAUTH_SCOPES,
            state=state,
            redirect_uri=self._client.redirect_uri,
            code_verifier=self._code_verifier(state),
            autogenerate_code_verifier=False,
        )

    def _code_verifier(self, state: str) -> str:
        return pkce_verifier(self._verifier_key, PKCE_PURPOSE, state)

    @staticmethod
    def _calendar_items(service: CalendarClient) -> list[dict[str, object]]:
        items: list[dict[str, object]] = []
        page_token: str | None = None
        while True:
            response = json_answer(service.calendarList().list(pageToken=page_token).execute())
            items.extend(item for item in response.get("items", []) if isinstance(item, dict))
            page_token = response.get("nextPageToken")
            if not page_token:
                return items

    def _require_client_configuration(self) -> None:
        if not self._client.complete:
            raise AuthorizationNotConfigured(
                "configure the Google OAuth client ID, secret, and redirect URI"
            )


class _Credentials(Credentials):
    """Credentials whose refresh fails as Google's answers do, also when googleapiclient starts it
    because a request was answered 401."""

    def refresh(self, request: object) -> None:
        try:
            super().refresh(request)  # type: ignore[no-untyped-call]
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            # How google-auth fails on an answer that is not the JSON it reads.
            raise UnusableAnswer from error


def _calendar_client(credentials: Credentials) -> CalendarClient:
    client: CalendarClient = build("calendar", "v3", credentials=credentials, cache_discovery=False)
    return client


def discovered_calendar(item: Mapping[str, object]) -> DiscoveredCalendar:
    """One Google calendar list entry, without Google's access-role vocabulary."""
    summary = item.get("summary")
    named = isinstance(summary, str) and bool(summary.strip())
    return DiscoveredCalendar(
        id=str(item["id"]),
        # Google lists a calendar without a summary by its id, which is no name to show.
        summary=str(summary) if named else str(item["id"]),
        access=_google_access(item.get("accessRole")),
        primary=bool(item.get("primary")),
        named=named,
    )


def _google_access(role: object) -> CalendarAccess:
    """`role`'s provider-neutral access; a missing or unknown role is never writable."""
    if isinstance(role, str):
        return GOOGLE_ACCESS_ROLES.get(role, CalendarAccess.READER)
    return CalendarAccess.READER


def _optional_text(value: object) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _https_url(value: object) -> str | None:
    url = _optional_text(value)
    if url is None or len(url) > 2048:
        return None
    parsed = urlparse(url)
    return url if parsed.scheme == "https" and parsed.netloc else None


def _refused_access(error: Exception) -> AccountAccessCheckFailed:
    """Why Google refused a request about an account, as an access check reports it."""
    status = status_code(error)
    cause = cause_of(error, status)
    # A refresh Google rejected carries no status.
    if status == 401 or (isinstance(error, RefreshError) and grant_refused(error)):
        return AccountAccessCheckFailed(
            "Google authorization has expired; reauthorize this account",
            ProviderFailureKind.AUTHENTICATION,
            cause,
        )
    if status == 403 and cause not in _KEEPS_ACCESS:
        return AccountAccessCheckFailed(
            "Google Calendar access was denied; confirm the Calendar API is enabled "
            "and reauthorize this account",
            ProviderFailureKind.AUTHORIZATION,
            cause,
        )
    return AccountAccessCheckFailed(
        "Google Calendar access could not be verified; try again",
        ProviderFailureKind.TEMPORARY,
        cause,
    )
