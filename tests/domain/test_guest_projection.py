from dataclasses import replace

from calendar_sync.domain.guests import Guest
from calendar_sync.domain.model import ProjectionContent, TransformationPolicy
from calendar_sync.domain.services import EventProjector
from tests.helpers import event, rule


def test_guest_descriptions_follow_the_rule_policy() -> None:
    source = replace(
        event(),
        description="Bring the agenda",
        shareable_guests=(Guest("avery@example.test", "Avery Chen"), Guest("robin@example.test")),
    )
    opted_in = replace(
        rule(),
        transformation=TransformationPolicy(
            content=ProjectionContent.DETAILS, include_guest_list=True
        ),
    )
    projector = EventProjector()
    assert projector.project(source, opted_in).description == (
        "Bring the agenda\n\nGuests\nAvery Chen (avery@example.test)\nrobin@example.test"
    )
    assert (
        projector.project(replace(source, shareable_guests=()), opted_in).description
        == source.description
    )
    opted_out = replace(
        opted_in, transformation=replace(opted_in.transformation, include_guest_list=False)
    )
    assert projector.project(source, opted_out).description == source.description
    busy = replace(opted_in, transformation=TransformationPolicy(include_guest_list=True))
    assert not busy.transformation.include_guest_list
    assert projector.project(source, busy).description == ""


def test_guest_name_is_single_line_text_in_html_capable_descriptions() -> None:
    guest = Guest.from_values(" AVERY@example.test ", "Avery\n<script>")
    assert guest is not None
    assert guest.description_line() == "Avery \u2039script\u203a (avery@example.test)"
