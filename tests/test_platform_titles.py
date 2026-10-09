"""A title per platform.

eBay allows 80 characters and ranks on keywords in the title; Vinted allows
100 and reads more like a sentence. One is not a truncation of the other, so
each platform gets its own field — and falls back to the inventory name when
that field is empty.
"""
from decimal import Decimal

from app.models import Item
from app.platforms.ebay.adapter import EBAY_TITLE_LIMIT, seo_title
from app.platforms.vinted.util import VINTED_TITLE_LIMIT, build_listing_fields


def item(**kw):
    base = dict(sku="CL-T", title="Lululemon Steady State Jogger Green Large",
                brand="Lululemon", price=Decimal("45.00"))
    base.update(kw)
    return Item(**base)


def test_ebay_uses_its_own_title_when_one_is_written():
    written = "Lululemon Steady State Jogger Green L Mens Sweatpants Cotton Fleece"
    assert seo_title(item(title_ebay=written)) == written


def test_ebay_falls_back_to_the_generated_title():
    got = seo_title(item(title_ebay=""))
    assert "Lululemon" in got and len(got) <= EBAY_TITLE_LIMIT


def test_an_over_long_ebay_title_is_cut_to_the_limit():
    got = seo_title(item(title_ebay="Lululemon " + "keyword " * 20))
    assert len(got) <= EBAY_TITLE_LIMIT


def test_vinted_uses_its_own_title_when_one_is_written():
    written = "Lululemon Steady State Jogger Regular Green Large L Relaxed Fit Sweatpants"
    assert build_listing_fields(item(title_vinted=written))["title"] == written


def test_vinted_falls_back_to_the_inventory_title():
    fields = build_listing_fields(item(title_vinted=""))
    assert fields["title"] == "Lululemon Steady State Jogger Green Large"


def test_vinted_title_is_capped_at_its_own_limit():
    fields = build_listing_fields(item(title_vinted="x" * 200))
    assert len(fields["title"]) <= VINTED_TITLE_LIMIT


def test_the_two_platforms_do_not_share_a_title():
    it = item(title_ebay="EBAY VERSION Lululemon Jogger Green L",
              title_vinted="VINTED VERSION Lululemon Steady State Jogger Green Large L")
    assert seo_title(it).startswith("EBAY VERSION")
    assert build_listing_fields(it)["title"].startswith("VINTED VERSION")
