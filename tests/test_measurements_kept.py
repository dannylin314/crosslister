"""Measurements typed on the form must survive, whatever the AI replied.

The AI is told never to invent measurements, so they are the one part of a
listing that can only come from the seller. When the AI's reply carried its own
written description the form's measurements were dropped on the floor —
silently, with the listing looking perfectly fine. Nine Montbell jackets went
out that way.
"""
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.ai_listing import build_description, with_measurements
from app.models import Item, ItemStatus

AI_BODY = """Brand: Montbell
Style/Model: Long Down Puffer Coat
Colour: Brown
Size: Medium (95)
Condition: Very Good

#montbell #downcoat #gorpcore"""

MEASURED = {"pit_to_pit": '22"', "length": '38"'}


def test_the_measurements_land_in_an_ai_written_description():
    out = with_measurements(AI_BODY, MEASURED)
    assert "Measurements:" in out
    assert 'Pit to Pit: 22"' in out
    assert 'Length: 38"' in out


def test_the_guide_explains_each_row():
    out = with_measurements(AI_BODY, MEASURED)
    assert "Measurement Guide:" in out
    assert "Armpit to armpit" in out


def test_the_size_line_points_at_them():
    out = with_measurements(AI_BODY, MEASURED)
    assert "Size: Medium (95) (See Measurements)" in out


def test_hashtags_stay_at_the_bottom():
    """They read as a closing block; measurements belong above them."""
    out = with_measurements(AI_BODY, MEASURED)
    assert out.rstrip().endswith("#montbell #downcoat #gorpcore")
    assert out.index("Measurements:") < out.index("#montbell")


def test_blank_measurements_change_nothing():
    assert with_measurements(AI_BODY, {}) == AI_BODY
    assert with_measurements(AI_BODY, None) == AI_BODY
    assert with_measurements(AI_BODY, {"pit_to_pit": "", "length": "  "}) == AI_BODY


def test_re_running_does_not_stack_them():
    once = with_measurements(AI_BODY, MEASURED)
    assert with_measurements(once, MEASURED) == once


def test_a_description_with_no_hashtags_just_gets_them_appended():
    body = "Brand: Montbell\nSize: Medium\nCondition: Very Good"
    out = with_measurements(body, MEASURED)
    assert out.rstrip().endswith('Length: 38"')


def test_only_the_rows_supplied_appear():
    out = with_measurements(AI_BODY, {"pit_to_pit": '22"'})
    assert "Pit to Pit" in out
    assert "Inseam" not in out
    assert "Collar" not in out


def test_the_json_path_still_folds_them_in():
    """The other branch — a JSON reply with no written description — always
    worked, and must keep working."""
    out = build_description(
        {"brand": "Montbell", "style": "Down Parka", "size": "Medium (95)"},
        MEASURED)
    assert 'Pit to Pit: 22"' in out
    assert "(See Measurements)" in out


# ---- through the route ----

@pytest.fixture()
def item(session):
    it = Item(sku="CL-MEAS", title="New item", price=Decimal("0"), quantity=1,
              status=ItemStatus.UNLISTED)
    session.add(it)
    session.commit()
    return it


def test_the_route_keeps_measurements_from_a_written_reply(client, session, item):
    """The whole bug, end to end: a reply carrying its own description, with
    measurements typed alongside it."""
    import json
    client.post(f"/items/{item.id}/ai-apply", data={
        "ai_json": json.dumps({"title": "Montbell Down Coat",
                               "description": AI_BODY}),
        "pit_to_pit": '22"', "length": '38"',
    }, follow_redirects=False)
    # the test session's read transaction predates the route's write, and the
    # item is already in its identity map — both have to be let go of
    session.rollback()
    session.expire_all()
    fresh = session.scalars(select(Item).where(Item.sku == "CL-MEAS")).one()
    assert 'Pit to Pit: 22"' in fresh.description
    assert "Measurement Guide:" in fresh.description
