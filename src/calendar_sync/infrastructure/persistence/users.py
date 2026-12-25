"""Users, their password hashes, and their sessions (ADR 0030)."""

from __future__ import annotations

import logging
import secrets
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from calendar_sync.application.identity.administration import AdministratorRequired
from calendar_sync.application.identity.credentials import CredentialSnapshot
from calendar_sync.application.identity.errors import EmailTaken, SignInStorageUnavailable
from calendar_sync.application.identity.ports import (
    Session,
    SignInBrowser,
    SignInCredentials,
    UserPage,
    UserQuery,
    UserSort,
)
from calendar_sync.application.shared.ports import Clock
from calendar_sync.domain.access import Role, User, UserId, UserState, require_administrator_remains
from calendar_sync.domain.plans import InvalidPlan, PlanKey
from calendar_sync.infrastructure.persistence.connections import (
    BUSY_TIMEOUT_SECONDS,
    sqlite_failures_as,
    transaction,
)
from calendar_sync.infrastructure.persistence.email_change_records import revoke_email_changes
from calendar_sync.infrastructure.persistence.provider_flow_records import cancel_browser
from calendar_sync.infrastructure.security import token_hash

logger = logging.getLogger(__name__)

SESSION_LIFETIME = timedelta(days=7)
_COLUMNS = (
    "id, email, role, state, language, notify_by_email, instant_sync, created_at, "
    "last_sign_in_at, plan_key"
)
_SORT_COLUMNS = {
    UserSort.JOINED: "created_at",
    UserSort.EMAIL: "email",
    UserSort.LAST_SIGN_IN: "last_sign_in_at",
}


@contextmanager
def _sign_in_transaction(database: Path, *, timeout: float) -> Iterator[sqlite3.Connection]:
    with (
        sqlite_failures_as(SignInStorageUnavailable),
        transaction(database, timeout=timeout) as connection,
    ):
        yield connection


def active_administrator(connection: sqlite3.Connection, user_id: UserId) -> bool:
    """Whether `user_id` may act as an Installation Administrator at this moment."""
    row = connection.execute(
        "SELECT 1 FROM users WHERE id = ? AND role = 'installation_administrator' "
        "AND state = 'active'",
        (user_id.value,),
    ).fetchone()
    return row is not None


def require_active_administrator(connection: sqlite3.Connection, user_id: UserId) -> None:
    if not active_administrator(connection, user_id):
        raise AdministratorRequired("an active Installation Administrator is required")


class SqliteUserDirectory:
    def __init__(
        self,
        database_path: Path,
        *,
        sign_in_timeout: float = BUSY_TIMEOUT_SECONDS,
        read_timeout: float = BUSY_TIMEOUT_SECONDS,
    ) -> None:
        self._database_path = database_path
        self._sign_in_timeout = sign_in_timeout
        self._read_timeout = read_timeout

    def sign_in_credentials(self, email: str | None) -> SignInCredentials | None:
        with transaction(self._database_path, timeout=self._sign_in_timeout) as connection:
            row = connection.execute(
                f"SELECT {_COLUMNS}, password_hash, credential_revision FROM users "  # noqa: S608
                "WHERE email IS ?",
                (email,),
            ).fetchone()
        if row is None:
            return None
        user = _user(row)
        return SignInCredentials(
            user,
            CredentialSnapshot(
                user.id, int(row["credential_revision"]), row["password_hash"], user.email
            ),
        )

    def count(self) -> int:
        with transaction(self._database_path) as connection:
            return int(connection.execute("SELECT COUNT(*) FROM users").fetchone()[0])

    def list(self) -> tuple[User, ...]:
        with transaction(self._database_path) as connection:
            rows = connection.execute(
                f"SELECT {_COLUMNS} FROM users ORDER BY created_at, rowid"  # noqa: S608
            ).fetchall()
        return tuple(_user(row) for row in rows)

    def find(self, query: UserQuery) -> UserPage:
        conditions, parameters = _conditions(query)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        column = _SORT_COLUMNS[query.sort]
        direction = "DESC" if query.descending else "ASC"
        with transaction(self._database_path) as connection:
            total = connection.execute(
                f"SELECT COUNT(*) FROM users {where}",  # noqa: S608
                parameters,
            ).fetchone()[0]
            rows = connection.execute(
                f"""
                SELECT {_COLUMNS} FROM users {where}
                ORDER BY {column} IS NULL, {column} {direction}, created_at, rowid
                LIMIT ? OFFSET ?
                """,  # noqa: S608
                # SQLite reads a negative limit as no limit.
                (*parameters, -1 if query.limit is None else query.limit, query.offset),
            ).fetchall()
        return UserPage(tuple(_user(row) for row in rows), int(total))

    def get(self, user_id: UserId) -> User | None:
        return self._one("id = ?", user_id.value)

    def by_email(self, email: str) -> User | None:
        return self._one("email = ?", email)

    def without_email(self) -> User | None:
        return self._one("email IS NULL")

    def add_first(self, user: User, password_hash: str) -> bool:
        with transaction(self._database_path) as connection:
            # Held from the check to the insert, so two first-run requests cannot both succeed.
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None:
                return False
            insert_user(connection, user, password_hash)
        return True

    def add(self, user: User, password_hash: str) -> None:
        with transaction(self._database_path) as connection:
            insert_user(connection, user, password_hash)

    def set_email(self, user_id: UserId, email: str) -> None:
        try:
            with transaction(self._database_path) as connection:
                connection.execute(
                    "UPDATE users SET email = ?, email_verified = 0, "
                    "credential_revision = credential_revision + 1 WHERE id = ?",
                    (email, user_id.value),
                )
                revoke_email_changes(connection, user_id, datetime.now(UTC).isoformat())
        except sqlite3.IntegrityError as error:
            raise _taken_or(error) from error

    def set_notification_email(self, user_id: UserId, notify_by_email: bool) -> None:
        with transaction(self._database_path) as connection:
            connection.execute(
                "UPDATE users SET notify_by_email = ? WHERE id = ?",
                (int(notify_by_email), user_id.value),
            )

    def set_instant_sync(self, user_id: UserId, wanted: bool) -> None:
        with transaction(self._database_path) as connection:
            connection.execute(
                "UPDATE users SET instant_sync = ? WHERE id = ?", (int(wanted), user_id.value)
            )

    def password_hash(self, user_id: UserId) -> str | None:
        with transaction(self._database_path) as connection:
            row = connection.execute(
                "SELECT password_hash FROM users WHERE id = ?", (user_id.value,)
            ).fetchone()
        return row[0] if row is not None and row[0] is not None else None

    def set_password_hash(self, user_id: UserId, password_hash: str) -> None:
        with transaction(self._database_path) as connection:
            connection.execute(
                "UPDATE users SET password_hash = ?, "
                "credential_revision = credential_revision + 1 WHERE id = ?",
                (password_hash, user_id.value),
            )
            revoke_email_changes(connection, user_id, datetime.now(UTC).isoformat())

    def record_sign_in(self, user_id: UserId, at: datetime) -> None:
        with _sign_in_transaction(self._database_path, timeout=self._sign_in_timeout) as connection:
            connection.execute(
                "UPDATE users SET last_sign_in_at = ? WHERE id = ?",
                (at.isoformat(), user_id.value),
            )

    def set_role(self, user_id: UserId, role: Role) -> None:
        self._guarded(
            user_id,
            lambda user: replace(user, role=role),
            "UPDATE users SET role = ? WHERE id = ?",
            (role.value, user_id.value),
        )

    def set_state(self, user_id: UserId, state: UserState) -> None:
        self._guarded(
            user_id,
            lambda user: replace(user, state=state),
            "UPDATE users SET state = ?, credential_revision = credential_revision "
            "+ CASE WHEN ? = 'disabled' THEN 1 ELSE 0 END WHERE id = ?",
            (state.value, state.value, user_id.value),
        )

    def delete(self, user_id: UserId) -> None:
        # Every owned table refers to its User or its parent with ON DELETE CASCADE (ADR 0029),
        # so one statement removes the User's accounts, rules, activity, tokens, and sessions.
        self._guarded(
            user_id, lambda _user: None, "DELETE FROM users WHERE id = ?", (user_id.value,)
        )

    def _guarded(
        self,
        user_id: UserId,
        change: Callable[[User], User | None],
        statement: str,
        parameters: tuple[str, ...],
    ) -> None:
        """Write a change to one User only if an Installation Administrator remains after it.

        The write lock is held from the check to the write, so two administrators changing each
        other at once are serialized and the second is checked against the first's result.
        """
        with transaction(self._database_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            # The User, every active administrator, and one other User when there is one: all
            # require_administrator_remains needs, however many Users the installation has.
            rows = connection.execute(
                f"""
                SELECT {_COLUMNS} FROM users
                WHERE id = :user
                    OR (role = 'installation_administrator' AND state = 'active')
                    OR id = (SELECT id FROM users WHERE id != :user LIMIT 1)
                """,  # noqa: S608
                {"user": user_id.value},
            ).fetchall()
            users = tuple(_user(row) for row in rows)
            current = next((user for user in users if user.id == user_id), None)
            if current is None:
                return
            require_administrator_remains(users, user_id, change(current))
            connection.execute(statement, parameters)
            after = change(current)
            if after is not None and after.state is UserState.DISABLED:
                revoke_email_changes(connection, user_id, datetime.now(UTC).isoformat())

    def _one(self, condition: str, *values: object) -> User | None:
        with transaction(self._database_path, timeout=self._read_timeout) as connection:
            # Interpolates only the constant columns and one of this class's own conditions.
            row = connection.execute(
                f"SELECT {_COLUMNS} FROM users WHERE {condition}",  # noqa: S608
                values,
            ).fetchone()
        return _user(row) if row is not None else None


def insert_user(connection: sqlite3.Connection, user: User, password_hash: str | None) -> None:
    """Add a User inside the caller's transaction; raises EmailTaken."""
    try:
        connection.execute(
            """
            INSERT INTO users (
                id, email, password_hash, role, state, language, notify_by_email, instant_sync,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user.id.value,
                user.email,
                password_hash,
                user.role.value,
                user.state.value,
                user.language,
                int(user.notify_by_email),
                int(user.instant_sync),
                user.created_at.isoformat(),
            ),
        )
    except sqlite3.IntegrityError as error:
        raise _taken_or(error) from error


def _taken_or(error: sqlite3.IntegrityError) -> Exception:
    """EmailTaken when another User has the email; any other refusal unchanged."""
    if "UNIQUE" in str(error) and "users.email" in str(error):
        return EmailTaken("another User signs in with this email")
    return error


def _conditions(query: UserQuery) -> tuple[list[str], list[str]]:
    conditions: list[str] = []
    parameters: list[str] = []
    if query.search:
        escaped = query.search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        conditions.append("email LIKE ? ESCAPE '\\'")
        parameters.append(f"%{escaped}%")
    if query.role is not None:
        conditions.append("role = ?")
        parameters.append(query.role.value)
    if query.state is not None:
        conditions.append("state = ?")
        parameters.append(query.state.value)
    if query.plan is not None:
        # Their own Plan, or else the Default Plan, as a Plan's listing counts who has it.
        conditions.append(
            "COALESCE(plan_key, (SELECT default_plan_key FROM installation_settings"
            " WHERE singleton = 1)) = ?"
        )
        parameters.append(query.plan.value)
    return conditions, parameters


def _user(row: sqlite3.Row) -> User:
    signed_in = row["last_sign_in_at"]
    user_id = UserId(str(row["id"]))
    return User(
        id=user_id,
        email=str(row["email"]) if row["email"] is not None else None,
        role=Role(str(row["role"])),
        state=UserState(str(row["state"])),
        created_at=datetime.fromisoformat(str(row["created_at"])),
        last_sign_in_at=datetime.fromisoformat(str(signed_in)) if signed_in else None,
        language=str(row["language"]) if row["language"] is not None else None,
        notify_by_email=bool(row["notify_by_email"]),
        instant_sync=bool(row["instant_sync"]),
        plan=_own_plan(user_id, row["plan_key"]),
    )


def _own_plan(user_id: UserId, stored: object) -> PlanKey | None:
    """The User's own Plan, or None for the Default Plan. A key this release cannot read names
    no Plan, so a key a later release wrote never stops anyone from signing in."""
    if stored is None:
        return None
    try:
        return PlanKey(str(stored))
    except InvalidPlan:
        logger.warning(
            "User %s names a plan this release cannot read; the Default Plan applies",
            user_id.value,
        )
        return None


class SqliteSessions:
    """Sessions of seven days; only each token's hash is stored."""

    def __init__(
        self, database_path: Path, clock: Clock, *, sign_in_timeout: float = BUSY_TIMEOUT_SECONDS
    ) -> None:
        self._database_path = database_path
        self._clock = clock
        self._sign_in_timeout = sign_in_timeout

    def start(
        self,
        user_id: UserId,
        password_hash: str,
        email: str | None,
        revision: int,
        browser: SignInBrowser | None = None,
    ) -> Session | None:
        token = secrets.token_urlsafe(32)
        digest = token_hash(token)
        previous = (
            token_hash(browser.previous_token) if browser and browser.previous_token else None
        )
        browser_hash = token_hash(browser.proof) if browser and browser.proof else None
        with _sign_in_transaction(self._database_path, timeout=self._sign_in_timeout) as connection:
            connection.execute("BEGIN IMMEDIATE")
            now = self._clock.now()
            expires = now + SESSION_LIFETIME
            # One statement, so a password change or reset that ends every session cannot fall
            # between the check and the insert.
            started = connection.execute(
                """
                INSERT INTO user_sessions(token_hash, user_id, created_at, expires_at, browser_hash)
                SELECT ?, id, ?, ?, ? FROM users
                WHERE id = ? AND password_hash = ? AND email IS ?
                    AND credential_revision = ? AND state = 'active'
                """,
                (
                    digest,
                    now.isoformat(),
                    expires.isoformat(),
                    browser_hash,
                    user_id.value,
                    password_hash,
                    email,
                    revision,
                ),
            ).rowcount
            if started == 1:
                if previous:
                    connection.execute(
                        "DELETE FROM user_sessions WHERE token_hash = ?", (previous,)
                    )
                if browser_hash:
                    cancel_browser(connection, browser_hash, keep_session_hash=digest)
            connection.execute(
                "DELETE FROM user_sessions WHERE expires_at <= ?", (now.isoformat(),)
            )
        return Session(token, expires, user_id) if started == 1 else None

    def user_of(self, token: str | None) -> UserId | None:
        if not token:
            return None
        with transaction(self._database_path, timeout=self._sign_in_timeout) as connection:
            row = connection.execute(
                """
                SELECT user_sessions.user_id, user_sessions.expires_at FROM user_sessions
                JOIN users ON users.id = user_sessions.user_id AND users.state = 'active'
                WHERE token_hash = ?
                """,
                (token_hash(token),),
            ).fetchone()
        if row is None or datetime.fromisoformat(str(row["expires_at"])) <= self._clock.now():
            return None
        return UserId(str(row["user_id"]))

    def end(self, token: str | None) -> None:
        if not token:
            return
        with transaction(self._database_path) as connection:
            connection.execute(
                "DELETE FROM user_sessions WHERE token_hash = ?", (token_hash(token),)
            )

    def end_all(self, user_id: UserId, *, keep: str | None = None) -> None:
        kept = token_hash(keep) if keep else None
        with transaction(self._database_path) as connection:
            connection.execute(
                "DELETE FROM user_sessions WHERE user_id = ? AND token_hash IS NOT ?",
                (user_id.value, kept),
            )
