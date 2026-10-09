"""Relisting on Vinted: delete the live listing, rebuild the photos (no
metadata, slight crop, new filenames), then stop at a draft to publish by hand."""
import io

import pytest
from PIL import Image
from app import media
from app.models import (
    Item,
    ItemStatus,
    Listing,
    ListingStatus,
    Photo,
    Platform,
    generate_sku,
)


def jpeg_with_exif(size=(3024, 4032)) -> bytes:
    """A JPEG carrying camera EXIF, like a phone photo."""
    exif = Image.Exif()
    exif[0x010F] = "TestPhone"              # Make
    exif[0x0110] = "X1"                     # Model
    exif[0x0132] = "2026:08:22 12:34:56"    # DateTime
    buf = io.BytesIO()
    Image.new("RGB", size, "teal").save(buf, format="JPEG", exif=exif, quality=95)
    return buf.getvalue()


@pytest.fixture()
def item_with_photo(session, data_dir):
    item = Item(sku=generate_sku(session), title="Nike hoodie grey",
                status=ItemStatus.LISTED)
    session.add(item)
    session.flush()
    processed = media.process_photo(item.sku, jpeg_with_exif(), "phone.jpg")
    session.add(Photo(item_id=item.id, filename=processed.filename,
                      original_filename=processed.original_filename,
                      width=processed.width, height=processed.height))
    session.commit()
    return item


def photo_dir(data_dir, item):
    return data_dir / "photos" / item.sku


# ---------- the image work ----------

def test_relist_crop_is_slight_but_real(session, data_dir, item_with_photo):
    """A few percent off each edge: enough that it isn't the same file, little
    enough that the picture looks unchanged."""
    item = item_with_photo
    photo = item.photos[0]
    uncropped = media.process_photo(item.sku, jpeg_with_exif(), "again.jpg")

    fresh = media.recrop_for_relist(item.sku, photo.original_filename,
                                    photo.filename)

    for new, full in ((fresh.width, uncropped.width), (fresh.height, uncropped.height)):
        assert 0.93 <= new / full < 1.0, f"{new}/{full} is not a slight crop"


def test_relist_photo_has_no_metadata(session, data_dir, item_with_photo):
    item = item_with_photo
    photo = item.photos[0]
    # the untouched original still carries the phone's EXIF/GPS
    assert media.file_has_metadata(photo_dir(data_dir, item) / photo.original_filename)

    fresh = media.recrop_for_relist(item.sku, photo.original_filename, photo.filename)

    assert not media.file_has_metadata(photo_dir(data_dir, item) / fresh.filename)


def test_relist_writes_a_new_file_and_drops_the_old_one(session, data_dir,
                                                        item_with_photo):
    item = item_with_photo
    photo = item.photos[0]
    old_name = photo.filename
    old_bytes = (photo_dir(data_dir, item) / old_name).read_bytes()

    fresh = media.recrop_for_relist(item.sku, photo.original_filename, old_name)

    assert fresh.filename != old_name                      # new name
    assert not (photo_dir(data_dir, item) / old_name).exists()   # old file gone
    new_bytes = (photo_dir(data_dir, item) / fresh.filename).read_bytes()
    assert new_bytes != old_bytes                          # genuinely a new image
    assert "_" in fresh.filename and fresh.filename.count("_") <= 2  # no stacked stems


def test_repeated_relists_do_not_shrink_the_photo_away(session, data_dir,
                                                       item_with_photo):
    """Each relist re-derives from the ORIGINAL at the standard size, so ten
    reposts don't nibble the picture down — the fixture's original is bigger
    than the processing cap, which is exactly when a naive rule ratchets."""
    item = item_with_photo
    photo = item.photos[0]
    full = media.process_photo(item.sku, jpeg_with_exif(), "baseline.jpg")

    name, sizes = photo.filename, []
    for _ in range(10):
        fresh = media.recrop_for_relist(item.sku, photo.original_filename, name)
        name = fresh.filename
        sizes.append((fresh.width, fresh.height))

    # Every relist sits in the same 2-6% band off the uncropped size, however
    # many have run before it — a ratchet would walk the later ones out of it.
    # (Compared against the baseline, not against each other: the crop is random,
    # so run-to-run ratios wobble either way by design.)
    for i, (w, h) in enumerate(sizes):
        assert 0.93 <= w / full.width <= 0.99, f"relist {i + 1} width drifted: {w}"
        assert 0.93 <= h / full.height <= 0.99, f"relist {i + 1} height drifted: {h}"


def test_recrop_falls_back_when_there_is_no_original(session, data_dir,
                                                     item_with_photo):
    item = item_with_photo
    photo = item.photos[0]
    (photo_dir(data_dir, item) / photo.original_filename).unlink()

    fresh = media.recrop_for_relist(item.sku, photo.original_filename, photo.filename)

    assert (photo_dir(data_dir, item) / fresh.filename).exists()


def test_every_border_is_cropped(session, data_dir, item_with_photo):
    """'A small bit from each border' — all four, never a no-op re-encode."""
    import random
    from app.media import _slight_crop_box

    rng = random.Random(1)
    for w, h in ((1536, 2048), (2048, 1536), (800, 600), (520, 520),
                 (500, 500), (420, 380), (120, 90), (40, 30)):
        left, top, right, bottom = _slight_crop_box(w, h, rng)
        assert left >= 1, f"{w}x{h}: left border untouched"
        assert top >= 1, f"{w}x{h}: top border untouched"
        assert w - right >= 1, f"{w}x{h}: right border untouched"
        assert h - bottom >= 1, f"{w}x{h}: bottom border untouched"
        assert right - left < w and bottom - top < h


def test_small_photos_are_barely_cropped(session, data_dir):
    """Imported photos only exist at Vinted's own 800px. Taking 3% off those
    drops them under the size Vinted displays at, and it upscales them into
    softness — so the crop scales with the picture."""
    from app.media import relist_crop_band

    big_lo, big_hi = relist_crop_band(3000)
    small_lo, small_hi = relist_crop_band(800)
    assert (big_lo, big_hi) == (0.010, 0.030)
    assert small_hi <= 0.01, "a small photo must not lose 3% an edge"
    assert small_lo > 0, "but it still has to lose something"
    # a 600x800 import keeps ~99% of its pixels
    assert 800 * (1 - 2 * small_hi) >= 780


def test_a_small_photo_keeps_its_resolution_and_sharpness(session, data_dir):
    """End to end on a Vinted-sized source: still a different file, but not a
    visibly worse one."""
    import io
    from PIL import Image, ImageFilter, ImageStat
    from app.models import generate_sku

    def sharpness(img):
        return ImageStat.Stat(
            img.convert("L").filter(ImageFilter.FIND_EDGES)).stddev[0]

    item = Item(sku=generate_sku(session), title="Imported photo",
                status=ItemStatus.LISTED)
    session.add(item)
    session.flush()
    # a detailed 600x800 image, like a photo pulled back from Vinted's CDN
    src = Image.new("RGB", (600, 800))
    for x in range(600):
        for y in range(0, 800, 3):
            src.putpixel((x, y), ((x * 7) % 256, (y * 5) % 256, (x + y) % 256))
    buf = io.BytesIO()
    src.save(buf, format="JPEG", quality=95)
    processed = media.process_photo(item.sku, buf.getvalue(), "import.jpg")
    before_path = photo_dir(data_dir, item) / processed.filename
    before_bytes = before_path.read_bytes()
    with Image.open(before_path) as im:
        before_sharp = sharpness(im.convert("RGB"))

    fresh = media.recrop_for_relist(item.sku, processed.original_filename,
                                    processed.filename)

    after_path = photo_dir(data_dir, item) / fresh.filename
    with Image.open(after_path) as im:
        after = im.convert("RGB")
    assert after_path.read_bytes() != before_bytes      # still a new file
    assert fresh.width >= 600 * 0.97                    # kept its resolution
    assert fresh.height >= 800 * 0.97
    assert sharpness(after) >= before_sharp * 0.97      # and its detail


def test_crop_is_off_centre_so_the_framing_shifts(session, data_dir):
    """Each border gets its OWN trim, so it isn't just a centred zoom."""
    import random
    from app.media import _slight_crop_box

    rng = random.Random(11)
    asymmetric = 0
    for _ in range(50):
        left, top, right, bottom = _slight_crop_box(2000, 3000, rng)
        if left != 2000 - right or top != 3000 - bottom:
            asymmetric += 1
    assert asymmetric > 40, "crops look centred — the framing never shifts"


def test_a_relisted_photo_of_a_small_image_still_differs(session, data_dir):
    """Even at eBay's floor the bytes must change — an identical re-upload is
    the thing this whole step exists to avoid."""
    import io
    from PIL import Image
    from app.models import generate_sku

    item = Item(sku=generate_sku(session), title="Small", status=ItemStatus.LISTED)
    session.add(item)
    session.flush()
    buf = io.BytesIO()
    Image.new("RGB", (500, 500), "red").save(buf, format="JPEG")
    processed = media.process_photo(item.sku, buf.getvalue(), "small.jpg")
    before = (photo_dir(data_dir, item) / processed.filename).read_bytes()

    fresh = media.recrop_for_relist(item.sku, processed.original_filename,
                                    processed.filename)

    after = (photo_dir(data_dir, item) / fresh.filename).read_bytes()
    assert (fresh.width, fresh.height) != (500, 500)
    assert after != before


def test_recrop_keeps_a_small_image_above_ebays_floor(session, data_dir):
    from app.models import generate_sku
    item = Item(sku=generate_sku(session), title="Tiny", status=ItemStatus.LISTED)
    session.add(item)
    session.flush()
    buf = io.BytesIO()
    Image.new("RGB", (520, 520), "red").save(buf, format="JPEG")
    processed = media.process_photo(item.sku, buf.getvalue(), "small.jpg")

    fresh = media.recrop_for_relist(item.sku, processed.original_filename,
                                    processed.filename)

    assert min(fresh.width, fresh.height) >= media.EBAY_MIN_EDGE_PX


# ---------- the relist flow ----------

def test_relist_deletes_then_drafts_never_republishes(session, data_dir,
                                                      item_with_photo, monkeypatch):
    from app.routes import vinted as vr

    item = item_with_photo
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        platform_listing_id="999",
                        url="https://www.vinted.co.uk/items/999",
                        status=ListingStatus.ACTIVE))
    session.commit()
    item_id, old_photo = item.id, item.photos[0].filename

    calls = []

    class FakeAdapter:
        def __init__(self, account=None):
            pass

        def delist(self, ref):
            calls.append(("delist", ref.listing_id))

        def save_draft(self, fresh_item, with_price=False):
            # the draft must be filled with the REBUILT photo, not the old file,
            # and carry the item's price so publishing it is one click
            assert with_price, "a relist draft must keep the item's price"
            calls.append(("save_draft", [p.filename for p in fresh_item.photos]))

        def publish(self, *a, **kw):  # pragma: no cover - must never happen
            calls.append(("publish", None))
            raise AssertionError("relist must stop at a draft, not publish")

    monkeypatch.setattr(vr, "_adapter", lambda account=None: FakeAdapter())
    result = vr._vinted_relist_refresh_core(item_id)

    assert [c[0] for c in calls] == ["delist", "save_draft"]   # order matters
    assert calls[0][1] == "999"
    assert calls[1][1] != [old_photo]                         # fresh photo file
    assert "draft" in result and "✓" in result

    session.expire_all()
    fresh = session.get(Item, item_id)
    assert fresh.photos[0].filename != old_photo
    assert not fresh.needs_relist          # must not trigger the auto-publish sweep
    # a relist ends with a draft waiting to be published, so the item reads as
    # a draft rather than sitting in delisted with work already done
    assert fresh.status == ItemStatus.DRAFT
    statuses = {l.status for l in fresh.listings}
    assert ListingStatus.ACTIVE not in statuses
    assert ListingStatus.DRAFT in statuses  # marker so the import links it later


def test_relist_stops_if_the_old_listing_cannot_be_deleted(session, data_dir,
                                                           item_with_photo,
                                                           monkeypatch):
    from app.routes import vinted as vr
    from app.platforms.vinted.adapter import VintedActionIncomplete

    item = item_with_photo
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        platform_listing_id="777", status=ListingStatus.ACTIVE))
    session.commit()
    item_id, old_photo = item.id, item.photos[0].filename

    class FailingDelist:
        def delist(self, ref):
            raise VintedActionIncomplete("window closed")

        def save_draft(self, item, with_price=False):  # pragma: no cover
            raise AssertionError("must not draft when the old listing is still up")

    monkeypatch.setattr(vr, "_adapter", lambda account=None: FailingDelist())
    result = vr._vinted_relist_refresh_core(item_id)

    assert "couldn't delete" in result
    session.expire_all()
    fresh = session.get(Item, item_id)
    assert fresh.photos[0].filename == old_photo   # photos untouched
    assert fresh.listings[0].status == ListingStatus.ACTIVE


def test_prepare_photos_leaves_unreadable_photos_alone(session, data_dir,
                                                       item_with_photo):
    from app.routes.vinted import _prepare_photos_for_relist

    item = item_with_photo
    photo = item.photos[0]
    (photo_dir(data_dir, item) / photo.original_filename).unlink()
    (photo_dir(data_dir, item) / photo.filename).unlink()
    name_before = photo.filename

    assert _prepare_photos_for_relist(item.id) == 0
    session.expire_all()
    assert session.get(Item, item.id).photos[0].filename == name_before


# ---------- drafts must be publishable as they stand ----------

def test_a_draft_is_saved_with_its_price():
    """A draft saved without a price can't be published without opening it and
    typing one — which is the work drafting ahead is meant to remove."""
    import inspect

    from app.platforms.vinted.adapter import VintedAdapter

    signature = inspect.signature(VintedAdapter.save_draft)
    assert signature.parameters["with_price"].default is True


def test_the_listing_fields_carry_a_tidied_description():
    """One blank row between blocks, never a run of them, and never a blank
    row splitting lines that belong together."""
    from app.models import Item
    from app.platforms.vinted.util import build_listing_fields

    from decimal import Decimal

    item = Item(sku="CL-DESC", title="A tee", price=Decimal("20.00"),
                description="A tee\n\nBrand: X\nSize: M\n\n\nCondition: New")
    description = build_listing_fields(item)["description"]
    assert description == "A tee\n\nBrand: X\nSize: M\nCondition: New"
    assert "\n\n\n" not in description
