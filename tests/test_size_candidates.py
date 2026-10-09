"""Stored sizes have to meet Vinted's labels.

Shoes are stored with every region at once ("UK 8 / EU 42 / US 9.5 / JP 26.5")
while a grid lists one of them; women's grids label options "S / UK 8-10", so
an exact "S" matched nothing. Both left drafts short of a size.
"""
import pytest

from app.platforms.vinted.util import size_candidates as candidates


def test_every_region_is_offered_separately():
    got = candidates("UK 8 / EU 42 / US 9.5 / JP 26.5")
    for expected in ("UK 8", "EU 42", "US 9.5", "JP 26.5"):
        assert expected in got


def test_the_bare_number_is_offered_too():
    got = candidates("UK 8 / EU 42")
    assert "8" in got and "42" in got


def test_fractional_shoe_sizes_survive():
    got = candidates("UK 12.5 / EU 48 / US 13 / JP 31")
    assert "UK 12.5" in got and "12.5" in got


def test_a_plain_size_is_left_alone():
    assert candidates("S") == ["S"]
    assert candidates("W30") == ["W30"]


def test_a_parenthesised_size_offers_its_head():
    assert candidates("XL (18-20 / Adult XL)") == ["XL (18-20 / Adult XL)", "XL"]


def test_no_junk_from_word_sizes():
    # Stripping letters blindly turned "Adult XL" into "lt XL".
    for value in ("One Size", "XL (18-20 / Adult XL)"):
        assert not any(candidate.startswith(("lt ", "(")) or candidate == "Size"
                       for candidate in candidates(value)), value


def test_a_slash_label_offers_both_halves():
    assert candidates("S / UK 8-10") == ["S / UK 8-10", "S", "UK 8-10"]


@pytest.mark.parametrize("value", ["", None, "   "])
def test_no_size_means_no_candidates(value):
    assert candidates(value) == []


def test_candidates_are_unique_and_ordered_most_specific_first():
    got = candidates("UK 8 / UK 8")
    assert got[0] == "UK 8 / UK 8"
    assert got.count("UK 8") == 1
