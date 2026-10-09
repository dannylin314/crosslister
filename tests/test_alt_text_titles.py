"""Grid cards give a title with metadata tacked on the end.

A card's alt text reads "TITLE, brand: Columbia, size: M, £20.00". Matching on
the whole blob means the price and size contribute words, which is how an exact
title match scored a dead tie with a different shirt and the import made a
duplicate item rather than linking the draft.
"""
from app.platforms.vinted.util import titles_match
from app.vinted_import import _title_words, clean_scraped_title


def test_the_price_is_not_part_of_the_title():
    assert clean_scraped_title(
        "Columbia Blue Plaid Shirt Medium, £0.00") == "Columbia Blue Plaid Shirt Medium"


def test_brand_and_size_metadata_go_too():
    assert clean_scraped_title(
        "Lululemon Tee, brand: Lululemon, size: M, £20.00") == "Lululemon Tee"


def test_a_plain_title_is_untouched():
    for title in ("A plain title", "Nike Air Max 90, White", ""):
        assert clean_scraped_title(title) == title.strip()


def test_a_price_in_the_middle_is_left_alone():
    """Only a trailing metadata run is stripped."""
    assert "£" in clean_scraped_title("Bundle worth £200 of shirts")


def test_the_price_no_longer_dilutes_a_match():
    """Without this the junk words '0' and '00' cost the true match its lead."""
    blob = "Columbia Blue Plaid Check Shirt Medium, £0.00"
    real = "Columbia Blue Plaid Check Shirt Medium"
    other = "Columbia Plaid Check Shirt Red Blue Medium"

    want = _title_words(clean_scraped_title(blob))
    score = lambda t: len(want & _title_words(t)) / max(len(want), len(_title_words(t)))
    assert score(real) == 1.0
    assert score(real) > score(other), "the exact title must win outright"


def test_titles_match_ignores_the_appended_metadata():
    assert titles_match("Columbia Blue Plaid Shirt Medium",
                        "Columbia Blue Plaid Shirt Medium, brand: Columbia, £0.00")
