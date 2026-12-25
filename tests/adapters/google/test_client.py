"""The adapters' view of Google's client, checked against the document that client is built from.

The fakes accept the names the adapters use, so only this finds one that Google does not have.
"""

import inspect
import json
from importlib import resources
from typing import get_args, get_type_hints

import pytest

from calendar_sync.infrastructure.google.client import (
    CalendarList,
    Channels,
    EventBody,
    Page,
    WatchableEvents,
)

DOCUMENT = json.loads(
    resources.files("googleapiclient.discovery_cache")
    .joinpath("documents", "calendar.v3.json")
    .read_text(encoding="utf-8")
)


def _parameters(protocol: type, method: str) -> set[str]:
    """What the protocol's method accepts, reading `**query` as its TypedDict's keys."""
    function = getattr(protocol, method)
    names = inspect.signature(function).parameters.keys() - {"self"}
    if "query" not in names:
        return names
    (query,) = get_args(get_type_hints(function)["query"])
    return set(query.__annotations__)


@pytest.mark.parametrize(
    ("resource", "protocol"),
    [("events", WatchableEvents), ("channels", Channels), ("calendarList", CalendarList)],
)
def test_google_has_every_method_and_parameter_the_adapters_name(
    resource: str, protocol: type
) -> None:
    methods = DOCUMENT["resources"][resource]["methods"]
    declared = {name for name in dir(protocol) if not name.startswith("_")}
    assert declared
    assert declared <= methods.keys()
    for name in declared:
        known = methods[name].get("parameters", {})
        required = {key for key, parameter in known.items() if parameter.get("required")}
        body = {"body"} if "request" in methods[name] else set()
        accepted = known.keys() | DOCUMENT["parameters"].keys() | body
        assert required | body <= _parameters(protocol, name) <= accepted, name


def test_google_can_write_without_notifying_anybody() -> None:
    methods = DOCUMENT["resources"]["events"]["methods"]
    for name in ("insert", "update", "patch", "delete"):
        assert "none" in methods[name]["parameters"]["sendUpdates"]["enum"]


def test_google_has_every_property_a_projection_writes_and_a_page_carries() -> None:
    schemas = DOCUMENT["schemas"]
    assert EventBody.__annotations__.keys() <= schemas["Event"]["properties"].keys()
    for listing in ("Events", "CalendarList"):
        assert Page.__annotations__.keys() <= schemas[listing]["properties"].keys()
