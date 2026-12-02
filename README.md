# CrossLister

**Project dates:** July 2026 to present. First published here on 9 October 2026 as a single snapshot of a private working copy, so the commit history does not show the working period.

A self-hosted crosslisting tool for a UK secondhand-clothing resale operation. One local
inventory of ~340 items, published to **eBay** and **Vinted** across multiple seller
accounts, with sales on one platform automatically taking the stock down on the other.

Built and run in production since July 2026. ~15k lines of application code,
~12k lines of tests (1,100 of them), FastAPI + SQLite + Playwright, no cloud
dependencies.

> ⚠️ **Vinted disclaimer:** Vinted has no official public API. This tool automates a normal
> browser session on **your own account only**, which may breach Vinted's Terms of Service.
> Use entirely at your own risk. No credential harvesting, no third-party accounts, no
> scraping of other sellers.

## What it does

- **One inventory, two platforms.** Items are listed to eBay through its official
  Inventory/Trading APIs and to Vinted by driving a real browser, since Vinted has no API.
- **Cross-delisting.** When a unit sells anywhere, stock is decremented and the item's
  other live listings are ended — including a second listing on the *other* eBay account,
  which is where the oversells came from.
- **Multiple accounts per platform.** Two Vinted logins, each with its own browser profile
  (separate cookies and fingerprint), and two eBay seller accounts on one developer keyset.
  Every listing records the account it lives on, so work always runs as the right seller.
- **A listing plan.** Decides what to publish next and in what order — alternating used and
  new, and moving between brands, because six near-identical items in a row reads as a bulk
  seller rather than a wardrobe.
- **Deliberate pacing.** A job queue runs one browser task at a time with randomised
  15–30 minute gaps, a per-account daily cap, and an evening-only publishing window.
- **Job lots and margins.** Stock is bought in lots; cost per piece is derived rather than
  typed, so sell-through and margin fall out of the sale data.

## Engineering notes

The interesting problems here were not the CRUD:

- **Automating a site with no API, without lying to yourself.** Nothing is recorded as done
  because a click was sent — every step reads the page back. A delete is only recorded once
  the listing is confirmed gone; a draft is only "ready" once the colour, size, category and
  parcel size are read back off the form. Several bugs were the absence of that check.
- **Multi-account correctness.** A surprising number of faults were single-account
  assumptions surviving into a two-account world: a shared cache handing one seller's
  business-policy IDs to the other, a stock sync updating only the first of two listings,
  a cross-delist that ended one copy and left the other live.
- **Resilience against a hostile page.** Vinted serves an error dialog over a working form;
  dialogs open unprompted and swallow clicks; its grid lags behind an upload so a
  just-published listing looks unconfirmed. Each needed detecting rather than assuming.
- **Rate-limit and footprint discipline.** An eBay sale poll that once used ~26k Trading API
  calls a day was rewritten to one call; Vinted work is capped, spaced and windowed.
- **Tests as the specification.** Each test file opens with the real failure that motivated
  it. The suite is the record of what went wrong and why the fix is shaped as it is.

## Stack

FastAPI · SQLAlchemy 2 · SQLite · Jinja2 · htmx · Playwright · APScheduler · Pillow · pytest

## Setup

Requires Python 3.11+ (spec targets 3.12; 3.11 works fine for now).

```powershell
cd crosslister
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m playwright install chromium   # browser for the Vinted side
copy .env.example .env   # fill in your eBay developer keys
```

## Run

```powershell
.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8321 --reload
```

`--reload` auto-restarts the server when code changes — recommended while the
tool is under active development so fixes apply without a manual restart.

Open http://127.0.0.1:8321 — the UI is localhost-only, single user, no login.

## eBay setup

1. Create an app in the [eBay Developer Program](https://developer.ebay.com) (sandbox keyset first).
2. Put **App ID (client ID)**, **Cert ID (client secret)** and your **RuName** (redirect URI
   name) into `.env` as `EBAY_CLIENT_ID` / `EBAY_CLIENT_SECRET` / `EBAY_REDIRECT_URI`.
   For the redirect to land back in the app, set the RuName's "Your auth accepted URL" to
   `http://localhost:8321/ebay/callback` — if that's not possible, use the manual
   paste-the-code form on the `/ebay` page instead.
3. Set your postcode in `config.yaml` (`ebay.location.postcode`) — eBay requires an
   inventory location before the first publish; the app creates it automatically.
4. Start the app, open **eBay** in the nav, click **Connect eBay account**, and consent.
   The refresh token is stored in `data/ebay_tokens.json` (lasts ~18 months).
5. On an item page, click **Suggest categories** (Taxonomy API) or set the category ID in
   `mappings/categories.json`, then **Publish to eBay**. Business policies are auto-picked
   from the account if the IDs aren't set in `config.yaml`.

## Vinted setup

One-time login (per account):

1. Start the app, open **Accounts** in the nav. Vinted lists one card per
   account; **Add account** creates another.
2. Click **Log in** on the account's card. A real Chrome/Chromium window opens
   on vinted.co.uk. Log in normally (the tool never sees or stores your
   password — only that account's browser profile under
   `data/browser_profile_<name>/` keeps the session, like any browser).
3. Close the window. Click **Verify session** to confirm it stuck.

### Multiple accounts

Each account has its **own browser profile**: separate cookies and browser
fingerprint, so the logins are never driven through one shared session (same
device and IP is fine — the sessions are what must stay apart). Only one
browser runs at a time, and the hourly action cap is shared across accounts on
purpose: it's a footprint guard for the machine, not per login.

- Every Vinted listing records the account it lives on, so a wardrobe **import
  only reconciles that account's listings** — importing one account can never
  end another's live listings.
- Relists, delists and sold-checks go back to the account a listing is on.
- The **inventory is the aggregate** of all accounts: one pool of items, with
  an account chip on each live Vinted row and an "account" filter in the
  toolbar. New listings go to the account you pick (or the **default** one).
- **Remove account** keeps its items and history in the inventory (they just
  lose the account tag); tick the boxes to also mark its live listings ended
  locally and delete its saved browser session. Removing the *last* account is
  allowed — the app then refuses Vinted actions until you add one, rather than
  falling back to a stale browser profile.

Publishing (assisted mode — the default and recommended):

- On an item page click **Publish to Vinted**. A browser window opens with
  photos uploaded and title/description/price typed in with human-like pacing.
- You choose category/brand/size/condition and click **Upload** yourself.
  The tool detects the new listing URL and records it automatically.

Delisting and **Check sold now** (on the /vinted page) run in the same visible
browser. Failures save a screenshot to `data/logs/screenshots/` and, where it
makes sense, leave the window open for you to finish by hand.

Risk controls (see `config.yaml` → `vinted:`): max 8 browser tasks/hour,
randomised 5–18s pauses, always headed, immediate stop on CAPTCHA or logout,
background polling is opt-in. `auto_submit: true`
makes the tool click Upload itself — leave it off unless selectors have proven
reliable on your machine.

## Tests

```powershell
.venv\Scripts\python.exe -m pytest
```

## Layout

- `app/` — FastAPI app: models, routes, templates, photo processing
- `app/platforms/` — `PlatformAdapter` interface; eBay and Vinted adapters
- `mappings/categories.json` — internal category → eBay category ID / Vinted path (editable)
- `config.yaml` — behaviour (poll intervals, rate limits, sandbox/prod); secrets go in `.env`
- `data/` — gitignored: SQLite DB, photos (`photos/<SKU>/`), logs, browser profile
