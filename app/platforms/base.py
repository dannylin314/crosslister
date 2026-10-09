"""PlatformAdapter interface — both eBay (M2) and Vinted (M4) implement this."""
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from app.models import Item, Platform


@dataclass
class ListingRef:
    platform: Platform
    listing_id: str
    url: str = ""
    offer_id: str = ""  # eBay-only: needed to withdraw/update an offer


@dataclass
class SaleEvent:
    platform: Platform
    listing_id: str
    sold_at: datetime
    sku: str = ""
    sale_price: Decimal | None = None
    order_id: str = ""
    # One line item can be several units; counting events instead of units
    # under-counts a sale of two.
    quantity: int = 1


class PlatformAdapter(ABC):
    platform: Platform

    @abstractmethod
    def publish(self, item: Item) -> ListingRef: ...

    @abstractmethod
    def delist(self, ref: ListingRef) -> None: ...

    @abstractmethod
    def check_sales(self) -> list[SaleEvent]: ...

    @abstractmethod
    def update_price(self, ref: ListingRef, price: Decimal) -> None: ...
