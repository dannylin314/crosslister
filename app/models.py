import enum
import re
import secrets
import string
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import (
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    select,
)
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship

from app.db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ItemStatus(str, enum.Enum):
    UNLISTED = "unlisted"   # stock on hand: nothing live, nothing drafted
    DRAFT = "draft"         # a draft saved on a platform, waiting to publish
    LISTED = "listed"
    SOLD = "sold"
    DELISTED = "delisted"   # legacy: an older "came down" state, kept so old
                            # rows still load. Nothing writes it any more.


# The states that mean "not live anywhere", i.e. this item can be listed.
NOT_LIVE = (ItemStatus.UNLISTED, ItemStatus.DRAFT, ItemStatus.DELISTED)


# unlisted <-> draft -> listed -> sold; a listing coming down returns the item
# to unlisted (or draft, if a draft was saved in its place); anything can be
# marked sold by hand; sold -> listed supports relisting a restocked item.
ALLOWED_TRANSITIONS: dict[ItemStatus, set[ItemStatus]] = {
    ItemStatus.UNLISTED: {ItemStatus.DRAFT, ItemStatus.LISTED, ItemStatus.SOLD},
    ItemStatus.DRAFT: {ItemStatus.UNLISTED, ItemStatus.LISTED, ItemStatus.SOLD},
    # not LISTED -> DRAFT: a live listing isn't a draft, and a draft saved
    # alongside it (on another account) leaves it listed
    ItemStatus.LISTED: {ItemStatus.UNLISTED, ItemStatus.SOLD, ItemStatus.DELISTED},
    ItemStatus.DELISTED: {ItemStatus.UNLISTED, ItemStatus.DRAFT,
                          ItemStatus.LISTED, ItemStatus.SOLD},
    ItemStatus.SOLD: {ItemStatus.LISTED},
}


class InvalidTransition(Exception):
    pass


class Condition(str, enum.Enum):
    NEW_WITH_TAGS = "new_with_tags"
    NEW_WITHOUT_TAGS = "new_without_tags"
    VERY_GOOD = "very_good"
    GOOD = "good"
    SATISFACTORY = "satisfactory"


CONDITION_LABELS = {
    Condition.NEW_WITH_TAGS: "New with tags",
    Condition.NEW_WITHOUT_TAGS: "New without tags",
    Condition.VERY_GOOD: "Very good",
    Condition.GOOD: "Good",
    Condition.SATISFACTORY: "Satisfactory",
}


class Platform(str, enum.Enum):
    EBAY = "ebay"
    VINTED = "vinted"


_SKU_ALPHABET = string.ascii_uppercase + string.digits


def generate_sku(session: Session) -> str:
    while True:
        sku = "CL-" + "".join(secrets.choice(_SKU_ALPHABET) for _ in range(6))
        if session.scalar(select(Item.id).where(Item.sku == sku)) is None:
            return sku


class VintedAccount(Base):
    """One Vinted login. Each account owns a SEPARATE Chrome profile directory
    (its own cookies and browser fingerprint), so two accounts are never driven
    through the same browser session. Listings carry the account they live on,
    which is what keeps a wardrobe import from touching another account's rows."""
    __tablename__ = "vinted_accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str] = mapped_column(String(60))
    # bare folder name under data/ — the Chrome user-data-dir for this account
    profile_dir: Mapped[str] = mapped_column(String(80), unique=True)
    # this account's own Vinted profile page; blank = auto-detect once logged in
    profile_url: Mapped[str] = mapped_column(String(200), default="")
    enabled: Mapped[bool] = mapped_column(default=True)      # scheduled sweeps use it
    is_default: Mapped[bool] = mapped_column(default=False)  # target for new listings
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    @property
    def member_id(self) -> str:
        """The numeric member id out of the profile URL ("" if not set)."""
        m = re.search(r"/member/(\d+)", self.profile_url or "")
        return m.group(1) if m else ""


class Lot(Base):
    """A job lot of stock bought together at one price.

    `unit_count` is how many pieces came in it (not how many are still here),
    so cost per piece stays honest as they sell. A lot with more bought than
    sold still has stock in it - that's the sell-through."""
    __tablename__ = "lots"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    supplier: Mapped[str] = mapped_column(String(80), default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    unit_count: Mapped[int] = mapped_column(Integer, default=0)      # pieces bought
    total_cost: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0"))
    bought_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    season: Mapped[str] = mapped_column(String(20), default="")      # e.g. winter
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    items: Mapped[list["Item"]] = relationship(back_populates="lot")

    @property
    def cost_each(self) -> Decimal:
        """What one piece cost, to the penny."""
        if not self.unit_count:
            return Decimal("0")
        return (Decimal(self.total_cost or 0) / self.unit_count).quantize(
            Decimal("0.01"))

    @property
    def sold_items(self) -> list["Item"]:
        return [i for i in self.items if i.quantity_sold > 0]

    @property
    def revenue(self) -> Decimal:
        """What the lot has taken, at what each piece actually sold for."""
        return sum((Decimal(i.price or 0) * i.quantity_sold for i in self.items),
                   Decimal("0"))

    @property
    def cost_of_sold(self) -> Decimal:
        units = sum(i.quantity_sold for i in self.items)
        return (self.cost_each * units).quantize(Decimal("0.01"))

    @property
    def profit(self) -> Decimal:
        return self.revenue - self.cost_of_sold

    @property
    def margin(self) -> Decimal:
        """Profit as a share of revenue, 0 when nothing has sold."""
        revenue = self.revenue
        if revenue <= 0:
            return Decimal("0")
        return (self.profit / revenue * 100).quantize(Decimal("0.1"))

    @property
    def multiple(self) -> Decimal:
        """Average sale price over cost each - the number that predicts profit.
        Below about 2.5x there is nothing left after promotion."""
        units = sum(i.quantity_sold for i in self.items)
        if not units or self.cost_each <= 0:
            return Decimal("0")
        return ((self.revenue / units) / self.cost_each).quantize(Decimal("0.01"))

    @property
    def sold_through(self) -> int:
        """Percent of the pieces bought that have sold."""
        if not self.unit_count:
            return 0
        return int(sum(i.quantity_sold for i in self.items) / self.unit_count * 100)

    @property
    def unsold_value_at_cost(self) -> Decimal:
        """Money still tied up in this lot."""
        left = max(0, self.unit_count - sum(i.quantity_sold for i in self.items))
        return (self.cost_each * left).quantize(Decimal("0.01"))


class Item(Base):
    __tablename__ = "items"

    id: Mapped[int] = mapped_column(primary_key=True)
    sku: Mapped[str] = mapped_column(String(16), unique=True, index=True)  # internal CL-xxxxxx
    custom_sku: Mapped[str] = mapped_column(String(60), default="", index=True)  # your own code
    title: Mapped[str] = mapped_column(String(100))
    description: Mapped[str] = mapped_column(Text, default="")
    brand: Mapped[str] = mapped_column(String(80), default="")
    category: Mapped[str] = mapped_column(String(80), default="")
    size: Mapped[str] = mapped_column(String(40), default="")
    colour: Mapped[str] = mapped_column(String(40), default="")
    material: Mapped[str] = mapped_column(String(60), default="")
    country_of_origin: Mapped[str] = mapped_column(String(60), default="")
    condition: Mapped[Condition] = mapped_column(
        Enum(Condition, values_callable=lambda e: [c.value for c in e]),
        default=Condition.GOOD,
    )
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0"))
    price_ebay: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    price_vinted: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    cost: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)  # what I paid
    lot_id: Mapped[int | None] = mapped_column(
        ForeignKey("lots.id", ondelete="SET NULL"), nullable=True, index=True)
    price_dropped_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # last price cut
    quantity: Mapped[int] = mapped_column(Integer, default=1)          # CURRENT available stock (decrements on each sale)
    quantity_sold: Mapped[int] = mapped_column(Integer, default=0)     # lifetime units sold — a running record, kept across restocks
    verified: Mapped[bool] = mapped_column(default=False)              # stock-take: I have it
    verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    hidden: Mapped[bool] = mapped_column(default=False)                # hidden on Vinted
    in_review: Mapped[bool] = mapped_column(default=False)             # Vinted checking before it goes live
    needs_relist: Mapped[bool] = mapped_column(default=False)          # sold a unit on Vinted, stock left
    takedown_reason: Mapped[str] = mapped_column(String(120), default="")  # platform removed the listing (e.g. "Vinted: potential counterfeit")
    # Marked by hand as finished and worth listing: photographed, described,
    # priced. The listing plan draws only from these, so adding stock to the
    # app doesn't put half-finished items in the queue.
    ready_to_list: Mapped[bool] = mapped_column(default=False, index=True)
    # Per-platform titles. `title` stays the inventory name; these override it
    # where a platform wants something different. eBay's limit is 80 characters
    # against Vinted's 100, and eBay ranks on keywords in the title, so the two
    # genuinely differ — one isn't a truncation of the other.
    title_ebay: Mapped[str] = mapped_column(String(80), default="")
    title_vinted: Mapped[str] = mapped_column(String(100), default="")
    # The Vinted form as we filled it: category path, brand, size and colour
    # exactly as their pickers label them, material, parcel size, price. The
    # item columns hold what we MEANT; this holds what Vinted accepted, which
    # is what lets a draft be rebuilt without picking through the grids again.
    vinted_specifics: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[ItemStatus] = mapped_column(
        Enum(ItemStatus, values_callable=lambda e: [s.value for s in e]),
        default=ItemStatus.UNLISTED,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    photos_updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    photos_replaced: Mapped[bool] = mapped_column(default=False)       # own photos added (not just the Vinted import)
    listed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    sold_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    lot: Mapped["Lot | None"] = relationship(back_populates="items")

    photos: Mapped[list["Photo"]] = relationship(
        back_populates="item",
        cascade="all, delete-orphan",
        order_by="Photo.position",
    )
    listings: Mapped[list["Listing"]] = relationship(
        back_populates="item", cascade="all, delete-orphan"
    )

    def effective_price(self, platform: Platform) -> Decimal:
        override = self.price_ebay if platform == Platform.EBAY else self.price_vinted
        return override if override is not None else self.price

    def transition_to(self, new_status: ItemStatus) -> None:
        # Column defaults only apply at INSERT; an unflushed Item has status None.
        current = self.status or ItemStatus.UNLISTED
        if new_status == current:
            self.status = current
            return
        if new_status not in ALLOWED_TRANSITIONS[current]:
            raise InvalidTransition(f"{current.value} -> {new_status.value}")
        self.status = new_status
        if new_status == ItemStatus.LISTED:
            if current == ItemStatus.SOLD:  # relist: fresh cycle
                self.sold_at = None
                self.listed_at = utcnow()
            elif self.listed_at is None:
                self.listed_at = utcnow()
        if new_status == ItemStatus.SOLD:
            self.sold_at = utcnow()

    @property
    def days_listed(self) -> int | None:
        if self.listed_at is None:
            return None
        end = self.sold_at or utcnow()
        listed = self.listed_at
        if listed.tzinfo is None:  # SQLite returns naive datetimes
            listed = listed.replace(tzinfo=timezone.utc)
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        return max(0, (end - listed).days)

    @property
    def remaining(self) -> int:
        # `quantity` IS the live available count (a sale decrements it), so
        # remaining is just quantity. quantity_sold is a separate lifetime record.
        return max(0, self.quantity or 0)

    @property
    def is_listed(self) -> bool:
        return any(l.status == ListingStatus.ACTIVE for l in self.listings)

    @property
    def on_platform(self) -> bool:
        """Does a listing of this item EXIST on a platform, live or as a draft?

        Deleting the item would drop the only record of it, so this — not the
        item's status — is what guards a delete. A publish the app couldn't
        confirm leaves an item reading "listed" with no listing at all, and
        that is exactly the row you need to be able to delete."""
        return any(l.status in (ListingStatus.ACTIVE, ListingStatus.DRAFT)
                   for l in self.listings)

    def draft_listing(self, platform: "Platform") -> "Listing | None":
        for l in self.listings:
            if l.platform == platform and l.status == ListingStatus.DRAFT:
                return l
        return None

    def active_listing(self, platform: "Platform") -> "Listing | None":
        for l in self.listings:
            if l.platform == platform and l.status == ListingStatus.ACTIVE:
                return l
        return None

    def active_listings(self, platform: "Platform") -> list["Listing"]:
        """Every live listing on a platform — one per Vinted account it's up on."""
        return [l for l in self.listings
                if l.platform == platform and l.status == ListingStatus.ACTIVE]

    def sync_vinted_flags(self) -> None:
        """`hidden` and `in_review` describe a LIVE Vinted listing. With nothing
        live on Vinted they're stale — a listing that's gone can't be hidden, and
        one that no longer exists isn't under review. Called wherever a Vinted
        listing stops being active (sold, delisted, deleted, account removed)."""
        if not self.active_listings(Platform.VINTED):
            self.hidden = False
            self.in_review = False

    @property
    def vinted_accounts(self) -> list["VintedAccount"]:
        """The Vinted accounts this item is currently live on (deduped, in id
        order) — what the inventory shows next to the Vinted badge."""
        seen, out = set(), []
        for l in self.active_listings(Platform.VINTED):
            if l.account is not None and l.account.id not in seen:
                seen.add(l.account.id)
                out.append(l.account)
        return sorted(out, key=lambda a: a.id)

    @property
    def relist_due(self) -> bool:
        """A relist candidate: still live on Vinted, price was cut 7+ days ago,
        and it still hasn't sold — time to repost it fresh at the dropped price."""
        if self.price_dropped_at is None:
            return False
        if self.active_listing(Platform.VINTED) is None:
            return False
        dropped = self.price_dropped_at
        if dropped.tzinfo is None:
            dropped = dropped.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dropped).days >= 7

    @property
    def cover_photo(self) -> "Photo | None":
        return self.photos[0] if self.photos else None


class Photo(Base):
    __tablename__ = "photos"

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"), index=True)
    filename: Mapped[str] = mapped_column(String(255))  # processed file, relative to photos/<sku>/
    original_filename: Mapped[str] = mapped_column(String(255))
    ebay_url: Mapped[str] = mapped_column(String(400), default="")  # cached EPS upload URL
    position: Mapped[int] = mapped_column(Integer, default=0)
    width: Mapped[int] = mapped_column(Integer, default=0)
    height: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    item: Mapped[Item] = relationship(back_populates="photos")


class PooledPhoto(Base):
    """Unassigned photo uploaded in bulk (e.g. from a phone), later assigned to
    an item. Stored under photos/_pool/."""
    __tablename__ = "pooled_photos"

    id: Mapped[int] = mapped_column(primary_key=True)
    filename: Mapped[str] = mapped_column(String(255))       # relative to photos/_pool/
    original_filename: Mapped[str] = mapped_column(String(255))
    width: Mapped[int] = mapped_column(Integer, default=0)
    height: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class VintedSale(Base):
    """A row from Vinted's order history (My Orders → Sold), cached for sales
    analytics. Vinted is the source of truth here — the app's own sold-listing
    records under-count (they only track items it imported). Keyed by Vinted's
    transaction_id so re-imports upsert rather than duplicate."""
    __tablename__ = "vinted_sales"

    id: Mapped[int] = mapped_column(primary_key=True)
    transaction_id: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    # which Vinted login the order belongs to (NULL for rows imported before
    # multi-account, or whose account has since been removed)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("vinted_accounts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    title: Mapped[str] = mapped_column(String(255), default="")
    amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0"))
    currency: Mapped[str] = mapped_column(String(8), default="GBP")
    status: Mapped[str] = mapped_column(String(80), default="")  # Vinted's status text
    sold_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    imported_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    @property
    def is_cancelled(self) -> bool:
        return "cancel" in (self.status or "").lower()

    @property
    def is_completed(self) -> bool:
        # Only "Sale completed!" means funds are released. "Package delivered"
        # is still in escrow — the buyer hasn't confirmed yet — so it counts as
        # pending, not completed.
        return "completed" in (self.status or "").lower()


class ListingStatus(str, enum.Enum):
    ACTIVE = "active"
    ENDED = "ended"
    SOLD = "sold"
    DRAFT = "draft"   # created on the platform but not published (finish it yourself)


class Listing(Base):
    __tablename__ = "listings"

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"), index=True)
    platform: Mapped[Platform] = mapped_column(
        Enum(Platform, values_callable=lambda e: [p.value for p in e])
    )
    # Which Vinted login this listing lives on (NULL for eBay, and for Vinted
    # rows that predate multi-account — those are backfilled to the default).
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("vinted_accounts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    platform_listing_id: Mapped[str] = mapped_column(String(80), default="")
    offer_id: Mapped[str] = mapped_column(String(80), default="")  # eBay offer, for withdraw
    # eBay seller the listing belongs to (its UserID). Blank = the account this
    # app is connected to. Set when it's someone else's — a listing you made by
    # hand on a second account — because then the app can see it but has no
    # authority over it: it must not end it, and must never conclude it's gone
    # just because the connected account's active list doesn't mention it.
    seller_account: Mapped[str] = mapped_column(String(64), default="")
    # Units of THIS listing counted sold (eBay multi-qty). NULL means "not yet
    # baselined": eBay reuses an offer across republishes and its soldQuantity
    # is a lifetime figure, so the first poll adopts it rather than treating
    # old sales as new ones.
    sold_units: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    url: Mapped[str] = mapped_column(String(500), default="")
    status: Mapped[ListingStatus] = mapped_column(
        Enum(ListingStatus, values_callable=lambda e: [s.value for s in e]),
        default=ListingStatus.ACTIVE,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # First scrape this listing went missing from its wardrobe. One absence is
    # not proof it was deleted - a restricted account hides its listings, and
    # ending them loses stock that is coming back.
    missing_since: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    item: Mapped[Item] = relationship(back_populates="listings")
    account: Mapped["VintedAccount | None"] = relationship(lazy="selectin")


class Job(Base):
    """A queued background task (e.g. create a Vinted/eBay draft) run one at a
    time with a random gap between each, to space out browser actions."""
    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"), index=True)
    action: Mapped[str] = mapped_column(String(40))
    # which Vinted account a vinted-* job should run on (NULL = the default)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("vinted_accounts.id", ondelete="SET NULL"), nullable=True
    )
    # one argument for the action, e.g. "10" for a 10% price drop. Kept as text
    # so a new parameterised job doesn't need another column.
    payload: Mapped[str] = mapped_column(String(120), default="")
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)  # queued/running/done/failed
    result: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    item: Mapped[Item] = relationship()
    account: Mapped["VintedAccount | None"] = relationship(lazy="selectin")


class QueueEntry(Base):
    """An item waiting to be listed on a particular Vinted account.

    Separate from Job: a Job is a browser task to run now, this is the plan for
    what gets listed over the coming days. Order matters — the listing window
    works through each account's queue in position order, and the order is
    chosen so brand-new items and brands don't come out back to back."""
    __tablename__ = "queue_entries"

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(
        ForeignKey("items.id", ondelete="CASCADE"), index=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("vinted_accounts.id", ondelete="CASCADE"), index=True)
    position: Mapped[int] = mapped_column(Integer, default=0, index=True)
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    listed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    note: Mapped[str] = mapped_column(String(200), default="")

    item: Mapped[Item] = relationship(lazy="selectin")
    account: Mapped["VintedAccount"] = relationship(lazy="selectin")


class ActionLog(Base):
    __tablename__ = "action_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    platform: Mapped[str] = mapped_column(String(20), default="app")
    action: Mapped[str] = mapped_column(String(60))
    sku: Mapped[str] = mapped_column(String(16), default="", index=True)
    result: Mapped[str] = mapped_column(String(20), default="ok")  # ok | error
    detail: Mapped[str] = mapped_column(Text, default="")


def log_action(
    session: Session,
    action: str,
    *,
    sku: str = "",
    platform: str = "app",
    result: str = "ok",
    detail: str = "",
) -> None:
    session.add(
        ActionLog(action=action, sku=sku, platform=platform, result=result, detail=detail)
    )
