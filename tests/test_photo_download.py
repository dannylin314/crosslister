"""Downloading an item's photos as a zip, for listing it by hand on a platform."""
import io
import zipfile

from PIL import Image


def png_upload(name: str = "photo.png", size: int = 700, colour: str = "blue"):
    buf = io.BytesIO()
    Image.new("RGB", (size, size), colour).save(buf, format="PNG")
    buf.seek(0)
    return ("photos", (name, buf, "image/png"))


FORM = {
    "title": "Nike Tech Fleece Hoodie Grey", "description": "", "brand": "Nike",
    "category": "hoodies", "size": "M", "colour": "Grey", "condition": "good",
    "price": "25.00", "quantity": "1",
}


def make_item(client, **overrides):
    resp = client.post("/items", data={**FORM, **overrides}, follow_redirects=False)
    return int(resp.headers["location"].rsplit("/", 1)[1])


def test_zip_contains_every_photo_in_order(client):
    item_id = make_item(client)
    for n, colour in enumerate(("red", "green", "blue"), 1):
        client.post(f"/items/{item_id}/photos",
                    files=[png_upload(f"shot{n}.png", colour=colour)])

    resp = client.get(f"/items/{item_id}/photos.zip")

    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
        names = archive.namelist()
        assert len(names) == 3
        assert names == sorted(names), "photos must be numbered in display order"
        assert names[0].startswith("01_"), names
        # every member is a real image
        for name in names:
            with Image.open(io.BytesIO(archive.read(name))) as img:
                assert img.size[0] > 0


def test_the_filename_is_recognisable_in_a_downloads_folder(client):
    item_id = make_item(client)
    client.post(f"/items/{item_id}/photos", files=[png_upload()])

    resp = client.get(f"/items/{item_id}/photos.zip")

    disposition = resp.headers["content-disposition"]
    assert disposition.startswith("attachment;")
    assert "nike-tech-fleece-hoodie-grey" in disposition.lower()
    assert ".zip" in disposition


def test_your_own_sku_is_used_when_set(client):
    item_id = make_item(client)
    client.post(f"/items/{item_id}/photos", files=[png_upload()])
    client.post(f"/items/{item_id}/custom_sku", data={"custom_sku": "SHELF-12"})

    resp = client.get(f"/items/{item_id}/photos.zip")
    assert "SHELF-12" in resp.headers["content-disposition"]


def test_full_size_gives_back_the_resolution_you_uploaded(client, data_dir):
    """The copies the app sends to platforms are capped well below a phone
    photo — a manual eBay listing should get the real thing."""
    item_id = make_item(client)
    buf = io.BytesIO()
    Image.new("RGB", (3000, 4000), "teal").save(buf, format="JPEG", quality=95)
    buf.seek(0)
    client.post(f"/items/{item_id}/photos",
                files=[("photos", ("big.jpg", buf, "image/jpeg"))])

    full = client.get(f"/items/{item_id}/photos.zip")             # default
    listed = client.get(f"/items/{item_id}/photos.zip?size=listed")

    def first_image(resp):
        with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
            return Image.open(io.BytesIO(archive.read(archive.namelist()[0])))

    with first_image(full) as img:
        assert img.size == (3000, 4000), "full size must not be downscaled"
    with first_image(listed) as img:
        assert max(img.size) <= 2048, "the 'as listed' copy stays capped"


def test_full_size_photos_carry_no_metadata(client, data_dir):
    """Originals hold EXIF — including GPS. None of it may reach a marketplace."""
    item_id = make_item(client)
    buf = io.BytesIO()
    exif = Image.Exif()
    exif[0x010F] = "TestPhone"
    exif[0x0110] = "X1"
    Image.new("RGB", (2400, 3200), "teal").save(buf, format="JPEG", exif=exif)
    buf.seek(0)
    client.post(f"/items/{item_id}/photos",
                files=[("photos", ("phone.jpg", buf, "image/jpeg"))])
    # the original on disk still has it…
    from app import media
    from app.db import session_scope
    from app.models import Item
    with session_scope() as s:
        item = s.get(Item, item_id)
        original = media.item_photo_dir(item.sku) / item.photos[0].original_filename
    assert media.file_has_metadata(original)

    resp = client.get(f"/items/{item_id}/photos.zip")

    with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
        data = archive.read(archive.namelist()[0])
    with Image.open(io.BytesIO(data)) as img:
        assert img.size == (2400, 3200)          # …full resolution…
        assert dict(img.getexif()) == {}         # …but nothing personal
        assert "exif" not in img.info


def test_a_photo_with_no_original_falls_back_instead_of_vanishing(client, data_dir):
    item_id = make_item(client)
    client.post(f"/items/{item_id}/photos", files=[png_upload()])
    from app import media
    from app.db import session_scope
    from app.models import Item
    with session_scope() as s:
        item = s.get(Item, item_id)
        (media.item_photo_dir(item.sku) / item.photos[0].original_filename).unlink()

    resp = client.get(f"/items/{item_id}/photos.zip")
    assert resp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
        assert len(archive.namelist()) == 1


def test_the_as_listed_zip_holds_the_stripped_upload_copies(client, data_dir):
    """What goes to a marketplace must carry no EXIF/GPS."""
    from app import media

    item_id = make_item(client)
    buf = io.BytesIO()
    exif = Image.Exif()
    exif[0x010F] = "TestPhone"
    exif[0x0110] = "X1"
    Image.new("RGB", (900, 1200), "teal").save(buf, format="JPEG", exif=exif)
    buf.seek(0)
    client.post(f"/items/{item_id}/photos",
                files=[("photos", ("phone.jpg", buf, "image/jpeg"))])

    resp = client.get(f"/items/{item_id}/photos.zip?size=listed")

    with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
        data = archive.read(archive.namelist()[0])
    with Image.open(io.BytesIO(data)) as img:
        assert dict(img.getexif()) == {}, "downloaded photo still carries metadata"
        assert "exif" not in img.info


def test_an_item_with_no_photos_says_so(client):
    item_id = make_item(client)
    resp = client.get(f"/items/{item_id}/photos.zip")
    assert resp.status_code == 404


def test_the_button_appears_wherever_the_item_does(client):
    item_id = make_item(client)
    client.post(f"/items/{item_id}/photos", files=[png_upload()])

    assert f'/items/{item_id}/photos.zip' in client.get("/").text          # inventory row
    assert f'/items/{item_id}/photos.zip' in client.get(f"/items/{item_id}").text


def test_no_button_for_an_item_without_photos(client):
    item_id = make_item(client, title="Photoless thing")
    assert f'/items/{item_id}/photos.zip' not in client.get(f"/items/{item_id}").text
