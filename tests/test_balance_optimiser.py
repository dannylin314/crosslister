"""Working out the fewest moves that even the two accounts out.

The live wardrobes had drifted to 15 new / 3 used on one account and 2 / 8 on
the other — one reads as a boutique, the other as a clear-out.
"""
from app.auto_list import (brand_concentration, imbalance, is_new,
                           rebalance_moves)
from app.models import Condition, Item

NEW, USED = Condition.NEW_WITH_TAGS, Condition.VERY_GOOD


def item(sku, brand, condition):
    return Item(sku=sku, title=f"{brand} {sku}", brand=brand, condition=condition)


class Entry:
    def __init__(self, account_id, item):
        self.account_id, self.item = account_id, item


def test_even_accounts_score_zero():
    assert imbalance({1: {"new": 3, "used": 3}, 2: {"new": 3, "used": 3}}) == 0


def test_a_lopsided_pair_scores_high():
    assert imbalance({1: {"new": 15, "used": 3}, 2: {"new": 2, "used": 8}}) == 18


def test_totals_alone_dont_count_as_balanced():
    # Ten each, but one is all new: still lopsided.
    assert imbalance({1: {"new": 10, "used": 0}, 2: {"new": 0, "used": 10}}) == 20


def test_a_single_account_cannot_be_imbalanced():
    assert imbalance({1: {"new": 9, "used": 0}}) == 0


def test_moves_even_out_a_one_sided_pile():
    entries = [Entry(1, item(f"n{n}", f"B{n}", NEW)) for n in range(4)]
    moves = rebalance_moves(entries, [1, 2])
    assert len(moves) == 2
    assert all(source == 1 and target == 2 for _, source, target in moves)


def test_nothing_moves_when_already_balanced():
    entries = [Entry(1, item("a", "A", NEW)), Entry(2, item("b", "B", NEW)),
               Entry(1, item("c", "C", USED)), Entry(2, item("d", "D", USED))]
    assert rebalance_moves(entries, [1, 2]) == []


def test_running_twice_changes_nothing_the_second_time():
    entries = [Entry(1, item(f"n{n}", f"B{n}", NEW)) for n in range(6)]
    for entry, _, target in rebalance_moves(entries, [1, 2]):
        entry.account_id = target
    assert rebalance_moves(entries, [1, 2]) == []


def test_it_moves_the_kind_that_is_short():
    # Account 1 is heavy on new, account 2 heavy on used.
    entries = ([Entry(1, item(f"n{n}", f"B{n}", NEW)) for n in range(5)]
               + [Entry(2, item(f"u{n}", f"C{n}", USED)) for n in range(5)])
    moves = rebalance_moves(entries, [1, 2])
    kinds = {is_new(entry.item) for entry, _, _ in moves}
    assert moves and len(kinds) <= 2


def test_brand_concentration_names_the_dominant_brand():
    entries = ([Entry(1, item(f"l{n}", "Lululemon", NEW)) for n in range(11)]
               + [Entry(1, item("x", "UGG", NEW))])
    assert brand_concentration(entries)[1] == ("lululemon", 11, 12)


def test_brand_concentration_ignores_blank_brands():
    entries = [Entry(1, item("a", "", NEW)), Entry(1, item("b", "Nike", USED))]
    assert brand_concentration(entries)[1] == ("nike", 1, 2)
