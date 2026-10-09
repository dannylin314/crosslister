"""Deleting a Vinted listing must be CONFIRMED gone before the app records it.

The relist flow deletes first and then reposts; if a failed delete were recorded
as a success, the repost would put a second copy of a still-live listing up.
"""
import importlib

import pytest
from playwright.sync_api import Error as PlaywrightError

from app.platforms.base import ListingRef
from app.models import Platform


def mod():
    """Resolve the adapter module late: another test reloads it, which rebinds
    its classes — a module-level import here would hold stale ones and make
    `pytest.raises` miss the exception depending on test order."""
    return importlib.import_module("app.platforms.vinted.adapter")

ITEM_URL = "https://www.vinted.co.uk/items/12345"


class FakeResponse:
    def __init__(self, status):
        self.status = status


#: what a real own-item page offers (from the live markup):
#:   <button data-testid="item-delete-button" ...><span>Delete</span></button>
DIRECT_DELETE = '[data-testid="item-delete-button"]'
ACTIONS_MENU = '[data-testid="item-actions-menu"]'
CONFIRM = '[data-testid="delete-item-modal-confirm-button"]'


class FakePage:
    """Just enough Page for the delete flow: a scripted sequence of page states,
    plus the set of controls that actually exist on the page."""

    def __init__(self, states, click_error=False, present=(DIRECT_DELETE, CONFIRM),
                 goto_errors=0):
        # states: list of (status, url, body) applied in order on each goto()
        self.states = list(states)
        self.state = self.states.pop(0)
        self.click_error = click_error
        self.present = set(present)
        self.goto_errors = goto_errors   # navigations that raise before settling
        self.clicks = []
        self.gotos = 0

    def _matches(self, selector: str) -> bool:
        """A comma-separated selector matches if any of its parts is present."""
        return any(part.strip() in self.present for part in selector.split(","))

    def goto(self, url, **kw):
        self.gotos += 1
        if self.goto_errors > 0:
            self.goto_errors -= 1
            raise PlaywrightError(
                "page.goto: net::ERR_ABORTED; maybe frame was detached?")
        if self.states:
            self.state = self.states.pop(0)
        if self.state[0] == "boom":
            raise PlaywrightError("navigation failed")
        return FakeResponse(self.state[0])

    def wait_for_timeout(self, ms):
        pass

    @property
    def url(self):
        return self.state[1]

    def evaluate(self, script, *a):
        return self.state[2]

    def locator(self, selector):
        page = self

        class Loc:
            @property
            def first(self):
                return self

            def is_visible(self, **kw):
                return page._matches(selector)

            def click(self, **kw):
                if not page._matches(selector):
                    raise PlaywrightError(f"no element for {selector}")
                page.clicks.append(selector)
                if page.click_error:
                    raise PlaywrightError("element not clickable")

        return Loc()

    def screenshot(self, **kw):
        pass

    def title(self):
        return ""


LIVE = (200, ITEM_URL, "Nike hoodie grey\n£25.00\nBuy now")
GONE_404 = (404, ITEM_URL, "")
GONE_TEXT = (200, ITEM_URL, "Sorry, this item is no longer available")
GONE_REDIRECT = (200, "https://www.vinted.co.uk/member/3174505888", "My wardrobe")
BLOCKED = (200, ITEM_URL, "Please verify you are a human")
# Vinted's real 404 (screenshotted 2026-08-23): served on the item URL with a
# 200 and no redirect, so the body text is the only signal that it's gone.
GONE_404_PAGE = (200, ITEM_URL,
                 "Page not found\nCheck the link is correct, or browse the "
                 "catalogue for your next great find. Need help? Visit our "
                 "Help Centre.\nExplore Vinted\nVisit Help Center")


@pytest.fixture()
def adapter(monkeypatch, data_dir):
    m = mod()

    a = m.VintedAdapter()
    monkeypatch.setattr(a.limiter, "check_and_record", lambda *a, **k: None)
    monkeypatch.setattr(m, "require_logged_in", lambda page: None)
    monkeypatch.setattr(m, "save_screenshot", lambda page, label: "shot.png")
    monkeypatch.setattr(m, "human_pause", lambda *a, **k: None)
    monkeypatch.setattr(a, "_pause", lambda: None)
    monkeypatch.setattr(a.notifier, "send", lambda msg: None)
    return a


def run_delist(adapter, monkeypatch, page, on_manual_close=None):
    from contextlib import contextmanager

    m = mod()

    @contextmanager
    def fake_browser(profile=""):
        yield ("ctx", page)

    def fake_wait(context, timeout_s=600):
        if on_manual_close:
            on_manual_close(page)

    monkeypatch.setattr(m, "vinted_browser", fake_browser)
    monkeypatch.setattr(m, "wait_for_manual_close", fake_wait)
    adapter.delist(ListingRef(platform=Platform.VINTED, listing_id="12345",
                              url=ITEM_URL))
    return page


# ---------- what counts as "gone" ----------

@pytest.mark.parametrize("state,expected", [
    (GONE_404, True),
    ((410, ITEM_URL, ""), True),
    (GONE_TEXT, True),
    (GONE_REDIRECT, True),
    (LIVE, False),
    (GONE_404_PAGE, True),    # soft 404 on the item URL = deleted
    (BLOCKED, None),          # a bot-wall is not proof of anything
    ((429, ITEM_URL, ""), None),
    ((503, ITEM_URL, ""), None),
    (("boom", ITEM_URL, ""), None),
])
def test_listing_state_verdicts(adapter, state, expected):
    assert adapter._listing_state(FakePage([state]), ITEM_URL, "12345") is expected


# ---------- the delete flow ----------

def test_delete_uses_the_button_on_the_item_page(adapter, monkeypatch):
    """The live page has a direct Delete button — no actions menu involved."""
    page = run_delist(adapter, monkeypatch, FakePage([LIVE, LIVE, GONE_404]))
    assert any(DIRECT_DELETE in c for c in page.clicks), page.clicks
    assert not any(ACTIONS_MENU in c for c in page.clicks), "went hunting in a menu"
    assert any(CONFIRM in c for c in page.clicks), "never confirmed the dialog"
    assert page.gotos >= 2, "must re-load the item page to verify the delete"


def test_delete_falls_back_to_the_actions_menu(adapter, monkeypatch):
    """Older/variant layouts hide Delete behind a '...' menu."""
    page = run_delist(adapter, monkeypatch, FakePage(
        [LIVE, LIVE, GONE_404],
        present=(ACTIONS_MENU, '[role="menuitem"]:text-is("Delete")', CONFIRM)))
    assert any(ACTIONS_MENU in c for c in page.clicks), page.clicks


def test_delete_without_a_confirm_dialog_still_works(adapter, monkeypatch):
    """If Vinted deletes without asking, the missing dialog isn't a failure —
    the verification decides."""
    page = run_delist(adapter, monkeypatch, FakePage(
        [LIVE, LIVE, GONE_404], present=(DIRECT_DELETE,)))
    assert any(DIRECT_DELETE in c for c in page.clicks)


def test_no_delete_button_anywhere_is_not_a_silent_success(adapter, monkeypatch):
    with pytest.raises(mod().VintedActionIncomplete):
        run_delist(adapter, monkeypatch,
                   FakePage([LIVE, LIVE, LIVE], present=()))


def test_delete_that_leaves_the_listing_live_is_not_reported_as_success(adapter,
                                                                       monkeypatch):
    """The dangerous case: clicks 'work' but the listing is still up. Silently
    accepting that is what would let a relist post a duplicate."""
    with pytest.raises(mod().VintedActionIncomplete):
        run_delist(adapter, monkeypatch, FakePage([LIVE, LIVE, LIVE, LIVE]))


def test_an_unreadable_page_is_never_taken_as_deleted(adapter, monkeypatch):
    with pytest.raises(mod().VintedActionIncomplete):
        run_delist(adapter, monkeypatch, FakePage([LIVE, LIVE, BLOCKED, BLOCKED]))


def test_a_delete_finished_by_hand_is_accepted(adapter, monkeypatch):
    """Clicks fail, the seller deletes it in the open window — the app must
    notice instead of insisting the listing is still live."""
    def deleted_by_hand(page):
        page.states.append(GONE_404)

    page = FakePage([LIVE, LIVE], click_error=True)
    run_delist(adapter, monkeypatch, page, on_manual_close=deleted_by_hand)


def test_clicks_failing_and_nothing_deleted_still_raises(adapter, monkeypatch):
    with pytest.raises(mod().VintedActionIncomplete):
        run_delist(adapter, monkeypatch, FakePage([LIVE, LIVE, LIVE],
                                                  click_error=True))


def test_the_real_button_markup_matches_the_selector():
    """Guard the selector against the markup Vinted actually serves."""
    from app.platforms.vinted import selectors as S
    markup = ('<button type="button" class="web_ui__Button__button '
              'web_ui__Button__outlined web_ui__Button__medium '
              'web_ui__Button__warning web_ui__Button__truncated" '
              'data-testid="item-delete-button"><span '
              'class="web_ui__Button__content"><span '
              'class="web_ui__Button__label">Delete</span></span></button>')
    assert 'data-testid="item-delete-button"' in markup
    assert '[data-testid="item-delete-button"]' in S.ITEM_DELETE_BUTTON
    # and it stays reachable from the menu path too
    assert '[data-testid="item-delete-button"]' in S.DELETE_MENU_ENTRY


def test_already_deleted_listing_is_a_no_op(adapter, monkeypatch):
    """A retry after a half-finished attempt shouldn't fail on a missing menu."""
    page = run_delist(adapter, monkeypatch, FakePage([GONE_404]))
    assert page.clicks == []


# ---------- the selectors themselves ----------

def _browser_page():
    """A blank local page in headless chromium, or None if it isn't installed.
    No network, no Vinted — this is purely to run Playwright's selector engine."""
    from playwright.sync_api import sync_playwright
    try:
        pw = sync_playwright().start()
        browser = pw.chromium.launch(headless=True)
    except Exception:
        return None, None, None
    return pw, browser, browser.new_page()


REAL_ITEM_PAGE = (
    "<html><body><h1>Nike hoodie grey</h1>"
    '<button type="button" class="web_ui__Button__button web_ui__Button__outlined '
    'web_ui__Button__medium web_ui__Button__warning web_ui__Button__truncated" '
    'data-testid="item-delete-button"><span class="web_ui__Button__content">'
    '<span class="web_ui__Button__label">Delete</span></span></button>'
    "</body></html>"
)


def test_selectors_parse_and_match_the_real_markup():
    """Playwright parses a comma-separated list as ONE css selector, so mixing
    in a `text="..."` engine selector silently breaks every alternative in it.
    A fake page can't catch that — only the real engine can."""
    from app.platforms.vinted import selectors as S

    pw, browser, page = _browser_page()
    if page is None:
        pytest.skip("chromium not installed")
    try:
        page.set_content(REAL_ITEM_PAGE)
        assert page.locator(S.ITEM_DELETE_BUTTON).count() == 1
        assert page.locator(S.DELETE_MENU_ENTRY).count() >= 1

        page.set_content('<html><body><button data-testid="item-actions-menu">…</button>'
                         '<div role="menu"><div role="menuitem">Hide</div>'
                         '<div role="menuitem">Delete</div></div></body></html>')
        assert page.locator(S.ITEM_MENU_BUTTON).count() == 1
        assert page.locator(S.DELETE_MENU_ENTRY).count() >= 1

        page.set_content('<html><body><div role="dialog"><h2>Delete item?</h2>'
                         "<button>Cancel</button><button>Delete</button>"
                         "</div></body></html>")
        assert page.locator(S.DELETE_CONFIRM_BUTTON).count() >= 1

        # nothing in the module may be an unparseable selector
        page.set_content("<html><body></body></html>")
        broken = []
        for name in dir(S):
            if name.startswith("_") or name.endswith("_JS") or "URL" in name:
                continue
            value = getattr(S, name)
            for sel in ([value] if isinstance(value, str)
                        else value if isinstance(value, list) else []):
                if not isinstance(sel, str) or not sel.strip():
                    continue
                try:
                    page.locator(sel).count()
                except Exception as exc:
                    broken.append(f"{name}: {str(exc).splitlines()[0][:60]}")
        assert not broken, broken
    finally:
        browser.close()
        pw.stop()


def test_vinteds_own_404_page_counts_as_deleted(adapter, monkeypatch):
    """Regression: "page not found" is in the shared BLOCK_PHRASES list (so an
    import never stores a 404 body as item data), which made every successful
    delete report "the item page couldn't be read" and sit waiting for a manual
    close that wasn't needed."""
    page = run_delist(adapter, monkeypatch,
                      FakePage([LIVE, LIVE, GONE_404_PAGE]))
    assert any(DIRECT_DELETE in c for c in page.clicks)
    # no VintedActionIncomplete: the delete is accepted on the 404 body alone


def test_a_bot_wall_is_still_not_proof(adapter, monkeypatch):
    """The reorder must not turn a block page into a false 'deleted'."""
    assert adapter._listing_state(
        FakePage([(200, ITEM_URL, "Access denied. Please verify you are a human.")]),
        ITEM_URL, "12345") is None


def test_a_navigation_aborted_by_vinteds_own_redirect_is_retried(adapter, monkeypatch):
    """The check runs seconds after clicking Delete, while Vinted's client-side
    redirect is still in flight — goto() then raises net::ERR_ABORTED. Treating
    that one-off as "couldn't be read" sent successful deletes to the manual
    prompt (seen live twice on 2026-08-23)."""
    page = FakePage([LIVE, LIVE, GONE_404], goto_errors=1)
    run_delist(adapter, monkeypatch, page)   # no raise = delete accepted
    assert page.gotos >= 3, "must retry the aborted navigation"


def test_a_persistently_unreachable_page_still_refuses(adapter, monkeypatch):
    with pytest.raises(mod().VintedActionIncomplete):
        run_delist(adapter, monkeypatch,
                   FakePage([LIVE, LIVE, LIVE], goto_errors=99))


def test_the_reason_reaches_the_message(adapter, monkeypatch):
    """A vague "couldn't be read" is undebuggable — say which branch gave up."""
    sent = []
    monkeypatch.setattr(adapter.notifier, "send", lambda m: sent.append(m))
    with pytest.raises(mod().VintedActionIncomplete):
        run_delist(adapter, monkeypatch,
                   FakePage([LIVE, LIVE, LIVE], goto_errors=99))
    assert any("navigation kept failing" in m for m in sent), sent


def test_a_bot_wall_is_not_retried(adapter, monkeypatch):
    """Hammering a verification page is exactly the wrong response to one."""
    page = FakePage([BLOCKED])
    assert adapter._listing_state(page, ITEM_URL, "12345") is None
    assert page.gotos == 1
    assert "bot-wall" in adapter._state_reason
