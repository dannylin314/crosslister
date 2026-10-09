import io

from PIL import Image


def png_upload(name: str = "photo.png", size: int = 700):
    buf = io.BytesIO()
    Image.new("RGB", (size, size), "blue").save(buf, format="PNG")
    buf.seek(0)
    return ("photos", (name, buf, "image/png"))


FORM = {
    "title": "Nike hoodie grey",
    "description": "Worn twice",
    "brand": "Nike",
    "category": "mens-hoodies",
    "size": "M",
    "colour": "Grey",
    "condition": "very_good",
    "price": "25.00",
    "price_ebay": "27.50",
    "price_vinted": "",
    "quantity": "1",
}


def create_item(client) -> int:
    resp = client.post("/items", data=FORM, follow_redirects=False)
    assert resp.status_code == 303
    return int(resp.headers["location"].rsplit("/", 1)[1])


def test_create_and_view_item(client):
    item_id = create_item(client)
    page = client.get(f"/items/{item_id}")
    assert page.status_code == 200
    assert "Nike hoodie grey" in page.text
    assert "CL-" in page.text


def test_dashboard_lists_item(client):
    create_item(client)
    page = client.get("/")
    assert "Nike hoodie grey" in page.text
    assert "draft" in page.text


def test_dashboard_hides_sold_by_default_with_toggle(client):
    item_id = create_item(client)  # a single-qty item, still has stock
    # mark it sold (leaves remaining=1, so only the sold-status rule hides it)
    client.post(f"/items/{item_id}/status", data={"status": "sold"},
                follow_redirects=False)

    row = f'id="item-{item_id}"'
    assert row not in client.get("/").text                 # hidden by default
    assert "Show sold / out-of-stock" in client.get("/").text
    assert row in client.get("/?oos=yes").text             # toggle reveals it
    assert row in client.get("/?status=sold").text         # Sold filter still works


def test_dashboard_search_filter_sort(client):
    create_item(client)  # Nike hoodie grey, category mens-hoodies
    other = dict(FORM, title="Adidas tee", brand="Adidas", category="mens-tshirts")
    client.post("/items", data=other, follow_redirects=False)

    # search by brand
    assert "Nike hoodie grey" in client.get("/?q=nike").text
    assert "Adidas tee" not in client.get("/?q=nike").text
    # search by category
    assert "Adidas tee" in client.get("/?q=tshirt").text
    # words match in ANY order and across fields ("Nike hoodie grey" / brand Nike)
    assert "Nike hoodie grey" in client.get("/?q=grey+nike").text
    assert "Nike hoodie grey" in client.get("/?q=nike+grey+hoodie").text
    # every word must be present — a missing one excludes the item
    assert "Nike hoodie grey" not in client.get("/?q=nike+blue").text
    # status filter (neither has ever been listed, so both are unlisted stock)
    assert "Nike hoodie grey" in client.get("/?status=unlisted").text
    assert "Nike hoodie grey" not in client.get("/?status=draft").text
    assert "Nike hoodie grey" not in client.get("/?status=sold").text
    # sort accepts known + falls back on unknown
    assert client.get("/?sort=price_high").status_code == 200
    assert client.get("/?sort=sold_recent").status_code == 200
    assert client.get("/?sort=bogus").status_code == 200


def test_update_item(client):
    item_id = create_item(client)
    updated = dict(FORM, title="Nike hoodie grey L", size="L")
    resp = client.post(f"/items/{item_id}", data=updated, follow_redirects=False)
    assert resp.status_code == 303
    assert "Nike hoodie grey L" in client.get(f"/items/{item_id}").text


def test_status_transitions_via_ui(client):
    item_id = create_item(client)
    assert client.post(f"/items/{item_id}/status", data={"status": "listed"},
                       headers={"HX-Request": "true"}).status_code == 200
    assert client.post(f"/items/{item_id}/status", data={"status": "sold"},
                       headers={"HX-Request": "true"}).status_code == 200
    # sold cannot be delisted, but can be relisted
    assert client.post(f"/items/{item_id}/status", data={"status": "delisted"},
                       headers={"HX-Request": "true"}).status_code == 409
    assert client.post(f"/items/{item_id}/status", data={"status": "listed"},
                       headers={"HX-Request": "true"}).status_code == 200


def test_custom_sku(client):
    resp = client.post("/items", data=dict(FORM, custom_sku="RAIL-A12"),
                       follow_redirects=False)
    item_id = int(resp.headers["location"].rsplit("/", 1)[1])
    # shown on detail page and inventory
    assert "RAIL-A12" in client.get(f"/items/{item_id}").text
    assert "RAIL-A12" in client.get("/").text
    # searchable by custom SKU
    assert "Nike hoodie grey" in client.get("/?q=RAIL-A12").text
    assert "Nike hoodie grey" in client.get("/?q=rail-a12").text  # case-insensitive
    # editable via full form
    client.post(f"/items/{item_id}", data=dict(FORM, custom_sku="RAIL-B99"),
                follow_redirects=False)
    assert "RAIL-B99" in client.get(f"/items/{item_id}").text
    # editable inline from the inventory table (HTMX returns the row)
    resp = client.post(f"/items/{item_id}/custom_sku", data={"custom_sku": "RAIL-C00"},
                       headers={"HX-Request": "true"})
    assert resp.status_code == 200
    assert 'value="RAIL-C00"' in resp.text
    assert "RAIL-C00" in client.get("/").text


def test_verified_stock_take(client):
    item_id = create_item(client)
    # tick verified
    resp = client.post(f"/items/{item_id}/verified", data={"verified": "true"},
                       headers={"HX-Request": "true"})
    assert resp.status_code == 200
    assert 'type="checkbox" checked' in resp.text
    # dashboard reflects verified state and filters
    assert "Nike hoodie grey" in client.get("/?verified=yes").text
    assert "Nike hoodie grey" not in client.get("/?verified=no").text
    # untick
    resp = client.post(f"/items/{item_id}/verified", data={"verified": "false"},
                       headers={"HX-Request": "true"})
    assert resp.status_code == 200
    assert 'type="checkbox" checked' not in resp.text
    assert "Nike hoodie grey" in client.get("/?verified=no").text


def test_photo_upload_reorder_delete(client):
    item_id = create_item(client)
    resp = client.post(f"/items/{item_id}/photos",
                       files=[png_upload("a.png"), png_upload("b.png")])
    assert resp.status_code == 200
    assert resp.text.count("photo-card") >= 2

    # invalid file is reported as a warning, not a 500
    resp = client.post(f"/items/{item_id}/photos",
                       files=[("photos", ("bad.txt", io.BytesIO(b"junk"), "text/plain"))])
    assert resp.status_code == 200
    assert "Not a valid image" in resp.text


def test_restock_sold_item_makes_it_available(client):
    item_id = create_item(client)
    client.post(f"/items/{item_id}/status", data={"status": "sold"}, follow_redirects=False)
    # restock: set the stock box back to a positive number -> available again
    row = client.post(f"/items/{item_id}/quantity", data={"quantity": "2"},
                      headers={"HX-Request": "true"}).text
    assert "badge-listed" in row
    assert "badge-sold" not in row


def test_parallel_photo_upload_preserves_order(client):
    # photos are processed concurrently now; upload order must still be preserved
    item_id = create_item(client)
    r = client.post(f"/items/{item_id}/photos",
                    files=[png_upload(f"p{i}.png", size=600 + i * 20) for i in range(6)])
    assert r.status_code == 200
    import re
    ids = [int(x) for x in re.findall(r'data-id="(\d+)"', r.text)]
    assert len(ids) == 6
    assert ids == sorted(ids)  # inserted in upload order -> ascending row ids


def test_photo_reorder(client):
    item_id = create_item(client)
    r = client.post(f"/items/{item_id}/photos",
                    files=[png_upload("a.png"), png_upload("b.png"), png_upload("c.png")])
    import re
    ids = re.findall(r'data-id="(\d+)"', r.text)
    assert len(ids) == 3
    # move the last photo to the front (new cover)
    new_order = ",".join([ids[2], ids[0], ids[1]])
    r = client.post(f"/items/{item_id}/photos/order", data={"order": new_order})
    assert r.status_code == 200
    reordered = re.findall(r'data-id="(\d+)"', r.text)
    assert reordered == [ids[2], ids[0], ids[1]]
    # the new first card carries the Cover badge
    assert re.search(r'data-id="%s"[^>]*>\s*<img[^>]*>\s*<figcaption>Cover' % ids[2], r.text)


def test_photo_replace_all_and_clear(client):
    item_id = create_item(client)
    client.post(f"/items/{item_id}/photos",
                files=[png_upload("a.png"), png_upload("b.png")])
    # replace: uploading one new photo with replace=1 wipes the previous two
    resp = client.post(f"/items/{item_id}/photos", data={"replace": "1"},
                       files=[png_upload("c.png")])
    assert resp.status_code == 200
    assert resp.text.count("photo-card") == 1
    assert "saved automatically" in resp.text  # autosave confirmation
    # clear: delete-all leaves none
    resp = client.post(f"/items/{item_id}/photos/clear")
    assert resp.status_code == 200
    assert "photo-card" not in resp.text
    assert "No photos yet" in resp.text


def test_ai_draft_applies_attributes(client, monkeypatch):
    from app import ai_listing
    item_id = create_item(client)
    client.post(f"/items/{item_id}/photos", files=[png_upload("a.png")])

    monkeypatch.setattr(ai_listing, "is_configured", lambda: True)
    monkeypatch.setattr(ai_listing, "analyse_photo", lambda b: {
        "brand": "Ralph Lauren", "style": "Polo Shirt", "colour": "Navy",
        "material": "100% Cotton", "condition": "Very Good", "size": "M",
        "title": "Ralph Lauren Navy Polo Shirt M",
    })
    resp = client.post(f"/items/{item_id}/ai-draft",
                       data={"pit_to_pit": '21"', "length": '28"'},
                       follow_redirects=False)
    assert resp.status_code == 303
    page = client.get(f"/items/{item_id}")
    assert "Ralph Lauren Navy Polo Shirt M" in page.text
    assert "Measurement Guide" in page.text
    assert 'Pit to Pit: 21' in page.text


def test_quick_add_form_loads(client):
    resp = client.get("/items/quick")
    assert resp.status_code == 200
    assert "Add item" in resp.text


def test_quick_add_applies_pasted_ai_json(client):
    pasted = ('```json\n{"brand":"Nike","style":"Tee","colour":"Black",'
              '"condition":"Good","size":"M","title":"Nike Black Tee M"}\n```')
    resp = client.post("/items/quick",
                       data={"ai_json": pasted, "pit_to_pit": '21\"'},
                       files=[png_upload("a.png"), png_upload("b.png")],
                       follow_redirects=False)
    assert resp.status_code == 303
    page = client.get(resp.headers["location"].split("?")[0])
    assert "Nike Black Tee M" in page.text
    assert "Measurement Guide" in page.text  # measurements folded into description


def test_quick_add_accepts_labeled_listing(client):
    pasted = ("Title:\nAdidas Samba OG Black UK 8\n\nDescription:\n\n"
              "Brand: Adidas\nColour: Black\nSize: UK 8\n"
              "Condition: Excellent Used Condition\n\nCategory: Men > Shoes")
    resp = client.post("/items/quick", data={"ai_json": pasted},
                       files=[png_upload("a.png")], follow_redirects=False)
    assert resp.status_code == 303
    page = client.get(resp.headers["location"].split("?")[0])
    assert "Adidas Samba OG Black UK 8" in page.text
    assert "Brand: Adidas" in page.text  # kept the written description


def test_photos_replaced_flag_and_filter(client):
    item_id = create_item(client)
    # upload own photos -> flagged replaced, shows on the row + in the filter
    client.post(f"/items/{item_id}/photos", files=[png_upload("a.png")])
    assert "photo-flag done" in client.get("/").text
    assert "Nike hoodie grey" in client.get("/?photos=done").text
    assert "Nike hoodie grey" not in client.get("/?photos=todo").text


def test_imported_photos_get_no_amber_flag(session, client):
    """Only the green tick survives — rows for imported photos carry no badge."""
    from app.models import Item, ItemStatus, Photo, generate_sku
    from app.db import session_scope
    with session_scope() as s:
        item = Item(sku=generate_sku(s), title="Imported photos item",
                    status=ItemStatus.DRAFT, photos_replaced=False)
        s.add(item)
        s.flush()
        s.add(Photo(item_id=item.id, filename="x.jpg", original_filename="x.jpg"))

    page = client.get("/").text
    assert "Imported photos item" in page
    assert "photo-flag todo" not in page
    assert "Still using imported photos" not in page


def test_quick_add_without_ai_just_saves_photos(client):
    resp = client.post("/items/quick", files=[png_upload("a.png")],
                       follow_redirects=False)
    assert resp.status_code == 303
    assert "/items/" in resp.headers["location"]  # created a draft with the photo


def test_quick_add_requires_a_photo(client):
    resp = client.post("/items/quick", data={"details": "x"}, follow_redirects=False)
    assert resp.status_code == 303
    assert "error=" in resp.headers["location"]


def test_ai_apply_from_pasted_json(client):
    item_id = create_item(client)
    pasted = ('Here you go:\n```json\n{"brand":"Levi","style":"Denim Jacket",'
              '"colour":"Blue","material":"Denim","condition":"Very Good","size":"L",'
              '"title":"Levi Blue Denim Jacket L"}\n```')
    resp = client.post(f"/items/{item_id}/ai-apply",
                       data={"ai_json": pasted, "pit_to_pit": '22"'},
                       follow_redirects=False)
    assert resp.status_code == 303
    page = client.get(f"/items/{item_id}")
    assert "Levi Blue Denim Jacket L" in page.text
    assert "Measurement Guide" in page.text


def test_ai_apply_bad_json_redirects(client):
    item_id = create_item(client)
    resp = client.post(f"/items/{item_id}/ai-apply", data={"ai_json": "not json"},
                       follow_redirects=False)
    assert resp.status_code == 303
    assert "error=" in resp.headers["location"]


def test_ai_draft_not_configured_redirects(client, monkeypatch):
    from app import ai_listing
    monkeypatch.setattr(ai_listing, "is_configured", lambda: False)
    item_id = create_item(client)
    client.post(f"/items/{item_id}/photos", files=[png_upload("a.png")])
    resp = client.post(f"/items/{item_id}/ai-draft", follow_redirects=False)
    assert resp.status_code == 303
    assert "not%20set%20up" in resp.headers["location"] or "not+set+up" in resp.headers["location"]


def test_price_drop(client):
    # FORM price is 25.00; drop 10% -> 22.50
    item_id = create_item(client)
    resp = client.post(f"/items/{item_id}/price-drop", data={"pct": "10"},
                       follow_redirects=False)
    assert resp.status_code == 303
    page = client.get(f"/items/{item_id}")
    assert "22.50" in page.text
    # 22.50 - 90% = 2.25 (still above the £1 floor)
    client.post(f"/items/{item_id}/price-drop", data={"pct": "90"})
    page = client.get(f"/items/{item_id}")
    assert "2.25" in page.text
    # a further big drop hits the £1 floor
    client.post(f"/items/{item_id}/price-drop", data={"pct": "90"})
    page = client.get(f"/items/{item_id}")
    assert "1.00" in page.text


def test_link_vinted_listing_manually(client):
    item_id = create_item(client)
    # paste a full URL
    resp = client.post(f"/items/{item_id}/vinted/link",
                       data={"url": "https://www.vinted.co.uk/items/987654321?referrer=x"},
                       follow_redirects=False)
    assert resp.status_code == 303
    page = client.get(f"/items/{item_id}")
    assert "987654321" in page.text          # listing recorded
    assert "badge-listed" in page.text or "listed" in page.text
    # a bare id also works
    other = create_item(client)
    resp = client.post(f"/items/{other}/vinted/link", data={"url": "123456789"},
                       follow_redirects=False)
    assert resp.status_code == 303
    assert "123456789" in client.get(f"/items/{other}").text
    # garbage is rejected with an error, not a crash
    resp = client.post(f"/items/{item_id}/vinted/link", data={"url": "not a link"},
                       follow_redirects=False)
    assert resp.status_code == 303
    assert "error=" in resp.headers["location"]


def test_queue_add_view_clear(client):
    item_id = create_item(client)
    resp = client.post("/queue/add",
                       data={"item_id": item_id, "action": "vinted-draft", "next": "/"},
                       follow_redirects=False)
    assert resp.status_code == 303
    page = client.get("/queue")
    assert "Vinted draft" in page.text
    assert "Nothing queued" not in page.text
    # dedup: same item+action doesn't double-queue
    client.post("/queue/add", data={"item_id": item_id, "action": "vinted-draft"})
    assert client.get("/queue").text.count("Vinted draft") == 1
    # clear empties the queue
    client.post("/queue/clear")
    assert "Nothing queued" in client.get("/queue").text


def test_analytics_page(client):
    create_item(client)  # a draft, no sales
    resp = client.get("/analytics")
    assert resp.status_code == 200
    assert "Best-selling brands" in resp.text
    assert "Slowest-moving current listings" in resp.text


def test_validation_errors(client):
    resp = client.post("/items", data=dict(FORM, title="  "), follow_redirects=False)
    assert resp.status_code == 422
    resp = client.post("/items", data=dict(FORM, price="abc"), follow_redirects=False)
    assert resp.status_code == 422


def test_delete_item(client):
    item_id = create_item(client)
    resp = client.post(f"/items/{item_id}/delete", follow_redirects=False)
    assert resp.status_code == 303
    assert "Deleted" in resp.headers["location"]
    assert client.get(f"/items/{item_id}").status_code == 404


def test_inventory_row_has_a_delete_button(client):
    item_id = create_item(client)
    row = client.get("/").text
    assert f'hx-post="/items/{item_id}/delete"' in row
    assert "and its photos? This cannot be undone." in row


def test_delete_from_a_row_removes_it_from_the_table(client):
    """htmx delete swaps the row for nothing, so it just disappears."""
    item_id = create_item(client)
    resp = client.post(f"/items/{item_id}/delete", headers={"HX-Request": "true"})
    assert resp.status_code == 200
    assert resp.text.strip() == ""
    assert client.get(f"/items/{item_id}").status_code == 404
    assert f'id="item-{item_id}"' not in client.get("/").text


def test_deleting_a_listed_item_is_refused_with_a_reason(client, session):
    """What protects an item is a listing that exists on a platform, not the
    status flag — see tests/test_delete_orphan.py."""
    from app.models import Item, Listing, ListingStatus, Platform
    from sqlalchemy import select

    item_id = create_item(client)
    client.post(f"/items/{item_id}/status", data={"status": "listed"})
    session.add(Listing(item_id=item_id, platform=Platform.VINTED,
                        platform_listing_id="900900", status=ListingStatus.ACTIVE))
    session.commit()

    resp = client.post(f"/items/{item_id}/delete", headers={"HX-Request": "true"})
    assert resp.status_code == 200
    assert f'id="item-{item_id}"' in resp.text        # row kept intact
    assert "still listed" in resp.headers["HX-Trigger"]
    assert client.get(f"/items/{item_id}").status_code == 200  # still there

    plain = client.post(f"/items/{item_id}/delete", follow_redirects=False)
    assert plain.status_code == 303
    assert "error=" in plain.headers["location"]
    assert client.get(f"/items/{item_id}").status_code == 200


def test_listed_row_shows_the_delete_button_disabled(client, session):
    """Disabled by a listing that exists on a platform — an item merely marked
    listed, with nothing live, keeps its delete button."""
    from app.models import Listing, ListingStatus, Platform

    item_id = create_item(client)
    client.post(f"/items/{item_id}/status", data={"status": "listed"})
    assert f'hx-post="/items/{item_id}/delete"' in client.get("/").text

    session.add(Listing(item_id=item_id, platform=Platform.VINTED,
                        platform_listing_id="900901", status=ListingStatus.ACTIVE))
    session.commit()
    row = client.get("/").text
    assert f'hx-post="/items/{item_id}/delete"' not in row
    assert "delist it (or mark it sold) first" in row


def test_delete_removes_the_photo_files(client, data_dir):
    item_id = create_item(client)
    client.post(f"/items/{item_id}/photos", files=[png_upload()])
    sku = client.get(f"/items/{item_id}").text.split("CL-")[1][:6]
    folder = data_dir / "photos" / f"CL-{sku}"
    assert list(folder.glob("*.jpg")), "processed photo should exist first"

    client.post(f"/items/{item_id}/delete", headers={"HX-Request": "true"})
    assert not folder.exists()  # files AND the item's folder are gone


def test_activity_log_records_actions(client):
    create_item(client)
    page = client.get("/activity")
    assert "item.create" in page.text
