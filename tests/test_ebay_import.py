from sqlalchemy import select

from app.ebay_import import _html_to_text, sync_ebay_listings
from app.models import Item, ItemStatus, Listing, ListingStatus, Platform


def _summary(legacy, title, item_id="v1|x|0"):
    return {"legacyItemId": legacy, "title": title, "itemId": item_id,
            "itemWebUrl": f"https://www.ebay.co.uk/itm/{legacy}",
            "price": {"value": "20.00"}}


def _detail(**kw):
    d = {"price": {"value": "20.00"}, "condition": "New with tags",
         "description": "<p>Nice &amp; clean</p><br>Second line",
         "estimatedAvailabilities": [{"estimatedAvailableQuantity": 2}],
         "image": {"imageUrl": "http://img/1.jpg"},
         "additionalImages": [{"imageUrl": "http://img/2.jpg"}],
         "localizedAspects": [{"name": "Brand", "value": "Nike"},
                              {"name": "Size", "value": "M"}]}
    d.update(kw)
    return d


def fake_fetch(url):
    # tiny valid JPEG replaced by conftest? keep it simple: raise so the photo
    # counts as a failure without aborting the import
    raise RuntimeError("no network in tests")


def test_sync_links_known_and_imports_new(session):
    # an item we track with no eBay listing: same title on eBay must LINK
    known = Item(sku="CL-EBAY01", title="Levi jeans blue W32", status=ItemStatus.LISTED)
    session.add(known)
    session.flush()
    # an already-tracked eBay listing: must be skipped as known
    tracked = Item(sku="CL-EBAY02", title="Tracked thing", status=ItemStatus.LISTED)
    session.add(tracked)
    session.flush()
    session.add(Listing(item_id=tracked.id, platform=Platform.EBAY,
                        platform_listing_id="111", status=ListingStatus.ACTIVE))
    session.commit()

    summaries = [
        _summary("111", "Tracked thing"),                  # known -> skip
        _summary("222", "Levi jeans blue W32"),            # matches -> link
        _summary("333", "Pokemon card Surfing Pikachu"),   # new -> import
    ]
    stats = sync_ebay_listings(session, summaries, get_detail=lambda _id: _detail(),
                               fetch_bytes=fake_fetch)
    session.commit()

    assert stats["known"] == 1
    assert stats["linked"] == 1
    assert stats["imported"] == 1

    linked = session.scalar(select(Listing).where(Listing.platform_listing_id == "222"))
    assert linked.item_id == known.id and linked.status == ListingStatus.ACTIVE

    new_listing = session.scalar(select(Listing).where(Listing.platform_listing_id == "333"))
    new_item = session.get(Item, new_listing.item_id)
    assert new_item.title == "Pokemon card Surfing Pikachu"
    assert new_item.brand == "Nike"
    assert new_item.quantity == 2
    assert float(new_item.price) == 20.0
    assert new_item.status == ItemStatus.LISTED
    assert new_item.photos_replaced is True
    assert stats["photo_failures"] == 2  # both photo fetches failed (offline)


def test_parse_getmyebayselling_items():
    # the ActiveList XML parser must pull every <Item> with id/title/price
    from app.ebay_import import _ITEM_RE
    import html as _html
    import re
    xml = """<ActiveList><ItemArray>
      <Item><ItemID>287400000001</ItemID><Title>Nike Tee &amp; Shorts</Title>
        <SellingStatus><CurrentPrice currencyID="GBP">24.99</CurrentPrice></SellingStatus></Item>
      <Item><ItemID>287400000002</ItemID><Title>Adidas Hoodie</Title>
        <SellingStatus><CurrentPrice currencyID="GBP">40.00</CurrentPrice></SellingStatus></Item>
    </ItemArray></ActiveList>"""
    active = re.search(r"<ActiveList>(.*?)</ActiveList>", xml, re.S).group(1)
    rows = []
    for m in _ITEM_RE.finditer(active):
        b = m.group(1)
        iid = re.search(r"<ItemID>(\d+)</ItemID>", b).group(1)
        title = _html.unescape(re.search(r"<Title>(.*?)</Title>", b).group(1))
        price = re.search(r"<CurrentPrice[^>]*>([\d.]+)</CurrentPrice>", b).group(1)
        rows.append((iid, title, price))
    assert rows == [("287400000001", "Nike Tee & Shorts", "24.99"),
                    ("287400000002", "Adidas Hoodie", "40.00")]


def test_html_to_text():
    assert _html_to_text("<p>Nice &amp; clean</p><br>Second") == "Nice & clean\n\nSecond"
    assert _html_to_text("") == ""
