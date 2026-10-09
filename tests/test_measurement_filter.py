"""Finding the items whose descriptions have no measurements.

Measurements live only in the free text of the description, so that is the only
place to look. A one-off "standardise" pass on 7 Sep rebuilt descriptions from
the stored fields and dropped the measurement block from 63 imported items;
this filter is how you find them to type back in.

Temporary in intent — delete the filter once the backlog is cleared.
"""
from decimal import Decimal

import pytest

from app.models import Condition, Item, ItemStatus

WITH = """Brand: Columbia
Size: XXL

Measurements:
Pit to Pit: 26"
Length: 30\""""

WITHOUT = """Brand: Columbia
Size: XXL

#columbia #plaidshirt"""


@pytest.fixture()
def stock(client, session):
    session.add(Item(sku="CL-HASM", title="Measured shirt", brand="Columbia",
                     price=Decimal("20"), quantity=1, description=WITH,
                     condition=Condition.VERY_GOOD, status=ItemStatus.UNLISTED))
    session.add(Item(sku="CL-NOM", title="Bare shirt", brand="Columbia",
                     price=Decimal("20"), quantity=1, description=WITHOUT,
                     condition=Condition.VERY_GOOD, status=ItemStatus.UNLISTED))
    session.add(Item(sku="CL-EMPTY", title="No description at all", brand="Nike",
                     price=Decimal("20"), quantity=1, description="",
                     condition=Condition.VERY_GOOD, status=ItemStatus.UNLISTED))
    session.commit()
    return client


def test_missing_shows_only_the_ones_to_fix(stock):
    html = stock.get("/?measure=missing").text
    assert "CL-NOM" in html
    assert "CL-EMPTY" in html, "an empty description has no measurements either"
    assert "CL-HASM" not in html


def test_has_shows_only_the_ones_already_done(stock):
    html = stock.get("/?measure=has").text
    assert "CL-HASM" in html
    assert "CL-NOM" not in html
    assert "CL-EMPTY" not in html


def test_no_filter_shows_everything(stock):
    html = stock.get("/").text
    for sku in ("CL-HASM", "CL-NOM", "CL-EMPTY"):
        assert sku in html


def test_the_match_is_case_insensitive(client, session):
    """Your older listings write "MEASUREMENTS:" in caps."""
    session.add(Item(sku="CL-CAPS", title="Shouty", price=Decimal("20"),
                     quantity=1, description="MEASUREMENTS:\nPit to Pit: 22\"",
                     condition=Condition.VERY_GOOD, status=ItemStatus.UNLISTED))
    session.commit()
    assert "CL-CAPS" not in client.get("/?measure=missing").text
    assert "CL-CAPS" in client.get("/?measure=has").text


def test_the_dropdown_is_on_the_page(stock):
    html = stock.get("/").text
    assert 'name="measure"' in html
    assert "Missing measurements" in html


def test_the_choice_sticks(stock):
    html = stock.get("/?measure=missing").text
    assert '<option value="missing" selected>' in html.replace(" >", ">")


def test_it_stacks_with_the_other_filters(stock):
    """Columbia AND missing — the way you would actually work through them."""
    assert "CL-NOM" in stock.get("/?measure=missing&q=columbia").text
    assert "CL-EMPTY" not in stock.get("/?measure=missing&q=columbia").text


def test_the_stock_toggle_keeps_it(stock, session):
    session.add(Item(sku="CL-SOLDM", title="Gone", price=Decimal("20"),
                     quantity=1, description="", condition=Condition.VERY_GOOD,
                     status=ItemStatus.SOLD))
    session.commit()
    html = stock.get("/?measure=missing").text
    assert "oos=yes" in html, "no stock toggle rendered — the test proves nothing"
    assert "measure=missing" in html, "the toggle URL dropped the filter"
