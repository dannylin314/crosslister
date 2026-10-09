"""Adding a listing by pasting text that has no "Title:" line.

A paste is normally written as a headline plus labelled attributes, or just the
attributes. Either way an item without a title is useless, so one is found or
built rather than left blank.
"""
import pytest

from app.ai_listing import AIError, parse_listing_text
from app.listing_copy import compose_title

LABELLED = """Brand: The North Face
Size: Small (Unisex)
Colour: Black
Style: Mountain Jacket 40th Anniversary Relaxed Sweatshirt
Condition: Brand New With Tags (BNWT)"""

WITH_HEADLINE = """The North Face Drew Peak Pullover Hoodie Men's Small Olive Green

Brand: The North Face
Size: Small (Men's)
Colour: Olive Green
Style: Drew Peak Pullover Hoodie
Condition: Brand New With Tags (BNWT)"""

WITH_TITLE_LABEL = """Title: The North Face Drew Peak Hoodie Small Olive

Brand: The North Face
Size: Small
Colour: Olive Green"""


# ---------- where the title comes from ----------

def test_an_explicit_title_label_still_wins():
    attrs = parse_listing_text(WITH_TITLE_LABEL)
    assert attrs["title"] == "The North Face Drew Peak Hoodie Small Olive"


def test_a_plain_opening_line_is_taken_as_the_title():
    attrs = parse_listing_text(WITH_HEADLINE)
    assert attrs["title"] == (
        "The North Face Drew Peak Pullover Hoodie Men's Small Olive Green")


def test_the_headline_is_not_repeated_in_the_description():
    attrs = parse_listing_text(WITH_HEADLINE)
    assert attrs["title"] not in attrs["description"]
    assert "Brand: The North Face" in attrs["description"]


def test_a_title_is_built_when_every_line_is_labelled():
    attrs = parse_listing_text(LABELLED)
    assert attrs["title"] == (
        "The North Face Mountain Jacket 40th Anniversary Relaxed Sweatshirt "
        "Black Small")


def test_the_labelled_body_stays_as_the_description():
    attrs = parse_listing_text(LABELLED)
    assert attrs["description"].startswith("Brand: The North Face")


def test_style_is_read_as_well_as_model():
    """A paste written with "Style:" used to lose what the item actually is —
    the most valuable word in any title."""
    assert parse_listing_text(LABELLED)["style"] == (
        "Mountain Jacket 40th Anniversary Relaxed Sweatshirt")
    assert parse_listing_text("Brand: UGG\nModel: Kellan Eyelet Shorts")["style"] == (
        "Kellan Eyelet Shorts")


def test_nothing_usable_is_still_an_error():
    with pytest.raises(AIError):
        parse_listing_text("Size: M\nColour: Grey\nCondition: Good")


# ---------- how a built title is put together ----------

def test_a_built_title_leads_with_the_brand():
    assert compose_title(brand="Lululemon", style="Align Legging",
                         colour="Black", size="XS").startswith("Lululemon")


def test_a_built_title_drops_the_size_aside():
    title = compose_title(brand="The North Face", style="Hoodie",
                          colour="Black", size="Small (Unisex)")
    assert title.endswith("Small")
    assert "(" not in title


@pytest.mark.parametrize("size,expected", [
    ("XXS / UK 2", "XXS"), ("M / UK 12-14", "M"), ("Turquoise, Blue", "Turquoise"),
])
def test_only_the_first_part_of_a_multi_value_field_is_used(size, expected):
    assert compose_title(brand="Brand", size=size).endswith(expected)


def test_a_word_already_present_is_not_repeated():
    title = compose_title(brand="Lululemon", style="Lululemon Align Legging")
    assert title.count("Lululemon") == 1


def test_condition_noise_never_reaches_a_built_title():
    title = compose_title(brand="Nike", style="Hoodie BNWT", colour="Grey")
    assert "BNWT" not in title


def test_a_built_title_stays_within_ebays_limit():
    title = compose_title(brand="A Very Long Brand Name Indeed",
                          style="With An Extremely Long Style Description Attached",
                          colour="Turquoise", size="Medium")
    assert len(title) <= 80


def test_empty_parts_contribute_nothing():
    assert compose_title(brand="Nike", style="", colour=None, size="") == "Nike"
    assert compose_title() == ""


def test_a_stray_paste_does_not_become_an_item_title():
    """A headline counts only when the rest reads as a listing — otherwise any
    scrap of text pasted by mistake would name an item."""
    with pytest.raises(AIError):
        parse_listing_text("not json")
    with pytest.raises(AIError):
        parse_listing_text("hello there" + chr(10) + "second line of nothing")


def test_a_headline_with_a_written_description_is_enough():
    pasted = ("Nike Tech Fleece Hoodie Grey Medium" + chr(10) * 2
              + "Description: Worn twice, no marks, from a smoke-free home.")
    attrs = parse_listing_text(pasted)
    assert attrs["title"] == "Nike Tech Fleece Hoodie Grey Medium"
    assert attrs["description"].startswith("Worn twice")
