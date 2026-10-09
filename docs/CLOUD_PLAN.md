# CrossLister — Cloud Hosting Plan

Planning doc (not yet built). Goal: run CrossLister **hosted in the cloud**, reachable
**from anywhere** (phone, out and about, PC off), while keeping the Vinted account safe.

---

## The one hard constraint

Everything can move to the cloud **except the Vinted browser automation**, which needs:

1. A **residential IP** — Vinted flags datacenter/cloud IPs; automating from a cloud
   server is a serious ban risk (the exact thing the current design avoids).
2. A **visible browser** you interact with — the assisted publish opens a real browser
   for you to review and click "Upload".

So Vinted import / relist / delist must run on a machine **at your home**. Everything
else (eBay, data, UI, sale detection) runs in the cloud.

---

## Target architecture

```
   Phone / laptop (anywhere)
            │  https (login)
            ▼
   ┌─────────────────────┐        eBay Sell APIs (all cloud-side)
   │   CLOUD              │───────────────────────────────►
   │   - web app + UI     │
   │   - Postgres (data)  │        object storage (photos)
   │   - photos in R2/S3  │◄──────────────────────────────
   │   - eBay automation  │
   │   - job queue        │
   └─────────┬───────────┘
             │  outbound long-poll / websocket  (companion dials OUT — no inbound,
             ▼                                    so no router/firewall setup at home)
   ┌─────────────────────┐
   │   HOME companion     │   residential IP + headed browser
   │   - Vinted import    │   (main PC when on, OR a ~£40 Pi / old laptop always-on)
   │   - Vinted relist    │
   │   - Vinted delist    │
   │   - Vinted sold-check│
   └─────────────────────┘
```

**"Run from anywhere" falls out for free:** the cloud app has a public HTTPS URL behind a
login, so any device reaches it — no LAN, no router isolation, no Tailscale, no VPN
fights (the whole problem we've been hitting). The home companion **dials out** to the
cloud, so there's nothing to open or forward on your home router.

---

## Component-by-component migration

| Component            | Today (local)                    | Cloud                                              | Effort |
|----------------------|----------------------------------|----------------------------------------------------|--------|
| **Auth**             | none (localhost only)            | **Add login** — mandatory on a public URL          | S–M    |
| **Database**         | SQLite file                      | Managed **Postgres** (Neon/Supabase free tier, or VPS) | M      |
| **Photos**           | local disk `data/photos/`        | **Object storage** (Cloudflare R2 / S3), served via URLs | M      |
| **Web app + UI**     | uvicorn on localhost             | Same FastAPI app on a **VPS or PaaS** (Fly/Render/Railway) | S–M    |
| **eBay automation**  | in-process scheduler             | Cloud worker (same code) — publish/delist/sale-poll/reconcile/promote | S |
| **eBay OAuth**       | tokens in `data/`               | tokens in Postgres/secrets; redirect URI → cloud domain | S      |
| **Vinted tasks**     | in-process Playwright + browser  | **Home companion** dialing the cloud for jobs      | L      |
| **Config/secrets**   | `.env`, `config.yaml`            | host env vars / secrets manager                    | S      |

S = small, M = medium, L = large.

The heavy lift is **Vinted companion split** (L) and getting **Postgres + object storage
+ auth + deploy** wired (several M's). The eBay side barely changes — it's already API.

---

## Vinted companion — the two ways to run it (decision still open)

The companion is a small program on a home machine that logs into the cloud, pulls Vinted
jobs, runs them in a headed browser on your residential IP, and reports back.

- **Option A — cheap always-on device (~£40 Raspberry Pi, or an old laptop).**
  Left plugged in at home; Vinted stays fully automated 24/7; your main PC stays off.
  Best "set and forget", small one-off cost + a few watts.
- **Option B — main PC, on demand.** No extra device. eBay + inventory stay live in the
  cloud the whole time; you turn your PC on only when you want to import/relist/delist.
  Vinted actions happen only while it's on; eBay is unaffected.

Either way the companion reuses the existing `app/platforms/vinted/` code almost verbatim
— the split is mostly "where does it get its job list and where does it report results".

---

## Cost (rough, £/month)

- **VPS** (app + Postgres if self-hosted): ~£4–6/mo (Hetzner/DigitalOcean), or **free
  tiers** to start (Fly.io/Render + Neon Postgres + Cloudflare R2 free).
- **Object storage:** pennies at this scale (R2 free up to 10GB).
- **Domain** (optional, for a nice URL + HTTPS): ~£10/year.
- **Pi** (only if Option A): ~£40 one-off.

Realistic: **£0–6/month** running cost.

---

## Suggested rollout (staged — each stage is usable on its own)

1. **Stage 0 — Auth.** Add a login to the existing app (needed before anything is public).
   Small, and useful even locally.
2. **Stage 1 — Minimal always-on.** Put just **eBay sale-detection + a phone-viewable
   inventory** into a tiny cloud worker reading a hosted DB. Gets you "check stock from my
   phone anywhere" + "eBay sales caught even with PC off", for very little work and **zero
   Vinted risk**. Good first taste of cloud without the full migration.
3. **Stage 2 — Full app in the cloud.** Migrate DB → Postgres, photos → R2, deploy the
   whole UI + eBay automation. Now everything except Vinted is cloud, PC-off.
4. **Stage 3 — Vinted companion.** Split Vinted tasks into the home companion + job queue.
   Pick Option A or B above. Now it's the full hosted product.

You can stop after any stage. **Stage 1 alone** may scratch most of the itch (anywhere
access + always-on eBay) at a fraction of the effort.

---

## Open decisions (for when you're ready)

- Vinted companion: **always-on Pi (A)** vs **PC on demand (B)**.
- Host: **managed PaaS** (easier, Fly/Render) vs **plain VPS** (cheaper, more control).
- How far to go: **Stage 1 only** vs **full Stage 3**.
- Auth: single-user password is enough (it's just you).

---

## Not changing

- The Vinted safety model (residential IP, headed browser, rate caps, stop-on-CAPTCHA)
  is preserved — it just moves to the home companion instead of the local app.
- The eBay behaviour (policies, aspects, promotion, Simple Delivery caveat) is unchanged.
