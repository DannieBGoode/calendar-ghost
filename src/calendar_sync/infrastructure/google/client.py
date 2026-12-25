"""The part of Google's Calendar client the adapters use.

googleapiclient ships no types: it builds its methods from the API's discovery document when it
runs. These protocols name the calls, query parameters, and event properties Calendar Ghost sends,
and `tests/adapters/google/test_client.py` checks them against that document. An answered event is
untrusted JSON, so its fields stay `object` until `translation.py` has checked them.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal, NotRequired, Protocol, Required, TypedDict, Unpack


class GoogleRequest[Answer](Protocol):
    """What each method returns; nothing is sent until `execute`."""

    def execute(self) -> Answer: ...


class Page(TypedDict, total=False):
    """What surrounds the items of a listing."""

    kind: str
    items: list[dict[str, object]]
    nextPageToken: str
    nextSyncToken: str


class EventsQuery(TypedDict, total=False):
    calendarId: Required[str]
    fields: str
    maxResults: int
    pageToken: str
    privateExtendedProperty: str
    showDeleted: bool
    singleEvents: bool
    syncToken: str
    timeMin: str


class InstancesQuery(TypedDict, total=False):
    calendarId: Required[str]
    eventId: Required[str]
    fields: str
    maxResults: int
    originalStart: str
    pageToken: str
    showDeleted: bool
    timeMax: str
    timeMin: str


class EventBody(TypedDict):
    """Every property a projection may write: no attendees, conferencing, or attachments."""

    summary: str
    description: str
    location: str
    start: dict[str, str]
    end: dict[str, str]
    extendedProperties: dict[str, dict[str, str]]
    recurrence: NotRequired[list[str]]
    status: NotRequired[Literal["confirmed"]]


class Events(Protocol):
    """`events()`. Every write must ask Google to notify nobody."""

    def list(self, **query: Unpack[EventsQuery]) -> GoogleRequest[Page]: ...

    def instances(self, **query: Unpack[InstancesQuery]) -> GoogleRequest[Page]: ...

    def get(self, *, calendarId: str, eventId: str) -> GoogleRequest[Mapping[str, object]]: ...

    def insert(
        self, *, calendarId: str, body: EventBody, sendUpdates: Literal["none"]
    ) -> GoogleRequest[Mapping[str, object]]: ...

    def update(
        self, *, calendarId: str, eventId: str, body: EventBody, sendUpdates: Literal["none"]
    ) -> GoogleRequest[Mapping[str, object]]: ...

    def patch(
        self, *, calendarId: str, eventId: str, body: EventBody, sendUpdates: Literal["none"]
    ) -> GoogleRequest[Mapping[str, object]]: ...

    def delete(
        self, *, calendarId: str, eventId: str, sendUpdates: Literal["none"]
    ) -> GoogleRequest[object]: ...


class WatchableEvents(Events, Protocol):
    def watch(
        self, *, calendarId: str, body: Mapping[str, object]
    ) -> GoogleRequest[Mapping[str, object]]: ...


class Channels(Protocol):
    def stop(self, *, body: Mapping[str, str]) -> GoogleRequest[object]: ...


class CalendarList(Protocol):
    def list(self, *, pageToken: str | None) -> GoogleRequest[Page]: ...


class EventsClient(Protocol):
    def events(self) -> Events: ...


class CalendarClient(Protocol):
    def events(self) -> WatchableEvents: ...

    def channels(self) -> Channels: ...

    def calendarList(self) -> CalendarList: ...
