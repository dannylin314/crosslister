"""The dashboard's inline script must actually parse.

A newline written into a JS string literal is a syntax error, and one broke the
entire script — row selection, select-all, shift-click and the bulk bar all
stopped working at once, with nothing to see but a dead checkbox.
"""
import re
from decimal import Decimal

import pytest

from app.models import Condition, Item, ItemStatus


@pytest.fixture()
def stocked(client, session):
    """A page with a row in it: the bulk bar only renders when there's stock,
    and that's the state the selection code has to work in."""
    session.add(Item(sku="CL-ROW", title="A thing", brand="Nike",
                     price=Decimal("20"), quantity=1,
                     condition=Condition.VERY_GOOD, status=ItemStatus.UNLISTED))
    session.commit()
    return client


@pytest.fixture()
def script(stocked):
    html = stocked.get("/").text
    return "\n".join(re.findall(r"<script>(.*?)</script>", html, re.S))


def test_no_string_literal_runs_over_a_line_break(script):
    """An odd count of quotes on a line means the string never closed."""
    for number, line in enumerate(script.splitlines(), 1):
        code = line.split("//")[0]
        assert code.count("'") % 2 == 0, f"line {number}: {line.strip()[:70]}"
        assert code.count('"') % 2 == 0, f"line {number}: {line.strip()[:70]}"


def test_brackets_balance(script):
    for opener, closer in (("{", "}"), ("(", ")"), ("[", "]")):
        assert script.count(opener) == script.count(closer), f"{opener}{closer}"


def test_the_script_bails_out_when_there_is_no_bulk_bar(script):
    """An empty inventory renders no bulk bar; the script must not touch it."""
    start = script.index("bulk-bar")
    assert "if (!bar) return" in script[start:start + 140]


def test_the_selection_handlers_are_present(script):
    for needed in ("row-select", "select-all", "refresh", "shiftKey"):
        assert needed in script, needed


def test_every_element_the_script_grabs_exists_in_the_page(stocked):
    """getElementById on a missing id throws, taking the rest of the script
    with it — which is how a bulk button could break row selection.

    Only ids dereferenced on the spot count: ones assigned to a variable are
    null-checked first (the lot picker only renders when lots exist)."""
    html = stocked.get("/").text
    script = "\n".join(re.findall(r"<script>(.*?)</script>", html, re.S))
    for element_id in set(re.findall(r"getElementById\('([\w-]+)'\)\s*\.", script)):
        assert f'id="{element_id}"' in html, f"script dereferences #{element_id}"
