"""Parcel size decides the buyer's postage, so it gets chosen deliberately.

It used to be left alone on the belief that Vinted pre-selects the right one.
On a shorts draft the "Recommended" badge sat on Small while Medium was the
option actually checked.
"""
from app.models import Item
from app.platforms.vinted.adapter import VintedAdapter as V


def item(title, category=""):
    return Item(sku="CL-TEST", title=title, category=category)


# ---------- our own sizing, used when Vinted doesn't recommend ----------

def size_for(title, category=""):
    return V.__new__(V)._wanted_parcel_size(item(title, category))


def test_most_things_go_small():
    assert size_for("Reebok Training Shorts Black XXL") == "Small"
    assert size_for("Under Armour Tech T-Shirt Grey M") == "Small"
    assert size_for("Monica Vinader Silver Pendant") == "Small"


def test_hoodies_shoes_and_bags_go_medium():
    for title in ("Nike Tech Fleece Hoodie Black L",
                  "Arc'teryx Trail Running Shoes UK 9",
                  "Under Armour Sling Bag 13L",
                  "Carhartt Detroit Jacket W34",
                  "Adidas Samba Trainers UK 8"):
        assert size_for(title) == "Medium", title


def test_the_category_can_decide_it_too():
    assert size_for("Sylan GTX W", "Women > Shoes > Sports shoes") == "Medium"


# ---------- following Vinted's badge ----------

class FakeParcel:
    def __init__(self, cells):
        # cells: [(name, recommended, checked)]
        self.cells = [{"n": i + 1, "label": f"package_type_selector_{i + 1}",
                       "name": n, "recommended": r, "checked": c, "present": True}
                      for i, (n, r, c) in enumerate(cells)]
        self.clicked = None

    def evaluate(self, _js, *_args):
        return [dict(c) for c in self.cells]

    def locator(self, selector):
        parcel = self
        label = selector.split('data-testid="')[1].split('"')[0]

        class Loc:
            @property
            def first(self):
                return self

            def click(self, timeout=None):
                parcel.clicked = label
                for cell in parcel.cells:
                    cell["checked"] = cell["label"] == label
        return Loc()


def ensure(page, it):
    return V.__new__(V)._ensure_parcel_size(page, it)


def test_the_recommended_badge_wins_over_what_is_checked():
    # The exact case seen on Vinted: Small recommended, Medium checked.
    page = FakeParcel([("Small", True, False), ("Medium", False, True),
                       ("Large", False, False)])
    assert ensure(page, item("Reebok Shorts")) is True
    assert page.clicked == "package_type_selector_1"


def test_recommended_and_already_checked_is_left_alone():
    page = FakeParcel([("Small", True, True), ("Medium", False, False),
                       ("Large", False, False)])
    assert ensure(page, item("Reebok Shorts")) is True
    assert page.clicked is None


def test_our_rule_applies_when_nothing_is_recommended():
    page = FakeParcel([("Small", False, False), ("Medium", False, False),
                       ("Large", False, False)])
    assert ensure(page, item("Nike Tech Fleece Hoodie")) is True
    assert page.clicked == "package_type_selector_2"


def test_a_click_that_doesnt_take_is_reported():
    page = FakeParcel([("Small", True, False)])

    class Stuck(FakeParcel):
        def locator(self, selector):
            class Loc:
                @property
                def first(self):
                    return self

                def click(self, timeout=None):
                    pass            # swallowed
            return Loc()

    assert ensure(Stuck([("Small", True, False)]), item("Shorts")) is False


def test_no_parcel_section_at_all():
    assert ensure(FakeParcel([]), item("Shorts")) is False


# ---------- the badge may raise the size, never lower it ----------

def test_outerwear_is_medium_whatever_vinted_recommends():
    """Vinted recommended Small on a down parka. A jacket in a small parcel is
    the wrong postage, and the buyer is the one who pays it."""
    for title in ("Montbell Alpine Light Down Parka Red Black Medium",
                  "Montbell EX 800 Down Puffer Parka Jacket Black Large",
                  "Montbell Long Hooded Down Puffer Coat Black Medium"):
        page = FakeParcel([("Small", True, True), ("Medium", False, False),
                           ("Large", False, False)])
        assert ensure(page, item(title)) is True, title
        assert page.clicked == "package_type_selector_2", title


def test_a_parka_is_medium_on_our_own_sizing():
    assert size_for("Montbell Alpine Light Down Parka Red Black Medium") == "Medium"
    assert size_for("Berghaus Anorak Blue L") == "Medium"
    assert size_for("Nike Windbreaker Black M") == "Medium"


def test_the_badge_still_wins_when_it_is_bigger():
    """Vinted knows things we don't — a bulky item we'd call Small."""
    page = FakeParcel([("Small", False, True), ("Medium", False, False),
                       ("Large", True, False)])
    assert ensure(page, item("Reebok Training Shorts")) is True
    assert page.clicked == "package_type_selector_3"
