"""Sorting the inventory by your own code.

The codes are a mix of bare numbers ("09", "74") and letter-and-number ("H2",
"TS4"), so they have to sort the way a person reads them: 9 before 74, H2
before H10, and items with no code at the bottom rather than the top.
"""
from app.routes.items import SORTS, SORT_OPTIONS


class Fake:
    def __init__(self, custom_sku):
        self.custom_sku = custom_sku


def order(codes):
    items = [Fake(c) for c in codes]
    return [i.custom_sku for i in sorted(items, key=SORTS["custom_sku"])]


def test_it_is_offered_in_the_ui():
    assert ("custom_sku", "Custom ID") in SORT_OPTIONS


def test_numbers_sort_as_numbers_not_text():
    assert order(["74", "9", "10", "1"]) == ["1", "9", "10", "74"]


def test_a_number_inside_a_code_sorts_as_a_number():
    """Plain text order would put H10 between H1 and H2."""
    assert order(["H10", "H2", "H1"]) == ["H1", "H2", "H10"]


def test_codes_group_by_their_letters():
    assert order(["TS4", "H2", "TS1", "H1"]) == ["H1", "H2", "TS1", "TS4"]


def test_leading_zeros_dont_change_the_order():
    assert order(["09", "10", "01"]) == ["01", "09", "10"]


def test_items_without_a_code_go_last():
    assert order(["H1", "", "09", None]) == ["09", "H1", "", None]


def test_whitespace_only_counts_as_no_code():
    assert order(["  ", "H1"]) == ["H1", "  "]


def test_case_doesnt_split_a_group():
    assert order(["h2", "H1", "H3"]) == ["H1", "h2", "H3"]
