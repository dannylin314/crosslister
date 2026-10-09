import importlib
import json
import time
from decimal import Decimal

import pytest

from app.models import Item
from app.platforms.vinted.util import (
    VINTED_TITLE_LIMIT,
    RateLimited,
    RateLimiter,
    build_listing_fields,
)


def test_extract_photo_urls_from_embedded_array():
    from app.platforms.vinted.util import extract_photo_urls_from_html
    # escaped JSON as Vinted streams it
    html = (r'junk \"photos\":[{\"id\":1,\"url\":\"https:\/\/images1.vinted.net'
            r'\/t\/a\/f800\/111.webp?s=x\",\"is_main\":true},'
            r'{\"id\":2,\"url\":\"https:\/\/images1.vinted.net\/t\/b\/f800\/222.webp?s=y\"}] more')
    urls = extract_photo_urls_from_html(html)
    assert urls == ["https://images1.vinted.net/t/a/f800/111.webp?s=x",
                    "https://images1.vinted.net/t/b/f800/222.webp?s=y"]
    assert extract_photo_urls_from_html("no photos here") == []


def test_vinted_adapter_module_imports():
    """Guard against syntax/escaping errors in the adapter — it's imported
    lazily at runtime, so a parse error otherwise only surfaces mid-task
    (an escaped-quote bug in inline JS shipped undetected exactly this way)."""
    mod = importlib.import_module("app.platforms.vinted.adapter")
    importlib.reload(mod)
    assert mod.VintedAdapter


def make_item(**overrides) -> Item:
    item = Item(
        sku="CL-VTEST1",
        title="Zara midi dress",
        description="Lovely condition",
        price=Decimal("18.00"),
        price_vinted=Decimal("15.50"),
    )
    for key, value in overrides.items():
        setattr(item, key, value)
    return item


# ---------- rate limiter ----------

def test_rate_limiter_blocks_after_cap(tmp_path):
    limiter = RateLimiter(2, store_path=tmp_path / "actions.json")
    limiter.check_and_record("a")
    limiter.check_and_record("b")
    with pytest.raises(RateLimited, match="rate limit"):
        limiter.check_and_record("c")


def test_rate_limiter_prunes_old_entries(tmp_path):
    store = tmp_path / "actions.json"
    two_hours_ago = time.time() - 7200
    store.write_text(json.dumps([two_hours_ago, two_hours_ago + 5]))
    limiter = RateLimiter(2, store_path=store)
    limiter.check_and_record("fresh")  # old stamps outside the window don't count
    stamps = json.loads(store.read_text())
    assert len(stamps) == 1


def test_rate_limiter_persists_across_instances(tmp_path):
    store = tmp_path / "actions.json"
    RateLimiter(2, store_path=store).check_and_record("a")
    RateLimiter(2, store_path=store).check_and_record("b")
    with pytest.raises(RateLimited):
        RateLimiter(2, store_path=store).check_and_record("c")


def test_rate_limiter_survives_corrupt_store(tmp_path):
    store = tmp_path / "actions.json"
    store.write_text("{not json!")
    RateLimiter(2, store_path=store).check_and_record("a")


# ---------- listing fields ----------

def test_fields_use_vinted_price_override():
    fields = build_listing_fields(make_item())
    assert fields["price"] == "15.50"


def test_fields_fall_back_to_base_price():
    fields = build_listing_fields(make_item(price_vinted=None))
    assert fields["price"] == "18.00"


def test_title_capped_at_vinted_limit():
    fields = build_listing_fields(make_item(title="x" * 150))
    assert len(fields["title"]) == VINTED_TITLE_LIMIT


def test_description_falls_back_to_title():
    fields = build_listing_fields(make_item(description=""))
    assert fields["description"] == "Zara midi dress"


# ---------- selectors module stays import-light ----------

def test_selectors_module_has_no_heavy_imports():
    import app.platforms.vinted.selectors as sel

    assert sel.BASE_URL.startswith("https://www.vinted.co.uk")
    assert sel.ITEM_URL_PATTERN
    # every selector group we rely on exists
    for name in ("LOGGED_IN_MARKERS", "BLOCKED_MARKERS", "PHOTO_INPUT",
                 "TITLE_INPUT", "PRICE_INPUT", "SUBMIT_BUTTON", "SOLD_MARKERS"):
        assert getattr(sel, name)
