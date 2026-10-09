"""The photo folder for an item must never be the photo root.

item_photo_dir() feeds shutil.rmtree() in the item-delete path. A blank or
stray SKU used to resolve to data/photos itself — one bad call from deleting
every photo the business owns, silently, because the rmtree ignores errors.
"""
import pytest

from app.media import UnsafeSku, item_photo_dir
from app import paths


@pytest.mark.parametrize("sku", ["", "   ", None, ".", "..", "/", "\\"])
def test_a_sku_that_is_not_a_folder_name_is_refused(sku, data_dir):
    with pytest.raises(UnsafeSku):
        item_photo_dir(sku)


@pytest.mark.parametrize("sku", ["../secrets", "a/b", "..\..\windows"])
def test_a_sku_cannot_escape_the_photo_root(sku, data_dir):
    with pytest.raises(UnsafeSku):
        item_photo_dir(sku)


def test_a_real_sku_still_works(data_dir):
    path = item_photo_dir("CL-ABC123")
    assert path.parent == paths.photos_dir()
    assert path.name == "CL-ABC123"
