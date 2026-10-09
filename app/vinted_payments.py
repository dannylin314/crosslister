"""Pull an account's Vinted payment history out to a spreadsheet.

Read-only: it opens the account's browser, goes to the balance/payments page,
and collects the transaction data the page itself loads. Nothing is listed,
edited or deleted — this is for an account you only want the money records from.

Rather than guessing Vinted's wallet endpoint (it has moved more than once, and
a wrong guess here silently exports nothing), it listens to the API calls the
page makes and keeps the JSON that comes back. Whatever Vinted's front end asks
for, we read the same answer.
"""
import csv
import io
import json
import re
from datetime import datetime, timezone

# API paths whose responses carry money records. Matched loosely: the page also
# fetches items, conversations and adverts, none of which belong in a statement.
_MONEY_URL = re.compile(
    r"/api/v2/(wallet|invoices?|transactions?|payments?|balance|payouts?)", re.I)
_ORDER_URL = re.compile(r"/api/v2/(my_orders|orders|transactions/\d+)", re.I)

# Keys worth putting first in the sheet, in the order a statement reads.
_PREFERRED = ("account", "source", "date", "created_at", "updated_at", "type",
              "item", "brand", "entry_type", "status",
              "title", "description", "reason", "amount", "value", "currency",
              "currency_code", "balance", "balance_after", "fee", "id",
              "transaction_id", "invoice_id", "order_id", "user_id")


def _flatten(prefix: str, value, out: dict) -> None:
    """One row per transaction, one column per leaf — a nested amount object
    becomes amount_value / amount_currency rather than a blob of JSON."""
    if isinstance(value, dict):
        for key, inner in value.items():
            _flatten(f"{prefix}_{key}" if prefix else str(key), inner, out)
    elif isinstance(value, list):
        if value and all(not isinstance(v, (dict, list)) for v in value):
            out[prefix] = ", ".join(str(v) for v in value)
        else:
            for i, inner in enumerate(value):
                _flatten(f"{prefix}_{i}", inner, out)
    else:
        out[prefix] = "" if value is None else value


def extract_rows(payload) -> list[dict]:
    """The transaction-shaped records inside one API response.

    Vinted wraps its lists under different keys depending on the endpoint, so
    take the longest list of objects in the payload rather than hard-coding a
    name that will change."""
    if isinstance(payload, list):
        candidates = [payload]
    elif isinstance(payload, dict):
        candidates = [v for v in payload.values() if isinstance(v, list)]
        # a single-object response (one invoice) is still a row
        if not candidates and any(k in payload for k in ("amount", "value", "id")):
            candidates = [[payload]]
    else:
        return []
    rows = []
    for candidate in sorted(candidates, key=len, reverse=True):
        objects = [c for c in candidate if isinstance(c, dict)]
        if objects:
            rows = objects
            break
    return [_flat_row(row) for row in rows]


def _flat_row(row: dict) -> dict:
    out: dict = {}
    _flatten("", row, out)
    return out


def dedupe(rows: list[dict]) -> list[dict]:
    """The page refetches pages as you scroll, so the same record arrives more
    than once. Identity is the record's own id when it has one — but scoped to
    the account and kind it came from: each account numbers its invoices from 1,
    so an id alone would drop one account's record as the other's duplicate."""
    seen, unique = set(), []
    for row in rows:
        own_id = next((str(row[k]) for k in ("id", "transaction_id", "invoice_id")
                       if row.get(k) not in (None, "")), None)
        key = (f"{row.get('account', '')}|{row.get('source', '')}|{own_id}"
               if own_id else None)
        key = key or json.dumps(row, sort_keys=True, default=str)
        if key in seen:
            continue
        seen.add(key)
        unique.append(row)
    return unique


def known_brands(session=None) -> list[str]:
    """The brands the inventory knows, longest first.

    Longest first matters: "Burberry London" has to win over "Burberry", or
    every Burberry London sale is filed under the wrong label."""
    from sqlalchemy import select

    from app.models import Item

    def read(active) -> list[str]:
        rows = active.execute(select(Item.brand)).all()
        return sorted({(b or "").strip() for (b,) in rows if (b or "").strip()},
                      key=lambda b: (-len(b), b.lower()))

    if session is not None:
        return read(session)
    from app.db import session_scope
    with session_scope() as active:
        return read(active)


# Older listings were titled "What it is - Brand - Size 32" rather than
# brand-first, so the brand can be read out of the middle segment.
_DASH_SEGMENTS = re.compile(r"\s+[\u2013\u2014-]\s+")
_BRAND_ALIASES = {"ysl": "Yves Saint Laurent", "tnf": "The North Face"}

# The inventory only knows the brands still in it, and the older accounts sold
# plenty that never got there. These fill the gap - names common enough in
# second-hand clothing that matching one is not a guess.
_COMMON_BRANDS = (
    "Adidas", "Barbour", "Berghaus", "Champion", "Dickies", "Fila", "GAP",
    "Harley Davidson", "Jack Wolfskin", "Jordan", "Levi's", "Mossy Oak",
    "New Balance", "Nike", "Patagonia", "Puma", "Route 66", "Stussy",
    "Timberland", "Tommy Hilfiger", "Uniqlo", "Vans",
)


def _normalise(text: str) -> str:
    """Lower-cased, with the curly apostrophe folded onto the straight one -
    "Levi\u2019s" and "Levi's" are the same brand."""
    return str(text or "").replace("\u2019", "'").replace("\u02bc", "'").lower()


def brand_in_dashes(title: str) -> str:
    """The brand out of a "... - Brand - Size 32" title, or ""."""
    parts = [p.strip() for p in _DASH_SEGMENTS.split(str(title or "")) if p.strip()]
    if len(parts) >= 3 and parts[-1].lower().startswith("size"):
        candidate = parts[-2]
        if 1 < len(candidate) <= 40 and not candidate.lower().startswith("size"):
            return candidate
    return ""


def brand_for(title: str, brands) -> str:
    """The brand a listing title names, or "".

    Titles are composed brand-first ("Lululemon Metal Vent Tech..."), so the
    start of the title is checked first, then anywhere in it, then the two ways
    a brand hides: an abbreviation, and the older dash-separated title format."""
    raw = str(title or "").strip()
    text = f" {_normalise(raw)} "
    for brand in brands:
        if text.startswith(f" {_normalise(brand)} "):
            return brand
    for brand in brands:
        if f" {_normalise(brand)} " in text:
            return brand
    for short, full in _BRAND_ALIASES.items():
        if f" {short} " in text:
            return full
    return brand_in_dashes(raw)


def add_item_columns(rows: list[dict], brands) -> list[dict]:
    """Name the item each row is about, and its brand.

    A sold order keeps the item in `title`; the balance page keeps it in the
    description beside "Sold". Rows that aren't about an item - withdrawals,
    bumps, balances - get blanks rather than the bank mask or an empty string
    dressed up as a name."""
    def item_name(row: dict) -> str:
        source, kind = row.get("source", ""), str(row.get("type", "")).lower()
        if source == "sale":
            return str(row.get("title") or "")
        if source == "transaction" and kind.startswith("sold"):
            return str(row.get("description") or "")
        return ""

    # A brand named in one old-format title is a brand worth recognising in
    # every other title, including the ones that only mention it in passing.
    vocabulary = list(brands)
    known = {_normalise(b) for b in vocabulary}
    for brand in _COMMON_BRANDS:
        if _normalise(brand) not in known:
            vocabulary.append(brand)
    for row in rows:
        learned = brand_in_dashes(item_name(row))
        if learned and _normalise(learned) not in {_normalise(b) for b in vocabulary}:
            vocabulary.append(learned)
    vocabulary.sort(key=lambda b: (-len(b), b.lower()))

    for row in rows:
        item = item_name(row)
        row["item"] = item
        row["brand"] = brand_for(item, vocabulary) if item else ""
    return rows


# A sold order carries the item's whole photo record - a dozen thumbnail URLs,
# sizes and colours. None of it is money, and it buries the columns that are.
_NOISE_PREFIXES = ("photo_", "user_photo_", "item_photo_")


def to_csv(rows: list[dict]) -> str:
    """A spreadsheet: every field any transaction had, statement fields first."""
    if not rows:
        return "no transactions found\n"
    keys: list[str] = []
    for row in rows:
        for key in row:
            if key not in keys and not key.startswith(_NOISE_PREFIXES):
                keys.append(key)
    # A column that is blank in every row is an artefact of one endpoint's
    # shape, not a fact about the money.
    keys = [k for k in keys if any(str(row.get(k, "")).strip() for row in rows)]
    ordered = ([k for k in _PREFERRED if k in keys]
               + sorted(k for k in keys if k not in _PREFERRED))
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=ordered, extrasaction="ignore",
                            lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: row.get(k, "") for k in ordered})
    return buf.getvalue()


def export_filename(label: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    safe = re.sub(r"[^A-Za-z0-9._-]", "-", label or "account")[:40]
    return f"vinted-payments-{safe}-{stamp}.csv"


# Sold orders still come from the API - it pages cleanly and carries the buyer,
# fees and payout that the page only shows one order at a time.
SOLD_ORDERS = "/api/v2/my_orders?type=sold&status=all&per_page=20&page={page}"

# The transaction list, though, is server-rendered into /wallet/history and has
# no API behind it at all (the page makes no money calls whatsoever), so it is
# read from the DOM - which is also where the promo charges show up by name.
PROMO_WORDS = ("bump", "showcase", "spotlight", "promot", "boost", "advert")

_MONEY = re.compile(r"(-?)\s*([\u00a3$\u20ac])\s*([\d,]+(?:\.\d+)?)")
_CURRENCY = {"\u00a3": "GBP", "$": "USD", "\u20ac": "EUR"}


def parse_money(text: str) -> tuple[str, str]:
    """"-\u00a350.00" -> ("-50.00", "GBP"). Blank when there is no amount in it."""
    match = _MONEY.search(str(text or ""))
    if not match:
        return "", ""
    sign, symbol, digits = match.groups()
    return f"{sign}{digits.replace(',', '')}", _CURRENCY.get(symbol, symbol)


def parse_history_date(text: str) -> str:
    """"31 August 2026" -> "2026-08-31", so the sheet sorts by date."""
    for fmt in ("%d %B %Y", "%d %b %Y", "%B %d, %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(text or "").strip(), fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return ""


def history_rows(cells: list[dict], account: str = "") -> list[dict]:
    """Turn the cells scraped off /wallet/history into statement rows.

    A cell is a transaction when it has a date next to its amount; the two
    balance cells at the top don't, and are kept as their own kind of row.
    Each row keeps its position, because two identical sales on one day are two
    real transactions and must not collapse into one."""
    out = []
    for index, cell in enumerate(cells):
        amount, currency = parse_money(cell.get("amount", ""))
        date_text = (cell.get("date") or "").strip()
        kind = (cell.get("title") or "").strip()
        description = (cell.get("body") or "").strip()
        if not kind:                      # "Ending balance" sits in the body
            kind, description = description, ""
        if not (amount or kind):
            continue
        out.append({
            "account": account,
            "source": "transaction" if date_text else "balance",
            "date": parse_history_date(date_text) or date_text,
            "date_text": date_text,
            "type": kind,
            "description": description,
            "amount": amount,
            "currency": currency,
            "row_index": index,
            "entry_url": cell.get("href", ""),
        })
    return out


def promo_summary(rows: list[dict]) -> dict:
    """What the bumps and spotlights cost, by name and in total.

    Vinted charges these as their own wallet transactions ("Bump order",
    "Showcase order"), so they are counted straight off the statement. The VAT
    invoices carry a total and no line items, so they cannot break this down."""
    from decimal import Decimal, InvalidOperation

    by_type: dict = {}
    total = Decimal("0")
    for row in rows:
        kind = str(row.get("type", ""))
        if not any(word in kind.lower() for word in PROMO_WORDS):
            continue
        try:
            spend = abs(Decimal(str(row.get("amount") or "0")))
        except InvalidOperation:
            continue
        entry = by_type.setdefault(kind, {"count": 0, "total": Decimal("0")})
        entry["count"] += 1
        entry["total"] += spend
        total += spend
    return {
        "total": f"{total:.2f}",
        "by_type": {k: {"count": v["count"], "total": f"{v['total']:.2f}"}
                    for k, v in sorted(by_type.items())},
    }


def promo_line(rows: list[dict]) -> str:
    """One human sentence about promo spend, for the notification and the log."""
    summary = promo_summary(rows)
    if not summary["by_type"]:
        return "no bump or spotlight charges found"
    parts = [f"{k} \u00d7{v['count']} \u00a3{v['total']}"
             for k, v in summary["by_type"].items()]
    return f"\u00a3{summary['total']} on promotion ({', '.join(parts)})"


HISTORY_JS = r"""() => {
    const root = document.querySelector('[data-testid="wallet-content"]')
                 || document.body;
    const out = [];
    for (const cell of root.querySelectorAll('.web_ui__Cell__cell')) {
        // wrappers hold other cells; only the leaves are transactions
        if (cell.querySelector('.web_ui__Cell__cell')) continue;
        const suffix = cell.querySelector('.web_ui__Cell__suffix');
        if (!suffix) continue;
        const lines = (suffix.innerText || '').split('\n')
                        .map(t => t.trim()).filter(Boolean);
        const text = (t) => (t ? (t.innerText || '').trim() : '');
        out.push({
            title: text(cell.querySelector('.web_ui__Cell__title')),
            body: text(cell.querySelector('.web_ui__Cell__body')),
            amount: lines[0] || '',
            date: lines[1] || '',
            href: cell.getAttribute('href') || '',
        });
    }
    return out;
}"""


def scrape_wallet_history(page, say=lambda m: None) -> list[dict]:
    """Every row on the account's balance page, with the whole list scrolled in.

    Two things make this less direct than it looks:

    * The list grows as you scroll, so keep going until the page stops getting
      taller - stopping early silently drops the oldest transactions, which is
      exactly what a statement is for.
    * Vinted redirects these URLs (session refresh, and a blocked account gets
      bounced to /main/banned), and the bounce lands AFTER the first paint - so
      whether we're blocked is decided once the rows have been read, not before.
    """
    from app.platforms.vinted import selectors as S

    def harvest() -> list[dict]:
        _scroll_to_bottom(page)
        cells = _read_cells(page)
        return [] if cells is None else history_rows(cells)

    def transactions(rows) -> int:
        return sum(1 for r in rows if r["source"] == "transaction")

    _open(page, S.WALLET_HISTORY_URL, say)
    rows = harvest()

    # A blocked account is bounced off the payment history entirely (the in-app
    # link to it too). Its balance page still answers, and still carries the
    # current period's transactions and the money Vinted is holding - so take
    # what is left rather than exporting nothing for the account.
    if not transactions(rows) and _blocked(page):
        say("Vinted has BLOCKED this account \u2014 its payment history is "
            "closed; reading what the balance page still shows\u2026")
        _open(page, S.WALLET_BALANCE_PAGE_URL, say)
        rows = harvest()
        if not transactions(rows) and _blocked(page):
            say("the balance page is closed to it too \u2014 no transactions "
                "readable. Sold orders below still come through.")
            return []
        say(f"{transactions(rows)} transaction(s) readable on the balance page "
            f"(a blocked account only shows the current period)")
        return rows

    say(f"{transactions(rows)} transaction(s) on the balance page")
    return rows


def _open(page, url: str, say=lambda m: None) -> None:
    """Go to a wallet URL and let its redirects finish.

    A redirect mid-navigation raises rather than returning, so a bounce reads as
    a hard failure unless it is retried - and the page it bounces to is usually
    the one we want to look at anyway."""
    from playwright.sync_api import Error as PlaywrightError

    for attempt in range(3):
        try:
            page.goto(url, wait_until="domcontentloaded")
            break
        except PlaywrightError as exc:
            if attempt == 2:
                say(f"couldn't open {url}: {str(exc).splitlines()[0][:60]}")
            page.wait_for_timeout(1500)
    _settle(page)


def _scroll_to_bottom(page) -> None:
    """Scroll (and click any "show more") until the list stops growing."""
    from playwright.sync_api import Error as PlaywrightError

    previous, stable = -1, 0
    for _ in range(60):
        try:
            height = page.evaluate("() => document.body.scrollHeight")
        except PlaywrightError:
            return
        if height == previous:
            more = page.locator('button:has-text("Show more"), '
                                'button:has-text("Load more"), '
                                'a:has-text("Show more")')
            try:
                if more.count() and more.first.is_visible():
                    more.first.click()
                    page.wait_for_timeout(1500)
                    previous, stable = -1, 0
                    continue
            except PlaywrightError:
                pass
            stable += 1
            if stable >= 2:
                return
        else:
            stable = 0
        previous = height
        try:
            page.mouse.wheel(0, 8000)
        except PlaywrightError:
            return
        page.wait_for_timeout(800)


def _settle(page, timeout_ms: int = 8000) -> None:
    """Wait for Vinted to stop redirecting.

    The wallet URLs bounce (session refresh, or the notice a blocked account
    gets), and reading the page mid-bounce sees either the wrong page or a torn
    down document - which cost a whole account's statement once already."""
    from playwright.sync_api import Error as PlaywrightError

    page.wait_for_timeout(1500)
    previous, same, waited = None, 0, 0
    while waited < timeout_ms:
        try:
            current = page.url
        except PlaywrightError:
            current = None
        same = same + 1 if current and current == previous else 0
        if same >= 2:                 # unchanged across two polls, not just one
            break
        previous = current
        page.wait_for_timeout(700)
        waited += 700
    page.wait_for_timeout(1500)


def _read_cells(page):
    """The page's cells, or None if the page couldn't be read at all."""
    from playwright.sync_api import Error as PlaywrightError

    try:
        return page.evaluate(HISTORY_JS) or []
    except PlaywrightError:
        return None


def _blocked(page) -> bool:
    """Did Vinted bounce us onto its "your account is blocked" notice?

    Checked by URL and by wording: the redirect can still be in flight when the
    text has already rendered, and vice versa."""
    from playwright.sync_api import Error as PlaywrightError

    try:
        if "/main/banned" in (page.url or ""):
            return True
        text = (page.inner_text("body") or "").lower()
    except PlaywrightError:
        return False
    return "account is blocked" in text or "account has been blocked" in text


def _json(context, path: str):
    """GET a Vinted API path with the account's cookies. None on any failure -
    a missing endpoint is normal (they differ by locale and account age)."""
    from app.platforms.vinted import selectors as S
    try:
        response = context.request.get(
            f"{S.BASE_URL}{path}", headers={"Accept": "application/json"},
            timeout=30000)
        if not response.ok:
            return None
        return response.json()
    except Exception:
        return None


def collect_sales(context, say=lambda m: None) -> list[dict]:
    """Every sold order, page by page until a page comes back empty."""
    import time

    out: list[dict] = []
    for page_no in range(1, 101):
        data = _json(context, SOLD_ORDERS.format(page=page_no)) or {}
        orders = data.get("my_orders") or []
        if not orders:
            break
        for order in orders:
            # every row in the sheet says what it is in one column, so a sold
            # order is filterable next to the wallet's own "Sold" entries
            out.append({"source": "sale", "type": "Sale", **order})
        say(f"{len(out)} sold order(s)\u2026")
        time.sleep(0.3)
    return out


def collect_records(context, page, want_payments: bool = True,
                    want_sales: bool = True, say=lambda m: None) -> list[dict]:
    """The account's money records: wallet transactions and sold orders.

    Deliberately NOT the VAT invoices. They are a per-month total with no line
    items behind them (there is no detail endpoint), so they add rows to the
    sheet that say nothing the transactions don't already say - and the
    transactions name their charges, which the invoices never do."""
    out: list[dict] = []
    if want_payments:
        out.extend(scrape_wallet_history(page, say))
    if want_sales:
        out.extend(_flat_row(order) for order in collect_sales(context, say))
    return out


def fetch_payment_history(account, progress=None, timeout_s: int = 900) -> list[dict]:
    """Just the money side of one account (see fetch_account_records)."""
    return fetch_account_records(account, progress=progress, timeout_s=timeout_s,
                                 want_sales=False)


def fetch_account_records(account, progress=None, timeout_s: int = 900,
                          want_payments: bool = True,
                          want_sales: bool = True) -> list[dict]:
    """Open `account`'s browser and read its wallet and sold-order history.

    Read-only: it lists, edits and deletes nothing, which is why it's allowed on
    a paused account. Every row is tagged with the account it came from and what
    kind of record it is, so several accounts go into one sheet and stay
    distinguishable.

    If the account isn't logged in, the window waits for you to log in."""
    import time

    from playwright.sync_api import Error as PlaywrightError

    from app.platforms.vinted import selectors as S
    from app.platforms.vinted.session import is_logged_in, vinted_browser

    def say(message: str) -> None:
        if progress:
            progress(message)

    label = account.label if account else ""
    with vinted_browser(account.profile_dir if account else "") as (context, page):
        say("opening Vinted\u2026")
        page.goto(S.BASE_URL, wait_until="domcontentloaded")
        if not is_logged_in(page):
            say("not logged in - log in to this account in the open window; "
                "the export carries on by itself once you're in")
            deadline = time.time() + timeout_s
            while time.time() < deadline:
                page.wait_for_timeout(2000)
                try:
                    if is_logged_in(page):
                        break
                except PlaywrightError:
                    return []
            else:
                return []

        # No assert_not_blocked here: a blocked account still has a statement,
        # and reading it is the one thing you still want out of one.
        say("reading the balance page\u2026")
        raw = collect_records(context, page, want_payments, want_sales, say)

    rows = []
    for record in raw:
        if not isinstance(record, dict):
            continue
        flat = record if "row_index" in record else _flat_row(record)
        flat["account"] = label
        rows.append(flat)
    rows = dedupe(rows)
    try:
        add_item_columns(rows, known_brands())
    except Exception:            # a statement is still worth having unlabelled
        pass
    kinds: dict = {}
    for row in rows:
        kinds[row.get("source", "?")] = kinds.get(row.get("source", "?"), 0) + 1
    say(f"{len(rows)} record(s): "
        + (", ".join(f"{n} {k}" for k, n in sorted(kinds.items())) or "nothing found"))
    return rows
