# MECH v3 (connected): API + customer app + staff portal, $0 on Neon + Render free

One Python service now serves everything from the same address, so the pages call the API without CORS or extra setup:

| URL | What it is |
|---|---|
| `/` | Customer app (book, track, pay, review, account) |
| `/portal` | Staff portal: workshops log in or register here, admins log in here |
| `/api/v3/...` | The API |

Files: `v3_api.py`, `schema.sql`, `requirements.txt`, `public/customer.html`, `public/portal.html`. Keep the `public` folder next to `v3_api.py`.

First run checklist: set the env vars below, open `/portal`, log in with ADMIN_EMAIL / ADMIN_PASSWORD, then register a workshop (second browser or private window), verify the email code (from your email, or the Render logs if SMTP is not set), approve it in the admin Workshops tab, and book from `/` to watch it move through the portals.

## Setup

### 1. Neon (database)
1. Create a free project at neon.tech, copy the connection string (it ends with `?sslmode=require`).
2. Nothing else to do: `init_db()` applies `schema.sql` automatically on start (safe to re-run).
   You can also paste `schema.sql` into Neon's SQL Editor.

### 2. Render (hosting)
Keep MECH 2.0 untouched. Either:
- **Option A (separate service):** new Render Web Service from this folder.
  Build: `pip install -r requirements.txt`   Start: `python v3_api.py`
- **Option B (same service as 2.0):** copy `v3_api.py`, `schema.sql` and `public/` next to your `server.py`, add
  `psycopg2-binary` to requirements, route `/api/v3/*` to `handle(...)` (see the top of `v3_api.py`), and serve
  `public/customer.html` and `public/portal.html` at the paths you prefer.

Environment variables:
| Name | Value |
|---|---|
| DATABASE_URL | Neon connection string |
| SECRET_KEY | long random string (e.g. `python -c "import secrets;print(secrets.token_hex(32))"`) |
| ADMIN_EMAIL / ADMIN_PASSWORD | your admin login (created on first start) |
| SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS, SMTP_FROM | optional, free: Brevo (300 emails/day) or Gmail app password |
| DEV_OTP | `1` only while testing, returns the OTP in the response |

No SMTP set? OTP codes are printed in the Render logs, so registration still works at $0.

### 3. Quick test
```
curl $URL/api/v3/health
curl "$URL/api/v3/services?mode=sos"
curl -X POST $URL/api/v3/bookings -H 'Content-Type: application/json' -d '{
  "name":"Rahim","phone":"01712345678","vehicle_type":"bike","mode":"sos",
  "service_id":2,"address":"Mirpur 10, Dhaka"}'
```

## Endpoints (all under /api/v3)
Public: `GET /services` `GET /workshops?area=&mode=&service_id=` `POST /auth/register` `POST /auth/verify-otp` `POST /auth/login`
Guest or customer: `POST /bookings`, `GET /bookings/track?code=&phone=`,
`POST /bookings/{code}/accept|cancel|pay|review` (body includes `phone`)
Customer: `GET /me/bookings`
Workshop: `GET /workshop/bookings`, `POST /workshop/bookings/{id}/quote|status`, `GET /workshop/payments`, `POST /workshop/payments/{id}/confirm`
Admin: `GET /admin/overview|workshops|bookings|payments`, `POST /admin/workshops/{id}/status`, `POST /admin/payments/{id}/confirm`

## Flow
requested → (workshop quotes) quoted → (customer accepts) accepted → in_progress → completed
Payment: customer submits bKash/Nagad trx ID or cash → workshop or admin confirms → platform fee (default 10%) is recorded.
Customer phone is hidden from workshops until the customer accepts the quote.

## Automation (set up once, then it runs itself)
- **GitHub Actions CI** (`.github/workflows/ci.yml`): every push runs the API tests on a real Postgres and checks the pages parse.
- **Render deploys itself**: connect the repo once with the Blueprint (`render.yaml`); after that every push to `main` redeploys once CI is green.
- **Neon schema** updates itself: `schema.sql` is applied on every start.
- **Keep-alive** (optional): add a repo variable `APP_URL` and `keepalive.yml` pings the free Render service every 10 minutes.
- **`CLAUDE.md`** holds the project brief, so Claude Code can continue the work on its own.
