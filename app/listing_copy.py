"""Tidying an item's own title and description.

Separate from the eBay adapter's `seo_title`, which builds a title for one
listing at publish time. This rewrites what's stored on the item, so every
platform and every future relist inherits it.

Deliberately conservative: it removes noise, fixes length and normalises
punctuation. It never invents a fact, and it never appends the stored `colour`
— that field holds Vinted's palette value ("Mint" for a sage-green jacket), so
pasting it into a title that already names the real colour makes the listing
wrong.
"""
import re

from app.models import Condition, Item

TITLE_LIMIT = 80        # eBay's cap; Vinted allows 100, so this is safe for both

# Condition abbreviations. Both platforms have a condition FIELD, so these are
# duplicated information spending characters that could hold a keyword — and
# "BNWT" is not a term buyers search for.
CONDITION_NOISE = re.compile(
    r"\b(bnwt|b\.n\.w\.t|bnwot|nwt|nwot|bnib|bnwb|brand\s+new\s+with\s+tags)\b",
    re.I)

_SMART_QUOTES = {"’": "'", "‘": "'", "“": '"', "”": '"', "–": "-", "—": "-"}

# Does the title already say what size it is? Matched as whole words, and never
# across an apostrophe — otherwise the "s" in "Men's" reads as size S.
_SIZE_SIGNAL = re.compile(
    r"(?<!['\w])(?:xxxs|xxs|xs|s|m|l|xl|xxl|xxxl|small|medium|large)(?!['\w])"
    r"|\bsize\s*\d|\buk\s*\d|\bw\d{2}\b|\beu\s*\d", re.I)

# A trailing "Size S" / "Large" is the most filter-relevant part of a title, so
# it survives shortening while the words before it give way.
_TRAILING_SIZE = re.compile(
    r"\s+((?:size\s*)?(?:xxxs|xxs|xs|s|m|l|xl|xxl|xxxl|small|medium|large|\d{1,2}))$",
    re.I)

CONDITION_LINE = {
    Condition.NEW_WITH_TAGS: "Brand new with tags",
    Condition.NEW_WITHOUT_TAGS: "New without tags",
    Condition.VERY_GOOD: "Very good condition",
    Condition.GOOD: "Good condition",
    Condition.SATISFACTORY: "Satisfactory condition",
}


def _normalise(text: str) -> str:
    """Straight quotes and single spaces. eBay's search matches literally, so a
    curly apostrophe in "Women's" is a keyword that never matches a typed one."""
    for fancy, plain in _SMART_QUOTES.items():
        text = text.replace(fancy, plain)
    text = "".join(ch for ch in text if ch.isprintable())
    text = re.sub(r"\s+-\s+", " ", text)      # " - " separators buy nothing in search
    return re.sub(r"\s+", " ", text).strip(" -|,·")


def optimise_title(item: Item, limit: int = TITLE_LIMIT) -> str:
    """The item's title without condition noise, tidied, within the limit.

    Adds the size when the title doesn't already carry it and there's room:
    buyers filter on size, and it's the one field that can't contradict the
    title. Never lengthens past the limit; never drops a word to make space."""
    title = _normalise(CONDITION_NOISE.sub(" ", item.title or ""))
    if not title:
        return _normalise(item.title or "")[:limit]

    # Only add a size when the title gives none — "Men's Large" already tells a
    # buyer (and eBay's filters) what they need, and tacking "L" on the end of
    # it just reads as a typo.
    size = _normalise(re.split(r"[/,]", item.size or "")[0])
    if size and not _SIZE_SIGNAL.search(title):
        candidate = f"{title} {size}"
        if len(candidate) <= limit:
            title = candidate

    if len(title) <= limit:
        return title

    # Too long. Before sacrificing a real keyword, drop a word that says the
    # same thing as one already there ("Flared Leggings Pant" -> "Flared
    # Leggings"). Only ever when shortening is needed: with room to spare, both
    # spellings are worth having, since buyers search for either.
    title = _drop_redundant_words(title, limit)
    if len(title) <= limit:
        return title

    # Still too long: keep a trailing size phrase and shorten the words before
    # it, dropping whole words rather than cutting one in half.
    suffix = ""
    match = _TRAILING_SIZE.search(title)
    if match and len(match.group(0)) < limit // 2:
        suffix = match.group(0)
        title = title[:match.start()]
    words = title.split()
    while words and len(" ".join(words)) + len(suffix) > limit:
        words.pop()
    return _normalise(" ".join(words) + suffix)


# Words meaning the same garment. Keeping both is fine — until the title has to
# lose something, and then the duplicate is the cheapest thing to give up.
_SYNONYMS = (
    ("leggings", "pant", "pants", "tights"),
    ("t-shirt", "tshirt", "tee"),
    ("jumper", "sweater"),
    ("trainers", "sneakers"),
)


def _drop_redundant_words(title: str, limit: int) -> str:
    for group in _SYNONYMS:
        if len(title) <= limit:
            break
        words = title.split()
        seen = False
        kept = []
        for word in words:
            bare = word.lower().strip(".,-")
            if bare in group:
                if seen:
                    continue        # a second word for the same thing — drop it
                seen = True
            kept.append(word)
        title = " ".join(kept)
    return title


def optimise_description(item: Item) -> str:
    """The description with a keyword headline on top and one consistent
    condition line. Everything the seller wrote is kept."""
    body = _normalise_lines(item.description or "")
    headline = optimise_title(item)

    lines = [line for line in body.splitlines() if line.strip()]
    # drop an existing condition line — it's re-added in one consistent form
    lines = [line for line in lines
             if not re.match(r"^\s*condition\s*:", line, re.I)]
    # and an existing headline, so re-running doesn't stack copies
    if lines and _normalise(lines[0]).lower() == headline.lower():
        lines = lines[1:]

    condition = CONDITION_LINE.get(item.condition, "")
    parts = [headline, ""] if headline else []
    parts += lines
    if condition:
        parts += ["", f"Condition: {condition}"]
    return "\n".join(parts).strip()


def _normalise_lines(text: str) -> str:
    out = []
    for line in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        out.append(_normalise(line))
    return "\n".join(out)


def compose_title(brand: str = "", style: str = "", colour: str = "",
                  size: str = "", limit: int = TITLE_LIMIT) -> str:
    """A title built from the parts, for a listing pasted without one.

    Brand first (the strongest keyword), then what the thing is, then the
    details buyers filter on — each added only while it fits and only if it
    isn't already said. Nothing is invented: an empty field contributes
    nothing."""
    words: list[str] = []
    seen: set[str] = set()
    for part in (brand, style, colour, size):
        value = _normalise(CONDITION_NOISE.sub(" ", str(part or "")))
        if part is size:      # "Small (Unisex)" / "XXS / UK 2" -> "Small" / "XXS"
            value = re.split(r"[/,(]", value)[0].strip()
        for word in value.split():
            key = word.lower().strip("-,.")
            if not key or key in seen:
                continue      # "The North Face" + "North Face Hoodie" says it once
            if len(" ".join(words + [word])) > limit:
                continue
            seen.add(key)
            words.append(word)
    return " ".join(words)


def needs_work(item: Item) -> bool:
    """True when optimising would actually change something."""
    return (optimise_title(item) != (item.title or "")
            or optimise_description(item) != (item.description or ""))
