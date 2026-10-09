# eBay Application Growth Check — call-limit increase request

Paste the relevant sections into eBay's Application Growth Check form
(developer.ebay.com → your account → Application Growth Check). Adjust the
numbers if your volumes change.

---

## Application name
CrossLister

## Application type
Private, single-seller inventory-management and cross-listing tool. Not a
public or multi-tenant product — it is used only by my own eBay seller
account to manage my own listings. It is self-hosted and not distributed to
other users.

## What the application does
CrossLister is a personal tool that keeps my inventory in sync across the two
marketplaces I sell on (eBay UK and Vinted). It lets me:

- create and publish my own eBay listings from a single inventory record
  (photos, title, description, price, quantity, item specifics);
- keep stock levels accurate across both platforms — when a unit sells on one,
  the other is updated or ended automatically;
- detect sales and ended listings so my records stay correct;
- import my existing active eBay listings so everything lives in one place.

I sell second-hand and new clothing, footwear, fragrance and collectibles
(trading cards, LEGO). Typical catalogue size is a few hundred items.

## eBay APIs and calls used, and why
- **Sell Inventory API** — `createOrReplaceInventoryItem`, `createOffer`,
  `publishOffer`, `bulkUpdatePriceQuantity`, `withdrawOffer`: to create,
  publish, restock and end my own listings.
- **Trading API** — `UploadSiteHostedPictures`: to host my listing photos on
  eBay Picture Services (one call per photo). `GetItem`: to read a listing's
  status for reconciliation.
- **Sell Fulfillment API** — `getOrders`: to detect my own sales so stock and
  cross-platform state stay correct.
- **Buy Browse API** — `item_summary/search`, `getItem`: to import my own
  active eBay listings into the tool (read-only, my own listings).
- **Sell Account API** — business-policy lookup for publishing.
- **Commerce Taxonomy API** — category suggestions when listing.

## Why I need a higher call limit
The binding constraint is `UploadSiteHostedPictures`: every listing photo is
one call, and my items average around seven photos each. When I add or
cross-list a batch of new items in a day, the photo uploads alone quickly
exceed the default daily allowance (I hit error 518 "call usage limit reached"
after roughly 15–20 items). This blocks me from listing my own inventory at a
normal pace.

I already minimise calls: photos are the only high-volume call, uploaded URLs
are cached and reused so re-lists and edits don't re-upload, and quantity
changes use the lightweight price/quantity endpoint rather than re-listing.

## Current and projected call volume
- Current: a few hundred Trading API calls on an active listing day (mostly
  photo uploads), well under a hundred on a quiet day.
- Projected: bursts of up to ~1,500–2,000 calls/day when I list a large batch
  of new stock, averaging a few hundred/day.

## API products used (list for the Application Details box)
1. Trading API
2. Inventory API (Sell)
3. Account API (Sell)
4. Marketing API (Sell) — Promoted Listings
5. Fulfillment API (Sell)
6. Browse API (Buy)
7. Taxonomy API (Commerce)

## Estimated peak call volume (all calls used, by product)

Trading API:
UploadSiteHostedPictures: Hourly 350: Daily 2000
GetItem: Hourly 200: Daily 2000

Inventory API (Sell):
createOrReplaceInventoryItem: Hourly 50: Daily 300
createOffer: Hourly 50: Daily 300
publishOffer: Hourly 50: Daily 300
getOffer: Hourly 30: Daily 200
bulkUpdatePriceQuantity: Hourly 20: Daily 200
withdrawOffer: Hourly 20: Daily 100
createInventoryLocation: Hourly 5: Daily 20

Account API (Sell):
getFulfillmentPolicies: Hourly 5: Daily 20
getPaymentPolicies: Hourly 5: Daily 20
getReturnPolicies: Hourly 5: Daily 20

Marketing API (Sell):
getCampaigns: Hourly 5: Daily 20
createAdsByInventoryReference: Hourly 50: Daily 300

Fulfillment API (Sell):
getOrders: Hourly 12: Daily 300

Browse API (Buy):
search: Hourly 20: Daily 100
getItem: Hourly 100: Daily 500
getItemByLegacyId: Hourly 5: Daily 20

Taxonomy API (Commerce):
getDefaultCategoryTreeId: Hourly 2: Daily 10
getCategorySuggestions: Hourly 40: Daily 300

(UploadSiteHostedPictures is the binding constraint — one call per photo,
~7 photos per item. The rest are low-volume per-listing or background calls.)

## Requested limit
A daily call allowance of at least ~5,000 Trading API calls on the production
keyset, sufficient to list and manage my own inventory without hitting the cap
during normal batch listing.

## Compliance
The application uses only my own authenticated eBay seller account, operates
solely on my own listings and orders, stores no third-party user data, and is
not offered to other users. It complies with the eBay API License Agreement
and marketplace policies.
