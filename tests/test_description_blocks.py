"""A description reads as blocks: specs, bullets, hashtags.

Collapsing every blank row ran all three together; keeping every blank row
double-spaced the whole thing. One blank row where the block changes, none
inside a block.
"""
from app.vinted_import import clean_description

WANTED = """Brand: Under Armour
Style/Model: UA Tech Utility Shorts
Colour: Grey
Size: Medium
Fit: Loose
Condition: New With Tags

* Elasticated waistband
* Internal drawstring adjustment
* Side pockets

#UnderArmour #UAShorts #GymShorts"""


def test_blocks_are_separated_by_one_blank_row():
    assert clean_description(WANTED.replace("\n\n", "\n")) == WANTED


def test_double_spaced_import_is_tightened_within_blocks():
    doubled = WANTED.replace("\n", "\n\n")
    assert clean_description(doubled) == WANTED


def test_already_correct_text_is_left_alone():
    assert clean_description(WANTED) == WANTED


def test_spec_lines_the_importer_doesnt_know_stay_in_the_spec_block():
    # "Style/Model:" and "Fit:" aren't imported attributes, but a reader sees
    # them as spec lines; treating them as prose split the block up.
    text = "Brand: Nike\nStyle/Model: Air Max\nFit: Regular\nCondition: Good"
    assert clean_description(text) == text


def test_bullet_styles_all_count_as_one_block():
    text = "* one\n• two\n- three"
    assert clean_description(text) == text


def test_prose_paragraph_is_kept_apart_from_the_specs():
    text = "Brand: Nike\nSize: M\nWorn twice, no marks.\n#Nike"
    assert clean_description(text) == "Brand: Nike\nSize: M\n\nWorn twice, no marks.\n\n#Nike"


def test_blank_field_lines_are_still_dropped():
    assert clean_description("Brand: Nike\nMaterial:\nSize: M") == "Brand: Nike\nSize: M"


def test_runs_of_blank_rows_never_survive():
    assert "\n\n\n" not in clean_description("Brand: Nike\n\n\n\n* a bullet")


def test_material_is_taken_from_the_description_when_the_item_lacks_one():
    from app.vinted_import import parse_description_attributes
    text = ("Brand: Under Armour\nMaterial: Polyester\nSize: M\n\n"
            "* Elasticated waistband")
    assert parse_description_attributes(text)["material"] == "Polyester"
