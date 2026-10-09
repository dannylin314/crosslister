"""Choosing what to publish next, and in what order.

A wardrobe that posts six Carhartt shorts in a row, all "new with tags", reads
as a bulk seller to buyers and to Vinted alike. The seller's own rule: don't
list brand-new items back to back, and don't list the same brand back to back
— alternate used and new, and move between brands.

Both constraints can't always hold: a batch of twelve items from one brand has
to repeat it eventually. When they conflict, the brand rule wins — a repeated
brand is what a browsing buyer notices first.
"""
from __future__ import annotations

from app.models import Condition, Item

# Conditions that read as "brand new" to a buyer.
NEW_CONDITIONS = (Condition.NEW_WITH_TAGS, Condition.NEW_WITHOUT_TAGS)

# How much each rule matters when no candidate satisfies both.
_BRAND_WEIGHT = 2
_CONDITION_WEIGHT = 1


def is_new(item: Item) -> bool:
    """Does this item read as brand new?"""
    return item.condition in NEW_CONDITIONS


def _brand_of(item: Item) -> str:
    return (item.brand or "").strip().lower()


def _score(item: Item, previous: Item | None) -> int:
    """How good a follow-on this item is. Higher is better."""
    if previous is None:
        return _BRAND_WEIGHT + _CONDITION_WEIGHT
    score = 0
    if _brand_of(item) != _brand_of(previous) or not _brand_of(item):
        score += _BRAND_WEIGHT
    if is_new(item) != is_new(previous):
        score += _CONDITION_WEIGHT
    return score


def list_order(items: list[Item]) -> list[Item]:
    """Order items so neither the brand nor new/used repeats where avoidable.

    Greedy: at each step take the best available follow-on, keeping the given
    order as the tie-break so the result is stable and predictable. Never drops
    an item — a run of one brand still gets listed, just spread as far apart as
    the pool allows."""
    remaining = list(items)
    ordered: list[Item] = []
    previous: Item | None = None

    while remaining:
        best_index, best_score = 0, -1
        for index, candidate in enumerate(remaining):
            score = _score(candidate, previous)
            if score > best_score:
                best_index, best_score = index, score
            if best_score == _BRAND_WEIGHT + _CONDITION_WEIGHT:
                break                      # can't do better than both rules met
        previous = remaining.pop(best_index)
        ordered.append(previous)
    return ordered


def order_warnings(ordered: list[Item]) -> list[str]:
    """Where the ordering had to break a rule, so it can be reported.

    The pool sometimes makes a repeat unavoidable (everything left is one
    brand). Saying so beats a silent run of six Carhartts."""
    warnings = []
    for previous, item in zip(ordered, ordered[1:]):
        if _brand_of(item) and _brand_of(item) == _brand_of(previous):
            warnings.append(f"{item.sku}: same brand as the one before "
                            f"({item.brand})")
        elif is_new(item) and is_new(previous):
            warnings.append(f"{item.sku}: brand new, and so was the one before")
    return warnings


# ---------------------------------------------------------------- queueing --

def account_mix(entries) -> dict[int, dict[str, int]]:
    """How many new and used items each account has queued.

    `entries` are QueueEntry rows (anything with .account_id and .item)."""
    mix: dict[int, dict[str, int]] = {}
    for entry in entries:
        counts = mix.setdefault(entry.account_id, {"new": 0, "used": 0})
        counts["new" if is_new(entry.item) else "used"] += 1
    return mix


def choose_account(item: Item, account_ids: list[int],
                   mix: dict[int, dict[str, int]]) -> int:
    """Which account should take this item, to keep both accounts balanced.

    Balance is per kind, not just per total: an account holding all the
    brand-new stock and none of the used looks like a different sort of seller
    than one with a mix, however even the totals are. So the account with the
    fewest of THIS item's kind wins, then the smaller queue, then the lowest id
    so the answer is stable."""
    if not account_ids:
        raise ValueError("no accounts to queue onto")
    kind = "new" if is_new(item) else "used"

    def rank(account_id: int):
        counts = mix.get(account_id) or {"new": 0, "used": 0}
        return (counts[kind], counts["new"] + counts["used"], account_id)

    return min(account_ids, key=rank)


def plan_queue(items: list[Item], account_ids: list[int],
               mix: dict[int, dict[str, int]] | None = None
               ) -> dict[int, list[Item]]:
    """Spread items across accounts, then order each account's queue.

    Two steps, deliberately: balance decides WHERE an item goes, list_order
    decides WHEN — so neither an account's mix nor its running order ends up
    lopsided."""
    mix = {k: dict(v) for k, v in (mix or {}).items()}
    assigned: dict[int, list[Item]] = {account_id: [] for account_id in account_ids}

    for item in items:
        account_id = choose_account(item, account_ids, mix)
        assigned[account_id].append(item)
        counts = mix.setdefault(account_id, {"new": 0, "used": 0})
        counts["new" if is_new(item) else "used"] += 1

    return {account_id: list_order(queued) for account_id, queued in assigned.items()}


# --------------------------------------------------------------- optimising --

def imbalance(mix: dict[int, dict[str, int]]) -> float:
    """How lopsided the accounts are, 0 (even) upward.

    Measured per kind rather than on totals: two accounts can hold ten items
    each and still look like different sellers if one is all brand-new."""
    if len(mix) < 2:
        return 0.0
    score = 0.0
    for kind in ("new", "used"):
        counts = [counts.get(kind, 0) for counts in mix.values()]
        score += max(counts) - min(counts)
    return float(score)


def brand_concentration(entries) -> dict[int, tuple[str, int, int]]:
    """The most repeated brand on each account: (brand, count, total).

    Eleven Lululemon in eighteen live listings reads as a brand reseller, which
    is the thing a mixed second-hand wardrobe is trying not to look like."""
    by_account: dict[int, list] = {}
    for entry in entries:
        by_account.setdefault(entry.account_id, []).append(entry.item)

    out = {}
    for account_id, items in by_account.items():
        counts: dict[str, int] = {}
        for item in items:
            brand = (item.brand or "").strip().lower()
            if brand:
                counts[brand] = counts.get(brand, 0) + 1
        if counts:
            brand, count = max(counts.items(), key=lambda kv: kv[1])
            out[account_id] = (brand, count, len(items))
    return out


def rebalance_moves(entries, account_ids: list[int]) -> list[tuple]:
    """The fewest moves that even the accounts out.

    Returns [(entry, from_account, to_account)]. Greedy and deliberately
    conservative: it only moves an item when doing so genuinely reduces the
    imbalance, so running it twice changes nothing the second time."""
    if len(account_ids) < 2:
        return []

    placed = {account_id: [] for account_id in account_ids}
    for entry in entries:
        placed.setdefault(entry.account_id, []).append(entry)

    def mix_of(placement) -> dict[int, dict[str, int]]:
        return {account_id: {
            "new": sum(1 for e in items if is_new(e.item)),
            "used": sum(1 for e in items if not is_new(e.item)),
        } for account_id, items in placement.items()}

    moves = []
    for _ in range(len(entries)):          # each pass moves at most one item
        current = imbalance(mix_of(placed))
        best = None
        for source in account_ids:
            for entry in list(placed.get(source, [])):
                for target in account_ids:
                    if target == source:
                        continue
                    placed[source].remove(entry)
                    placed[target].append(entry)
                    after = imbalance(mix_of(placed))
                    placed[target].remove(entry)
                    placed[source].append(entry)
                    if after < current - 0.001 and (best is None or after < best[0]):
                        best = (after, entry, source, target)
        if best is None:
            break                          # nothing left that helps
        _, entry, source, target = best
        placed[source].remove(entry)
        placed[target].append(entry)
        moves.append((entry, source, target))
    return moves


# ---- pacing: how many go out, and when ----
#
# Volume is what a "commercial selling" restriction reads, so publishing from
# the plan is deliberately rationed: a few per account per day, and only during
# the hours a person would plausibly be listing. Both are arithmetic, so they
# live here rather than in the route.

def in_window(now, start_hour: int, end_hour: int) -> bool:
    """Is `now` (a local datetime) inside the listing window?

    Half-open — `end_hour` is the hour it stops, so 18-23 means six until
    eleven. A window that wraps midnight (22-2) is read the long way round.
    start == end means no window at all: any time is fine."""
    if start_hour == end_hour:
        return True
    hour = now.hour
    if start_hour < end_hour:
        return start_hour <= hour < end_hour
    return hour >= start_hour or hour < end_hour


def window_label(start_hour: int, end_hour: int) -> str:
    if start_hour == end_hour:
        return "any time"

    def clock(hour: int) -> str:
        if hour == 0 or hour == 24:
            return "midnight"
        if hour == 12:
            return "noon"
        return f"{hour % 12 or 12}{'am' if hour < 12 else 'pm'}"

    return f"{clock(start_hour)}–{clock(end_hour)}"


def allowance(limit: int, already_today: int) -> int:
    """How many more this account may list today. `limit` 0 means no cap."""
    if limit <= 0:
        return 10_000        # effectively uncapped, still a number to count with
    return max(0, limit - already_today)
