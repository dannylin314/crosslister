"""Vinted adapter (Playwright, assisted-by-default).

Default publish flow = "assisted": the automation opens the listing form,
uploads photos and fills title/description/price, then YOU review, pick the
category/brand/size dropdowns, and click Upload. The tool watches for the
resulting item URL and records the listing. Set vinted.auto_submit: true in
config.yaml to let it click Upload itself (higher selector-breakage risk;
same detection risk either way since the browser is always headed).
"""
import re
from datetime import datetime, timezone
from decimal import Decimal

from app.models import Condition

from playwright.sync_api import Error as PlaywrightError, Page

from app import paths
from app.config import load_yaml_live
from app.models import Item, Platform
from app.notifier import get_notifier
from app.platforms.base import ListingRef, PlatformAdapter, SaleEvent
from app.platforms.vinted import selectors as S
from app.platforms.vinted.session import (
    VintedBlocked,
    assert_not_blocked,
    goto,
    on_error_page,
    recover_from_error_page,
    require_logged_in,
    save_screenshot,
    vinted_browser,
    wait_for_manual_close,
)
from app.platforms.vinted.util import (
    material_candidates,
    size_candidates,
    RateLimiter,
    build_listing_fields,
    human_pause,
    titles_match,
    typing_delay_ms,
)


# Our condition enum -> the wording in Vinted's condition picker
VINTED_CONDITION_LABELS = {
    Condition.NEW_WITH_TAGS: "New with tags",
    Condition.NEW_WITHOUT_TAGS: "New without tags",
    Condition.VERY_GOOD: "Very good",
    Condition.GOOD: "Good",
    Condition.SATISFACTORY: "Satisfactory",
}


def _same_text(current: str | None, wanted: str) -> bool:
    """Whitespace-insensitive compare — Vinted normalises line endings, so a
    description can round-trip with different newlines and identical words."""
    if current is None:
        return False
    return " ".join((current or "").split()) == " ".join((wanted or "").split())


def _same_price(current: str | None, wanted) -> bool:
    if current is None:
        return False
    try:
        return abs(Decimal(str(current).replace(",", ".").strip() or "0")
                   - Decimal(wanted)) < Decimal("0.01")
    except (ArithmeticError, ValueError):
        return False


def changed_fields(current: dict, wanted: dict) -> dict:
    """Of the fields we mean to set, the ones the form doesn't already hold.

    Typing into this form is slow on purpose — human-paced, ~40-120ms a
    character — so retyping a description that hasn't changed costs a minute of
    browser time and needlessly rewrites a field the seller may have edited on
    Vinted directly. A price drop should touch the price and nothing else."""
    changes = {}
    for field, value in wanted.items():
        if value is None:
            continue
        same = (_same_price(current.get(field), value) if field == "price"
                else _same_text(current.get(field), value))
        if not same:
            changes[field] = value
    return changes


class VintedError(Exception):
    pass


class VintedActionIncomplete(Exception):
    """The browser flow ended without confirming the action (window closed /
    timed out). Nothing was recorded; finish or retry manually."""


class VintedNotADraft(Exception):
    """We were asked to complete a draft, but Vinted's edit page shows a live
    listing (a single 'Save', no 'Save draft'). The listing is mislabelled in
    inventory — it's live or sold — and nothing was changed."""


class VintedSavedAsDraft(Exception):
    """An unattended publish couldn't fill every required field, so the form
    was saved as a Vinted draft instead of published. The seller finishes it
    in Vinted > Drafts; the next import links it."""


def _vinted_config() -> dict:
    """Read live: the pacing values (action delays, hourly cap) are meant to be
    tunable without restarting the app."""
    return load_yaml_live().get("vinted", {}) or {}


# Word sizes and letter sizes are the same size; which one Vinted's list shows
# depends on the category, so offer both.
SIZE_ALIASES = {
    "xx-small": ("XXS",), "xxs": ("XX-Small", "XXS"),
    "x-small": ("XS",), "extra small": ("XS",), "xs": ("X-Small", "Extra small"),
    "small": ("S",), "s": ("Small",),
    "medium": ("M",), "m": ("Medium",),
    "large": ("L",), "l": ("Large",),
    "x-large": ("XL",), "extra large": ("XL",), "xl": ("X-Large", "Extra large"),
    "xx-large": ("XXL",), "xxl": ("XX-Large", "2XL"),
    "one size": ("Universal", "One size"),
}


class VintedAdapter(PlatformAdapter):
    """Drives ONE Vinted account. `account` (an accounts.AccountRef) decides
    which browser profile — i.e. which login — every action in this adapter
    runs against; None falls back to the config.yaml profile, which is what
    exists before any account row does."""

    platform = Platform.VINTED

    def __init__(self, account=None):
        self.account = account
        self._state_reason = ""   # why the last delete-verification was unsure
        cfg = _vinted_config()
        self.min_delay = float(cfg.get("min_action_delay_seconds", 5))
        self.max_delay = float(cfg.get("max_action_delay_seconds", 18))
        self.auto_submit = bool(cfg.get("auto_submit", False))
        self.limiter = RateLimiter(int(cfg.get("max_actions_per_hour", 20)))
        self.notifier = get_notifier()

    def _pause(self):
        human_pause(self.min_delay, self.max_delay)

    @property
    def _profile(self) -> str:
        """This account's browser-profile directory name ("" = config default)."""
        return self.account.profile_dir if self.account is not None else ""

    def _profile_url(self) -> str:
        """This account's own Vinted profile page. Per-account first; the
        config.yaml value is only a fallback for the pre-accounts setup, and is
        never used for a real account row (pointing an import at another
        account's profile is exactly the mix-up that must not happen)."""
        if self.account is not None:
            return self.account.profile_url or ""
        from app.config import vinted_profile_url
        return vinted_profile_url()

    @property
    def label(self) -> str:
        return self.account.label if self.account is not None else "Vinted"

    # ---------- login ----------

    def login_flow(self, timeout_s: int = 1800) -> bool:
        """Open a headed browser at Vinted; the user logs in manually and closes
        the window. Session cookies persist in the browser profile."""
        with vinted_browser(self._profile) as (context, page):
            goto(page, S.BASE_URL, wait_until="domcontentloaded")
            assert_not_blocked(page)
            if is_in := self._logged_in_quiet(page):
                self.notifier.send(f"Vinted [{self.label}]: already logged in — session looks good.")
                return True
            self.notifier.send(
                f"Vinted [{self.label}]: log in using the browser window that "
                f"just opened, then close the window."
            )
            wait_for_manual_close(context, timeout_s)
            # Can't re-check after close; verify on next action instead.
            return False

    def open_browser(self, timeout_s: int = 12 * 3600) -> bool:
        """Open the headed Vinted browser for manual use and leave it open.

        The window is yours until you close it: the timeout is a safety net for
        a session left running overnight (it holds the browser lock, so nothing
        else can run while it's open), not a working limit. It used to be 30
        minutes, which shut the window mid-task."""
        with vinted_browser(self._profile) as (context, page):
            goto(page, S.BASE_URL, wait_until="domcontentloaded")
            # No assert_not_blocked: a blocked account is exactly the one you
            # want a window on - to read the notice, appeal it, or get a
            # balance out. Refusing would leave you locked out by your own app.
            logged_in = self._logged_in_quiet(page)
            self.notifier.send(
                f"Vinted [{self.label}]: browser open — logged in. Close the "
                f"window when done." if logged_in else
                f"Vinted [{self.label}]: browser open — NOT logged in. Log in "
                f"if you want, then close the window."
            )
            wait_for_manual_close(context, timeout_s)
            return logged_in

    def _logged_in_quiet(self, page: Page) -> bool:
        from app.platforms.vinted.session import is_logged_in
        return is_logged_in(page)

    def verify_session(self) -> bool:
        """Quick headed check: are we still logged in?"""
        self.limiter.check_and_record("verify")
        with vinted_browser(self._profile) as (_, page):
            goto(page, S.BASE_URL, wait_until="domcontentloaded")
            assert_not_blocked(page)
            return self._logged_in_quiet(page)

    # ---------- publish ----------

    def publish(self, item: Item, assisted: bool = True) -> ListingRef:
        """Fill the Vinted upload form and publish. `assisted` means a human is
        watching the browser and can finish anything the bot can't (the manual
        Relist/Publish buttons). When NOT assisted (the unattended auto-relist
        sweep), a form with unfillable required fields is saved as a draft
        instead of waiting for a click that will never come — raising
        VintedSavedAsDraft rather than timing out and retrying forever."""
        self.limiter.check_and_record("publish")
        fields = build_listing_fields(item)
        photo_paths = [
            str(paths.photos_dir() / item.sku / p.filename) for p in item.photos
        ]
        if not photo_paths:
            raise VintedError("Item has no photos — Vinted requires at least one")

        with vinted_browser(self._profile) as (context, page):
            goto(page, S.BASE_URL, wait_until="domcontentloaded")
            require_logged_in(page)
            self._pause()

            goto(page, S.NEW_ITEM_URL, wait_until="domcontentloaded")
            assert_not_blocked(page)
            self._pause()

            self._fill_basic_fields(page, item, fields, photo_paths)
            unfilled = self._fill_all_fields(page, item)
            if unfilled and not assisted:
                # nobody is watching to finish it — save a draft and stop
                if self._click_draft_button(page):
                    human_pause(2.0, 4.0)
                    raise VintedSavedAsDraft(item.sku)
                save_screenshot(page, f"relist_draft_fail_{item.sku}")
                raise VintedActionIncomplete(
                    f"couldn't fill {', '.join(unfilled)} or save a draft")
            if unfilled:
                tail = (" — then click Upload yourself (I won't auto-submit with "
                        "required fields missing)." if self.auto_submit else "")
                self.notifier.send(
                    f"Vinted: set these by hand before uploading {item.sku}: "
                    f"{', '.join(unfilled)}" + tail
                )

            # Only auto-click Upload when everything required is filled — clicking
            # with a missing category/brand/size just makes Vinted reject it.
            if self.auto_submit and not unfilled:
                try:
                    self._pause()
                    if not self._click_first(page, S.SUBMIT_BUTTONS, 8000):
                        raise PlaywrightError("no Upload button")
                except PlaywrightError:
                    save_screenshot(page, f"publish_submit_{item.sku}")
                    self.notifier.send(
                        "Vinted: couldn't click Upload — click it yourself in the window."
                    )
            elif not self.auto_submit:
                self.notifier.send(
                    f"Vinted: draft for {item.sku} is filled in. Review it, choose "
                    f"category/brand/size/condition, then click Upload. "
                    f"I'll record the listing automatically."
                )

            # After Upload, Vinted usually lands on the new item page — but items
            # sent to "Check in progress" review don't, so fall back to grabbing
            # the newest item from the profile grid.
            # When the human has to click Upload themselves (auto_submit off, or
            # required fields left for them to fill by hand), give them a long
            # window to finish — filling pickers by hand easily exceeds 150s, and
            # cutting off early is what made manual uploads read as "not confirmed".
            auto_clicked = self.auto_submit and not unfilled
            listing_id, url = self._wait_for_item_url(
                page, timeout_s=150 if auto_clicked else 900)
            # Vinted's own grid lags behind the upload: one read a second after
            # Upload often misses a listing that appears moments later, and the
            # publish is then reported unconfirmed while being perfectly live —
            # three of them in three days, one of which came back as a
            # duplicate item on the next wardrobe import. Re-read a few times;
            # it costs seconds and only runs when the item page never appeared.
            for _attempt in range(3):
                if listing_id:
                    break
                listing_id, url = self._newest_from_profile(page,
                                                            expect_title=item.title)
                if not listing_id:
                    human_pause(6.0, 10.0)
            if not listing_id:
                save_screenshot(page, f"publish_unconfirmed_{item.sku}")
                raise VintedActionIncomplete(
                    "Listing not confirmed (window closed or timed out before "
                    "the item page appeared). If you did publish it, add the "
                    "listing manually or re-check later."
                )
            return ListingRef(platform=Platform.VINTED, listing_id=listing_id, url=url)

    def save_draft(self, item: Item, with_price: bool = True) -> None:
        """Fill the Vinted upload form (photos/title/description + pickers) and
        click 'Save as draft' — leaves it unpublished in Vinted > Drafts for the
        seller to finish. Does not create a live listing.

        `with_price` types the price in too. On by default: a draft saved
        without one can't be published without opening it and typing a price,
        which is the whole thing drafting ahead is meant to avoid."""
        self.limiter.check_and_record("draft")
        fields = build_listing_fields(item)
        photo_paths = [str(paths.photos_dir() / item.sku / p.filename) for p in item.photos]
        if not photo_paths:
            raise VintedError("Item has no photos — Vinted requires at least one")

        with vinted_browser(self._profile) as (context, page):
            goto(page, S.BASE_URL, wait_until="domcontentloaded")
            require_logged_in(page)
            self._pause()
            goto(page, S.NEW_ITEM_URL, wait_until="domcontentloaded")
            assert_not_blocked(page)
            self._pause()

            self._fill_basic_fields(page, item, fields, photo_paths,
                                    skip_price=not with_price)
            unfilled = self._fill_all_fields(page, item)
            if with_price and not self._ensure_price(page, fields["price"]):
                unfilled.append("price")

            if self._click_draft_button(page):
                human_pause(2.0, 4.0)
                # Say what's missing: a draft is meant to be publishable as it
                # stands, so a gap is worth knowing about now, not at publish.
                gaps = (" Couldn't fill: " + ", ".join(unfilled) + "."
                        if unfilled else "")
                self.notifier.send(
                    f"Vinted: draft saved for {item.sku}"
                    + (" — ready to publish." if not unfilled
                       else " — finish it in Vinted > Drafts.") + gaps)
            else:
                save_screenshot(page, f"draft_button_{item.sku}")
                self.notifier.send(
                    f"Vinted: filled the form for {item.sku} but couldn't find "
                    f"'Save as draft' — click it yourself in the open window.")
                human_pause(3.0, 6.0)  # give the user a moment before the window closes

    def publish_draft(self, listing_id: str, item: Item) -> ListingRef:
        """Publish a draft that already exists on Vinted.

        Opens it at /items/{id}/edit, where Vinted has the form filled from the
        draft, tops up whatever is missing (older drafts were saved with no
        price) and clicks Upload. Unlike publish(), this finishes the draft the
        seller already has rather than creating a second listing beside it."""
        self.limiter.check_and_record("publish-draft")
        fields = build_listing_fields(item)

        with vinted_browser(self._profile) as (context, page):
            goto(page, S.DRAFT_EDIT_URL.format(listing_id=listing_id),
                      wait_until="domcontentloaded")
            assert_not_blocked(page)
            require_logged_in(page)
            self._pause()

            if "/edit" not in (page.url or ""):
                raise VintedActionIncomplete(
                    f"draft {listing_id} wouldn't open for editing "
                    f"(landed on {page.url})")

            # The price is the one field drafts are routinely saved without.
            priced = self._ensure_price(page, fields["price"])
            unfilled = self._fill_all_fields(page, item)
            missing = ([] if priced else ["price"]) + unfilled
            if missing:
                # Stop here rather than publish something incomplete: it's live
                # the moment Upload is clicked, and a listing with no size or
                # the wrong price costs more to fix than to finish by hand.
                save_screenshot(page, f"draft_incomplete_{item.sku}")
                raise VintedActionIncomplete(
                    f"{item.sku}: not publishing — couldn't fill "
                    + ", ".join(missing)
                    + ". The draft is untouched; finish it in Vinted > Drafts.")

            try:
                if not self._click_first(page, S.SUBMIT_BUTTONS, 10000):
                    raise PlaywrightError("no Upload button")
            except PlaywrightError as exc:
                save_screenshot(page, f"publish_draft_{item.sku}")
                raise VintedActionIncomplete(
                    f"couldn't click Upload on draft {listing_id}: "
                    f"{str(exc).splitlines()[0][:80]}") from exc

            # Vinted redirects to the published item; that redirect IS the proof
            page.wait_for_timeout(6000)
            match = re.search(S.ITEM_URL_PATTERN, page.url or "")
            if not match or "/edit" in (page.url or ""):
                save_screenshot(page, f"publish_draft_unconfirmed_{item.sku}")
                raise VintedActionIncomplete(
                    f"clicked Upload for {item.sku} but Vinted didn't confirm a "
                    f"published listing (still on {page.url}). Check Drafts "
                    f"before retrying, so it isn't posted twice.")
            new_id = match.group(1)
            self.notifier.send(f"Vinted [{self.label}]: published {item.sku} "
                               f"from its draft.")
            return ListingRef(platform=Platform.VINTED, listing_id=new_id,
                              url=f"{S.BASE_URL}/items/{new_id}")

    # Words that say which department an item belongs in. "Women" is tested
    # first and as a whole word: it contains "men", and a substring test files
    # women's clothing under Men.
    _DEPARTMENTS = (
        ("Women", (r"\bwomen'?s?\b", r"\bladies\b", r"\bwmns?\b")),
        ("Men", (r"\bmen'?s?\b", r"\bmens\b")),
        ("Kids", (r"\bkids?\b", r"\bboys?\b", r"\bgirls?\b", r"\bchildren'?s?\b",
                  r"\bjunior\b", r"\byouth\b")),
    )

    # Vinted sizes men's bottoms by waist ("W30", "W34 L32") and women's by UK
    # number, so a W-size is a department signal when the title gives none.
    _WAIST_SIZE_RE = re.compile(r"^\s*w\d{2}\b", re.IGNORECASE)

    @classmethod
    def _department_for(cls, item: Item) -> str:
        """Which department this item belongs to. '' when nothing says."""
        haystack = f"{item.title or ''} {item.category or ''}".lower()
        for department, patterns in cls._DEPARTMENTS:
            if any(re.search(pattern, haystack) for pattern in patterns):
                return department
        if cls._WAIST_SIZE_RE.match(str(item.size or "")):
            return "Men"
        return ""

    @staticmethod
    def _row_department(row_text: str) -> str:
        """The department a picker row sits under.

        A row reads "<leaf> <Department> > ..." so the word just before the
        first ">" is the department."""
        head = row_text.split(">")[0].strip().split()
        return head[-1] if head else ""

    @classmethod
    def _row_leaf(cls, row_text: str) -> str:
        """The leaf name alone — "Running shoes" out of "Running shoes Men > ...".

        The department word is glued to the leaf in the row text, and typing it
        into the category search ("Running shoes Men") matches nothing."""
        head = row_text.split(">")[0].strip()
        department = cls._row_department(row_text)
        if department and head.endswith(department) and head != department:
            head = head[: -len(department)].strip()
        return head

    def _choose_suggested_category(self, page: Page, item: Item) -> str:
        """Pick a category from the picker's own rows. Returns the path, or ''.

        Vinted suggests categories from the title, and its first suggestion is
        often the right leaf under the WRONG department (it offered "Running
        shoes / Men" for a women's shoe). So we take Vinted's leaf and our own
        department, and refuse to guess when the two can't be reconciled — a
        miscategorised listing is worse than one the seller finishes by hand."""
        department = self._department_for(item)
        title_words = {w for w in re.findall(r"[a-z]+", (item.title or "").lower())
                       if len(w) > 2}

        def score(row_text: str) -> int:
            row_department = self._row_department(row_text)
            if (department and row_department in ("Men", "Women", "Kids")
                    and row_department != department):
                return -1                          # wrong department: never
            if not department and row_department == "Kids":
                # Nothing in the title says kids, and word overlap alone put a
                # pair of W30 cargo jeans under Boys. Better to report the
                # category as unfilled than to file an adult item in Kids.
                return -1
            leaf = self._row_leaf(row_text).lower()
            leaf_words = {w for w in re.findall(r"[a-z]+", leaf) if len(w) > 2}
            points = 10 if department and row_department == department else 0
            # Words shared with the title pull the leaf up; words the title
            # never mentions push it down. Without the penalty "Cargo shorts"
            # tied with "Jeans" on a pair of cargo JEANS, and won on order.
            points += 3 * len(leaf_words & title_words)
            points -= 1 * len(leaf_words - title_words)
            return points

        def best_row(rows):
            ranked = [(score(r["text"]), r) for r in rows if r.get("text")]
            ranked = [pair for pair in ranked if pair[0] > 0]
            if not ranked:
                return None
            ranked.sort(key=lambda pair: pair[0], reverse=True)
            return ranked[0]

        rows = page.evaluate(S.CATEGORY_ROWS_JS) or []
        picked = best_row(rows)

        # Nothing suitable among the suggestions: search on Vinted's own best
        # leaf, which usually surfaces the same leaf in the other departments.
        if picked is None and rows:
            leaf = self._row_leaf(rows[0]["text"])
            try:
                page.get_by_placeholder(S.CATEGORY_SEARCH_PLACEHOLDER).fill(leaf)
                human_pause(1.2, 2.2)
                picked = best_row(page.evaluate(S.CATEGORY_ROWS_JS) or [])
            except PlaywrightError:
                picked = None

        if picked is None:
            return ""
        row = picked[1]
        page.get_by_role("radio").nth(row["index"]).click(timeout=4000)
        human_pause(1.5, 2.5)     # the rest of the form renders only now
        return row["text"]

    def _ensure_category(self, page: Page, item: Item) -> tuple[bool, str]:
        """Make sure the form has a category. Returns (ok, path chosen here).

        Everything else on the form depends on this: with no category Vinted
        renders no brand, size, condition or colour rows at all."""
        if (page.evaluate(S.CATEGORY_VALUE_JS) or "").strip():
            return True, ""                        # the draft already has one

        self._open_picker(page, "category")
        human_pause(1.0, 2.0)

        if item.category:                          # a path we already know
            try:
                self._select_category(page, item.category)
                human_pause(1.5, 2.5)
                return True, ""
            except PlaywrightError:
                pass                               # fall through to suggestions

        chosen = self._choose_suggested_category(page, item)
        if not chosen:
            try:
                page.keyboard.press("Escape")
            except PlaywrightError:
                pass
            return False, ""
        return True, chosen

    def _ensure_description(self, page: Page, description: str) -> bool:
        """Rewrite the description if the draft's copy differs.

        Drafts saved before descriptions were tidied still carry blank rows
        between every line, and editing the draft is the only way to fix them."""
        try:
            field = page.locator(S.DESCRIPTION_INPUT).first
            current = field.input_value(timeout=4000) or ""
            if current.strip() == description.strip():
                return False
            field.fill(description, timeout=4000)
            human_pause(0.5, 1.0)
            return True
        except PlaywrightError:
            return False

    def fill_draft(self, listing_id: str, item: Item) -> dict:
        """Complete an existing draft in place and save it as a draft again.

        Reports what it did rather than assuming: {"unfilled": [...],
        "category": "<path picked here>", "description_rewritten": bool,
        "saved": bool}. An empty "unfilled" means the draft is ready to
        publish. Nothing goes live — this stops at "Save draft"."""
        self.limiter.check_and_record("fill-draft")
        fields = build_listing_fields(item)

        with vinted_browser(self._profile) as (context, page):
            goto(page, S.DRAFT_EDIT_URL.format(listing_id=listing_id),
                      wait_until="domcontentloaded")
            assert_not_blocked(page)
            require_logged_in(page)

            # The form arrives well after domcontentloaded; waiting on the title
            # field beats a fixed sleep, which read an empty page.
            try:
                page.locator(S.TITLE_INPUT).first.wait_for(state="visible",
                                                           timeout=30000)
            except PlaywrightError as exc:
                raise VintedActionIncomplete(
                    f"draft {listing_id} never loaded its edit form "
                    f"(on {page.url})") from exc
            self._pause()

            if "/edit" not in (page.url or ""):
                raise VintedActionIncomplete(
                    f"draft {listing_id} wouldn't open for editing "
                    f"(landed on {page.url})")

            unfilled: list[str] = []
            ok, chosen = self._ensure_category(page, item)
            if not ok:
                # Stop here: without a category the remaining rows don't exist,
                # so carrying on would report five failures for one cause — and
                # the draft is left exactly as it was.
                return {"unfilled": ["category"], "category": "",
                        "description_rewritten": False, "saved": False}

            unfilled += self._fill_structured_fields(page, item, skip_category=True)
            rewritten = self._ensure_description(page, fields["description"])
            if not self._ensure_price(page, fields["price"]):
                unfilled.append("price")

            # Read the form back rather than trusting the fills. A dropdown that
            # silently no-ops otherwise counts as done, and the draft gets
            # reported ready to publish while a required field is empty.
            values = self._form_fields(page)
            if values:                        # empty = couldn't see the form
                reported = {f.split(" ")[0] for f in unfilled}
                # Only fields we actually tried to set: an item with no size
                # (jewellery, beauty) has no size to check, and reporting one
                # sends the seller looking for a gap that isn't there.
                tried = getattr(self, "_attempted_fields", set())
                for field in ("brand", "size", "condition"):
                    if (field in tried and field not in reported
                            and not values.get(field)):
                        unfilled.append(f"{field} (didn't take)")

            if not self._click_draft_button(page):
                # A live listing's edit page carries a single "Save"; only a
                # real draft has Delete draft / Save draft / Upload. So a
                # missing Save-draft button means this isn't a draft at all,
                # and the item is mislabelled in inventory — worth saying,
                # rather than reporting it as a click that didn't land.
                save_screenshot(page, f"fill_draft_{item.sku}")
                if not page.locator(S.DRAFT_BUTTONS[0]).count():
                    raise VintedNotADraft(
                        f"{item.sku}: listing {listing_id} isn't a draft on "
                        f"Vinted — its edit page has no 'Save draft' button, "
                        f"so it's live or sold. Nothing was changed.")
                raise VintedActionIncomplete(
                    f"filled {item.sku} but couldn't click 'Save draft' — "
                    f"nothing was saved")
            human_pause(2.0, 4.0)
            return {"unfilled": unfilled, "category": chosen,
                    "description_rewritten": rewritten, "saved": True}

    def _ensure_price(self, page: Page, price: str) -> bool:
        """Make sure the form carries a price, and confirm it stuck.

        Read back rather than trusting the fill: a price that didn't land is a
        listing at the wrong money, which is worse than a failed publish."""
        try:
            field = page.locator(S.PRICE_INPUT).first
            current = (field.input_value(timeout=4000) or "").strip()
            if not current:
                field.fill(price, timeout=4000)
                human_pause(0.4, 0.9)
                current = (field.input_value(timeout=4000) or "").strip()
            return bool(current)
        except PlaywrightError:
            return False

    def _dismiss_modal(self, page: Page) -> bool:
        """Close any dialog Vinted has opened over the form.

        Returns True if one was there. These open unprompted — "Proof of
        authenticity" on bags and designer items — and swallow the click on
        whatever is behind them."""
        try:
            if not page.evaluate(S.MODAL_OPEN_JS):
                return False
        except PlaywrightError:
            return False

        for selector in S.MODAL_CLOSE_BUTTONS:
            try:
                page.locator(selector).first.click(timeout=2000)
                human_pause(0.5, 1.0)
                return True
            except PlaywrightError:
                continue
        for text in S.MODAL_CLOSE_TEXTS:
            try:
                page.get_by_role("button", name=text, exact=True).first.click(
                    timeout=2000)
                human_pause(0.5, 1.0)
                return True
            except PlaywrightError:
                continue
        try:
            page.keyboard.press("Escape")
            human_pause(0.5, 1.0)
            return True
        except PlaywrightError:
            return False

    def _click_first(self, page: Page, selectors, timeout: int) -> bool:
        """Click the first candidate that's actually there, in the order given.

        Deliberately NOT one comma-joined selector: Playwright resolves those in
        DOM order, so a loose fallback can beat the exact match — which is how a
        "save draft" click landed on "delete draft"."""
        recover_from_error_page(page)   # the card can land mid-form too
        self._dismiss_modal(page)
        for selector in selectors:
            try:
                button = page.locator(selector).first
                # The form is long and the buttons sit at the bottom; a click on
                # something off-screen (or under a picker that stayed open) just
                # times out, and the filled form is then thrown away unsaved.
                try:
                    button.scroll_into_view_if_needed(timeout=3000)
                except PlaywrightError:
                    pass
                button.click(timeout=timeout)
                return True
            except PlaywrightError:
                continue
        return False

    def _click_draft_button(self, page: Page) -> bool:
        """Click 'Save as draft' — exact selector first, then its known labels."""
        try:      # a picker left open swallows the click
            page.keyboard.press("Escape")
            human_pause(0.4, 0.9)
        except PlaywrightError:
            pass
        if self._click_first(page, S.DRAFT_BUTTONS, 8000):
            return True
        for text in S.DRAFT_BUTTON_TEXTS:
            try:
                page.get_by_text(text, exact=False).first.click(timeout=3000)
                return True
            except PlaywrightError:
                continue
        return False

    def _newest_from_profile(self, page: Page, expect_title: str = "") -> tuple[str, str]:
        """After an upload, read the profile grid and return the newest item id
        (highest = most recently posted) — used when the item went to review
        instead of navigating to its own page. With expect_title, only an entry
        whose title matches is accepted: the seller may publish other items
        concurrently (a relist once recorded a just-published jacket instead
        of its own upload), and a wrong link is worse than no link."""
        try:
            profile = self._profile_url()
            if not profile:
                profile = page.evaluate(S.FIND_PROFILE_URL_JS) or ""
            if not profile:
                return "", ""
            goto(page, profile, wait_until="domcontentloaded")
            assert_not_blocked(page)
            human_pause(1.5, 3.0)
            grid = page.evaluate(S.EXTRACT_GRID_JS) or []
            entries = sorted((e for e in grid if str(e.get("id", "")).isdigit()),
                             key=lambda e: int(e["id"]), reverse=True)
            for e in entries:
                if e.get("sold"):
                    continue
                # 0.9: sibling items one word apart (EdP vs EdT, size M vs L)
                # score ~0.86-0.89 — a looser guard once recorded the sibling's
                # listing id. Our own just-published title matches ~exactly.
                if expect_title and not titles_match(expect_title, e.get("title", ""),
                                                     threshold=0.9):
                    continue
                return str(e["id"]), f"{S.BASE_URL}/items/{e['id']}"
            return "", ""
        except Exception:
            return "", ""

    def _fill_all_fields(self, page: Page, item: Item) -> list[str]:
        """Fill every picker, category first.

        Order is not cosmetic: Vinted renders no brand, size, condition or
        colour rows until a category is chosen, so filling without one reports
        four failures for a single cause — and leaves a draft that can't be
        published."""
        ok, _chosen = self._ensure_category(page, item)
        if not ok:
            return ["category"]
        return self._fill_structured_fields(page, item, skip_category=True)

    def _fill_structured_fields(self, page: Page, item: Item,
                                skip_category: bool = False) -> list[str]:
        """Best-effort dropdown selection from the item's stored attributes
        (captured at import from the original listing). Every field is
        independent; failures are reported for the human to finish.

        `skip_category` is for a draft that already has one: re-opening that
        picker would only risk changing a category that's already right."""
        targets: list[tuple[str, str]] = []
        if item.category and not skip_category:
            targets.append(("category", item.category))
        if item.brand:
            targets.append(("brand", item.brand))
        if item.size:
            targets.append(("size", item.size))
        targets.append(("condition", VINTED_CONDITION_LABELS[item.condition]))
        if item.colour:
            targets.append(("colour", item.colour))          # may be "A, B" (up to 2)
        material = item.material
        if not material and item.description:
            # Descriptions routinely state it ("Material: Cotton") on items
            # imported before we captured the field.
            from app.vinted_import import parse_description_attributes
            material = parse_description_attributes(item.description).get("material", "")
        if material:
            targets.append(("material", material))

        attempted = {field for field, _value in targets}
        unfilled = []
        for field, value in targets:
            try:
                self._fill_dropdown(page, field, value)
                human_pause(0.6, 1.4)
            except Exception:  # one field must never abort the whole relist
                unfilled.append(f"{field} ({value})")
                save_screenshot(page, f"field_{field}_{item.sku}")
                try:  # close any half-open panel so the next field can open
                    page.keyboard.press("Escape")
                except PlaywrightError:
                    pass
        try:
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            human_pause(0.6, 1.2)
        except PlaywrightError:
            pass
        if not self._ensure_parcel_size(page, item):
            unfilled.append("parcel size")
        try:
            save_screenshot(page, f"form_bottom_{item.sku}")
        except PlaywrightError:
            pass
        self._attempted_fields = attempted
        return unfilled

    def _open_picker(self, page: Page, field: str) -> None:
        """Click the row that opens a picker: placeholder text first (matches
        the real form), CSS selector guesses as fallback.

        Every attempt clears whatever Vinted has opened over the form first.
        Its dialogs open unprompted — "Proof of authenticity" and friends —
        and swallow the click on the row behind them; the listing then dies
        with the form half filled. Two of four listings on 13 Sep went exactly
        that way, both on the category row, both reporting

            Locator.click: Timeout 3000ms exceeded ... attempting click action

        with the element FOUND and simply not reachable. _click_first already
        dismissed dialogs before the save buttons; the pickers never did.

        Two passes, because one blocked click used to end the job: the second
        comes after a dismiss and a pause for the page to settle, and waits
        longer. Still an ordinary click — nothing is forced through whatever
        is on top, since a click that lands on the wrong thing is worse than
        one that doesn't land."""
        text = S.UPLOAD_FORM_TRIGGER_TEXTS.get(field, "")
        css = S.UPLOAD_FORM_TRIGGERS.get(field)
        if not text and not css:
            raise PlaywrightError(f"could not open the {field} picker")

        last_error = None
        for attempt in range(2):
            # The card replaces the form without navigating, so nothing else in
            # this flow would notice: the browser just sits on it, which is what
            # "the error came up and nothing happened" looked like.
            recover_from_error_page(page)
            self._dismiss_modal(page)
            timeout = 3000 if attempt == 0 else 10000
            candidates = []
            if text:
                candidates.append(page.get_by_text(text, exact=True).first)
            if css:
                candidates.append(page.locator(css).first)
            for candidate in candidates:
                try:
                    try:
                        candidate.scroll_into_view_if_needed(timeout=2000)
                    except PlaywrightError:
                        pass       # off-screen is not fatal; the click may work
                    candidate.click(timeout=timeout)
                    return
                except PlaywrightError as exc:
                    last_error = exc
            human_pause(1.0, 2.0)   # let a dialog finish opening/closing
        raise last_error or PlaywrightError(f"could not open the {field} picker")

    def _fill_dropdown(self, page: Page, field: str, value: str) -> None:
        self._open_picker(page, field)
        human_pause(0.8, 1.6)
        if field == "category":
            self._select_category(page, value)
            human_pause(1.5, 2.5)  # brand/size/condition rows render only now
            save_screenshot(page, "form_after_category")
            return
        if field == "brand":
            # Brand picker: the wanted brand usually appears under "Suggested"
            # already (Vinted infers it from title/photos), so click its row
            # directly. Only if it's absent do we type into the brand-specific
            # "Search brands" box (NOT a generic "Search" — that matches the
            # top-nav search and blurs the panel shut).
            if not self._click_option_row(page, value):
                try:
                    page.get_by_placeholder("Search brands").fill(value)
                    human_pause(1.0, 1.8)
                except PlaywrightError:
                    pass
                if not self._click_option_row(page, value):
                    raise PlaywrightError(f"brand '{value}' not found in picker")
            return  # panel closes on select
        elif field == "colour":
            # Colours: Vinted takes up to 2. Stored values separate them with
            # a comma OR a slash ("Brown / Grey / Black"), and splitting on
            # commas alone left the whole string as one name that matches
            # nothing. Every name is offered, not just the first two: the point
            # is to land two the palette actually has.
            from app.vinted_import import vinted_colour
            names, seen = [], set()
            for part in re.split(r"[,/]", value):
                mapped = vinted_colour(part.strip())
                # "Navy Blue" isn't a palette name but "Navy" and "Blue" are,
                # so offer the words too — the grid only ticks exact labels.
                for option in (mapped, *mapped.split()) if mapped else ():
                    if option and option.lower() not in seen:
                        seen.add(option.lower())
                        names.append(option)
            if not self._tick_colours(page, names):
                raise PlaywrightError(
                    f"colour '{value}' not in palette (tried "
                    f"{', '.join(names) or 'nothing'})")
        elif field == "material":
            # Material is single-select, and the stored value is usually a
            # composition off the care label. Offer the biggest component
            # first, with its qualifier stripped if the palette lacks it.
            names = material_candidates(value)
            if not any(self._click_option_row(page, name) for name in names):
                raise PlaywrightError(
                    f"material '{value}' not in palette "
                    f"(tried {', '.join(names) or 'nothing'})")
        else:
            # size/condition: exact-text click (substring is unsafe — size "M"
            # would hit "Medium"/"XM"). Stored values can be richer than the
            # label: size "XL (18–20 / Adult XL)" shows as just "XL".
            candidates = [value]
            base = re.split(r"\s*[(/]", value)[0].strip()
            if base and base != value:
                candidates.append(base)
            if field == "size":
                # Every region the stored size names, plus the bare numbers.
                candidates += [c for c in size_candidates(value)
                               if c not in candidates]
                # Vinted's list may say "M" where the item says "Medium", or
                # the other way about, depending on the category.
                candidates += [alias for source in (value, base)
                               for alias in SIZE_ALIASES.get(source.strip().lower(), ())
                               if alias not in candidates]
            if field == "size" and self._tick_grid(page, candidates, multi=False):
                pass                           # ticked and confirmed
            else:
                self._click_option(page, candidates)
        page.keyboard.press("Escape")  # colour panel stays open; harmless elsewhere

    # Bulky enough to need a bigger parcel than the default. Everything else
    # goes small: it's the cheapest postage the buyer sees, so over-sizing
    # costs sales.
    _MEDIUM_PARCEL_WORDS = (
        "hoodie", "sweatshirt", "jumper", "sweater", "fleece", "jacket", "coat",
        "puffer", "parka", "anorak", "windbreaker", "gilet", "shoe", "trainer",
        "sneaker", "boot", "bag", "backpack", "rucksack", "holdall",
    )
    _PARCEL_ORDER = ("Small", "Medium", "Large")
    _LARGE_PARCEL_WORDS = ("moving box", "duvet", "suitcase")

    def _wanted_parcel_size(self, item: Item) -> str:
        """The parcel size this item needs when Vinted doesn't recommend one."""
        haystack = f"{item.title or ''} {item.category or ''}".lower()
        if any(word in haystack for word in self._LARGE_PARCEL_WORDS):
            return "Large"
        if any(word in haystack for word in self._MEDIUM_PARCEL_WORDS):
            return "Medium"
        return "Small"

    def _ensure_parcel_size(self, page: Page, item: Item) -> bool:
        """Pick a parcel size — never smaller than the item actually needs.

        Two ways this goes wrong, both seen live and both costing money:
        what's already checked can be wrong (Vinted recommended Small on a
        shorts draft while Medium sat selected), and the recommendation itself
        can be too small (Small on a down parka). So the badge is read rather
        than the checkbox, and it is only followed UP from our own sizing."""
        try:
            cells = page.evaluate(S.PARCEL_SIZES_JS) or []
        except PlaywrightError:
            return False
        if not cells:
            return False

        # Vinted's badge is a good default but it under-sizes outerwear — it
        # recommended Small on a down parka. Take whichever is BIGGER: the
        # badge can raise the size, never drop it below what the item needs.
        # (Small is the cheapest postage a buyer sees, so nothing is
        # over-sized that doesn't have to be.)
        ours = self._wanted_parcel_size(item)
        badge = next((c["name"] for c in cells if c["recommended"]), "")
        order = self._PARCEL_ORDER
        name = ours
        if badge in order and order.index(badge) > order.index(ours):
            name = badge
        wanted = next((c for c in cells if c["name"] == name), None)
        if wanted is None:      # an unfamiliar set of sizes — follow the badge
            wanted = next((c for c in cells if c["recommended"]), None)
        if wanted is None:
            return False
        if wanted["checked"]:
            return True

        try:
            page.locator(f'[data-testid="{wanted["label"]}"]').first.click(timeout=4000)
            human_pause(0.6, 1.2)
        except PlaywrightError:
            return False

        try:                        # read back: a click here can be swallowed
            after = page.evaluate(S.PARCEL_SIZES_JS) or []
        except PlaywrightError:
            return False
        return any(c["checked"] for c in after if c["n"] == wanted["n"])

    def _grid_options(self, page: Page) -> dict:
        """Every option in an open picker grid, keyed by label.

        Keyed twice: by the full label, and by its first segment — a women's
        size grid labels its options "S / UK 8-10", so an exact "S" finds
        nothing. Never by substring: the page also carries pricing options
        ("£8.00 Bargain"), and a loose match would tick one of those."""
        options = {}
        try:
            entries = page.evaluate(S.GRID_OPTIONS_JS) or []
        except PlaywrightError:
            return options

        for option in entries:
            options.setdefault(option["text"].strip().lower(), option)
        for option in entries:                 # weaker key, added second
            head = option["text"].split("/")[0].strip().lower()
            if head:
                options.setdefault(head, option)
        return options

    def _tick_grid(self, page: Page, wanted: list[str], multi: bool) -> bool:
        """Tick grid options and confirm they actually took.

        A click on one of these divs can leave it untouched while looking like
        it worked — a draft came back with no colour and no size, reported as
        ready to publish. So: read the grid, click by the option's own testid,
        then read the grid again."""
        options = self._grid_options(page)
        if not options or not wanted:
            return False

        targets, done = [], False
        for label in wanted:
            option = options.get(label.strip().lower())
            if not option:
                continue
            targets.append(option)
            if option["checked"]:
                done = True                    # already right; clicking untoggles
                if not multi:
                    break
                continue
            try:
                page.locator(f'[data-testid="{option["id"]}"]').first.click(timeout=3000)
                human_pause(0.5, 1.0)
            except PlaywrightError:
                continue
            if not multi:
                break

        if not targets:
            return False
        after = self._grid_options(page)
        ticked = any(after.get(o["text"].strip().lower(), {}).get("checked")
                     for o in targets)
        return ticked or done

    def _tick_colours(self, page: Page, wanted: list[str]) -> bool:
        """Colours are multi-select, and Vinted caps it at two.

        More names than that may be offered (a "Brown / Grey / Black" item
        gives three); the grid stops accepting after two, which is fine — the
        listing needs a colour, not every colour."""
        return self._tick_grid(page, wanted[:4], multi=True)

    def _form_fields(self, page: Page) -> dict:
        """What the form holds right now, field by field.

        An open picker replaces the form, so every field reads back empty and
        a filled draft looks unfilled. The title is the sentinel: it's always
        set on a draft, so a missing title means we're looking at a picker
        rather than the form — close it and read again."""
        try:
            # The specifics render a moment after the rest of the form; reading
            # too early reports filled fields as missing.
            page.locator('[data-testid*="condition"]').first.wait_for(
                state="attached", timeout=8000)
        except PlaywrightError:
            pass

        for attempt in range(3):
            try:
                values = page.evaluate(S.FORM_VALUES_JS, S.FORM_VALUE_IDS) or {}
            except PlaywrightError:
                return {}
            if values.get("title"):
                return values
            if attempt == 2:
                return {}          # never saw the form: report nothing, not gaps
            try:
                page.keyboard.press("Escape")
            except PlaywrightError:
                pass
            human_pause(0.8, 1.5)
        return {}

    def _click_option_row(self, page: Page, text: str) -> bool:
        """Click the picker option whose ROW contains `text`. The input
        (radio/checkbox) carries no text and the label sits beside it, so we
        climb from each input to its short enclosing row and match there —
        which also scopes out stray page text like the description field."""
        text_l = text.lower()
        for role in ("radio", "checkbox", "option"):
            opts = page.get_by_role(role)
            try:
                n = opts.count()
            except PlaywrightError:
                continue
            for i in range(min(n, 40)):
                o = opts.nth(i)
                try:
                    row = (o.evaluate(
                        "el => { let n = el.parentElement;"
                        " for (let i=0;i<5 && n;i++){ const t=(n.innerText||'').trim();"
                        " if (t && t.length < 60) return t;"
                        " n = n.parentElement; }"
                        " return el.parentElement ? el.parentElement.innerText : ''; }"
                    ) or "").strip().lower()
                except PlaywrightError:
                    continue
                if text_l in row:
                    try:
                        o.click(timeout=2000)
                        return True
                    except PlaywrightError:
                        continue
        # Fallback: click the option's exact-text label. Exactness scopes out
        # longer page text like the description's "Brand: Calvin Klein", and
        # covers pickers whose options aren't ARIA radio/checkbox roles.
        try:
            page.get_by_text(text, exact=True).first.click(timeout=2000)
            return True
        except PlaywrightError:
            return False

    def _select_category(self, page: Page, path: str) -> None:
        """Category picker is a panel with a 'Find a category' search box. Each
        result row is a title (the leaf) + a breadcrumb + a radio. The radio
        itself has NO text (matching it was the bug), so target the breadcrumb,
        which equals our stored path minus the leaf, e.g. the row
        'Underwear / Men > Clothing > Socks & underwear'."""
        save_screenshot(page, "category_panel_open")
        segments = [s for s in re.split(r"\s*[>/]\s*", path) if s]
        if not segments:
            raise PlaywrightError("empty category path")
        leaf = segments[-1]
        parent_breadcrumb = " > ".join(segments[:-1])

        page.get_by_placeholder(S.CATEGORY_SEARCH_PLACEHOLDER).fill(leaf)
        human_pause(1.2, 2.2)

        # Strategy 1: click the breadcrumb element that matches our parent path.
        # (Clicking anywhere in the row toggles its radio.)
        if parent_breadcrumb:
            for exact in (True, False):
                loc = page.get_by_text(parent_breadcrumb, exact=exact)
                try:
                    if loc.count() > 0:
                        loc.first.click(timeout=3000)
                        return
                except PlaywrightError:
                    pass

        # Strategy 2: score radios by the text of their enclosing ROW (climb out
        # of the radio to the row that carries title + breadcrumb).
        radios = page.get_by_role("radio")
        parents = [s.lower() for s in segments[:-1]]
        best, best_score = None, -1
        for i in range(min(radios.count(), 25)):
            r = radios.nth(i)
            try:
                row_text = (r.evaluate(
                    "el => { let n = el.parentElement;"
                    " for (let i=0;i<6 && n;i++){ const t=(n.innerText||'').trim();"
                    " if (t.includes('>') && t.length < 160) return t;"
                    " n = n.parentElement; }"
                    " return el.parentElement ? el.parentElement.innerText : ''; }"
                ) or "").lower()
            except PlaywrightError:
                continue
            if leaf.lower() not in row_text:
                continue
            score = sum(1 for p in parents if p in row_text)
            if score > best_score:
                best, best_score = r, score
        if best is not None:
            best.click(timeout=3000)
            return
        save_screenshot(page, "category_no_match")
        raise PlaywrightError(f"no category match for '{leaf}' / '{parent_breadcrumb}'")

    @staticmethod
    def _click_option(page: Page, candidates: list[str]) -> None:
        # A result row's radio has no text, so match on the visible option text.
        # Try exact first (avoids partial hits), then substring; last-in-DOM
        # first since the picker panel renders after any header duplicates.
        last_error = None
        for exact in (True, False):
            for text in candidates:
                loc = page.get_by_text(text, exact=exact)
                for pick in ("last", "first"):
                    try:
                        getattr(loc, pick).click(timeout=2000)
                        return
                    except PlaywrightError as exc:
                        last_error = exc
        raise last_error or PlaywrightError("no candidate matched")

    def _type(self, page: Page, selector: str, text: str, timeout_ms: int = 12000) -> None:
        field = page.locator(selector).first
        field.click(timeout=timeout_ms)
        field.fill("", timeout=timeout_ms)
        # .type() delays 40–120ms PER CHARACTER; Playwright's default 30s action
        # timeout otherwise cuts long descriptions off mid-word. Budget for the
        # worst-case per-char delay across the whole string, plus headroom.
        type_timeout = max(timeout_ms, len(text) * 130 + 5000)
        field.type(text, delay=typing_delay_ms(), timeout=type_timeout)
        human_pause(0.4, 1.2)

    def _fill_basic_fields(self, page: Page, item: Item, fields: dict,
                           photo_paths: list, skip_price: bool = False) -> list[str]:
        """Fill photos/title/description/price — each independently, so one
        stubborn field (e.g. a changed price selector) doesn't stop the rest.
        Returns the labels that failed. `skip_price` for drafts, which don't
        need a price."""
        failed: list[str] = []
        # Belt-and-suspenders: guarantee no EXIF/GPS leaves for Vinted right at the
        # upload boundary. Photos are already scrubbed at import/upload time, so
        # this is a cheap no-op unless one somehow still carries metadata.
        from app import media
        for p in photo_paths:
            media.scrub_file_metadata(p)
        try:
            page.locator(S.PHOTO_INPUT).first.set_input_files(photo_paths)
            self._pause()
        except PlaywrightError:
            failed.append("photos")
        targets = [("title", S.TITLE_INPUT), ("description", S.DESCRIPTION_INPUT)]
        if not skip_price:
            targets.append(("price", S.PRICE_INPUT))
        for label, sel in targets:
            try:
                self._type(page, sel, fields[label])
            except PlaywrightError:
                failed.append(label)
        if failed:
            save_screenshot(page, f"fill_{item.sku}")
            self.notifier.send(
                f"Vinted: couldn't auto-fill {', '.join(failed)} for {item.sku} — "
                f"add {'them' if len(failed) > 1 else 'it'} by hand in the open window.")
        return failed

    def _wait_for_item_url(self, page: Page, timeout_s: int) -> tuple[str, str]:
        """Wait (up to timeout_s) for the upload to complete and resolve to an
        /items/<id> URL. Returns ("","") if the form was submitted but landed
        somewhere else (e.g. a "Check in progress" review page) so the caller's
        profile-grid fallback can take over — rather than burning the whole
        timeout. Only the time spent still ON the /items/new form counts toward
        timeout_s, which is what lets a human take their time filling pickers."""
        import time as _time

        deadline = _time.time() + timeout_s
        seen_form = False
        while _time.time() < deadline:
            try:
                url = page.url
            except Exception:
                # window closed / driver pipe broke — give up cleanly
                return "", ""
            on_form = "/items/new" in url
            seen_form = seen_form or on_form
            match = re.search(S.ITEM_URL_PATTERN, url)
            if match and not on_form:
                return match.group(1), url.split("?")[0]
            if seen_form and not on_form:
                # Upload was clicked (we left the form) but we're not on the item
                # page — give the post-submit redirect a few seconds to land on
                # /items/<id>, then let the profile-grid fallback resolve review
                # items instead of waiting out the full timeout.
                for _ in range(6):
                    try:
                        u2 = page.url
                    except Exception:
                        return "", ""
                    m2 = re.search(S.ITEM_URL_PATTERN, u2)
                    if m2 and "/items/new" not in u2:
                        return m2.group(1), u2.split("?")[0]
                    try:
                        page.wait_for_timeout(1000)
                    except Exception:
                        return "", ""
                return "", ""
            # The card can land here too: Upload clicked, and Vinted answers
            # with "Sorry, something went wrong" instead of the item page. The
            # loop used to sit out its whole timeout staring at it — which from
            # the outside is the error appearing and nothing happening. Reload
            # it (the listing itself is usually fine) and carry on waiting.
            if on_error_page(page):
                recover_from_error_page(page)
                continue
            try:
                page.wait_for_timeout(1500)
            except Exception:
                return "", ""
        return "", ""

    # ---------- delist ----------

    # Phrases Vinted shows in place of an item that no longer exists. The first
    # two are its actual 404 page ("Page not found / Check the link is correct,
    # or browse the catalogue…") — which is what a successfully deleted listing
    # looks like.
    _GONE_PHRASES = (
        "page not found", "check the link is correct",
        "no longer available", "not available", "isn't available",
        "is unavailable", "doesn\u2019t exist", "does not exist",
        "couldn't be found", "could not be found", "item not found",
        "has been deleted", "was deleted", "no longer exists",
    )

    def _click_if_present(self, page: Page, selector: str,
                          timeout_ms: int = 4000) -> bool:
        """Click the first visible match, or report False. Never raises: the
        delete flow has several possible layouts, and 'this one isn't here' is
        an ordinary outcome, not an error."""
        try:
            target = page.locator(selector).first
            if not target.is_visible(timeout=timeout_ms):
                return False
            target.click(timeout=timeout_ms)
            return True
        except PlaywrightError:
            return False

    def _listing_state(self, page: Page, url: str, listing_id: str,
                       attempts: int = 3):
        """Load the item page and report whether the listing still exists.

        True = gone, False = still up, None = couldn't tell. None must never be
        read as "deleted" — that is what would let a live listing be recorded as
        ended and then reposted alongside itself.

        Retries the navigation: this runs seconds after clicking Delete, when
        Vinted's own client-side redirect is often still in flight, and a
        goto() that collides with it raises net::ERR_ABORTED. Treating that
        one-off as "couldn't be read" is what sent successful deletes to the
        manual-finish prompt.

        The reason for a None verdict is kept on `_state_reason` so the message
        the seller gets says what actually happened."""
        self._state_reason = ""
        for attempt in range(max(1, attempts)):
            if attempt:
                page.wait_for_timeout(1500)  # let the in-flight navigation land
            try:
                resp = goto(page, url, wait_until="domcontentloaded")
            except PlaywrightError as exc:
                self._state_reason = ("navigation kept failing: "
                                      + str(exc).splitlines()[0][:90])
                continue

            status = resp.status if resp is not None else 0
            if status in (404, 410):
                return True                     # Vinted's own 404 = deleted
            if status == 429 or status >= 500:
                self._state_reason = f"Vinted returned HTTP {status}"
                continue                        # throttled/server-side: retry

            try:
                landed = page.url
            except PlaywrightError:
                self._state_reason = "couldn't read the page URL"
                continue
            if f"/items/{listing_id}" not in landed:
                # Bounced off the item page. That means "deleted" only if we
                # weren't bounced somewhere with nothing to say about the
                # listing — a logged-out session redirects to sign-in, and
                # reading that as "gone" would mark a live listing ended.
                if any(marker in landed.lower() for marker in
                       ("/login", "/signin", "/sign-in", "/auth", "/member/signup")):
                    self._state_reason = f"redirected to sign-in ({landed[:60]})"
                    return None
                return True

            try:
                body = page.evaluate(
                    "() => (document.body?.innerText || '').slice(0, 3000)") or ""
            except PlaywrightError:
                self._state_reason = "couldn't read the page text"
                continue

            lowered = body.lower()
            # Check "is it gone?" BEFORE "is this a bot-wall?": the shared
            # BLOCK_PHRASES list contains "page not found" (so a 404 body is
            # never stored as item data during an import), and Vinted's 404 page
            # is precisely how a deleted listing reads. Getting this order wrong
            # made every successful delete report "couldn't be read".
            if any(phrase in lowered for phrase in self._GONE_PHRASES):
                return True
            from app.platforms.vinted.util import looks_like_block_text
            if looks_like_block_text(body) and len(body.strip()) < 600:
                self._state_reason = "hit a verification/bot-wall page"
                return None                     # retrying a bot-wall helps nobody
            return False

        return None

    def _finish_delete_by_hand(self, context, page: Page, url: str,
                               listing_id: str, why: str) -> None:
        """Hand the open window to the seller, then CHECK what they did. Taking
        their word for it (the old behaviour) meant a listing deleted manually
        was still recorded as live, and one they left alone was recorded as
        deleted the moment the clicks happened to not raise."""
        shot = save_screenshot(page, f"delist_{listing_id}")
        self.notifier.send(
            f"Vinted: couldn't confirm the delete of listing {listing_id} "
            f"({why}) — delete it in the open window, then close it. "
            f"Screenshot: {shot}"
        )
        wait_for_manual_close(context, timeout_s=600)
        try:
            verdict = self._listing_state(page, url, listing_id)
        except PlaywrightError:
            verdict = None
        if verdict is True:
            self.notifier.send(f"Vinted: listing {listing_id} is gone — thanks.")
            return
        raise VintedActionIncomplete(
            f"Delete not confirmed for listing {listing_id} ({why}); the listing "
            f"still looks live, so nothing was changed here."
        )

    def delist(self, ref: ListingRef) -> None:
        """Delete a listing on Vinted, and only return once it's confirmed gone.

        The caller records the listing as ended off the back of this, so a
        silent failure would leave the app believing an item is down while it's
        still up — and a relist would then post a second copy of it."""
        self.limiter.check_and_record("delist")
        url = ref.url or f"{S.BASE_URL}/items/{ref.listing_id}"
        with vinted_browser(self._profile) as (context, page):
            if self._listing_state(page, url, ref.listing_id) is True:
                return  # already gone (e.g. retry after a half-finished attempt)
            require_logged_in(page)
            self._pause()

            # Delete lives directly on your own item page; only go digging in
            # the actions menu if it isn't there.
            clicked = self._click_if_present(page, S.ITEM_DELETE_BUTTON)
            if not clicked and self._click_if_present(page, S.ITEM_MENU_BUTTON):
                human_pause(0.6, 1.5)
                clicked = self._click_if_present(page, S.DELETE_MENU_ENTRY)
            if not clicked:
                self._finish_delete_by_hand(context, page, url, ref.listing_id,
                                            "no Delete button on the page")
                return

            human_pause(0.6, 1.5)
            self._click_if_present(page, S.DELETE_CONFIRM_BUTTON)  # if it asks
            human_pause(1.5, 3.0)

            # the clicks not raising is not proof — go and look
            verdict = self._listing_state(page, url, ref.listing_id)
            if verdict is True:
                return
            self._finish_delete_by_hand(
                context, page, url, ref.listing_id,
                "the item page still loads" if verdict is False
                else (self._state_reason or "the item page couldn't be read"))

    # ---------- sold detection ----------

    def check_listings_sold(self, listings: list[tuple[str, str]]) -> list[SaleEvent]:
        """listings: [(listing_id, url)] for our own ACTIVE Vinted listings.
        Visits each page (with pauses) and reports the ones showing Sold."""
        if not listings:
            return []
        self.limiter.check_and_record("sold_check")
        events: list[SaleEvent] = []
        with vinted_browser(self._profile) as (_, page):
            goto(page, S.BASE_URL, wait_until="domcontentloaded")
            require_logged_in(page)
            for listing_id, url in listings:
                self._pause()
                goto(page, url or f"{S.BASE_URL}/items/{listing_id}",
                          wait_until="domcontentloaded")
                assert_not_blocked(page)
                if self._page_shows_sold(page):
                    events.append(SaleEvent(
                        platform=Platform.VINTED,
                        listing_id=listing_id,
                        sold_at=datetime.now(timezone.utc),
                    ))
        return events

    def check_sales(self) -> list[SaleEvent]:
        # Route/scheduler layers pass explicit listings via check_listings_sold;
        # the interface method exists for M5 cross-delist wiring.
        return []

    def _page_shows_sold(self, page: Page) -> bool:
        # textContent, not is_visible: the status element sits in a hidden SSR
        # container on some renders, so is_visible() falsely returns False
        # (the same trap that broke category capture). The element is simply
        # ABSENT on active items and present with "Sold" on sold ones.
        try:
            return bool(page.evaluate(
                "() => { const e = document.querySelector("
                "'[data-testid=item-status--content]');"
                " return e ? /sold/i.test(e.textContent || '') : false; }"
            ))
        except PlaywrightError:
            return False

    # ---------- wardrobe import ----------

    def import_wardrobe(self, progress=None, skip_details_for=None) -> tuple[list[dict], str]:
        """Scrape our own profile grid (active + sold items), then visit each
        item's page for clean details (JSON-LD: title, price, description, all
        photo URLs). `skip_details_for` is a set of listing ids we already have
        good data for — skipping their page visit keeps the request count low so
        we don't rate-limit before reaching the new/thin items. Returns
        (entries, note)."""
        skip_details_for = skip_details_for or set()
        self.limiter.check_and_record("import")
        profile_url = self._profile_url()

        with vinted_browser(self._profile) as (_, page):
            goto(page, S.BASE_URL, wait_until="domcontentloaded")
            require_logged_in(page)

            if not profile_url:
                profile_url = page.evaluate(S.FIND_PROFILE_URL_JS) or ""
            if not profile_url:
                try:  # profile link may hide behind the avatar menu
                    page.locator(S.USER_MENU_BUTTON).first.click()
                    human_pause(0.8, 1.6)
                    profile_url = page.evaluate(S.FIND_PROFILE_URL_JS) or ""
                except PlaywrightError:
                    pass
            if not profile_url:
                save_screenshot(page, "import_no_profile")
                raise VintedError(
                    f"Couldn't find the profile URL for “{self.label}” "
                    f"automatically — set it on the Accounts page "
                    f"(e.g. https://www.vinted.co.uk/member/12345678)"
                )

            self._pause()
            goto(page, profile_url, wait_until="domcontentloaded")
            assert_not_blocked(page)

            # Scroll until the grid stops growing. Be patient: Vinted lazy-loads
            # in bursts, so a brief pause can look "done" — require many stable
            # reads with longer waits, and click any "show more" button, so we
            # don't cut off the tail of the profile (which dropped listings).
            prev, stable = -1, 0
            for _ in range(120):
                count = page.evaluate(S.GRID_COUNT_JS)
                stable = stable + 1 if count == prev else 0
                prev = count
                if stable >= 6:
                    clicked = False
                    for label in ("Show more", "Show more items", "Load more", "See more"):
                        try:
                            btn = page.get_by_text(label, exact=False).first
                            if btn.is_visible(timeout=800):
                                btn.click(timeout=2000)
                                clicked = True
                                stable = 0
                                human_pause(1.5, 3.0)
                                break
                        except PlaywrightError:
                            continue
                    if not clicked:
                        break
                    continue
                page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                human_pause(1.4, 2.8)

            raw = page.evaluate(S.EXTRACT_GRID_JS) or []
            assert_not_blocked(page)
            if not raw:
                save_screenshot(page, "import_empty_grid")
                return raw, ""

            note = ""
            for index, entry in enumerate(raw, start=1):
                if str(entry.get("id", "")) in skip_details_for:
                    continue  # already have good data — no page visit needed
                if progress:
                    progress(f"fetching details {index}/{len(raw)}…")
                try:
                    goto(page, entry["url"], wait_until="domcontentloaded")
                    assert_not_blocked(page)
                    human_pause(2.5, 6.0)
                    entry["details"] = self._extract_details(page)
                except VintedBlocked:
                    # Throttled mid-run (learned the hard way at item 53/56):
                    # stop fetching, keep everything gathered so far.
                    note = (f"Stopped detail fetching at {index}/{len(raw)} — "
                            f"Vinted rate-limited page views. Re-run the import "
                            f"in 30+ minutes to fill in the rest.")
                    self.notifier.send(f"Vinted: {note}")
                    break
                except PlaywrightError:
                    entry["details"] = {}  # grid data still imports
                if index % 8 == 0:  # periodic longer breather
                    if progress:
                        progress(f"pausing briefly after {index}/{len(raw)}…")
                    human_pause(12, 25)
            return raw, note

    @staticmethod
    def _extract_details(page) -> dict:
        details = page.evaluate(S.ITEM_DETAIL_JS) or {}
        # Pass EVERYTHING the extractor found through — a whitelist here once
        # silently dropped category_path/attributes and cost a debugging round.
        details.setdefault("title", "")
        details.setdefault("price", "")
        details.setdefault("brand", "")
        details.setdefault("description", "")
        details.setdefault("photo_urls", [])
        details.setdefault("attributes", {})
        details.setdefault("category_path", "")
        details.setdefault("sold", False)
        details.setdefault("status_text", "")
        # The DOM carousel doesn't render every photo, so the embedded photos[]
        # array is the reliable full set — prefer it when it has more.
        try:
            from app.platforms.vinted.util import extract_photo_urls_from_html
            embedded = extract_photo_urls_from_html(page.content())
            if len(embedded) > len(details["photo_urls"]):
                details["photo_urls"] = embedded
        except PlaywrightError:
            pass
        return details

    def fetch_item_details(self, url: str) -> dict:
        """Visit one of our own item pages for clean details (standalone task,
        used before relist/crosslist when an item lacks description/photos)."""
        self.limiter.check_and_record("details")
        with vinted_browser(self._profile) as (_, page):
            goto(page, url, wait_until="domcontentloaded")
            assert_not_blocked(page)
            human_pause(1.2, 2.5)
            return self._extract_details(page)

    # ---------- price ----------

    def update_price(self, ref: ListingRef, price: Decimal) -> None:
        """Set a live listing's price (see update_listing)."""
        self.update_listing(ref, price=price)

    def update_listing(self, ref: ListingRef, price: Decimal | None = None,
                       title: str | None = None, description: str | None = None,
                       percent_off=None) -> dict:
        """Edit a live Vinted listing in place, then CONFIRM it took.

        Vinted has no API, so this drives the item's edit form. Only the fields
        passed are touched — everything else on the listing (category, brand,
        size, photos) is left exactly as it is.

        The submit click not raising proves nothing: the same assumption in
        delist() had successful deletes reported as failures and failed ones
        recorded as done. So afterwards it re-reads the item page and checks the
        change is actually there, and raises VintedActionIncomplete if not —
        an app that believes it dropped a price it didn't is worse than one that
        says it couldn't."""
        wanted = {k: v for k, v in (("price", price), ("title", title[:100] if title else title),
                                    ("description", description))
                  if v is not None}
        if not wanted:
            return {}
        self.limiter.check_and_record("update")
        with vinted_browser(self._profile) as (context, page):
            goto(page, S.edit_url(ref.listing_id), wait_until="domcontentloaded")
            require_logged_in(page)
            assert_not_blocked(page)
            self._pause()

            current = self._form_values(page)

            # A discount is off the price the listing is ACTUALLY at, which is
            # what the edit form holds — not what the inventory believes, which
            # drifts whenever a price is changed on Vinted directly.
            if percent_off is not None:
                from app.pricing import drop_price
                try:
                    live = Decimal(str(current.get("price") or "").replace(",", ".")
                                   or "0")
                except (ArithmeticError, ValueError):
                    live = Decimal("0")
                if live <= 0:
                    raise VintedActionIncomplete(
                        f"Couldn't read the current price of listing "
                        f"{ref.listing_id} — no discount applied.")
                discounted = drop_price(live, Decimal(str(percent_off)))
                if discounted is None:
                    return {"unchanged": True, "from": live,
                            "reason": "too low to discount"}
                wanted["price"] = discounted
                self._last_live_price = live

            # Only touch what's actually different. The form already holds the
            # listing's current text, and retyping an unchanged description is
            # a minute of keystrokes that also clobbers any edit made on Vinted.
            changes = changed_fields(current, wanted)
            if not changes:
                self.notifier.send(
                    f"Vinted: listing {ref.listing_id} already matches the "
                    f"inventory — nothing to change.")
                return {"unchanged": True}

            try:
                if "title" in changes:
                    self._type(page, S.TITLE_INPUT, changes["title"])
                if "description" in changes:
                    self._type(page, S.DESCRIPTION_INPUT, changes["description"])
                if "price" in changes:
                    self._type(page, S.PRICE_INPUT, f"{Decimal(changes['price']):.2f}")
                if not self._click_first(page, S.SUBMIT_BUTTONS, 8000):
                    raise PlaywrightError("no Upload button")
                human_pause(2.0, 4.0)
            except PlaywrightError as exc:
                shot = save_screenshot(page, f"update_{ref.listing_id}")
                self.notifier.send(
                    f"Vinted: the edit for listing {ref.listing_id} needs "
                    f"finishing by hand. Screenshot: {shot}")
                wait_for_manual_close(context, timeout_s=600)
                raise VintedActionIncomplete(str(exc)) from exc

            shown = self._listing_now_shows(page, ref)
            problems = []
            if price is not None and shown.get("price") is not None:
                if abs(shown["price"] - Decimal(price)) > Decimal("0.01"):
                    problems.append(f"price is {shown['price']}, not "
                                    f"{Decimal(price):.2f}")
            if title is not None and shown.get("title"):
                if not titles_match(title, shown["title"], threshold=0.8):
                    problems.append("the title didn't change")
            if problems:
                save_screenshot(page, f"update_unconfirmed_{ref.listing_id}")
                raise VintedActionIncomplete(
                    f"Listing {ref.listing_id} didn't save: " + "; ".join(problems))
            shown["applied_price"] = wanted.get("price")
            shown["from"] = getattr(self, "_last_live_price", None)
            return shown

    def _form_values(self, page: Page) -> dict:
        """What the edit form currently holds, so we can skip fields that
        already say what we want. A field we can't read counts as different —
        better a slow retype than a silent no-op."""
        def read(selector: str):
            try:
                return page.locator(selector).first.input_value(timeout=5000)
            except PlaywrightError:
                return None

        return {"title": read(S.TITLE_INPUT),
                "description": read(S.DESCRIPTION_INPUT),
                "price": read(S.PRICE_INPUT)}

    def _listing_now_shows(self, page: Page, ref: ListingRef) -> dict:
        """{"price": Decimal|None, "title": str} as the live page reads now."""
        from app.vinted_import import parse_price
        try:
            goto(page, ref.url or f"{S.BASE_URL}/items/{ref.listing_id}",
                      wait_until="domcontentloaded")
            details = self._extract_details(page)
        except PlaywrightError:
            return {}
        value = parse_price(details.get("price") or "")
        return {"price": value if value > 0 else None,
                "title": details.get("title") or ""}
