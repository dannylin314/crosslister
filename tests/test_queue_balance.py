"""Spreading items across the two Vinted accounts.

Balance is per kind, not just per total: an account holding every brand-new
item and none of the used reads as a different sort of seller than one with a
mix, however even the totals look.
"""
from app.auto_list import account_mix, choose_account, is_new, plan_queue
from app.models import Condition, Item

NEW = Condition.NEW_WITH_TAGS
USED = Condition.VERY_GOOD


def item(sku, brand, condition):
    return Item(sku=sku, title=f"{brand} thing", brand=brand, condition=condition)


class Entry:
    def __init__(self, account_id, item):
        self.account_id = account_id
        self.item = item


def test_an_empty_queue_takes_the_first_account():
    assert choose_account(item("a", "Nike", NEW), [1, 2], {}) == 1


def test_the_account_with_fewer_of_this_kind_wins():
    mix = {1: {"new": 3, "used": 0}, 2: {"new": 0, "used": 3}}
    assert choose_account(item("a", "Nike", NEW), [1, 2], mix) == 2
    assert choose_account(item("b", "Nike", USED), [1, 2], mix) == 1


def test_totals_break_a_tie_on_kind():
    mix = {1: {"new": 1, "used": 5}, 2: {"new": 1, "used": 0}}
    assert choose_account(item("a", "Nike", NEW), [1, 2], mix) == 2


def test_account_mix_counts_new_and_used():
    entries = [Entry(1, item("a", "Nike", NEW)), Entry(1, item("b", "Puma", USED)),
               Entry(2, item("c", "Adidas", NEW))]
    assert account_mix(entries) == {1: {"new": 1, "used": 1},
                                    2: {"new": 1, "used": 0}}


def test_a_batch_of_new_stock_is_split_evenly():
    items = [item(str(n), f"Brand{n}", NEW) for n in range(6)]
    plan = plan_queue(items, [1, 2])
    assert len(plan[1]) == 3 and len(plan[2]) == 3


def test_new_and_used_are_both_spread_across_accounts():
    items = ([item(f"n{n}", f"B{n}", NEW) for n in range(4)]
             + [item(f"u{n}", f"C{n}", USED) for n in range(4)])
    plan = plan_queue(items, [1, 2])
    for account_id in (1, 2):
        queued = plan[account_id]
        assert sum(1 for i in queued if is_new(i)) == 2
        assert sum(1 for i in queued if not is_new(i)) == 2


def test_each_account_queue_is_ordered_not_just_filled():
    items = ([item(f"n{n}", "Carhartt", NEW) for n in range(2)]
             + [item(f"u{n}", "Nike", USED) for n in range(2)])
    plan = plan_queue(items, [1, 2])
    for queued in plan.values():
        kinds = [is_new(i) for i in queued]
        assert kinds in ([True, False], [False, True]), kinds


def test_an_existing_lopsided_queue_is_evened_out():
    # Account 1 already holds four new items; the next new ones go to 2.
    mix = {1: {"new": 4, "used": 0}, 2: {"new": 0, "used": 0}}
    plan = plan_queue([item("a", "Nike", NEW), item("b", "Puma", NEW)], [1, 2], mix)
    assert len(plan[2]) == 2 and plan[1] == []


def test_one_account_still_works():
    plan = plan_queue([item("a", "Nike", NEW)], [7])
    assert [i.sku for i in plan[7]] == ["a"]
