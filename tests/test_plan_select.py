"""Picking stock for the plan in bulk.

Queueing a batch meant ticking every box one at a time — thirty-odd clicks
before the "balance across accounts" option could do anything with them. The
page carries the same selection controls Inventory has, and this pins both the
markup they need and the script that drives them.
"""
import re
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models import Condition, Item, ItemStatus, VintedAccount


@pytest.fixture()
def ready_stock(client, session):
    """Two items marked ready to list, so the picker table renders."""
    for existing in session.scalars(select(VintedAccount)).all():
        existing.enabled = False
    session.add(VintedAccount(label="seller-one", profile_dir="p1", enabled=True))
    for sku, brand in (("CL-AAA", "Carhartt"), ("CL-BBB", "Lululemon")):
        session.add(Item(sku=sku, title=f"{brand} thing", brand=brand,
                         price=Decimal("20"), quantity=1, ready_to_list=True,
                         condition=Condition.VERY_GOOD, status=ItemStatus.UNLISTED))
    session.commit()
    return client


@pytest.fixture()
def page(ready_stock):
    return ready_stock.get("/plan").text


@pytest.fixture()
def script(page):
    return "\n".join(re.findall(r"<script>(.*?)</script>", page, re.S))


def test_the_picker_offers_a_select_all(page):
    assert 'id="plan-select-all"' in page
    assert page.count('class="plan-select"') == 2, "one checkbox per ready item"


def test_the_selection_controls_are_there(page):
    for element_id in ("plan-pick-all", "plan-pick-none", "plan-count", "plan-add"):
        assert f'id="{element_id}"' in page, element_id


def test_shift_click_and_row_click_are_wired(script):
    for needed in ("shiftKey", "plan-pick tbody tr", "indeterminate"):
        assert needed in script, needed


def test_no_string_literal_runs_over_a_line_break(script):
    """An odd count of quotes on a line means the string never closed — that
    is a syntax error, and it takes the whole script down with it."""
    for number, line in enumerate(script.splitlines(), 1):
        code = line.split("//")[0]
        assert code.count("'") % 2 == 0, f"line {number}: {line.strip()[:70]}"
        assert code.count('"') % 2 == 0, f"line {number}: {line.strip()[:70]}"


def test_brackets_balance(script):
    for opener, closer in (("{", "}"), ("(", ")"), ("[", "]")):
        assert script.count(opener) == script.count(closer), f"{opener}{closer}"


def test_every_element_the_script_grabs_exists(page, script):
    """getElementById on a missing id throws, taking the rest of the script
    with it."""
    for element_id in set(re.findall(r"getElementById\('([\w-]+)'\)\s*\.", script)):
        assert f'id="{element_id}"' in page, f"script dereferences #{element_id}"


def test_the_script_bails_out_when_nothing_is_ready(client, session):
    """With an empty picker the table isn't rendered, so the script must not
    touch its elements."""
    for item in session.scalars(select(Item)).all():
        item.ready_to_list = False
    session.commit()
    html = client.get("/plan").text
    assert 'id="plan-select-all"' not in html
    script = "\n".join(re.findall(r"<script>(.*?)</script>", html, re.S))
    start = script.index("plan-select-all")
    assert "if (!selectAll) return" in script[start:start + 160]
