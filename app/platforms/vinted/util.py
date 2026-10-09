"""Playwright-free helpers for the Vinted layer: rate limiting, human pacing,
listing field construction. Kept importable without a browser installed."""
import json
import random
import re
import sys
import time
from decimal import Decimal
from pathlib import Path

from app import paths
from app.models import Item, Platform

VINTED_TITLE_LIMIT = 100

# Full-size photo URLs from the item's embedded "photos" JSON array — the
# authoritative source (the DOM carousel doesn't render every photo up front,
# so scraping <img> tags misses some). URLs keep their ?s= signature.
_PHOTO_URL_RE = re.compile(r'"url":"(https://[^"]+?/f800/[^"]+?)"')


def extract_photo_urls_from_html(html: str, limit: int = 20) -> list[str]:
    idx = html.find('\\"photos\\":[')
    if idx == -1:
        idx = html.find('"photos":[')
    if idx == -1:
        return []
    chunk = html[idx:idx + 12000].replace('\\"', '"').replace('\\/', '/')
    urls: list[str] = []
    for match in _PHOTO_URL_RE.finditer(chunk):
        url = match.group(1)
        if url not in urls:
            urls.append(url)
        if len(urls) >= limit:
            break
    return urls

# Phrases that appear on Vinted's bot-wall / throttle pages instead of real
# content. Used both to detect blocks in the browser and to refuse to write
# scraped junk into the inventory.
BLOCK_PHRASES = [
    "rate limited",
    "too many requests",
    "access denied",
    "please verify",
    "one more step",
    "page not found",   # transient/removed listing — never store as item data
]


def looks_like_block_text(text: str) -> bool:
    lowered = (text or "").lower()
    return any(phrase in lowered for phrase in BLOCK_PHRASES)


class RateLimited(Exception):
    pass


class RateLimiter:
    """Hard cap on Vinted actions per rolling hour, persisted across restarts.
    An 'action' is one browser task (publish, delist, sold-check run) — not
    individual clicks.

    A cap of 0 (or less) means no cap: every check passes and nothing waits.
    Actions are still recorded, so the count remains available and turning the
    cap back on picks up the real recent history rather than a blank slate."""

    def __init__(self, max_per_hour: int, store_path: Path | None = None):
        self.max_per_hour = max_per_hour
        self.store_path = store_path or (paths.data_dir() / "vinted_actions.json")

    @property
    def unlimited(self) -> bool:
        return self.max_per_hour <= 0

    def _load(self) -> list[float]:
        if self.store_path.exists():
            try:
                stamps = json.loads(self.store_path.read_text(encoding="utf-8"))
                return [float(s) for s in stamps]
            except (json.JSONDecodeError, ValueError, OSError):
                pass
        return []

    def seconds_until_slot(self) -> float:
        """How long until check_and_record() would succeed (0 = free now).
        Peek only — records nothing."""
        return self.seconds_until_slots(1)

    def free_slots(self) -> int:
        if self.unlimited:
            return sys.maxsize
        now = time.time()
        return max(0, self.max_per_hour - len([s for s in self._load()
                                               if now - s < 3600]))

    def seconds_until_slots(self, count: int = 1) -> float:
        """How long until `count` actions could run (0 = now). Peek only.

        A task that must do several browser actions to leave things in a sane
        state — a relist is delete-then-repost — has to know it can finish
        BEFORE it starts. Starting one with a single slot left is what deleted
        listings and then failed to draft them."""
        if self.unlimited:
            return 0.0
        now = time.time()
        recent = sorted(s for s in self._load() if now - s < 3600)
        free = self.max_per_hour - len(recent)
        if free >= count:
            return 0.0
        needed = count - free           # this many stamps must age out
        if needed > len(recent):
            return float("inf")         # cap is smaller than the task needs
        return max(0.0, 3600.0 - (now - recent[needed - 1]))

    def check_and_record(self, action: str = "") -> None:
        now = time.time()
        recent = [s for s in self._load() if now - s < 3600]
        if not self.unlimited and len(recent) >= self.max_per_hour:
            wait_min = int((3600 - (now - min(recent))) / 60) + 1
            raise RateLimited(
                f"Vinted rate limit reached ({self.max_per_hour}/hour). "
                f"Try again in ~{wait_min} min."
            )
        recent.append(now)
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        self.store_path.write_text(json.dumps(recent), encoding="utf-8")


# "TITLE, brand: X, size: M, £20.00" - everything from the first marker is
# metadata the card appended, not part of the title.
_ALT_TAIL = re.compile(
    r",\s*(?:brand:|size:|condition:|\u00a3\s*[\d.,]+).*$", re.I | re.S)


def titles_match(a: str, b: str, threshold: float = 0.6) -> bool:
    """Loose word-overlap title match, tolerant of alt-text blob suffixes
    (\"TITLE, brand: X, condition: ...\") and small wording drift."""
    def words(t: str) -> set:
        t = _ALT_TAIL.sub("", t or "").lower()
        return set(re.sub(r"[^a-z0-9 ]", " ", t).split())
    wa, wb = words(a), words(b)
    if not wa or not wb:
        return False
    return len(wa & wb) / max(len(wa), len(wb)) >= threshold


def human_pause(min_s: float, max_s: float) -> None:
    time.sleep(random.uniform(min_s, max_s))


def typing_delay_ms() -> int:
    """Per-keystroke delay for page.type()."""
    return random.randint(40, 120)


# "61% Cotton" -> 61, "Cotton" -> no number
_COMPOSITION_RE = re.compile(r"^\s*(?:(\d{1,3})\s*%)?\s*(.+?)\s*$")
# Qualifiers Vinted's list doesn't carry: it has "Polyester", not "Recycled
# Polyester", and "Elastane", not "Lycra Elastane".
_MATERIAL_QUALIFIERS = ("recycled", "organic", "lycra", "brushed", "genuine",
                        "faux", "real", "pure", "washed", "stretch", "premium")


def material_candidates(value: str) -> list[str]:
    """Material names to try in the picker, most of the garment first.

    Takes a stored composition ("61% Cotton, 32% Recycled Polyester") and
    returns ["Cotton", "Polyester", ...] — the plain names Vinted lists."""
    parsed = []
    for index, part in enumerate(str(value or "").split(",")):
        match = _COMPOSITION_RE.match(part)
        if not match or not match.group(2):
            continue
        percent = int(match.group(1)) if match.group(1) else 0
        # No percentages given: keep the order they were written in.
        parsed.append((percent, -index, match.group(2).strip()))
    parsed.sort(reverse=True)

    candidates: list[str] = []
    for _percent, _order, name in parsed:
        for option in (name, _strip_qualifiers(name)):
            cleaned = option.strip(" .;/")
            if cleaned and cleaned.lower() not in {c.lower() for c in candidates}:
                candidates.append(cleaned)
    return candidates


def _strip_qualifiers(name: str) -> str:
    """"Recycled Polyester" -> "Polyester"; leaves a plain name alone."""
    words = name.split()
    while len(words) > 1 and words[0].lower() in _MATERIAL_QUALIFIERS:
        words = words[1:]
    return " ".join(words)


def size_candidates(value: str) -> list[str]:
    """Size labels to try, in order, for one stored size.

    A stored size carries every region ("UK 8 / EU 42 / US 9.5 / JP 26.5")
    while the grid shows one, and word sizes ("Medium") face letter grids."""
    raw = str(value or "").strip()
    if not raw:
        return []

    candidates: list[str] = []

    def add(text: str) -> None:
        text = text.strip(" .")
        if text and text.lower() not in {c.lower() for c in candidates}:
            candidates.append(text)

    add(raw)
    if "(" not in raw:            # "XL (18-20 / Adult XL)" isn't a region list
        for part in re.split(r"\s*/\s*", raw):
            add(part)
            # "UK 8" also appears as plain "8" in some grids. Only a known
            # region prefix is stripped, and only when a number is left:
            # blindly cutting letters turned "Adult XL" into "lt XL".
            match = re.match(r"^(?:UK|EU|US|JP|FR|IT|DE)\s*([\d.]+(?:\s*\d/\d)?)$",
                             part.strip(), re.IGNORECASE)
            if match:
                add(match.group(1))
    # "XL (18-20 / Adult XL)" -> "XL"
    head = re.split(r"\s*[(]", raw)[0].strip()
    if head != raw:
        add(head)
    return candidates


def build_listing_fields(item: Item) -> dict:
    """The values we type into the Vinted form."""
    price = item.effective_price(Platform.VINTED)
    if price <= 0:
        price = Decimal("1.00")
    from app.vinted_import import clean_description

    return {
        # A Vinted-specific title wins; otherwise the inventory name.
        "title": (getattr(item, "title_vinted", "") or item.title)[:VINTED_TITLE_LIMIT],
        # cleaned on the way out too: a description typed or imported with
        # blank rows shouldn't reach a listing with them
        "description": clean_description(item.description or item.title),
        "price": f"{price:.2f}",
    }
