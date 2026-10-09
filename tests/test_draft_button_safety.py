"""A 'save' click must never be able to land on 'delete'.

A comma-joined selector cost a real draft: Playwright resolves a comma-list in
DOM order, and Vinted renders "Delete draft" before "Save draft" on a draft's
edit page, so `.first` deleted it. These lock in the two things that prevented
a repeat: candidates are separate (tried in order) and loose ones exclude
delete.
"""
import pytest

from app.platforms.vinted import selectors as S
from app.platforms.vinted.adapter import VintedAdapter


DELETE_TESTIDS = ("upload-form-delete-draft-button", "item-delete-button")


def _matches(selector: str, testid: str) -> bool:
    """Would this selector match a <button data-testid="{testid}">?"""
    if ":not([data-testid*=\"delete\"])" in selector and "delete" in testid:
        return False
    core = selector.split(":not")[0]
    if f'data-testid="{testid}"' in core:
        return True
    if 'data-testid*=' in core:
        needle = core.split('data-testid*="')[1].split('"')[0]
        return needle in testid
    return 'button[type="submit"]' in core   # a delete button can be a submit


@pytest.mark.parametrize("selectors", [S.DRAFT_BUTTONS, S.SUBMIT_BUTTONS])
def test_no_candidate_can_match_a_delete_button(selectors):
    for selector in selectors:
        for testid in DELETE_TESTIDS:
            assert not _matches(selector, testid), (selector, testid)


@pytest.mark.parametrize("selectors", [S.DRAFT_BUTTONS, S.SUBMIT_BUTTONS])
def test_candidates_stay_separate(selectors):
    # One comma-list is exactly the shape that let DOM order pick the loser.
    assert isinstance(selectors, tuple) and len(selectors) >= 2
    for selector in selectors:
        assert "," not in selector, selector


def test_first_candidate_is_the_exact_testid():
    assert S.DRAFT_BUTTONS[0] == 'button[data-testid="upload-form-save-draft-button"]'
    assert S.SUBMIT_BUTTONS[0] == 'button[data-testid="upload-form-save-button"]'


def test_draft_text_labels_are_not_substrings_of_delete():
    # get_by_text(..., exact=False) means "Draft" also matches "Delete draft".
    for text in S.DRAFT_BUTTON_TEXTS:
        assert text.lower() not in "delete draft", text


def test_click_first_tries_in_order_and_stops():
    """Order comes from us, not from the DOM."""
    tried = []

    class Locator:
        def __init__(self, selector):
            self.selector = selector

        @property
        def first(self):
            return self

        def scroll_into_view_if_needed(self, timeout=None):
            return None

        def click(self, timeout=None):
            tried.append(self.selector)
            if "save-draft" not in self.selector:
                from playwright.sync_api import Error
                raise Error("not here")

    class Page:
        def locator(self, selector):
            return Locator(selector)

        def evaluate(self, _js, *_args):
            return False                      # no dialog covering the form

    adapter = VintedAdapter.__new__(VintedAdapter)
    assert adapter._click_first(Page(), S.DRAFT_BUTTONS, 100) is True
    assert tried == [S.DRAFT_BUTTONS[0]]      # stopped at the exact match


def test_a_button_out_of_view_is_scrolled_to_before_clicking():
    """A filled form thrown away unsaved is the worst outcome here."""
    events = []

    class Locator:
        def __init__(self, selector):
            self.selector = selector

        @property
        def first(self):
            return self

        def scroll_into_view_if_needed(self, timeout=None):
            events.append("scroll")

        def click(self, timeout=None):
            events.append("click")

    class Page:
        def locator(self, selector):
            return Locator(selector)

        def evaluate(self, _js, *_args):
            return False                      # no dialog covering the form

    adapter = VintedAdapter.__new__(VintedAdapter)
    assert adapter._click_first(Page(), S.DRAFT_BUTTONS, 100) is True
    assert events == ["scroll", "click"]
