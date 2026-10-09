"""ALL Vinted selectors and URLs live here so breakage is a one-file patch.

Vinted has no public API; these target the vinted.co.uk web UI as of mid-2026.
Most inputs carry data-testid attributes; each selector lists fallbacks.
If a selector stops matching, the assisted flow still works — automation fills
what it can and leaves the rest to the human in the open browser window.
"""

BASE_URL = "https://www.vinted.co.uk"
NEW_ITEM_URL = f"{BASE_URL}/items/new"

# ---- session state ----
# Present only when logged in:
LOGGED_IN_MARKERS = [
    'a[href*="/inbox"]',
    '[data-testid="header-avatar"]',
    'a[href*="/member/general/logout"]',
    '[data-testid="header--user-menu"]',
]
# Present only when logged OUT:
LOGGED_OUT_MARKERS = [
    '[data-testid="header--login-button"]',
    'a[href="/member/signup/select_type?ref_url=%2F"]',
]

# Primary login check (patched 2026-07-03 after a false "logged out" on a real
# session): a logged-in header has inbox/notification links and an avatar; a
# logged-out header has explicit "Log in" / "Sign up" buttons. Returns
# 'in' | 'out' | 'unknown'.
IS_LOGGED_IN_JS = """
() => {
  const header = document.querySelector('header, [class*="header"]') || document.body;
  if (header.querySelector(
    'a[href*="/inbox"], a[href*="/notifications"], a[href*="/favourite"], ' +
    '[data-testid*="avatar"], img[class*="avatar"], [class*="avatar"] img'
  )) return 'in';
  for (const el of header.querySelectorAll('a, button')) {
    const t = (el.innerText || '').trim().toLowerCase();
    if (t === 'log in' || t === 'login' || t === 'sign up' || t === 'sign up | log in')
      return 'out';
  }
  return 'unknown';
}
"""

# ---- bot-wall / CAPTCHA detection (DataDome) ----
BLOCKED_MARKERS = [
    "#datadome",
    'iframe[src*="datadome"]',
    'iframe[src*="captcha"]',
    'form#challenge-form',
]
BLOCKED_TITLE_SNIPPETS = ["access denied", "please verify", "one more step"]

# ---- new listing form ----
PHOTO_INPUT = 'input[type="file"]'
TITLE_INPUT = '[data-testid="title--input"], input[name="title"], #title'
DESCRIPTION_INPUT = (
    '[data-testid="description--input"], textarea[name="description"], #description'
)
PRICE_INPUT = ('[data-testid="price-input--input"], input[name="price"], #price, '
               'input[data-testid*="price"], input[inputmode="decimal"], '
               'input[placeholder="0.00"]')
# These are tried ONE AT A TIME, in order — never joined into one comma-list.
# Playwright resolves a comma-list in DOM order, so the loosest branch can win:
# on a draft's edit page "Delete draft" comes before "Save draft" in the DOM,
# and a comma-list deleted the draft it was asked to save. Every loose fallback
# also excludes delete explicitly, so a reordering by Vinted can't repeat it.
SUBMIT_BUTTONS = (
    'button[data-testid="upload-form-save-button"]',
    'form button[type="submit"]:not([data-testid*="delete"])',
)
SUBMIT_BUTTON = SUBMIT_BUTTONS[0]
# A saved draft opens on the ordinary upload form, pre-filled, at /items/{id}/edit.
DRAFT_EDIT_URL = BASE_URL + "/items/{listing_id}/edit"

# "Save as draft" on the upload form (leaves it unpublished in Vinted > Drafts).
DRAFT_BUTTONS = (
    'button[data-testid="upload-form-save-draft-button"]',
    'button[data-testid*="draft"]:not([data-testid*="delete"])',
)
DRAFT_BUTTON = DRAFT_BUTTONS[0]
# No bare "Draft" here: these match as substrings, and "Draft" is a substring
# of "Delete draft".
DRAFT_BUTTON_TEXTS = ["Save as draft", "Save draft", "Save for later"]
# After a successful upload Vinted redirects to the item page:
ITEM_URL_PATTERN = r"/items/(\d+)"

# ---- own item page (for delist / sold check) ----
# Vinted puts a Delete button straight on your own item page:
#   <button data-testid="item-delete-button" class="...web_ui__Button__warning...">
#     <span class="web_ui__Button__label">Delete</span></button>
# That's the path to take first; the actions-menu route below is the fallback
# for layouts (or A/B variants) that tuck it away behind a "..." menu.
ITEM_DELETE_BUTTON = (
    '[data-testid="item-delete-button"], '
    'button[data-testid*="delete-button"]'
)
ITEM_MENU_BUTTON = (
    '[data-testid="item-actions-menu"], '
    'button[aria-label="More actions"]'
)
# NB: every alternative here must be CSS — Playwright parses a comma-separated
# list as one CSS selector, so a `text="Delete"` engine selector mixed in makes
# the WHOLE thing fail to parse. Use :text-is() for exact text instead.
DELETE_MENU_ENTRY = (
    '[data-testid="item-delete-button"], '
    '[role="menuitem"]:text-is("Delete"), '
    '[role="menu"] button:text-is("Delete"), '
    'button:text-is("Delete")'
)
# The confirmation dialog that follows. Kept broad — the delete is verified
# afterwards by re-loading the item page, so a missed confirm surfaces as
# "still live" rather than as a silent success.
DELETE_CONFIRM_BUTTON = (
    '[data-testid="delete-item-modal-confirm-button"], '
    '[data-testid*="modal"] [data-testid*="confirm"], '
    '[data-testid*="delete"][data-testid*="confirm"], '
    'div[role="dialog"] button:has-text("Delete"), '
    'div[role="dialog"] button:has-text("Yes")'
)
HIDE_MENU_ENTRY = 'text="Hide"'
# Markers on an item page indicating it has sold:
SOLD_MARKERS = [
    '[data-testid="item-status--content"]:has-text("Sold")',
    '.item-status--sold',
    'div:has-text("Sold") >> nth=0',
]
SOLD_TEXT = "Sold"

# ---- balance / payments ----
# Confirmed from the logged-in user menu (2026-09-01): "Go to Balance" points at
# /wallet/balance, and its sub-nav offers "Payment history" and "Invoices".
# The exporter reads the API these pages use rather than scraping them.
WALLET_BALANCE_URL = f"{BASE_URL}/wallet/balance"
WALLET_HISTORY_URL = f"{BASE_URL}/wallet/history"
# A blocked account is redirected off /wallet/history, but not off this one:
# Vinted still lets you see (and withdraw) the money it is holding.
WALLET_BALANCE_PAGE_URL = f"{BASE_URL}/wallet/balance"
WALLET_INVOICES_URL = f"{BASE_URL}/wallet/invoices"
ORDER_HISTORY_URLS = [f"{BASE_URL}/my_orders?type=sold"]

# ---- edit page (price update) ----
def edit_url(listing_id: str) -> str:
    return f"{BASE_URL}/items/{listing_id}/edit"


# ---- new-listing form dropdowns (auto-fill on relist/publish) ----
# Trigger row texts confirmed from a real expanded-form screenshot (2026-07-06):
# the brand/size/condition/colour rows render only AFTER a category is chosen.
# The category picker is a panel with a "Find a category" search box.
UPLOAD_FORM_TRIGGER_TEXTS = {
    "category": "Select a category",
    "brand": "Select a brand",
    "size": "Select a size",
    "condition": "Select condition",
    "colour": "Select up to 2 colours",
    "material": "Select a material",
}
CATEGORY_SEARCH_PLACEHOLDER = "Find a category"

# Vinted opens dialogs unprompted ("Proof of authenticity" on bags and
# designer items). They intercept clicks on the form behind them, so they get
# closed before any button press. Tried in order.
MODAL_CLOSE_BUTTONS = (
    '[data-testid*="modal"] button[aria-label*="close" i]',
    '[role="dialog"] button[aria-label*="close" i]',
    '[data-testid*="modal"] [data-testid*="close"]',
    '[role="dialog"] [data-testid*="close"]',
)
MODAL_CLOSE_TEXTS = ("Close", "Not now", "Maybe later", "Cancel")
# Is a dialog covering the form right now?
# Vinted's generic failure page: a short message ("Oops", "Something went
# wrong", "Try again later") with a Refresh / Try again button and no real
# content behind it. Distinguished from an ordinary page by BOTH the wording
# and the page being nearly empty — a listing whose description happens to say
# "something went wrong" must not read as a broken page.
ERROR_PAGE_JS = r"""
() => {
  const WORDS = [
    'something went wrong', 'try refreshing', 'system error', 'try again later',
    'an error occurred', 'oops', 'page could not be loaded', 'unable to load'
  ];
  const hasWords = (t) => {
    const low = (t || '').toLowerCase();
    return WORDS.some(w => low.includes(w));
  };
  const visible = (el) =>
    el.offsetParent !== null || el.getClientRects().length > 0;

  // 1. As a DIALOG over a page that is working fine. This is how Vinted
  //    actually shows it on the upload form: the form is still behind it,
  //    fully populated, so the body-text test in (3) never fires. Scope the
  //    text to the dialog itself.
  const overlays = document.querySelectorAll(
    '[role="dialog"], [role="alertdialog"], [data-testid*="modal"], ' +
    '[class*="modal"], [class*="Modal"]');
  for (const node of overlays) {
    if (!visible(node)) continue;
    const text = (node.innerText || '').trim();
    if (text.length <= 400 && hasWords(text)) return true;
  }

  // 2. A visible Refresh/Try again control plus the wording somewhere. Catches
  //    the card however it is marked up, dialog or not.
  const body = (document.body ? document.body.innerText : '').trim();
  if (hasWords(body)) {
    for (const el of document.querySelectorAll('button, a')) {
      if (!visible(el)) continue;
      const t = (el.innerText || '').trim().toLowerCase();
      if (/^(refresh|refresh page|refresh the page|try again|reload)$/.test(t))
        return true;
    }
  }

  // 3. As a whole PAGE: nothing but the card. The length guard keeps a listing
  //    whose description happens to say "something went wrong" from matching.
  if (body.length > 600) return false;
  return hasWords(body);
}
"""



MODAL_OPEN_JS = r"""
() => {
  const nodes = document.querySelectorAll('[role="dialog"], [data-testid*="modal"]');
  for (const node of nodes) {
    if (node.offsetParent !== null || node.getClientRects().length) return true;
  }
  return false;
}
"""

# Parcel size: three cells, each with a radio. Vinted puts a "Recommended"
# badge inside one cell's text — and that is NOT always the one it leaves
# checked (a shorts draft recommended Small while Medium was selected), so the
# badge has to be read rather than the checked state trusted.
PARCEL_SIZES_JS = r"""
() => [1, 2, 3].map((n) => {
  const cell = document.querySelector('[data-testid="' + n + '-package-size--cell"]');
  const input = document.querySelector('[data-testid="package_type_selector_' + n + '--input"]');
  const text = cell ? (cell.innerText || '') : '';
  return {
    n: n,
    label: 'package_type_selector_' + n,
    name: (text.split('\n').find((line) => /^(Small|Medium|Large)$/.test(line.trim())) || '').trim(),
    recommended: text.toLowerCase().indexOf('recommended') !== -1,
    checked: input ? input.checked === true : false,
    present: Boolean(cell && input),
  };
}).filter((cell) => cell.present)
"""

# Colour and size options are role=checkbox DIVs (not inputs) whose selected
# state lives in aria-checked — clicking one can silently fail, so it has to
# be read back.
GRID_OPTIONS_JS = r"""
() => [...document.querySelectorAll('[role="checkbox"]')].map((el) => ({
  id: el.getAttribute('data-testid') || '',
  text: (el.innerText || '').trim(),
  checked: el.getAttribute('aria-checked') === 'true',
})).filter((o) => o.id && o.text)
"""

# What the form holds now. The testids differ by field type (a size can be a
# grid, a condition a list), so each is looked up by several ids.
FORM_VALUE_IDS = {
    "category": ("catalog-select-dropdown-input",),
    "brand": ("brand-select-dropdown-input",),
    "size": ("category-size-single-grid-input", "size-select-dropdown-input"),
    "condition": ("category-condition-single-list-input",
                  "condition-select-dropdown-input"),
    "material": ("category-material-multi-list-input",
                 "material-select-dropdown-input"),
    "price": ("price-input--input",),
    "title": ("title--input",),
    "description": ("description--input",),
}
FORM_VALUES_JS = r"""
(ids) => {
  const out = {};
  for (const [field, candidates] of Object.entries(ids)) {
    out[field] = '';
    for (const id of candidates) {
      const el = document.querySelector('[data-testid="' + id + '"]');
      if (el && (el.value || '').trim()) { out[field] = el.value.trim(); break; }
    }
  }
  return out;
}
"""

# Every option row in the category picker, with its index among the radios.
# A row reads "<leaf> <Department> > … > …" — e.g.
# "Running shoes Men > Shoes > Sports shoes" — so the text carries both the
# leaf and the full path, which is what lets us tell a men's category from the
# women's one sitting next to it.
CATEGORY_ROWS_JS = r"""
() => {
  const rows = [];
  const radios = document.querySelectorAll('[role="radio"]');
  for (let i = 0; i < radios.length; i++) {
    const text = (radios[i].innerText || '').replace(/\s+/g, ' ').trim();
    if (text.indexOf('>') !== -1) rows.push({index: i, text: text});
  }
  return rows;
}
"""

# Has a category been chosen yet? Until one is, Vinted doesn't render the
# brand / size / condition / colour rows at all.
CATEGORY_VALUE_JS = r"""
() => {
  const el = document.querySelector('[data-testid="catalog-select-dropdown-input"]');
  return el ? (el.value || '').trim() : '';
}
"""
UPLOAD_FORM_TRIGGERS = {
    "category": ('[data-testid="catalog-select-dropdown-input"], '
                 'input[placeholder*="category" i], [data-testid*="catalog"] input'),
    "brand": ('[data-testid="brand-select-dropdown-input"], '
              'input[placeholder*="brand" i]'),
    "size": ('[data-testid="size-select-dropdown-input"], '
             'input[placeholder*="size" i]'),
    "condition": ('[data-testid="condition-select-dropdown-input"], '
                  'input[placeholder*="condition" i]'),
    "colour": ('[data-testid="color-select-dropdown-input"], '
               'input[placeholder*="colour" i], input[placeholder*="color" i]'),
    "material": ('[data-testid="material-select-dropdown-input"], '
                 'input[placeholder*="material" i]'),
}


# ---- wardrobe import ----
USER_MENU_BUTTON = (
    '[data-testid="header-avatar"], button[aria-label*="profile" i], '
    '[data-testid="header--user-menu"], '
    'header [class*="avatar"], header img[class*="avatar"]'
)

# Find the LOGGED-IN user's own profile URL. Deliberately scoped so it can never
# pick up a seller from the item feed (a whole-page "first /member/ link" scan
# would): prefer the profile link sitting next to the logout link inside the user
# menu, then fall back to a link in the header/nav only.
FIND_PROFILE_URL_JS = """
() => {
  const idOf = (a) => {
    const h = a.getAttribute('href') || a.href || '';
    const m = h.match(/\\/member\\/(\\d+)(?:[/?#]|$)/);
    return m ? m[1] : '';
  };
  // 1) The user menu holds the "My profile" link right next to "Log out" — climb
  //    from the logout link and take the /member/<id> in the same container.
  const logout = document.querySelector('a[href*="/member/general/logout"]');
  for (let box = logout, i = 0; box && i < 8; box = box.parentElement, i++) {
    for (const a of box.querySelectorAll('a[href*="/member/"]')) {
      const id = idOf(a);
      if (id) return 'https://www.vinted.co.uk/member/' + id;
    }
  }
  // 2) Fallback: a profile link inside the header/nav only — not the feed.
  const header = document.querySelector('header, nav, [class*="header"]');
  if (header) {
    for (const a of header.querySelectorAll('a[href*="/member/"]')) {
      const id = idOf(a);
      if (id) return 'https://www.vinted.co.uk/member/' + id;
    }
  }
  return '';
}
"""

GRID_COUNT_JS = """
() => new Set(
  Array.from(document.querySelectorAll('a[href*="/items/"]'))
    .map(a => (a.href.match(/\\/items\\/(\\d+)/) || [])[1])
    .filter(Boolean)
).size
"""

# Scrape the profile grid: one entry per item id, merging data found across
# the multiple anchors a card usually contains. Deliberately structure-agnostic
# (climbs to the nearest card container) so minor DOM changes don't kill it.
EXTRACT_GRID_JS = """
() => {
  const seen = new Map();
  for (const a of document.querySelectorAll('a[href*="/items/"]')) {
    const m = a.href.match(/\\/items\\/(\\d+)/);
    if (!m) continue;
    const id = m[1];
    let box = a.closest('article, li, [data-testid*="item"]');
    if (!box) { box = a; for (let i = 0; i < 4 && box.parentElement; i++) box = box.parentElement; }
    const img = box.querySelector('img');
    const text = box.innerText || '';
    const title = (a.getAttribute('title') || (img && img.alt) || '').trim();
    // own-wardrobe cards may not render the price as text — the alt-text
    // blob ("..., size: M, £35.00") is the fallback source
    const priceMatch = text.match(/£\\s*([\\d.,]+)/) || title.match(/£\\s*([\\d.,]+)/);
    const sold = /\\bSold\\b/i.test(text);
    // On your OWN wardrobe, hidden items carry a "Hidden" badge/overlay.
    const hidden = /\\bHidden\\b/i.test(text);
    // ...and an unpublished draft carries a "Draft" badge. It has an item id
    // and a card like any other, but nobody can see or buy it, so it must not
    // read as a live listing.
    const draft = /\\bDraft\\b/i.test(text);
    // Newly (re)listed items Vinted is vetting before they go live show a
    // "Check in progress" / "reviewing" badge (rendered DOM, so innerText sees it).
    const in_review = /in progress|reviewing|being checked/i.test(text);
    const prev = seen.get(id) || {};
    seen.set(id, {
      id,
      url: 'https://www.vinted.co.uk/items/' + id,
      title: prev.title || title,
      price: prev.price || (priceMatch ? priceMatch[1] : ''),
      img: prev.img || (img ? (img.currentSrc || img.src) : ''),
      sold: Boolean(prev.sold) || sold,
      hidden: Boolean(prev.hidden) || hidden,
      draft: Boolean(prev.draft) || draft,
      in_review: Boolean(prev.in_review) || in_review,
    });
  }
  return Array.from(seen.values());
}
"""

# Item page details. Primary source: the schema.org Product JSON-LD blob that
# Vinted embeds for SEO — clean title, real price, full description, every
# photo URL. DOM scraping is only the fallback.
ITEM_DETAIL_JS = """
() => {
  const out = {title: '', price: '', description: '', photo_urls: [], brand: '',
               attributes: {}, category_path: '', sold: false, hidden: false,
               in_review: false, status_text: ''};
  // Sold/closed status. Verified against real pages (2026-07-05): the
  // [data-testid="item-status--content"] element is ABSENT on active items and
  // present with text "Sold" on sold ones. textContent (not is_visible) so a
  // hidden SSR container still reads — that visibility trap cost us the
  // category saga.
  const statusEl = document.querySelector('[data-testid="item-status--content"]');
  if (statusEl) {
    out.status_text = (statusEl.textContent || '').trim();
    out.sold = /sold/i.test(out.status_text);
    out.in_progress = /in progress|reserved/i.test(out.status_text);
    out.hidden = /hidden/i.test(out.status_text);
    out.in_review = /in progress|reviewing|being checked/i.test(out.status_text);
  }
  // Real Vinted attribute rows. Verified 2026-07-06 against live pages:
  // textContent (not innerText — '' on hidden SSR nodes), clone + strip the
  // nested menu buttons/icons, then drop the leading label word. Gives the true
  // Vinted values (colour "Multi", material "Cotton") rather than description
  // free-text. Brand stays sourced from JSON-LD/description (the DOM brand is a
  // menu-button whose name sits in a hard-to-isolate sibling).
  const ATTR = [
    ['item-attributes-color', 'colour', 'Colour'],
    ['item-attributes-material', 'material', 'Material'],
    ['item-attributes-size', 'size', 'Size'],
    ['item-attributes-status', 'condition', 'Condition'],
  ];
  for (const [tid, key, label] of ATTR) {
    const el = document.querySelector('[data-testid="' + tid + '"]');
    if (!el) continue;
    const clone = el.cloneNode(true);
    clone.querySelectorAll('button, svg, title').forEach(n => n.remove());
    let t = (clone.textContent || '').replace(/\\s+/g, ' ').trim();
    if (t.toLowerCase().startsWith(label.toLowerCase())) t = t.slice(label.length).trim();
    if (t) out.attributes[key] = t;
  }
  // Category breadcrumb. Vinted streams this into an initially-HIDDEN
  // container (Next.js SSR), so use textContent (innerText is '' on hidden
  // nodes — cost us several debugging rounds). The last crumb links to
  // /brand/ ("<Brand> Print t-shirts") and is not a category level — skip it.
  const crumbLinks = document.querySelectorAll(
    '.breadcrumbs li a, nav[aria-label*="readcrumb"] li a, [data-testid="breadcrumbs"] li a');
  const crumbParts = [];
  for (const a of crumbLinks) {
    if ((a.getAttribute('href') || '').includes('/brand/')) continue;
    const t = (a.textContent || '').trim();
    if (t && t.toLowerCase() !== 'home' && !crumbParts.includes(t)) crumbParts.push(t);
  }
  if (crumbParts.length) out.category_path = crumbParts.join(' > ');
  for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
    let data;
    try { data = JSON.parse(s.textContent); } catch (e) { continue; }
    for (const d of (Array.isArray(data) ? data : [data])) {
      const type = d && d['@type'];
      const isCrumbs = type === 'BreadcrumbList' ||
        (Array.isArray(type) && type.includes('BreadcrumbList'));
      if (isCrumbs) {
        out._crumbs = (d.itemListElement || [])
          .sort((a, b) => (a.position || 0) - (b.position || 0))
          .map(e => e.name || (e.item && e.item.name) || '')
          .filter(Boolean);
        continue;
      }
      const isProduct = type === 'Product' || (Array.isArray(type) && type.includes('Product'));
      if (!isProduct) continue;
      out.title = d.name || out.title;
      out.description = d.description || out.description;
      if (d.image) {
        const imgs = Array.isArray(d.image) ? d.image : [d.image];
        out.photo_urls = imgs.map(i => (typeof i === 'object' ? i.url : i)).filter(Boolean).slice(0, 20);
      }
      if (d.offers) {
        const o = Array.isArray(d.offers) ? d.offers[0] : d.offers;
        if (o && o.price != null) out.price = String(o.price);
      }
      if (d.brand) out.brand = typeof d.brand === 'object' ? (d.brand.name || '') : String(d.brand);
    }
  }
  if (!out.title) {
    const h1 = document.querySelector('h1');
    if (h1) out.title = h1.innerText.trim();
  }
  if (!out.price) {
    const m = (document.body.innerText || '').match(/£\\s*([\\d.,]+)/);
    if (m) out.price = m[1];
  }
  if (!out.description) {
    const el = document.querySelector(
      '[itemprop="description"], [data-testid="item-description"], [data-testid="description"]');
    if (el) out.description = el.innerText.trim();
  }
  // Full photo set. JSON-LD only exposes the PRIMARY image, so gather all
  // full-size (/f800/) vinted.net images from the DOM and keep the batch that
  // belongs to THIS item: its photos all share the same /f800/ trailing
  // filename number (one upload); related-item and avatar images differ.
  {
    // Keep the FULL url incl. the ?s= signature — /f800/ images 404 without it.
    // Dedup on the path (before ?), which differs per photo.
    const f800 = [];
    const seen = {};
    for (const img of document.querySelectorAll('img')) {
      const src = img.currentSrc || img.src || '';
      if (!/vinted\\.net\\/.*\\/f800\\//.test(src)) continue;
      if (img.closest('[class*="avatar"], [data-testid*="avatar"], ' +
                      'a[href*="/member/"]')) continue;
      const base = src.split('?')[0];
      if (seen[base]) continue;
      seen[base] = 1;
      f800.push(src);
    }
    if (f800.length) {
      const numOf = u => (u.match(/\\/f800\\/(\\d+)/) || [])[1] || '';
      const counts = {};
      f800.forEach(u => { const n = numOf(u); counts[n] = (counts[n] || 0) + 1; });
      const best = Object.keys(counts).sort((a, b) => counts[b] - counts[a])[0];
      const grouped = f800.filter(u => numOf(u) === best);
      if (grouped.length > out.photo_urls.length) out.photo_urls = grouped.slice(0, 20);
    }
  }
  if (out._crumbs) {
    const skip = new Set(['home', 'vinted']);
    const parts = out._crumbs.filter(p =>
      !skip.has(p.toLowerCase()) && p !== out.title);
    if (parts.length && !out.category_path) out.category_path = parts.join(' > ');
    delete out._crumbs;
  }
  return out;
}
"""
