import io

import pytest
from PIL import Image

from app import media


def png_bytes(width: int, height: int, mode: str = "RGB") -> bytes:
    buf = io.BytesIO()
    Image.new(mode, (width, height), "red").save(buf, format="PNG")
    return buf.getvalue()


def test_processes_to_jpeg_and_keeps_original(data_dir):
    result = media.process_photo("CL-AAAAAA", png_bytes(800, 600), "shirt front.png")
    photo_dir = media.item_photo_dir("CL-AAAAAA")
    assert (photo_dir / result.filename).exists()
    assert result.filename.endswith(".jpg")
    assert (photo_dir / result.original_filename).exists()
    assert result.original_filename.startswith("originals/")
    assert (result.width, result.height) == (800, 600)
    assert result.warnings == []


def test_downscales_large_images(data_dir):
    result = media.process_photo("CL-BBBBBB", png_bytes(4000, 3000), "big.png")
    assert max(result.width, result.height) == media.PROCESSED_MAX_EDGE_PX


def test_warns_when_below_ebay_minimum(data_dir):
    result = media.process_photo("CL-CCCCCC", png_bytes(300, 200), "tiny.png")
    assert any("500" in w for w in result.warnings)


def test_converts_rgba_to_rgb(data_dir):
    result = media.process_photo("CL-DDDDDD", png_bytes(600, 600, "RGBA"), "alpha.png")
    with Image.open(media.item_photo_dir("CL-DDDDDD") / result.filename) as img:
        assert img.mode == "RGB"


def test_rejects_non_image(data_dir):
    with pytest.raises(media.PhotoError):
        media.process_photo("CL-EEEEEE", b"not an image", "junk.txt")


def jpeg_with_exif() -> bytes:
    exif = Image.Exif()
    exif[0x010F] = "Apple"                 # Make
    exif[0x0110] = "iPhone 15 Pro"         # Model
    exif[0x0132] = "2026:08:03 12:34:56"   # DateTime
    buf = io.BytesIO()
    Image.new("RGB", (900, 700), "blue").save(buf, format="JPEG", exif=exif)
    return buf.getvalue()


def test_strips_metadata_from_uploaded_image(data_dir):
    data = jpeg_with_exif()
    assert 0x0110 in Image.open(io.BytesIO(data)).getexif()  # input really has EXIF

    result = media.process_photo("CL-EXIF01", data, "IMG_1234.jpg")
    photo_dir = media.item_photo_dir("CL-EXIF01")
    # the uploaded (processed) image has NO EXIF at all — no GPS/model/timestamp
    with Image.open(photo_dir / result.filename) as img:
        assert dict(img.getexif()) == {}
    # the local-only original is kept untouched (never uploaded)
    with Image.open(photo_dir / result.original_filename) as orig:
        assert 0x0110 in orig.getexif()


def test_delete_photo_files(data_dir):
    result = media.process_photo("CL-FFFFFF", png_bytes(600, 600), "gone.png")
    media.delete_photo_files("CL-FFFFFF", result.filename, result.original_filename)
    photo_dir = media.item_photo_dir("CL-FFFFFF")
    assert not (photo_dir / result.filename).exists()
    assert not (photo_dir / result.original_filename).exists()
