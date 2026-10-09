"""The JavaScript we inject has to survive being a Python string.

A regex written as "\b" in a non-raw Python string becomes a BACKSPACE
character, and the browser then matches nothing at all - silently. That is how
the wardrobe scraper stopped noticing hidden items, and it gives no error: the
JS runs fine, it just never matches.
"""
import re

from app.platforms.vinted import selectors as S

CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def js_blocks():
    return {name: value for name, value in vars(S).items()
            if isinstance(value, str) and ("=>" in value or "function" in value)}


def test_no_js_block_contains_a_control_character():
    for name, block in js_blocks().items():
        found = CONTROL.search(block)
        assert not found, (
            f"{name} contains {found.group()!r} - a regex escape was written in a "
            f"non-raw string, so the browser sees a control character")


def test_the_grid_scraper_still_looks_for_its_badges():
    js = S.EXTRACT_GRID_JS
    for word in ("Hidden", "Draft", "Sold"):
        # raw f-string on purpose: writing it any other way is the very bug
        # this test exists to catch
        assert rf"\b{word}\b" in js, (
            f"the {word} badge test lost its word boundaries")


def test_the_grid_scraper_reports_drafts():
    """A draft has an item id and a card like any other; only the badge says
    it isn't live."""
    assert "draft:" in S.EXTRACT_GRID_JS
