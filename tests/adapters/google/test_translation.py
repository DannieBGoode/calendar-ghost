import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from calendar_sync.domain.model import (
    AllDayRange,
    EventId,
    EventProjection,
    EventRef,
    EventStatus,
    InvitationResponse,
    OccurrenceIdentity,
    Recurrence,
    SyncRuleId,
    TimedInterval,
)
from calendar_sync.infrastructure.google.translation import (
    OPERATION_PROPERTY,
    ORIGINAL_START_PROPERTY,
    RULE_PROPERTY,
    projection_payload,
    to_domain_event,
)
from tests.helpers import endpoint, event


def test_google_all_day_series_translates_without_midnight_conversion() -> None:
    payload = {
        "id": "series-1",
        "etag": "revision-1",
        "summary": "Away",
        "start": {"date": "2026-08-30"},
        "end": {"date": "2026-09-01"},
        "recurrence": ["RRULE:FREQ=DAILY;COUNT=2"],
    }

    translated = to_domain_event(payload, endpoint("account", "calendar"))

    assert translated.time == AllDayRange(date(2026, 8, 30), date(2026, 9, 1))
    assert translated.recurrence == Recurrence(("RRULE:FREQ=DAILY;COUNT=2",))


def test_a_google_event_that_ends_as_it_starts_reads_as_lasting_no_time() -> None:
    instant = {"dateTime": "2026-11-22T10:00:00+01:00", "timeZone": "Europe/Madrid"}
    payload = {"id": "reminder-1", "etag": "revision-1", "start": instant, "end": instant}

    translated = to_domain_event(payload, endpoint("account", "calendar"))

    assert isinstance(translated.time, TimedInterval)
    assert translated.time.starts_at == translated.time.ends_at


def test_projection_payload_contains_private_identity_but_no_invitation_fields() -> None:
    source = event().reference
    projection = EventProjection(
        TimedInterval(
            datetime(2026, 8, 30, 10, tzinfo=UTC),
            datetime(2026, 8, 30, 11, tzinfo=UTC),
        ),
        "Busy",
    )

    payload = projection_payload(projection, SyncRuleId("rule-1"), source, "operation-1")
    private = payload["extendedProperties"]["private"]

    assert private[RULE_PROPERTY] == "rule-1"
    assert private[OPERATION_PROPERTY] == "operation-1"
    assert "attendees" not in payload
    assert "conferenceData" not in payload
    assert "attachments" not in payload


def test_managed_origin_round_trips_through_google_private_properties() -> None:
    source: EventRef = event().reference
    source_time = event().time
    assert source_time is not None
    projection = EventProjection(source_time, "Busy")
    payload = projection_payload(projection, SyncRuleId("rule-1"), source, "operation-1")
    payload.update({"id": "destination", "etag": "revision"})

    translated = to_domain_event(payload, endpoint("work", "destination"))

    assert translated.managed_origin is not None
    assert translated.managed_origin.source == source


def test_cancelled_google_tombstone_without_time_translates() -> None:
    translated = to_domain_event(
        {"id": "deleted-event", "etag": "revision-2", "status": "cancelled"},
        endpoint("account", "calendar"),
    )

    assert translated.status is EventStatus.CANCELLED
    assert translated.time is None


def test_only_https_google_event_links_are_translated() -> None:
    payload = {
        "id": "event-1",
        "etag": "revision-1",
        "start": {"dateTime": "2026-08-30T10:00:00+00:00"},
        "end": {"dateTime": "2026-08-30T11:00:00+00:00"},
    }
    calendar = endpoint("account", "calendar")

    linked = to_domain_event(
        {**payload, "htmlLink": "https://www.google.com/calendar/event?eid=synthetic"}, calendar
    )
    unsafe = to_domain_event({**payload, "htmlLink": "javascript:alert(1)"}, calendar)

    assert linked.web_link == "https://www.google.com/calendar/event?eid=synthetic"
    assert unsafe.web_link is None


FIXTURES = Path(__file__).parents[2] / "fixtures"


def _fixture(name: str) -> dict[str, object]:
    payload: dict[str, object] = json.loads((FIXTURES / name).read_text())
    return payload


def test_series_master_keeps_its_time_zone_and_recurrence_lines() -> None:
    translated = to_domain_event(_fixture("google_event_series.json"), endpoint("a", "c"))

    assert isinstance(translated.time, TimedInterval)
    assert translated.time.time_zone == "Europe/Madrid"
    assert translated.recurrence is not None
    assert translated.recurrence.lines[1].startswith("EXDATE")


def test_modified_occurrence_normalizes_its_original_start_to_utc() -> None:
    translated = to_domain_event(_fixture("google_modified_occurrence.json"), endpoint("a", "c"))

    assert translated.occurrence == OccurrenceIdentity(
        EventId("synthetic-series-001"), datetime(2026, 9, 8, 8, 0, tzinfo=UTC)
    )


def test_minimal_cancelled_occurrence_translates() -> None:
    translated = to_domain_event(_fixture("google_cancelled_occurrence.json"), endpoint("a", "c"))

    assert translated.status is EventStatus.CANCELLED
    assert translated.time is None
    assert translated.occurrence == OccurrenceIdentity(
        EventId("synthetic-series-001"), datetime(2026, 9, 22, 8, 0, tzinfo=UTC)
    )


def test_all_day_occurrence_keeps_its_original_date() -> None:
    payload = {
        "id": "series_20260908",
        "status": "cancelled",
        "recurringEventId": "series",
        "originalStartTime": {"date": "2026-09-08"},
    }

    translated = to_domain_event(payload, endpoint("a", "c"))

    assert translated.occurrence == OccurrenceIdentity(EventId("series"), date(2026, 9, 8))


def test_series_payload_writes_time_zone_and_single_payload_does_not() -> None:
    zoned = TimedInterval(
        datetime(2026, 9, 1, 8, 0, tzinfo=UTC),
        datetime(2026, 9, 1, 9, 0, tzinfo=UTC),
        "Europe/Madrid",
    )
    series_body = projection_payload(
        EventProjection(zoned, "Busy", recurrence=Recurrence(("RRULE:FREQ=WEEKLY",))),
        SyncRuleId("rule-1"),
        event().reference,
        "key",
    )
    single_body = projection_payload(
        EventProjection(zoned, "Busy"), SyncRuleId("rule-1"), event().reference, "key"
    )

    assert series_body["start"]["timeZone"] == "Europe/Madrid"
    assert series_body["end"]["timeZone"] == "Europe/Madrid"
    assert "timeZone" not in single_body["start"]


def test_occurrence_payload_records_the_original_start() -> None:
    body = projection_payload(
        EventProjection(
            TimedInterval(
                datetime(2026, 9, 8, 8, 0, tzinfo=UTC), datetime(2026, 9, 8, 9, 0, tzinfo=UTC)
            ),
            "Busy",
        ),
        SyncRuleId("rule-1"),
        event().reference,
        "key",
        original_start=datetime(2026, 9, 8, 8, 0, tzinfo=UTC),
    )

    private = body["extendedProperties"]["private"]
    assert private[ORIGINAL_START_PROPERTY] == "2026-09-08T08:00:00Z"
    assert "attendees" not in body


def _timed(**fields: object) -> dict[str, object]:
    return {
        "id": "event-1",
        "etag": "revision-1",
        "summary": "Planning",
        "start": {"dateTime": "2026-08-30T10:00:00Z"},
        "end": {"dateTime": "2026-08-30T11:00:00Z"},
        **fields,
    }


def test_guests_are_attendee_addresses_without_their_responses() -> None:
    payload = _timed(
        attendees=[
            {"email": "Ben@Example.com", "responseStatus": "accepted"},
            {"email": "ana@example.com", "responseStatus": "declined", "displayName": "Ana"},
            {"responseStatus": "needsAction"},
        ]
    )

    translated = to_domain_event(payload, endpoint("account", "calendar"))

    assert translated.guests == ("ana@example.com", "ben@example.com")


def test_an_event_without_attendees_has_no_guests() -> None:
    translated = to_domain_event(_timed(), endpoint("account", "calendar"))

    assert translated.guests == ()
    assert translated.conferencing == ()


def test_a_guest_list_google_shortened_is_unknown() -> None:
    payload = _timed(attendees=[{"email": "ana@example.com"}], attendeesOmitted=True)

    assert to_domain_event(payload, endpoint("account", "calendar")).guests is None


def test_conferencing_is_every_entry_point_and_the_meet_link() -> None:
    payload = _timed(
        hangoutLink="https://meet.google.com/abc-defg-hij",
        conferenceData={
            "entryPoints": [
                {"entryPointType": "video", "uri": "https://meet.google.com/abc-defg-hij"},
                {"entryPointType": "phone", "uri": "tel:+34-900-000-000", "pin": "1234"},
            ]
        },
    )

    translated = to_domain_event(payload, endpoint("account", "calendar"))

    assert translated.conferencing == (
        "https://meet.google.com/abc-defg-hij",
        "tel:+34-900-000-000",
    )


def test_a_cancelled_tombstone_has_unknown_guests_and_conferencing() -> None:
    payload = {"id": "event-1", "status": "cancelled"}

    translated = to_domain_event(payload, endpoint("account", "calendar"))

    assert translated.guests is None
    assert translated.conferencing is None


@pytest.mark.parametrize(
    ("status", "response"),
    [
        ("accepted", InvitationResponse.ACCEPTED),
        ("tentative", InvitationResponse.TENTATIVE),
        ("declined", InvitationResponse.DECLINED),
        ("needsAction", InvitationResponse.AWAITING),
        ("unheard-of", InvitationResponse.ACCEPTED),
    ],
)
def test_the_response_is_the_calendars_own_attendee_entry(
    status: str, response: InvitationResponse
) -> None:
    payload = _timed(
        attendees=[
            {"email": "organizer@example.com", "organizer": True, "responseStatus": "accepted"},
            {"email": "me@example.com", "self": True, "responseStatus": status},
            {"email": "ana@example.com", "responseStatus": "declined"},
        ]
    )

    assert to_domain_event(payload, endpoint("account", "calendar")).response is response


def test_an_event_the_calendar_was_not_invited_to_counts_as_accepted() -> None:
    others = _timed(attendees=[{"email": "ana@example.com", "responseStatus": "declined"}])

    for payload in (_timed(), others):
        translated = to_domain_event(payload, endpoint("account", "calendar"))
        assert translated.response is InvitationResponse.ACCEPTED


@pytest.mark.parametrize(
    ("event_type", "is_birthday"),
    [("birthday", True), ("default", False), ("outOfOffice", False), (None, False)],
)
def test_only_a_google_birthday_event_reads_as_a_birthday(
    event_type: str | None, is_birthday: bool
) -> None:
    # Google keeps contacts' birthdays among the primary calendar's own events (eventType).
    payload = _timed() if event_type is None else _timed(eventType=event_type)

    assert to_domain_event(payload, endpoint("account", "calendar")).is_birthday is is_birthday


@pytest.mark.parametrize(
    ("settings", "visible"),
    [
        ({}, True),
        ({"guestsCanSeeOtherGuests": False}, False),
        ({"attendeesOmitted": True}, False),
    ],
)
def test_google_only_shares_visible_complete_guest_lists(
    settings: dict[str, object], visible: bool
) -> None:
    payload = {
        "id": "guest-event",
        "start": {"date": "2026-08-30"},
        "end": {"date": "2026-08-31"},
        "attendees": [
            {"email": "organizer@example.test", "organizer": True},
            {"email": "avery@example.test", "displayName": "Avery Chen"},
        ],
        **settings,
    }
    translated = to_domain_event(payload, endpoint("account", "calendar"))

    assert [guest.description_line() for guest in translated.shareable_guests] == (
        ["Avery Chen (avery@example.test)"] if visible else []
    )
