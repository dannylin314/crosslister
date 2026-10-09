"""Tidying an item's stored title and description.

The rules exist because of real listings: "BNWT" duplicating the condition
field, curly apostrophes that never match a typed search, titles over eBay's
80-character cap, and a stored `colour` that says "Mint" for a sage-green
jacket.
"""
import pytest

from app.listing_copy import (
    TITLE_LIMIT,
    needs_work,
    optimise_description,
    optimise_title,
)
from app.models import Condition, Item


def make(title, **kw):
    return Item(sku="CL-TEST01", title=title,
                condition=kw.pop("condition", Condition.NEW_WITH_TAGS), **kw)


# ---------- the condition belongs in the condition field ----------

@pytest.mark.parametrize("title,expected", [
    ("Nike Hoodie Grey Medium BNWT", "Nike Hoodie Grey Medium"),
    ("Nike Hoodie BNWOT Grey Medium", "Nike Hoodie Grey Medium"),
    ("Nike Hoodie NWT Medium", "Nike Hoodie Medium"),
    ("Nike Hoodie Brand New With Tags Medium", "Nike Hoodie Medium"),
])
def test_condition_abbreviations_come_out(title, expected):
    assert optimise_title(make(title, size="M")) == expected


def test_a_word_containing_nwt_is_not_mangled():
    assert "Antwerp" in optimise_title(make("Antwerp Jacket Large", size="L"))


# ---------- punctuation eBay's search can actually match ----------

def test_curly_apostrophes_become_straight():
    out = optimise_title(make("The North Face Women’s Jacket Small", size="S"))
    assert "Women's" in out and "’" not in out


def test_filler_dashes_go():
    out = optimise_title(make("Lululemon Flared Pant - Size S", size="S"))
    assert " - " not in out
    assert out == "Lululemon Flared Pant Size S"


# ---------- size ----------

def test_size_is_added_when_the_title_has_none():
    assert optimise_title(make("Nike Tech Fleece Hoodie", size="M")).endswith(" M")


@pytest.mark.parametrize("title", [
    "Nike Hoodie Men's Large",          # word form
    "Lululemon Legging Size 4",         # numeric form
    "Levi's Jeans W32",                 # waist form
    "Nike Hoodie Mens Medium",
])
def test_size_is_not_repeated_when_the_title_already_says_it(title):
    """'Men's Large L' reads as a typo, and was what a naive check produced."""
    out = optimise_title(make(title, size="L"))
    assert out == out.rstrip(" L") or not out.endswith(" L"), out


def test_the_s_in_mens_is_not_read_as_a_size():
    out = optimise_title(make("Nike Hoodie Men's Grey", size="S"))
    assert out.endswith(" S"), "no size in the title, so one should be added"


# ---------- the 80-character cap ----------

def test_a_long_title_is_cut_to_whole_words_within_the_limit():
    long_title = "Brand " + " ".join(["Word"] * 30) + " Size S"
    out = optimise_title(make(long_title, size="S"))
    assert len(out) <= TITLE_LIMIT
    assert "Wor" not in out.replace("Word", ""), "cut a word in half"


def test_shortening_keeps_the_size_at_the_end():
    long_title = "Lululemon " + " ".join(["Descriptor"] * 9) + " Size S"
    out = optimise_title(make(long_title, size="S"))
    assert len(out) <= TITLE_LIMIT
    assert out.endswith("Size S"), out


def test_a_duplicate_garment_word_is_dropped_before_a_real_keyword():
    """'Flared Leggings Pant' says leggings twice; 'Sage Green' does not."""
    title = ("Lululemon Brushed Softstreme Mid-Rise Flared Leggings Pant "
             "Regular Sage Green Size S")
    out = optimise_title(make(title, size="S"))
    assert len(out) <= TITLE_LIMIT
    assert "Sage Green" in out, out
    assert "Pant" not in out, out


def test_both_spellings_are_kept_when_there_is_room():
    title = "The North Face Graphic T-Shirt Men's Large Blue Tee"
    assert optimise_title(make(title, size="L")) == title


# ---------- the stored colour is not trustworthy ----------

def test_the_vinted_palette_colour_is_never_appended():
    """Vinted stores 'Mint' for a sage-green jacket — pasting that into a title
    that already names the colour makes the listing wrong."""
    item = make("The North Face Full Zip Jacket Sage Green Small",
                size="S", colour="Mint")
    assert "Mint" not in optimise_title(item)


# ---------- description ----------

def test_description_gets_a_headline_and_one_condition_line():
    item = make("Nike Tech Fleece Hoodie Grey Medium", size="M",
                description="Brand: Nike\nSize: Medium\n"
                            "Condition: Brand New With Tags (BNWT)")
    out = optimise_description(item)

    assert out.startswith("Nike Tech Fleece Hoodie Grey Medium")
    assert out.count("Condition:") == 1
    assert out.endswith("Condition: Brand new with tags")
    assert "Brand: Nike" in out and "Size: Medium" in out   # nothing lost


def test_running_it_twice_changes_nothing_more():
    item = make("Nike Hoodie Grey Medium BNWT", size="M",
                description="Brand: Nike\nCondition: BNWT")
    item.title = optimise_title(item)
    item.description = optimise_description(item)
    once = (item.title, item.description)

    item.title = optimise_title(item)
    item.description = optimise_description(item)
    assert (item.title, item.description) == once
    assert not needs_work(item)


def test_the_condition_line_follows_the_items_condition():
    item = make("Nike Hoodie Medium", size="M", description="Brand: Nike",
                condition=Condition.VERY_GOOD)
    assert optimise_description(item).endswith("Condition: Very good condition")
