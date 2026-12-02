# CrossLister

Project dates: July 2026 to present. It was first published here on 9 October 2026 as a single snapshot of a private working copy, so the commit history does not show the working period.

A self-hosted crosslisting tool for a UK second-hand clothing business. It keeps one local
inventory of about 340 items and publishes them to eBay and Vinted across several
seller accounts. When an item sells on one platform, its listings on the others are taken
down automatically.

It has run in production since July 2026. It is about 15,000 lines of application code and
12,000 lines of tests (1,100 tests), built with FastAPI, SQLite and Playwright, and it uses
no cloud services.

> Vinted disclaimer: Vinted has no official public API. This tool automates a normal
> browser session on **your own account only**, which may breach Vinted's Terms of Service.
> Use entirely at your own risk. No credential harvesting, no third-party accounts, no
> scraping of other sellers.

## What it does

- It lists one inventory on two platforms. Items go on eBay through its official
  Inventory and Trading APIs, and on Vinted by driving a real browser, since Vinted has no
  API.
- It cross-delists. When a unit sells anywhere, stock is reduced and the item's other
  live listings are ended. That includes a second listing on the other eBay account, which
  is where the oversells used to come from.
- It handles multiple accounts per platform: two Vinted logins, each with its own browser
  profile (separate cookies and fingerprint), and two eBay seller accounts on one developer
  keyset. Every listing records the account it is on, so work always runs as the right
  seller.
- A listing plan decides what to publish next and in what order, alternating used
  and new items and moving between brands, so that a run of near-identical items does not
  look like a bulk seller.
- For pacing, a job queue runs one browser task at a time with randomised gaps of 15 to 30
  minutes, a daily cap per account, and an evening-only publishing window.
- It tracks job lots and margins. Stock is bought in lots. Cost per piece is calculated
  from the lot, so sell-through and margin come from the sale data.

## Engineering notes

- Vinted has no API, so the site is automated through the page. Nothing is recorded as done
  because a click was sent. Every step reads the page back. A delete is recorded only once
  the listing is confirmed gone, and a draft is "ready" only once the colour, size,
  category and parcel size have been read back off the form. Several bugs came from missing
  that check.
- Getting multiple accounts right took work. Many faults were assumptions from the
  single-account version that survived into the two-account one: a shared cache giving one
  seller's business-policy IDs to the other, a stock sync updating only the first of two
  listings, and a cross-delist that ended one copy and left the other live.
- The Vinted page is unreliable. It shows an error dialog over a working form.
  Dialogs open unprompted and swallow clicks. Its grid lags behind an upload, so a listing
  that has just been published looks unconfirmed. Each case has to be detected.
- On rate limits, an eBay sale poll that used about 26,000 Trading API calls a day was
  rewritten to use one. Vinted work is capped, spaced out and limited to a time window.
- The tests are the specification. Each test file opens with the real failure that led to
  it. The suite is the record of what went wrong and why each fix has the shape it has.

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

`--reload` restarts the server when code changes, which is useful while the tool is
under active development.

Open http://127.0.0.1:8321. The UI is for one user on this machine, with no login.

## eBay setup

1. Create an app in the [eBay Developer Program](https://developer.ebay.com) (sandbox keyset first).
2. Put **App ID (client ID)**, **Cert ID (client secret)** and your **RuName** (redirect URI
   name) into `.env` as `EBAY_CLIENT_ID` / `EBAY_CLIENT_SECRET` / `EBAY_REDIRECT_URI`.
   For the redirect to land back in the app, set the RuName's "Your auth accepted URL" to
   `http://localhost:8321/ebay/callback`. If that's not possible, use the manual
   paste-the-code form on the `/ebay` page instead.
3. Set your postcode in `config.yaml` (`ebay.location.postcode`). eBay requires an
   inventory location before the first publish, and the app creates it automatically.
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
   password; only that account's browser profile under
   `data/browser_profile_<name>/` keeps the session, like any browser).
3. Close the window. Click **Verify session** to confirm it stuck.

### Multiple accounts

Each account has its own browser profile: separate cookies and browser
fingerprint, so the logins are never driven through one shared session (same
device and IP is fine; the sessions are what must stay apart). Only one
browser runs at a time, and the hourly action cap is shared across accounts on
purpose: it's a footprint guard for the machine, not per login.

- Every Vinted listing records the account it lives on, so a wardrobe import
  only reconciles that account's listings. Importing one account can never
  end another's live listings.
- Relists, delists and sold-checks go back to the account a listing is on.
- The inventory is the aggregate of all accounts: one pool of items, with
  an account chip on each live Vinted row and an "account" filter in the
  toolbar. New listings go to the account you pick (or the default one).
- **Remove account** keeps its items and history in the inventory (they just
  lose the account tag); tick the boxes to also mark its live listings ended
  locally and delete its saved browser session. Removing the *last* account is
  allowed. The app then refuses Vinted actions until you add one, and does not
  fall back to a stale browser profile.

Publishing (assisted mode, the default and recommended):

- On an item page click **Publish to Vinted**. A browser window opens with
  photos uploaded and title/description/price typed in with human-like pacing.
- You choose category/brand/size/condition and click **Upload** yourself.
  The tool detects the new listing URL and records it automatically.

Delisting and **Check sold now** (on the /vinted page) run in the same visible
browser. Failures save a screenshot to `data/logs/screenshots/` and, where it
makes sense, leave the window open for you to finish by hand.

Risk controls (see `config.yaml` → `vinted:`): max 8 browser tasks/hour,
randomised 5 to 18s pauses, always headed, immediate stop on CAPTCHA or logout,
background polling is opt-in. `auto_submit: true`
makes the tool click Upload itself. Leave it off unless the selectors have proven
reliable on your machine.

## Tests

```powershell
.venv\Scripts\python.exe -m pytest
```

## Layout

- `app/`: FastAPI app: models, routes, templates, photo processing
- `app/platforms/`: `PlatformAdapter` interface; eBay and Vinted adapters
- `mappings/categories.json`: internal category → eBay category ID / Vinted path (editable)
- `config.yaml`: behaviour (poll intervals, rate limits, sandbox/prod); secrets go in `.env`
- `data/`: gitignored: SQLite DB, photos (`photos/<SKU>/`), logs, browser profile
