"""Choosing a category for a draft that hasn't got one.

Vinted's own suggestions supply the leaf; we supply the department. Its first
suggestion for a women's trail shoe was "Running shoes / Men > Shoes > Sports
shoes", so taking the top row on trust miscategorises the item.
"""
import pytest

from app.models import Item
from app.platforms.vinted.adapter import VintedAdapter as V


def item(title, category=""):
    return Item(sku="CL-TEST", title=title, category=category)


# ---------- department detection ----------

@pytest.mark.parametrize("title,expected", [
    ("Arc'teryx Sylan GTX W Women's Gore-Tex Trail Running Shoes", "Women"),
    ("Lululemon Align High-Rise Shorts 6” Size 6 Womens", "Women"),
    ("Ladies Barbour Quilted Jacket UK 12", "Women"),
    ("Under Armour UA Tech Utility Shorts Grey Men's Large", "Men"),
    ("Carhartt Mens Double Knee Jeans W34", "Men"),
    ("Nike Kids Boys Tracksuit Age 9-10", "Kids"),
    ("L’Occitane En Provence Shea Butter Hand Cream 30ml", ""),
    ("Monica Vinader Silver Diamond Pave Ring", ""),
])
def test_department_from_title(title, expected):
    assert V._department_for(item(title)) == expected


def test_women_is_not_read_as_men():
    # "women" contains "men" — a substring test files women's items under Men.
    assert V._department_for(item("Nike Women's Running Shorts")) == "Women"


def test_stored_category_can_supply_the_department():
    got = V._department_for(item("Sylan GTX Trail Shoes",
                                 category="Women > Shoes > Sports shoes"))
    assert got == "Women"


# ---------- reading a picker row ----------

@pytest.mark.parametrize("row,expected", [
    ("Running shoes Men > Shoes > Sports shoes", "Men"),
    ("Running shoes Women > Shoes > Sports shoes", "Women"),
    ("Slip-on trainers Kids > Girls clothing > Shoes > Trainers", "Kids"),
    ("Colanders, sieves & strainers Home > Kitchen tools", "Home"),
])
def test_row_department(row, expected):
    assert V._row_department(row) == expected


# ---------- picking, against a stand-in picker ----------

class FakePicker:
    """Just enough page for _choose_suggested_category."""

    def __init__(self, rows, search_rows=None):
        self.rows = rows
        self.search_rows = search_rows
        self.searched = None
        self.clicked = None

    def evaluate(self, _js):
        rows = self.rows if self.searched is None else self.search_rows
        return [{"index": i, "text": t} for i, t in enumerate(rows or [])]

    def get_by_placeholder(self, _p):
        picker = self

        class Box:
            def fill(self, value):
                picker.searched = value
        return Box()

    def get_by_role(self, _role):
        picker = self

        class Radios:
            def nth(self, index):
                class Radio:
                    def click(self, timeout=None):
                        picker.clicked = index
                return Radio()
        return Radios()


SHOE_SUGGESTIONS = [
    "Running shoes Men > Shoes > Sports shoes",
    "Hiking boots & shoes Men > Shoes > Sports shoes",
    "Running shoes Women > Shoes > Sports shoes",
]


def choose(page, it):
    return VintedAdapter_choose(page, it)


def VintedAdapter_choose(page, it):
    adapter = V.__new__(V)
    return adapter._choose_suggested_category(page, it)


def test_picks_the_womens_row_not_vinteds_first_suggestion():
    page = FakePicker(SHOE_SUGGESTIONS)
    chosen = choose(page, item("Arc'teryx Sylan GTX W Women's Trail Running Shoes"))
    assert chosen == "Running shoes Women > Shoes > Sports shoes"
    assert page.clicked == 2


def test_picks_the_mens_row_for_a_mens_item():
    page = FakePicker(SHOE_SUGGESTIONS)
    chosen = choose(page, item("Nike Men's Running Shoes UK 9"))
    assert chosen == "Running shoes Men > Shoes > Sports shoes"
    assert page.clicked == 0


def test_searches_when_the_right_department_is_absent():
    page = FakePicker(
        rows=["Running shoes Men > Shoes > Sports shoes"],
        search_rows=["Running shoes Men > Shoes > Sports shoes",
                     "Running shoes Women > Shoes > Sports shoes"],
    )
    chosen = choose(page, item("Salomon Women's Trail Running Shoes"))
    assert page.searched == "Running shoes"
    assert chosen == "Running shoes Women > Shoes > Sports shoes"


def test_refuses_rather_than_guess_a_wrong_department():
    page = FakePicker(rows=["Running shoes Men > Shoes > Sports shoes"],
                      search_rows=["Running shoes Men > Shoes > Sports shoes"])
    assert choose(page, item("Salomon Women's Trail Running Shoes")) == ""
    assert page.clicked is None


def test_genderless_item_takes_the_best_word_overlap():
    page = FakePicker(rows=[
        "Hand cream Beauty > Face > Moisturisers",
        "Body cream Beauty > Body care",
    ])
    chosen = choose(page, item("L’Occitane Shea Butter Hand Cream 30ml"))
    assert chosen == "Hand cream Beauty > Face > Moisturisers"


def test_no_rows_means_no_pick():
    page = FakePicker(rows=[])
    assert choose(page, item("Something obscure")) == ""
    assert page.clicked is None


@pytest.mark.parametrize("row,expected", [
    ("Running shoes Men > Shoes > Sports shoes", "Running shoes"),
    ("Slip-on trainers Kids > Girls clothing > Shoes", "Slip-on trainers"),
    ("Colanders, sieves & strainers Home > Kitchen tools", "Colanders, sieves & strainers"),
])
def test_row_leaf_drops_the_department(row, expected):
    # "Running shoes Men" typed into the category search matches nothing.
    assert V._row_leaf(row) == expected


def test_a_leaf_word_the_title_never_mentions_counts_against_it():
    # "Cargo shorts" beat "Jeans" on a pair of cargo JEANS: both matched one
    # word, and order decided it.
    page = FakePicker(["Cargo shorts Men > Clothing > Shorts",
                       "Jeans Men > Clothing > Jeans"])
    chosen = choose(page, item("Pull&Bear Black Cargo Jeans W30"))
    assert chosen.startswith("Jeans")


def test_a_waist_size_puts_an_ungendered_item_in_men():
    it = Item(sku="CL-T", title="Pull&Bear Black Cargo Jeans W30",
              category="", size="W30")
    assert V._department_for(it) == "Men"


def test_a_uk_size_is_not_read_as_a_waist_size():
    it = Item(sku="CL-T", title="Some jeans", category="", size="UK 12")
    assert V._department_for(it) == ""


def test_an_explicit_gender_word_still_beats_the_size_hint():
    it = Item(sku="CL-T", title="Women's Cargo Jeans", category="", size="W30")
    assert V._department_for(it) == "Women"
