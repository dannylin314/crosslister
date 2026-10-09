"""Filtering the inventory by the ready-to-list pool.

The plan only draws from items marked ready, so "what's left to finish" is a
view you want as often as "what's ready to go" — and neither was reachable
from the inventory page.
"""
from decimal import Decimal

import pytest

from app.models import Condition, Item, ItemStatus


@pytest.fixture()
def stock(client, session):
    """One item ready to list, one not."""
    session.add(Item(sku="CL-READY", title="Finished thing", brand="Carhartt",
                     price=Decimal("20"), quantity=1, ready_to_list=True,
                     condition=Condition.VERY_GOOD, status=ItemStatus.UNLISTED))
    session.add(Item(sku="CL-TODO", title="Half-done thing", brand="Nike",
                     price=Decimal("20"), quantity=1, ready_to_list=False,
                     condition=Condition.VERY_GOOD, status=ItemStatus.UNLISTED))
    session.commit()
    return client


def test_ready_only_shows_the_ready_pool(stock):
    html = stock.get("/?ready=yes").text
    assert "CL-READY" in html
    assert "CL-TODO" not in html


def test_not_ready_shows_what_is_left_to_finish(stock):
    html = stock.get("/?ready=no").text
    assert "CL-TODO" in html
    assert "CL-READY" not in html


def test_no_filter_shows_both(stock):
    html = stock.get("/").text
    assert "CL-READY" in html
    assert "CL-TODO" in html


def test_the_dropdown_is_on_the_page(stock):
    html = stock.get("/").text
    assert 'name="ready"' in html
    assert "Ready to list" in html
    assert "Not ready yet" in html


def test_the_choice_sticks_in_the_dropdown(stock):
    """Otherwise the page contradicts what it's actually showing."""
    html = stock.get("/?ready=no").text
    assert '<option value="no" selected>Not ready yet</option>' in html.replace(" >", ">")


def test_it_combines_with_the_other_filters(stock):
    """Filters stack — ready AND a search term, not one or the other."""
    assert "CL-READY" in stock.get("/?ready=yes&q=carhartt").text
    assert "CL-READY" not in stock.get("/?ready=yes&q=nike").text


def test_the_stock_toggle_keeps_the_ready_filter(stock, session):
    """The out-of-stock toggle rebuilds the URL from the other filters, so a
    dropped one silently resets the view. The toggle only appears when there
    is something out of stock to reveal."""
    session.add(Item(sku="CL-SOLD", title="Gone thing", price=Decimal("20"),
                     quantity=1, ready_to_list=True, condition=Condition.VERY_GOOD,
                     status=ItemStatus.SOLD))
    session.commit()
    html = stock.get("/?ready=yes").text
    assert "oos=yes" in html, "no stock toggle rendered — the test proves nothing"
    assert "ready=yes" in html, "the toggle URL lost the ready filter"
