"""What the tests of the emailed-proof APIs share: settings, privacy headers, a streamed body."""

import asyncio
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol

import httpx
from fastapi import FastAPI
from starlette.types import Message, Scope

from calendar_sync.bootstrap.config import Settings
from calendar_sync.infrastructure.security import CredentialCipher

KEY = CredentialCipher.generate_key()


def configured(path: Path, **changes: object) -> Settings:
    """An installation that can send identity email."""
    values: dict[str, Any] = {
        "master_key": KEY,
        "smtp_host": "smtp.example.test",
        "smtp_sender": "ghost@example.test",
        "public_url": "https://calendar.example.test",
    }
    values.update(changes)
    return Settings(path, **values)


class HasHeaders(Protocol):
    @property
    def headers(self) -> Mapping[str, str]: ...


def private(response: HasHeaders) -> None:
    headers = response.headers
    assert headers["cache-control"] == "no-store"
    assert headers["referrer-policy"] == "no-referrer"


def streamed(
    app: FastAPI, method: str, path: str, body: bytes, content_length: str | None
) -> httpx.Response:
    """Send `body` in three pieces with whatever length the client claims; a test client would
    always claim the true one."""
    headers = [(b"content-type", b"application/json")]
    if content_length is not None:
        headers.append((b"content-length", content_length.encode()))
    pieces = [body[:100], body[100:8000], body[8000:]]
    messages: list[Message] = []

    async def receive() -> Message:
        chunk = pieces.pop(0)
        return {"type": "http.request", "body": chunk, "more_body": bool(pieces)}

    async def send(message: Message) -> None:
        messages.append(message)

    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("192.0.2.1", 1234),
        "server": ("test", 80),
    }
    asyncio.run(app(scope, receive, send))
    return httpx.Response(messages[0]["status"], headers=messages[0]["headers"])
