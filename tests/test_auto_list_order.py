"""The order the auto-lister publishes in.

Six Carhartts in a row, all new with tags, reads as a bulk seller. Alternate
used and new, and move between brands. Where both can't hold, the brand rule
wins — a repeated brand is what a buyer notices first.
"""
from app.auto_list import is_new, list_order, order_warnings
from app.models import Condition, Item


def item(sku, brand, condition):
    return Item(sku=sku, title=f"{brand} thing", brand=brand, condition=condition)


NEW = Condition.NEW_WITH_TAGS
NEW2 = Condition.NEW_WITHOUT_TAGS
USED = Condition.VERY_GOOD


def brands(ordered):
    return [i.brand for i in ordered]


def newness(ordered):
    return [is_new(i) for i in ordered]


def test_new_and_used_alternate_when_they_can():
    pool = [item("a", "Nike", NEW), item("b", "Adidas", NEW),
            item("c", "Puma", USED), item("d", "Reebok", USED)]
    got = newness(list_order(pool))
    assert got in ([True, False, True, False], [False, True, False, True])


def test_brands_never_repeat_when_they_neednt():
    pool = [item("a", "Carhartt", NEW), item("b", "Carhartt", USED),
            item("c", "Nike", NEW), item("d", "Nike", USED)]
    got = brands(list_order(pool))
    assert all(x != y for x, y in zip(got, got[1:])), got


def test_both_rules_hold_on_a_mixed_pool():
    pool = [item("a", "Carhartt", NEW), item("b", "Carhartt", NEW),
            item("c", "Nike", USED), item("d", "Nike", USED)]
    ordered = list_order(pool)
    assert brands(ordered) == ["Carhartt", "Nike", "Carhartt", "Nike"]
    assert newness(ordered) == [True, False, True, False]


def test_new_without_tags_also_counts_as_new():
    assert is_new(item("a", "Nike", NEW2)) is True
    assert is_new(item("b", "Nike", USED)) is False


def test_brand_wins_when_the_rules_conflict():
    # Only one used item, and it shares its brand with the item before it.
    pool = [item("a", "Carhartt", NEW), item("b", "Carhartt", USED),
            item("c", "Nike", NEW)]
    got = brands(list_order(pool))
    assert all(x != y for x, y in zip(got, got[1:])), got


def test_an_unavoidable_run_is_still_listed_and_reported():
    pool = [item(str(n), "Carhartt", NEW) for n in range(4)]
    ordered = list_order(pool)
    assert len(ordered) == 4                       # nothing dropped
    assert len(order_warnings(ordered)) == 3       # every repeat reported


def test_a_clean_order_reports_nothing():
    pool = [item("a", "Carhartt", NEW), item("b", "Nike", USED)]
    assert order_warnings(list_order(pool)) == []


def test_items_without_a_brand_dont_block_each_other():
    pool = [item("a", "", NEW), item("b", "", USED)]
    assert len(list_order(pool)) == 2
    assert order_warnings(list_order(pool)) == []   # no brand to repeat


def test_the_order_is_stable_for_the_same_input():
    pool = [item("a", "Nike", NEW), item("b", "Puma", USED),
            item("c", "Adidas", NEW), item("d", "Reebok", USED)]
    assert [i.sku for i in list_order(pool)] == [i.sku for i in list_order(pool)]


def test_empty_and_single_item_pools():
    assert list_order([]) == []
    only = [item("a", "Nike", NEW)]
    assert [i.sku for i in list_order(only)] == ["a"]
