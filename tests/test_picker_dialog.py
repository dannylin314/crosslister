"""Vinted's own dialogs must not kill a listing.

Its dialogs open unprompted — "Proof of authenticity" on bags and designer
items — and swallow the click on whatever is behind them. _click_first already
dismissed them before the save buttons; the PICKERS never did, so a dialog that
appeared while the form loaded ate the category click and the listing died with
the form half filled:

    Locator.click: Timeout 3000ms exceeded
      - locator resolved to <input ... data-testid="catalog-select-dropdown-input">
      - attempting click action

The element was found. It just wasn't reachable. Two of four listings on
13 Sep went that way, both on the category row.
"""
import pytest

from app.platforms.vinted.adapter import VintedAdapter


class Blocked(Exception):
    """Stands in for playwright's error on a click that never lands."""


@pytest.fixture(autouse=True)
def _no_playwright_error(monkeypatch):
    """The adapter catches PlaywrightError; make our stand-in count as one."""
    monkeypatch.setattr("app.platforms.vinted.adapter.PlaywrightError", Blocked)
    monkeypatch.setattr("app.platforms.vinted.adapter.human_pause",
                        lambda *a, **k: None)


class Candidate:
    """A located element that refuses clicks until the dialog is closed."""

    def __init__(self, page, name):
        self.page, self.name = page, name

    @property
    def first(self):
        return self

    def scroll_into_view_if_needed(self, timeout=None):
        pass

    def click(self, timeout=None):
        self.page.attempts.append((self.name, timeout, self.page.dialog_open))
        if self.page.dialog_open:
            raise Blocked("Timeout exceeded — attempting click action")


class Page:
    def __init__(self, dialog_open=True, closes=True):
        self.dialog_open = dialog_open
        self.closes = closes
        self.attempts = []
        self.close_clicks = 0

    # what _dismiss_modal uses
    def evaluate(self, _js, *_a):
        return self.dialog_open

    def locator(self, selector):
        if "modal" in selector.lower() or "close" in selector.lower():
            return _CloseButton(self)
        return Candidate(self, "css")

    def get_by_text(self, _text, exact=False):
        return Candidate(self, "text")

    def get_by_role(self, _role, name=None, exact=False):
        return _CloseButton(self)

    @property
    def keyboard(self):
        page = self

        class K:
            def press(self, _key):
                if page.closes:
                    page.dialog_open = False
        return K()


class _CloseButton:
    def __init__(self, page):
        self.page = page

    @property
    def first(self):
        return self

    def click(self, timeout=None):
        self.page.close_clicks += 1
        if not self.page.closes:
            raise Blocked("close button not there")
        self.page.dialog_open = False


def adapter():
    return VintedAdapter.__new__(VintedAdapter)


def test_the_dialog_is_closed_and_the_picker_opens():
    """The whole fix: close it, then the click lands."""
    page = Page(dialog_open=True)
    adapter()._open_picker(page, "category")
    assert page.close_clicks >= 1, "it never tried to close the dialog"
    assert any(blocked is False for _n, _t, blocked in page.attempts), \
        "no click was attempted with the dialog gone"


def test_a_clear_form_is_untouched():
    """No dialog, no extra work — the click lands on the first attempt."""
    page = Page(dialog_open=False)
    adapter()._open_picker(page, "category")
    assert page.close_clicks == 0
    assert len(page.attempts) == 1


def test_the_second_pass_waits_longer():
    """One blocked click used to end the job. The retry gives the page time."""
    page = Page(dialog_open=True, closes=False)   # nothing ever dismisses it
    with pytest.raises(Blocked):
        adapter()._open_picker(page, "category")
    timeouts = [t for _n, t, _b in page.attempts]
    assert max(timeouts) > 3000, f"never waited longer than the first try: {timeouts}"


def test_it_gives_up_rather_than_forcing_the_click():
    """A click forced through whatever is on top could land on the wrong
    control — which is how a save once hit delete."""
    page = Page(dialog_open=True, closes=False)
    with pytest.raises(Blocked):
        adapter()._open_picker(page, "category")


def test_an_unknown_field_is_refused():
    page = Page(dialog_open=False)
    with pytest.raises(Blocked):
        adapter()._open_picker(page, "not-a-field")
