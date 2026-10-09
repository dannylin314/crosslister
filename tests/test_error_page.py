"""Vinted's "Something went wrong — Refresh" card is reloaded away.

Vinted sometimes serves an error card instead of the page asked for. It is
transient and the thing it asks for (reload) almost always works. Left alone it
was treated as a real page: a publish carried on against a page with no form on
it, and login checks read it as logged out — throwing away a session that was
perfectly fine.
"""
import pytest

from app.platforms.vinted import selectors as S
from app.platforms.vinted.session import on_error_page, recover_from_error_page


class Boom(Exception):
    """Stands in for playwright's error."""


@pytest.fixture(autouse=True)
def _playwright_error(monkeypatch):
    monkeypatch.setattr("app.platforms.vinted.session.PlaywrightError", Boom)


class Page:
    """A page that shows the error card until it has been reloaded enough."""

    def __init__(self, broken_for=1, reload_raises=False):
        self.broken_for = broken_for
        self.reload_raises = reload_raises
        self.reloads = 0
        self.waits = 0

    def evaluate(self, js, *_a):
        assert js is S.ERROR_PAGE_JS
        return self.broken_for > 0

    def reload(self, wait_until=None):
        if self.reload_raises:
            raise Boom("navigation failed")
        self.reloads += 1
        self.broken_for -= 1

    def wait_for_timeout(self, _ms):
        self.waits += 1


def test_a_healthy_page_is_left_alone():
    page = Page(broken_for=0)
    assert recover_from_error_page(page) is True
    assert page.reloads == 0, "a good page must not be reloaded"


def test_one_reload_clears_it():
    page = Page(broken_for=1)
    assert recover_from_error_page(page) is True
    assert page.reloads == 1


def test_a_second_reload_is_tried():
    page = Page(broken_for=2)
    assert recover_from_error_page(page) is True
    assert page.reloads == 2


def test_it_gives_up_rather_than_reloading_for_ever():
    page = Page(broken_for=99)
    assert recover_from_error_page(page) is False
    assert page.reloads == 2, "bounded"


def test_a_failed_reload_reports_failure():
    page = Page(broken_for=1, reload_raises=True)
    assert recover_from_error_page(page) is False


def test_a_page_that_cannot_be_probed_is_not_called_broken():
    """A closed page throws; that is a different problem and has its own error."""
    class Dead:
        def evaluate(self, *_a):
            raise Boom("Target page, context or browser has been closed")

    assert on_error_page(Dead()) is False


# ---- the probe itself ----

def run_probe(body_text, buttons=(), dialog_text=None):
    """Mirror of ERROR_PAGE_JS. `dialog_text` is a visible dialog's OWN text —
    the case that matters, since the card sits over a full working form."""
    WORDS = ("something went wrong", "try refreshing", "system error",
             "try again later", "an error occurred", "oops",
             "page could not be loaded", "unable to load")

    def has_words(t):
        low = (t or "").lower()
        return any(w in low for w in WORDS)

    # 1. a dialog over a working page
    if dialog_text is not None:
        text = dialog_text.strip()
        if len(text) <= 400 and has_words(text):
            return True

    body = body_text.strip()
    # 2. a refresh control plus the wording anywhere
    if has_words(body):
        for label in buttons:
            if label.strip().lower() in ("refresh", "refresh page",
                                         "refresh the page", "try again", "reload"):
                return True

    # 3. the card as a whole page
    if len(body) > 600:
        return False
    return has_words(body)


def test_the_error_card_is_recognised():
    assert run_probe("Oops! Something went wrong.", ["Refresh"])
    assert run_probe("An error occurred. Please try again later.", ["Try again"])


def test_an_ordinary_page_is_not():
    assert not run_probe("Carhartt Denim Shorts W38\n£25.00\nBuy now",
                         ["Buy now", "Make an offer"])


def test_a_listing_that_mentions_the_words_is_not_an_error_page():
    """A description saying "something went wrong with the stitching" on a
    full page must not read as a broken page — hence the length guard."""
    long_listing = ("Carhartt Denim Shorts W38. " * 30) + " something went wrong "
    assert len(long_listing) > 600
    assert not run_probe(long_listing, ["Buy now"])


def test_the_probe_is_wired_into_the_app_ready_wait():
    """The recovery is worthless if nothing calls it."""
    import inspect

    from app.platforms.vinted import session
    source = inspect.getsource(session.wait_for_app_ready)
    assert "recover_from_error_page(page)" in source


# ---- the card as it actually reads, verbatim ----

REAL_CARD = ("Sorry, something went wrong\n"
             "We’re working to solve this system error now. "
             "Try refreshing the page.")


def test_the_real_card_is_recognised_however_it_is_built():
    """Seen on 16 Sep. Matched whether or not a button is exposed, and
    whatever the button is labelled."""
    assert run_probe(REAL_CARD, ["Refresh"])
    assert run_probe(REAL_CARD, ["Refresh the page"])
    assert run_probe(REAL_CARD), "wording alone must be enough"


# ---- every navigation clears the card, not just the login check ----

def test_goto_clears_the_card_after_navigating(monkeypatch):
    """The card can be served for ANY page. Recovering only at the login check
    meant one appearing mid-flow was simply acted upon."""
    from app.platforms.vinted import session

    class Nav(Page):
        def __init__(self):
            super().__init__(broken_for=1)
            self.went = []

        def goto(self, url, **kwargs):
            self.went.append((url, kwargs.get("wait_until")))
            return "response"

    page = Nav()
    assert session.goto(page, "https://www.vinted.co.uk/items/new") == "response"
    assert page.went == [("https://www.vinted.co.uk/items/new", "domcontentloaded")]
    assert page.reloads == 1, "the card was left on screen"


def test_every_adapter_navigation_goes_through_it():
    """A page.goto() that bypasses the helper is a page nobody checks."""
    from pathlib import Path

    source = Path("app/platforms/vinted/adapter.py").read_text(encoding="utf-8")
    assert "page.goto(" not in source, "a raw navigation slipped back in"
    assert "goto(page, " in source


def test_the_post_upload_wait_recovers_too():
    """Upload clicked, Vinted answers with the card instead of the item page.
    The loop used to sit out its whole timeout staring at it."""
    import inspect

    from app.platforms.vinted.adapter import VintedAdapter
    source = inspect.getsource(VintedAdapter._wait_for_item_url)
    assert "on_error_page(page)" in source
    assert "recover_from_error_page(page)" in source


# ---- it clicks the button the card offers ----

class CardWithButton(Page):
    """The error card, with a working Refresh button."""

    def __init__(self, broken_for=1, button_label="Refresh the page"):
        super().__init__(broken_for=broken_for)
        self.button_label = button_label
        self.clicked = []

    def get_by_role(self, role, name=None, exact=False):
        page = self

        class Loc:
            @property
            def first(self):
                return self

            def click(self, timeout=None):
                if role != "button" or name not in page.button_label:
                    raise Boom("no such control")
                page.clicked.append((role, name))
                page.broken_for -= 1
        return Loc()


def test_the_refresh_button_is_clicked_not_just_reloaded():
    """What the user asked for, and what they watched not happen."""
    page = CardWithButton()
    assert recover_from_error_page(page) is True
    assert page.clicked, "the Refresh button was never clicked"
    assert page.reloads == 0, "it reloaded instead of pressing the button"


def test_a_bare_refresh_label_is_clicked_too():
    page = CardWithButton(button_label="Refresh")
    assert recover_from_error_page(page) is True
    assert page.clicked


def test_reload_is_the_fallback_when_there_is_no_button():
    """Some cards render the wording with no control at all."""
    page = Page(broken_for=1)          # no get_by_role => every click raises
    assert recover_from_error_page(page) is True
    assert page.reloads == 1


def test_the_form_filling_path_checks_for_the_card():
    """The card replaces the form without navigating, so nothing else in the
    publish flow would notice."""
    import inspect

    from app.platforms.vinted.adapter import VintedAdapter
    for method in (VintedAdapter._click_first, VintedAdapter._open_picker):
        source = inspect.getsource(method)
        assert "recover_from_error_page(page)" in source, method.__name__


# ---- the card as it really appears: a dialog over the working form ----

# Read off the screenshot taken at 21:42 on 16 Sep, mid-fill on CL-Q4U81L.
DIALOG = "\n".join([
    "Sorry, something went wrong",
    "We’re working to solve this system error now.",
    "Try refreshing the page.",
    "Refresh page",
])

# The upload form is still there behind it, fully populated — which is why a
# body-length test could never fire.
FORM_BEHIND = ("Condition Select condition Colours Select up to 2 colours "
               "Material (recommended) Select a material Pricing Price "
               "Shipping Select your parcel size The buyer always pays for "
               "postage Save draft Upload " * 4)


def test_the_dialog_over_a_full_form_is_recognised():
    """The real failure: two attempts at this missed because the probe read
    the WHOLE body, which is long, and gave up on the length guard."""
    assert len(FORM_BEHIND) > 600, "the page behind is long — that was the trap"
    assert run_probe(FORM_BEHIND + DIALOG, ["Refresh page"], dialog_text=DIALOG)


def test_it_is_found_from_the_dialog_alone():
    """Even with no button exposed to the probe."""
    assert run_probe(FORM_BEHIND + DIALOG, dialog_text=DIALOG)


def test_the_refresh_button_label_it_actually_uses():
    """The button says "Refresh page" — not "Refresh the page"."""
    from app.platforms.vinted.session import _ERROR_REFRESH_TEXTS
    assert "Refresh page" in _ERROR_REFRESH_TEXTS


def test_a_working_form_with_no_dialog_is_not_an_error():
    assert not run_probe(FORM_BEHIND, ["Upload", "Save draft"], dialog_text=None)


def test_an_ordinary_dialog_is_not_an_error_card():
    """Vinted opens its own dialogs (proof of authenticity); only the ones
    carrying the error wording count."""
    assert not run_probe(FORM_BEHIND,
                         ["Continue"],
                         dialog_text="Proof of authenticity\nContinue")


def test_a_recovery_leaves_a_trace(monkeypatch):
    """It used to happen silently, so "did it recover?" was unanswerable."""
    from app.platforms.vinted import session
    shots = []
    monkeypatch.setattr(session, "save_screenshot",
                        lambda _page, label: shots.append(label) or "")
    page = CardWithButton()
    assert recover_from_error_page(page) is True
    assert any(s.startswith("error_card_seen") for s in shots), shots
    assert "error_card_cleared" in shots, shots


def test_a_card_that_will_not_clear_says_so(monkeypatch):
    from app.platforms.vinted import session
    shots = []
    monkeypatch.setattr(session, "save_screenshot",
                        lambda _page, label: shots.append(label) or "")
    page = Page(broken_for=99)
    assert recover_from_error_page(page) is False
    assert "error_card_stuck" in shots, shots
