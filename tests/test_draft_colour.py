"""Ticking a colour has to be confirmed, not assumed.

A draft came back reported "ready to publish" with no colour set at all: the
colour options are role=checkbox divs whose state lives in aria-checked, so the
click had silently done nothing. Anything that only checks "did I click?" gives
the same wrong answer again.
"""
from app.platforms.vinted.adapter import VintedAdapter as V


class FakeColourGrid:
    """A colour grid where only the named options respond to a click."""

    def __init__(self, options, clickable=None):
        # options: [(testid, text, checked)]
        self.options = [{"id": i, "text": t, "checked": c} for i, t, c in options]
        self.clickable = clickable            # None = every option works
        self.clicks = []

    def evaluate(self, _js, *_args):
        return [dict(o) for o in self.options]

    def locator(self, selector):
        grid = self
        testid = selector.split('data-testid="')[1].split('"')[0]

        class Loc:
            @property
            def first(self):
                return self

            def click(self, timeout=None):
                grid.clicks.append(testid)
                if grid.clickable is not None and testid not in grid.clickable:
                    return                    # the silent no-op we got burned by
                for option in grid.options:
                    if option["id"] == testid:
                        option["checked"] = True
        return Loc()


def tick(page, wanted):
    return V.__new__(V)._tick_colours(page, wanted)


BASIC = [("filter-grid-option-1", "Black", False),
         ("filter-grid-option-3", "Grey", False),
         ("filter-grid-option-27", "Navy", False)]


def test_ticks_the_wanted_colour():
    page = FakeColourGrid(BASIC)
    assert tick(page, ["Black"]) is True
    assert page.clicks == ["filter-grid-option-1"]


def test_a_click_that_does_nothing_is_reported_as_failure():
    # The exact bug: clicked, nothing ticked, still called filled.
    page = FakeColourGrid(BASIC, clickable=set())
    assert tick(page, ["Black"]) is False


def test_already_ticked_colour_is_left_alone():
    page = FakeColourGrid([("filter-grid-option-1", "Black", True)])
    assert tick(page, ["Black"]) is True
    assert page.clicks == []                  # no pointless re-click (it toggles!)


def test_matches_regardless_of_case_and_spacing():
    page = FakeColourGrid(BASIC)
    assert tick(page, ["  black "]) is True


def test_two_colours_both_ticked():
    page = FakeColourGrid(BASIC)
    assert tick(page, ["Black", "Grey"]) is True
    assert set(page.clicks) == {"filter-grid-option-1", "filter-grid-option-3"}


def test_colour_absent_from_the_palette():
    page = FakeColourGrid(BASIC)
    assert tick(page, ["Chartreuse"]) is False
    assert page.clicks == []


def test_partial_success_still_counts():
    # One of two took: the listing has a colour, which is what publish needs.
    page = FakeColourGrid(BASIC, clickable={"filter-grid-option-1"})
    assert tick(page, ["Black", "Grey"]) is True


def test_empty_grid_or_no_wanted_colour():
    assert tick(FakeColourGrid([]), ["Black"]) is False
    assert tick(FakeColourGrid(BASIC), []) is False


class FakeForm:
    """A form that is hidden behind a picker until Escape is pressed."""

    def __init__(self, escapes_needed):
        self.escapes_needed = escapes_needed
        self.escapes = 0

    def evaluate(self, _js, *_args):
        if self.escapes < self.escapes_needed:
            return {"title": "", "brand": "", "size": ""}     # picker is covering it
        return {"title": "Reebok Shorts", "brand": "Reebok", "size": "XXL"}

    def locator(self, _selector):
        class Loc:
            @property
            def first(self):
                return self

            def wait_for(self, state=None, timeout=None):
                return None
        return Loc()

    @property
    def keyboard(self):
        form = self

        class Keyboard:
            def press(self, _key):
                form.escapes += 1
        return Keyboard()


def read_back(page):
    return V.__new__(V)._form_fields(page)


def test_read_back_closes_an_open_picker_first():
    page = FakeForm(escapes_needed=1)
    assert read_back(page)["brand"] == "Reebok"
    assert page.escapes == 1


def test_read_back_gives_up_rather_than_report_false_gaps():
    # Never saw the form: reporting "brand didn't take" would be a lie.
    assert read_back(FakeForm(escapes_needed=99)) == {}


def test_read_back_when_the_form_is_already_visible():
    page = FakeForm(escapes_needed=0)
    assert read_back(page)["size"] == "XXL"
    assert page.escapes == 0


def test_size_aliases_cover_word_and_letter_forms():
    from app.platforms.vinted.adapter import SIZE_ALIASES
    # A draft failed because the item said "Medium" and Vinted's list said "M".
    assert "M" in SIZE_ALIASES["medium"]
    assert "Medium" in SIZE_ALIASES["m"]
    assert "XL" in SIZE_ALIASES["x-large"]
    for key in SIZE_ALIASES:
        assert key == key.lower(), f"{key} must be lower-case to match on lookup"


def tick_size(page, candidates):
    return V.__new__(V)._tick_grid(page, candidates, multi=False)


SIZES = [("size-group-14-grid-option-207", "S", False),
         ("size-group-14-grid-option-208", "M", False),
         ("pricing-strategy-item-min", "£8.00 Bargain", False)]


def test_size_grid_ticks_the_letter_size():
    page = FakeColourGrid(SIZES)
    assert tick_size(page, ["Medium", "M"]) is True
    assert page.clicks == ["size-group-14-grid-option-208"]


def test_size_grid_stops_after_one_since_it_is_single_select():
    page = FakeColourGrid(SIZES)
    assert tick_size(page, ["M", "S"]) is True
    assert page.clicks == ["size-group-14-grid-option-208"]


def test_pricing_options_are_never_matched_by_a_size():
    # The pricing checkboxes sit in the same DOM; a loose match would tick one.
    page = FakeColourGrid(SIZES)
    assert tick_size(page, ["£8.00"]) is False
    assert page.clicks == []


def test_size_that_isnt_in_this_categorys_grid():
    page = FakeColourGrid(SIZES)
    assert tick_size(page, ["W34"]) is False


def test_first_segment_matching_finds_a_women_s_size_label():
    """A women's grid labels its options "S / UK 8-10"; "S" must still find it."""
    class Grid:
        def evaluate(self, _js, *_args):
            return [{"id": "opt-1", "text": "S / UK 8-10", "checked": False},
                    {"id": "opt-2", "text": "M / UK 12", "checked": False}]

    options = V.__new__(V)._grid_options(Grid())
    assert options["s"]["id"] == "opt-1"          # matched on the first segment
    assert options["s / uk 8-10"]["id"] == "opt-1"
    assert options["m"]["id"] == "opt-2"


def test_a_full_label_still_wins_over_a_first_segment():
    class Grid:
        def evaluate(self, _js, *_args):
            # "M" exists in its own right AND as the head of another option.
            return [{"id": "head", "text": "M / UK 12", "checked": False},
                    {"id": "exact", "text": "M", "checked": False}]

    options = V.__new__(V)._grid_options(Grid())
    assert options["m"]["id"] == "exact"
