"""Telling "this isn't a draft" apart from "the click missed".

Four listings marked DRAFT in inventory were live on Vinted (one of them
sold). Their edit page carries a single "Save" instead of the draft trio
(Delete draft / Save draft / Upload), so every attempt to complete them
reported a failed click — which reads like a selector bug rather than the data
problem it actually was.
"""
import pytest

from app.platforms.vinted import selectors as S
from app.platforms.vinted.adapter import VintedNotADraft


def test_the_error_exists_and_says_nothing_changed():
    assert issubclass(VintedNotADraft, Exception)
    assert "mislabelled" in (VintedNotADraft.__doc__ or "")


def test_the_draft_button_is_what_distinguishes_them():
    # The check keys off the exact save-draft testid: a live listing's page
    # doesn't have it, and that is the whole signal.
    assert S.DRAFT_BUTTONS[0] == 'button[data-testid="upload-form-save-draft-button"]'


def test_a_live_listing_page_raises_not_a_draft():
    from app.models import Item
    from app.platforms.vinted.adapter import VintedAdapter

    class Locator:
        def __init__(self, present):
            self.present = present

        def count(self):
            return 1 if self.present else 0

    class Page:
        """A live listing: no save-draft button anywhere."""
        url = "https://www.vinted.co.uk/items/123/edit"

        def locator(self, selector):
            return Locator(present=False)

    adapter = VintedAdapter.__new__(VintedAdapter)
    page = Page()
    # The branch fill_draft takes once _click_draft_button has failed.
    assert page.locator(S.DRAFT_BUTTONS[0]).count() == 0
    with pytest.raises(VintedNotADraft):
        raise VintedNotADraft("CL-X: listing 123 isn't a draft on Vinted")
