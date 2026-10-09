"""Photo processing with Pillow.

Originals are kept untouched under data/photos/<sku>/originals/.
Processed variants (JPEG, capped edge length, size-limited) live under
data/photos/<sku>/ and are what gets uploaded to platforms.
"""
import io
import random
import re
import secrets
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps

from app import paths

EBAY_MIN_EDGE_PX = 500
EBAY_MAX_BYTES = 12 * 1024 * 1024
MAX_PHOTOS_PER_ITEM = 20
PROCESSED_MAX_EDGE_PX = 2048  # long-edge cap for the uploaded image. eBay shows
                              # this at full size (recommends >=1600 for zoom);
                              # Vinted re-shrinks to ~800 on their end anyway.
JPEG_QUALITY = 92   # keep re-encode near-lossless
# How much a relist crop takes off each edge (fraction, picked per edge), by how
# big the picture is. The crop only has to make the file genuinely different —
# a few pixels does that — so it scales down on small images, where every pixel
# counts: a photo we only hold at Vinted's own 800px would otherwise come back
# under the size Vinted displays at, and get upscaled into softness.
RELIST_CROP_MIN = 0.01      # the band for a full-size photo
RELIST_CROP_MAX = 0.03
RELIST_CROP_BANDS = (
    # (long edge at least, min fraction, max fraction)
    (1600, 0.010, 0.030),
    (1000, 0.006, 0.015),
    (0,    0.003, 0.008),   # <1000px: 2-6px an edge, keeps ~99% of the picture
)
# Small sources are already scarce on detail, and bytes are cheap at that size,
# so don't spend another generation of JPEG loss on them.
RELIST_SMALL_EDGE_PX = 1200
RELIST_SMALL_QUALITY = 95


def relist_crop_band(long_edge: int) -> tuple[float, float]:
    for threshold, low, high in RELIST_CROP_BANDS:
        if long_edge >= threshold:
            return (low, high)
    return (RELIST_CROP_MIN, RELIST_CROP_MAX)


class PhotoError(Exception):
    pass


@dataclass
class ProcessedPhoto:
    filename: str            # processed file name, relative to the item's photo dir
    original_filename: str   # saved original, relative to the item's photo dir
    width: int
    height: int
    warnings: list[str]


class UnsafeSku(ValueError):
    """A SKU that would escape the photo root, or resolve to the root itself."""


def item_photo_dir(sku: str) -> Path:
    """This item's photo folder.

    Guarded because the deletion path rmtree()s whatever this returns: a blank
    or stray SKU used to resolve to the photos ROOT, which would have silently
    taken every photo the business owns with it."""
    clean = (sku or "").strip().strip("/\\")
    if not clean or clean in (".", "..") or "/" in clean or "\\" in clean:
        raise UnsafeSku(f"refusing to use {sku!r} as a photo folder name")
    root = paths.photos_dir().resolve()
    path = (root / clean).resolve()
    if path == root or root not in path.parents:
        raise UnsafeSku(f"{sku!r} does not resolve inside the photo folder")
    return root / clean


def _safe_stem(name: str) -> str:
    stem = Path(name).stem
    stem = re.sub(r"[^A-Za-z0-9_-]", "_", stem)[:40] or "photo"
    return f"{stem}_{secrets.token_hex(3)}"


def process_photo(sku: str, data: bytes, upload_name: str) -> ProcessedPhoto:
    """Save the original and a platform-ready JPEG. Returns metadata."""
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception as exc:
        raise PhotoError(f"Not a valid image: {upload_name}") from exc

    warnings: list[str] = []
    photo_dir = item_photo_dir(sku)
    originals = photo_dir / "originals"
    originals.mkdir(parents=True, exist_ok=True)

    stem = _safe_stem(upload_name)
    original_ext = (Path(upload_name).suffix or ".bin").lower()
    original_rel = f"originals/{stem}{original_ext}"
    (photo_dir / original_rel).write_bytes(data)

    # Respect EXIF orientation, flatten to RGB for JPEG output.
    img = ImageOps.exif_transpose(img)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")

    if max(img.size) > PROCESSED_MAX_EDGE_PX:
        img.thumbnail((PROCESSED_MAX_EDGE_PX, PROCESSED_MAX_EDGE_PX), Image.LANCZOS)

    if max(img.size) < EBAY_MIN_EDGE_PX:
        warnings.append(
            f"Image is {img.size[0]}x{img.size[1]}px — eBay requires the longest side "
            f"to be at least {EBAY_MIN_EDGE_PX}px."
        )

    # Strip ALL metadata from the image that gets uploaded to platforms — EXIF
    # (GPS coordinates, camera/phone model, timestamps), ICC profile, thumbnails,
    # the lot. _encode_jpeg rebuilds from raw pixels so nothing in the info dict
    # can survive the re-encode. exif_transpose() above already baked the correct
    # orientation into the pixels, so dropping the orientation tag is safe.
    # (Originals under originals/ keep their metadata but are never uploaded.)
    processed_rel = f"{stem}.jpg"
    (photo_dir / processed_rel).write_bytes(_encode_jpeg(img))

    return ProcessedPhoto(
        filename=processed_rel,
        original_filename=original_rel,
        width=img.size[0],
        height=img.size[1],
        warnings=warnings,
    )


def file_has_metadata(path) -> bool:
    """True if the image on disk still carries EXIF or XMP metadata."""
    try:
        with Image.open(path) as img:
            return bool(dict(img.getexif())) or "exif" in img.info or "xmp" in img.info
    except Exception:
        return False


def scrub_file_metadata(path) -> bool:
    """Guarantee an image file on disk carries no EXIF/XMP (GPS/device/etc.).
    A no-op (no re-encode) when it's already clean, so it's cheap to call before
    every upload. Returns True if it actually had to strip something. Never
    raises — a scrub hiccup must not block a listing."""
    from pathlib import Path
    p = Path(path)
    try:
        with Image.open(p) as img:
            if not (bool(dict(img.getexif())) or "exif" in img.info or "xmp" in img.info):
                return False  # already clean — leave the bytes untouched
            fmt = img.format or "JPEG"
            img.load()
            clean = Image.frombytes(img.mode, img.size, img.tobytes())
        clean.save(p, format=fmt, quality=JPEG_QUALITY, optimize=True)
        return True
    except Exception:
        return False


def _restem(name: str) -> str:
    """A fresh random stem for a re-derived file, without stacking suffixes:
    photo_a1b2c3.jpg -> photo_9f8e7d.jpg (not photo_a1b2c3_9f8e7d.jpg)."""
    stem = Path(name).stem
    return _safe_stem(re.sub(r"_[0-9a-f]{6}$", "", stem))


def _encode_jpeg(img: Image.Image, quality: int | None = None) -> bytes:
    """Metadata-free JPEG bytes, shrinking quality only if needed to fit eBay's
    size cap. Rebuilding from raw pixels drops EXIF/GPS/ICC/thumbnails outright
    — nothing in the info dict survives."""
    img = Image.frombytes(img.mode, img.size, img.tobytes())
    quality = JPEG_QUALITY if quality is None else quality
    buf = io.BytesIO()
    while True:
        buf.seek(0)
        buf.truncate()
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        if buf.tell() <= EBAY_MAX_BYTES or quality <= 40:
            return buf.getvalue()
        quality -= 10


def _slight_crop_box(width: int, height: int, rng: random.Random) -> tuple:
    """A crop box a hair inside the image: EVERY border trimmed by its own
    random RELIST_CROP_MIN..MAX fraction, so the framing and the aspect ratio
    both shift a little.

    Every border always loses at least one pixel — an "uncropped crop" would
    hand back the same pixels we're trying not to re-upload. The trim backs off
    towards that 1px when a full-size crop would take the edge under eBay's
    500px floor (and a picture already below the floor still gets its 1px)."""
    low, high = relist_crop_band(max(width, height))

    def trim(size: int) -> tuple[int, int]:
        if size < 4:
            return 0, size  # nothing sensible to take off a sliver
        # never back off past 1px per border, floor or no floor
        floor = min(EBAY_MIN_EDGE_PX, size - 2)
        lead = max(1, int(size * rng.uniform(low, high)))
        tail = max(1, int(size * rng.uniform(low, high)))
        while size - lead - tail < floor and (lead > 1 or tail > 1):
            if tail > lead and tail > 1:
                tail -= 1
            elif lead > 1:
                lead -= 1
            else:
                tail -= 1
        return lead, size - tail

    left, right = trim(width)
    top, bottom = trim(height)
    return (left, top, right, bottom)


def recrop_for_relist(sku: str, original_rel: str, processed_rel: str,
                      rng: random.Random | None = None) -> ProcessedPhoto:
    """Rebuild an item's upload image for a repost: same picture, cropped a
    little, no metadata, under a NEW filename.

    Vinted has already seen the previous file — re-uploading it byte-identical
    is what makes a repost look like a duplicate. This re-derives from the
    untouched copy in originals/ at the standard processing size every time,
    never from the last crop: capping to whatever went up last time instead
    would shave another few percent off at every relist until the picture was
    visibly cropped in. (For a legacy photo with no original kept, the previous
    file IS the only source, so those do lose a little each relist.)

    The old processed file is deleted; originals/ is left alone."""
    rng = rng or random.Random()
    photo_dir = item_photo_dir(sku)
    previous = photo_dir / processed_rel
    source = photo_dir / original_rel if original_rel else None
    if source is None or not source.exists():
        source = previous  # imported/legacy photo with no original kept
    if not source.exists():
        raise PhotoError(f"No image file to re-crop for {sku}/{processed_rel}")
    max_edge = PROCESSED_MAX_EDGE_PX

    try:
        img = Image.open(source)
        img.load()
    except Exception as exc:
        raise PhotoError(f"Couldn't read {source.name} to re-crop it") from exc

    img = ImageOps.exif_transpose(img)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    if max(img.size) > max_edge:
        img.thumbnail((max_edge, max_edge), Image.LANCZOS)
    img = img.crop(_slight_crop_box(img.size[0], img.size[1], rng))

    warnings = []
    if max(img.size) < EBAY_MIN_EDGE_PX:
        warnings.append(
            f"Image is {img.size[0]}x{img.size[1]}px — eBay requires the longest "
            f"side to be at least {EBAY_MIN_EDGE_PX}px.")

    quality = (RELIST_SMALL_QUALITY if max(img.size) < RELIST_SMALL_EDGE_PX
               else JPEG_QUALITY)
    new_rel = f"{_restem(processed_rel)}.jpg"
    (photo_dir / new_rel).write_bytes(_encode_jpeg(img, quality))
    if new_rel != processed_rel:
        try:
            (photo_dir / processed_rel).unlink(missing_ok=True)
        except OSError:
            pass  # stale file left behind is harmless
    return ProcessedPhoto(filename=new_rel, original_filename=original_rel,
                          width=img.size[0], height=img.size[1], warnings=warnings)


FULL_SIZE_QUALITY = 95   # near-lossless; these are for listing by hand


def full_size_jpeg(sku: str, original_rel: str, processed_rel: str) -> bytes:
    """The photo at the resolution it was uploaded at, as a clean JPEG.

    The copies we send to platforms are capped (1600px when older items were
    processed, 2048px now), which is well short of a modern phone photo. For
    listing something by hand you want the full thing — but never the raw file:
    it still carries EXIF, and that includes GPS. So this re-encodes from the
    untouched original with all metadata dropped and the orientation baked in.

    Falls back to the processed copy when no original was kept."""
    photo_dir = item_photo_dir(sku)
    source = photo_dir / original_rel if original_rel else None
    if source is None or not source.exists():
        source = photo_dir / processed_rel
    if not source.exists():
        raise PhotoError(f"No image file for {sku}/{processed_rel}")
    try:
        img = Image.open(source)
        img.load()
    except Exception as exc:
        raise PhotoError(f"Couldn't read {source.name}") from exc
    img = ImageOps.exif_transpose(img)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    return _encode_jpeg(img, FULL_SIZE_QUALITY)


def delete_photo_files(sku: str, processed_rel: str, original_rel: str) -> None:
    for rel in (processed_rel, original_rel):
        try:
            (item_photo_dir(sku) / rel).unlink(missing_ok=True)
        except OSError:
            pass  # never fail a request over file cleanup


def delete_item_photo_dir(sku: str) -> None:
    """Drop an item's whole photo folder — for when the item itself is deleted.
    Without it every deleted item leaves an empty <sku>/ and <sku>/originals/
    behind."""
    import shutil

    shutil.rmtree(item_photo_dir(sku), ignore_errors=True)
