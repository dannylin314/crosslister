"""Import Vinted order history (My Orders → Sold) for sales analytics.

Vinted exposes the seller's orders at /api/v2/my_orders as clean JSON — title,
price, status and the real sale date — which the browser session can read
directly (logged-in cookies). We paginate the whole list and upsert into the
VintedSale cache. This is the source of truth for analytics; the app's own
sold-listing records under-count (only items it imported).
"""
import statistics
from collections import defaultdict
from datetime import datetime
from decimal import Decimal

from sqlalchemy import select

from app.db import session_scope
from app.models import VintedSale, utcnow

_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def compute_stats(sales: list) -> dict:
    """Sales analytics from cached VintedSale rows. Revenue = completed sales;
    pending = shipped/in-escrow; cancelled excluded. Includes by-year and
    by-month (last 12) breakdowns off the real Vinted sale dates."""
    completed = [s for s in sales if s.is_completed]
    cancelled = [s for s in sales if s.is_cancelled]
    pending = [s for s in sales if not s.is_completed and not s.is_cancelled]
    booked = completed + pending  # non-cancelled = real sales

    def total(rows):
        return sum((r.amount for r in rows), Decimal("0"))

    amounts = [float(s.amount) for s in booked]
    by_year: dict = defaultdict(lambda: [0, Decimal("0")])
    by_month: dict = defaultdict(lambda: [0, Decimal("0")])
    for s in booked:
        if not s.sold_at:
            continue
        by_year[s.sold_at.year][0] += 1
        by_year[s.sold_at.year][1] += s.amount
        key = f"{s.sold_at.year}-{s.sold_at.month:02d}"
        by_month[key][0] += 1
        by_month[key][1] += s.amount

    years = [{"year": y, "count": by_year[y][0], "revenue": by_year[y][1]}
             for y in sorted(by_year, reverse=True)]
    months = []
    for key in sorted(by_month, reverse=True)[:12]:
        y, m = key.split("-")
        months.append({"label": f"{_MONTHS[int(m) - 1]} {y}",
                       "count": by_month[key][0], "revenue": by_month[key][1]})
    max_rev = max((m["revenue"] for m in months), default=Decimal("1")) or Decimal("1")
    for m in months:
        m["pct"] = int(m["revenue"] / max_rev * 100)

    return {
        "has_sales": bool(sales),
        "sales_count": len(booked),
        "revenue": total(completed),
        "total_revenue": total(booked),  # completed + pending (all non-cancelled)
        "pending_value": total(pending),
        "pending_count": len(pending),
        "cancelled_count": len(cancelled),
        "cancelled_value": total(cancelled),
        "avg_sale": (total(booked) / len(booked)) if booked else Decimal("0"),
        "median_sale": Decimal(str(round(statistics.median(amounts), 2))) if amounts else Decimal("0"),
        "biggest_sale": max((s.amount for s in booked), default=Decimal("0")),
        "by_year": years,
        "by_month": months,
        "top_sales": sorted(booked, key=lambda s: s.amount, reverse=True)[:10],
        "sales_updated": max((s.imported_at for s in sales), default=None),
    }

# in-browser paginator: fetch every page of the sold-orders API and return the
# combined list. Runs as page.evaluate so it rides the logged-in session.
_FETCH_JS = r"""async () => {
    const out = [];
    for (let page = 1; page <= 100; page++) {
        const url = `/api/v2/my_orders?type=sold&status=all&per_page=20&page=${page}`;
        let data;
        try {
            const r = await fetch(url, {headers: {'Accept': 'application/json'}});
            if (!r.ok) break;
            data = await r.json();
        } catch (e) { break; }
        const rows = (data && data.my_orders) || [];
        if (!rows.length) break;
        for (const o of rows) {
            out.push({
                transaction_id: String(o.transaction_id || o.conversation_id || ''),
                title: o.title || '',
                amount: (o.price && o.price.amount) || '0',
                currency: (o.price && o.price.currency_code) || 'GBP',
                status: o.status || '',
                date: o.date || '',
            });
        }
        // small politeness gap between pages
        await new Promise(res => setTimeout(res, 350));
    }
    return out;
}"""


def _parse_dt(s: str):
    if not s:
        return None
    try:
        # ISO 8601 with offset, e.g. 2026-07-12T23:32:06+01:00 -> naive UTC
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is not None:
            dt = dt.astimezone(tz=None).replace(tzinfo=None)
        return dt
    except ValueError:
        return None


def import_vinted_orders(progress=None, account=None) -> dict:
    """Open the browser on ONE account's session, page through its sold-orders
    API, and upsert the cache. Each order is tagged with that account, so two
    logins' sales are recorded separately rather than silently merged.
    Returns {fetched, new, updated}."""
    from decimal import Decimal

    from app.platforms.vinted.session import require_logged_in, vinted_browser
    from app.platforms.vinted import selectors as S

    account_id = account.id if account is not None else None
    if progress:
        progress("opening Vinted…")
    with vinted_browser(account.profile_dir if account is not None else "") as (_ctx, page):
        page.goto(S.BASE_URL, wait_until="domcontentloaded")
        require_logged_in(page)
        # land on the orders page so the API shares its referer/session
        page.goto("https://www.vinted.co.uk/my_orders", wait_until="domcontentloaded")
        if progress:
            progress("reading order history…")
        rows = page.evaluate(_FETCH_JS) or []

    stats = {"fetched": len(rows), "new": 0, "updated": 0}
    with session_scope() as s:
        for r in rows:
            tid = r["transaction_id"]
            if not tid:
                continue
            existing = s.scalar(select(VintedSale).where(
                VintedSale.transaction_id == tid))
            try:
                amount = Decimal(str(r["amount"]))
            except Exception:
                amount = Decimal("0")
            if existing is None:
                s.add(VintedSale(
                    transaction_id=tid, title=r["title"][:255], amount=amount,
                    currency=r["currency"][:8], status=r["status"][:80],
                    account_id=account_id,
                    sold_at=_parse_dt(r["date"]), imported_at=utcnow()))
                stats["new"] += 1
            else:
                existing.title = r["title"][:255]
                existing.amount = amount
                existing.status = r["status"][:80]  # status changes over time
                existing.sold_at = _parse_dt(r["date"]) or existing.sold_at
                if existing.account_id is None:
                    existing.account_id = account_id  # adopt on the first tagged run
                stats["updated"] += 1
    return stats
