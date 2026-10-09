"""Care-label compositions have to become material names.

Items store "61% Cotton, 32% Recycled Polyester, 7% Elastane"; Vinted's picker
lists "Cotton". Taking the text up to the first comma gave "61% Cotton", so
material came back unfilled on most drafts.
"""
import pytest

from app.platforms.vinted.util import material_candidates as candidates


def test_biggest_component_comes_first():
    got = candidates("32% Recycled Polyester, 61% Cotton, 7% Elastane")
    assert got[0] == "Cotton"                 # 61%, even though listed second


def test_qualifiers_are_offered_stripped_as_a_fallback():
    got = candidates("88% Recycled Nylon, 12% Lycra Elastane")
    assert got.index("Recycled Nylon") < got.index("Nylon")
    assert "Elastane" in got


def test_a_single_composition():
    assert candidates("100% Polyester") == ["Polyester"]


def test_a_plain_name_is_passed_through():
    assert candidates("Cotton") == ["Cotton"]
    assert candidates("Cotton Blend") == ["Cotton Blend"]


def test_no_percentages_keeps_the_written_order():
    assert candidates("Cotton, Polyester") == ["Cotton", "Polyester"]


def test_duplicates_are_not_repeated():
    got = candidates("50% Cotton, 50% Organic Cotton")
    assert got.count("Cotton") == 1


@pytest.mark.parametrize("value", ["", None, "   ", ",,,"])
def test_nothing_usable_gives_nothing(value):
    assert candidates(value) == []


def test_trailing_punctuation_is_trimmed():
    assert candidates("100% Wool.") == ["Wool"]
