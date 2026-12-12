# MECH v3 (Gari Sheba BD): project brief for Claude Code

Car and bike repair marketplace for Dhaka. Three ways to get service: SOS roadside, In-Home, In-Workshop.
Customers book as guests (name + phone, booking code) or with an account. Workshops quote; customers accept;
payment is bKash/Nagad/cash, confirmed by the workshop or admin; the platform keeps a fee (COMMISSION_PCT, default 10).

## Stack and layout (keep it $0 and dependency-light)
- `v3_api.py`: Python stdlib HTTP server + psycopg2, JSON API under `/api/v3`, serves `public/`. Also exposes `handle()` for mounting in another server.
- `schema.sql`: Neon PostgreSQL schema, idempotent, applied on start by `init_db()`.
- `public/customer.html` (served at `/`) and `public/portal.html` (served at `/portal`: workshops + admin). Plain HTML/CSS/JS, one file each, no build step, all API calls go through the `call()` helper.
- `tests/test_api.py`: end-to-end tests on real Postgres. `tests/pages/`: node tests that drive both pages against a fake API (`node tests/pages/test_customer.js`). `.github/workflows/ci.yml` runs them plus a JS syntax check.
- `render.yaml`: Render Blueprint. Deploys automatically after CI passes on `main`.

## Commands
- Run: `DATABASE_URL=... SECRET_KEY=... ADMIN_EMAIL=... ADMIN_PASSWORD=... DEV_OTP=1 python v3_api.py`
- Test: `DATABASE_URL=postgresql://... python -m unittest discover -s tests -v`

## Rules for working autonomously
- Work on `main` in small commits. Run the tests before every push. Never commit secrets (`.env` is ignored).
- Keep the API shapes and the pages in sync: if a response field changes, update both pages and the tests in the same commit.
- Privacy rule that must never break: a workshop sees the customer's phone only after the customer accepts its quote.
- Money and status changes must stay server-side checked (see `ws_quote`, `_confirm_payment`).
- Do not add paid services or heavy dependencies without being asked.

## Status
Done: schema, API, customer app (home page, 4-step booking, GPS pin, tracking, pay, review, accounts, Bangla/English toggle), staff portal (workshop + admin, map link for pinned SOS), CI, Render blueprint.
Next, in order: (1) fix anything the first real run on Neon shows; (2) redesign the UI (owner will say what to change; palette now charcoal #23272d, steel #3f6b8f, orange #c4541f, Archivo + Public Sans);
(3) Bangla for the staff portal and a native-speaker review of `BN` strings in customer.html; (4) SMS or push notifications; (5) admin: refunds, workshop commission reports.
