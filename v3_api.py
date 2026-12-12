"""
MECH v3 API: Python stdlib + psycopg2, Neon PostgreSQL, $0 hosting (Render free).

Two ways to run it:
  1. Standalone:  python v3_api.py            (serves /api/v3/*)
  2. Mounted into your existing server.py, so MECH 2.0 stays untouched:
       from v3_api import handle, init_db
       # in your request handler, for paths starting with /api/v3/:
       status, payload = handle(method, path, query_dict, body_dict, headers, client_ip)

Env vars:
  DATABASE_URL     Neon connection string (must include sslmode=require)
  SECRET_KEY       long random string used to sign login tokens
  ADMIN_EMAIL, ADMIN_PASSWORD   bootstrap admin account (created on start)
  SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS, SMTP_FROM   optional, for OTP emails
                   (free options: Brevo 300/day, Gmail app password)
                   If unset, OTP codes are printed to the server log instead.
  DEV_OTP=1        also return the OTP in the register response (local testing only)
  COMMISSION_PCT   platform fee on confirmed payments, default 10
  ALLOWED_ORIGIN   CORS origin, default *
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import smtplib
import time
from contextlib import contextmanager
from decimal import Decimal
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import psycopg2
import psycopg2.extras
import psycopg2.pool

log = logging.getLogger("mech.v3")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

PREFIX = "/api/v3"
SECRET = os.environ.get("SECRET_KEY", "")
COMMISSION = float(os.environ.get("COMMISSION_PCT", "10")) / 100.0
TOKEN_TTL = 60 * 60 * 24 * 14  # 14 days
MODES = ("sos", "in_home", "in_workshop")
UID = r"[0-9a-fA-F-]{36}"


# ----------------------------------------------------------------- database
_pool = None


def _get_pool():
    global _pool
    if _pool is None:
        _pool = psycopg2.pool.ThreadedConnectionPool(1, 8, os.environ["DATABASE_URL"])
    return _pool


@contextmanager
def db():
    """Yield a dict cursor; commit on success, rollback on error."""
    pool = _get_pool()
    conn = pool.getconn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        pool.putconn(conn)


def init_db():
    """Apply schema.sql and bootstrap the admin user."""
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "schema.sql"), encoding="utf-8") as f:
        sql = f.read()
    with db() as cur:
        cur.execute(sql)
    email, pw = os.environ.get("ADMIN_EMAIL"), os.environ.get("ADMIN_PASSWORD")
    if email and pw:
        with db() as cur:
            cur.execute("SELECT 1 FROM users WHERE email=%s", (email.lower(),))
            if not cur.fetchone():
                cur.execute(
                    "INSERT INTO users (role,name,email,password_hash,email_verified) "
                    "VALUES ('admin','Admin',%s,%s,true)",
                    (email.lower(), hash_password(pw)),
                )
                log.info("admin user created: %s", email)


# ------------------------------------------------------------------ security
def hash_password(pw, salt=None):
    salt = salt or secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1)
    return base64.b64encode(salt).decode() + "$" + base64.b64encode(h).decode()


def check_password(pw, stored):
    try:
        s, _ = stored.split("$")
        return hmac.compare_digest(hash_password(pw, base64.b64decode(s)), stored)
    except Exception:
        return False


def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def make_token(uid, role):
    payload = _b64(json.dumps({"uid": str(uid), "role": role, "exp": int(time.time()) + TOKEN_TTL}).encode())
    sig = _b64(hmac.new(SECRET.encode(), payload.encode(), hashlib.sha256).digest())
    return payload + "." + sig


def read_token(tok):
    try:
        payload, sig = tok.split(".")
        good = _b64(hmac.new(SECRET.encode(), payload.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, good):
            return None
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return data if data["exp"] > time.time() else None
    except Exception:
        return None


_hits = {}


def rate_limit(key, limit, window=300):
    now = time.time()
    arr = [t for t in _hits.get(key, []) if now - t < window]
    if len(arr) >= limit:
        _hits[key] = arr
        raise ApiError(429, "Too many attempts. Please wait a few minutes.")
    arr.append(now)
    _hits[key] = arr


def hash_otp(uid, code):
    return hashlib.sha256(f"{uid}:{code}:{SECRET}".encode()).hexdigest()


def send_otp_email(to, name, code):
    host = os.environ.get("SMTP_HOST")
    if not host:
        log.warning("SMTP not configured. OTP for %s is %s", to, code)
        return
    msg = EmailMessage()
    msg["Subject"] = "Your MECH verification code"
    msg["From"] = os.environ.get("SMTP_FROM", os.environ.get("SMTP_USER", "no-reply@mech.local"))
    msg["To"] = to
    msg.set_content(f"Hi {name},\n\nYour MECH verification code is {code}. It expires in 10 minutes.\n")
    with smtplib.SMTP(host, int(os.environ.get("SMTP_PORT", "587")), timeout=15) as s:
        s.starttls()
        s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"])
        s.send_message(msg)


# ------------------------------------------------------------------- helpers
class ApiError(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message


def need(body, *keys):
    miss = [k for k in keys if body.get(k) in (None, "")]
    if miss:
        raise ApiError(400, "Missing: " + ", ".join(miss))


def clean(v, n=300):
    return (v or "").strip()[:n]


def num(v, name):
    try:
        return float(v)
    except (TypeError, ValueError):
        raise ApiError(400, f"{name} must be a number")


def valid_phone(p):
    return bool(re.fullmatch(r"(\+?88)?01[3-9]\d{8}", re.sub(r"[\s-]", "", p or "")))


def norm_phone(p):
    d = re.sub(r"[\s-]", "", p or "")
    return d[-11:] if len(d) >= 11 else d


def new_code():
    return "MB-" + "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(6))


def my_workshop(cur, user):
    cur.execute("SELECT * FROM workshops WHERE owner_id=%s", (user["uid"],))
    w = cur.fetchone()
    if not w:
        raise ApiError(404, "Workshop profile not found")
    return w


def log_event(cur, booking_id, status, note=None):
    cur.execute("INSERT INTO booking_events (booking_id,status,note) VALUES (%s,%s,%s)", (booking_id, status, note))
    cur.execute("UPDATE bookings SET updated_at=now() WHERE id=%s", (booking_id,))


def booking_by_code(cur, code, phone):
    cur.execute("SELECT * FROM bookings WHERE code=%s", (clean(code, 20).upper(),))
    b = cur.fetchone()
    if not b or norm_phone(b["guest_phone"]) != norm_phone(phone):
        raise ApiError(404, "Booking not found. Check the code and phone number.")
    return b


# ------------------------------------------------------------------ handlers
def health(ctx):
    with db() as cur:
        cur.execute("SELECT 1 AS ok")
    return 200, {"ok": True}


def list_services(ctx):
    q = ctx["query"]
    sql, args = "SELECT id,name,category,vehicle,sos_ok,base_price FROM services WHERE active", []
    if q.get("vehicle") in ("car", "bike"):
        sql += " AND vehicle IN ('both',%s)"
        args.append(q["vehicle"])
    if q.get("mode") == "sos":
        sql += " AND sos_ok"
    with db() as cur:
        cur.execute(sql + " ORDER BY category,name", args)
        return 200, {"services": cur.fetchall()}


def list_workshops(ctx):
    q = ctx["query"]
    sql = ("SELECT id,name,area,address,lat,lng,modes,service_ids,rating,rating_count "
           "FROM workshops WHERE status='approved'")
    args = []
    if q.get("area"):
        sql += " AND area ILIKE %s"
        args.append("%" + q["area"] + "%")
    if q.get("mode") in MODES:
        sql += " AND %s = ANY(modes)"
        args.append(q["mode"])
    if q.get("service_id"):
        sql += " AND %s = ANY(service_ids)"
        args.append(int(q["service_id"]))
    with db() as cur:
        cur.execute(sql + " ORDER BY rating DESC, rating_count DESC LIMIT 50", args)
        return 200, {"workshops": cur.fetchall()}


def register(ctx):
    b = ctx["body"]
    need(b, "name", "email", "password")
    email = clean(b["email"], 120).lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise ApiError(400, "Invalid email")
    if len(b["password"]) < 8:
        raise ApiError(400, "Password must be at least 8 characters")
    phone = clean(b.get("phone"), 20)
    if phone and not valid_phone(phone):
        raise ApiError(400, "Invalid Bangladesh phone number")
    role = b.get("role", "customer")
    if role not in ("customer", "workshop"):
        raise ApiError(400, "Invalid role")
    rate_limit("reg:" + ctx["ip"], 10)
    code = f"{secrets.randbelow(10 ** 6):06d}"
    with db() as cur:
        cur.execute("SELECT id,email_verified FROM users WHERE email=%s", (email,))
        existing = cur.fetchone()
        if existing and existing["email_verified"]:
            raise ApiError(409, "Email already registered")
        if existing:  # unverified: let them restart
            cur.execute("DELETE FROM users WHERE id=%s", (existing["id"],))
        cur.execute(
            "INSERT INTO users (role,name,email,phone,password_hash) VALUES (%s,%s,%s,%s,%s) RETURNING id",
            (role, clean(b["name"], 80), email, phone or None, hash_password(b["password"])),
        )
        uid = cur.fetchone()["id"]
        if role == "workshop":
            need(b, "workshop_name", "area", "address")
            modes = [m for m in b.get("modes", ["in_workshop"]) if m in MODES] or ["in_workshop"]
            sids = [int(s) for s in b.get("service_ids", [])][:40]
            cur.execute(
                "INSERT INTO workshops (owner_id,name,area,address,lat,lng,modes,service_ids) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (uid, clean(b["workshop_name"], 100), clean(b["area"], 60), clean(b["address"], 200),
                 b.get("lat"), b.get("lng"), modes, sids),
            )
        cur.execute(
            "INSERT INTO email_otps (user_id,code_hash,expires_at) VALUES (%s,%s,now()+interval '10 minutes')",
            (uid, hash_otp(uid, code)),
        )
    try:
        send_otp_email(email, clean(b["name"], 80), code)
    except Exception:
        log.exception("OTP email failed")
    out = {"message": "Verification code sent. Check your email."}
    if os.environ.get("DEV_OTP") == "1":
        out["dev_otp"] = code
    return 201, out


def verify_otp(ctx):
    b = ctx["body"]
    need(b, "email", "code")
    email = clean(b["email"], 120).lower()
    rate_limit("otp:" + email, 8)
    with db() as cur:
        cur.execute("SELECT id,role,name,phone FROM users WHERE email=%s", (email,))
        u = cur.fetchone()
        if not u:
            raise ApiError(400, "Invalid code")
        cur.execute("SELECT * FROM email_otps WHERE user_id=%s AND NOT used ORDER BY id DESC LIMIT 1", (u["id"],))
        o = cur.fetchone()
        if not o or o["attempts"] >= 5:
            raise ApiError(400, "Code expired. Please register again.")
        cur.execute("SELECT now() > %s AS expired", (o["expires_at"],))
        if cur.fetchone()["expired"]:
            raise ApiError(400, "Code expired. Please register again.")
        if not hmac.compare_digest(o["code_hash"], hash_otp(u["id"], clean(str(b["code"]), 10))):
            cur.execute("UPDATE email_otps SET attempts=attempts+1 WHERE id=%s", (o["id"],))
            cur.connection.commit()
            raise ApiError(400, "Invalid code")
        cur.execute("UPDATE email_otps SET used=true WHERE id=%s", (o["id"],))
        cur.execute("UPDATE users SET email_verified=true WHERE id=%s", (u["id"],))
    return 200, {"token": make_token(u["id"], u["role"]), "role": u["role"], "name": u["name"], "phone": u["phone"]}


def login(ctx):
    b = ctx["body"]
    need(b, "email", "password")
    email = clean(b["email"], 120).lower()
    rate_limit("login:" + ctx["ip"] + email, 8)
    with db() as cur:
        cur.execute("SELECT * FROM users WHERE email=%s", (email,))
        u = cur.fetchone()
    if not u or not check_password(b["password"], u["password_hash"]):
        raise ApiError(401, "Wrong email or password")
    if not u["email_verified"]:
        raise ApiError(403, "Email not verified")
    return 200, {"token": make_token(u["id"], u["role"]), "role": u["role"], "name": u["name"], "phone": u["phone"]}


def create_booking(ctx):
    b, user = ctx["body"], ctx["user"]
    need(b, "vehicle_type", "mode", "service_id")
    if b["vehicle_type"] not in ("car", "bike") or b["mode"] not in MODES:
        raise ApiError(400, "Invalid vehicle_type or mode")
    name, phone = clean(b.get("name"), 80), clean(b.get("phone"), 20)
    with db() as cur:
        if user and user["role"] == "customer":
            cur.execute("SELECT name,phone FROM users WHERE id=%s", (user["uid"],))
            u = cur.fetchone()
            name, phone = name or u["name"], phone or (u["phone"] or "")
        if not name or not valid_phone(phone):
            raise ApiError(400, "A name and a valid Bangladesh phone number are required")
        rate_limit("book:" + ctx["ip"], 15, 3600)
        cur.execute("SELECT id,sos_ok FROM services WHERE id=%s AND active", (b["service_id"],))
        svc = cur.fetchone()
        if not svc:
            raise ApiError(400, "Unknown service")
        if b["mode"] == "sos" and not svc["sos_ok"]:
            raise ApiError(400, "That service is not available as SOS")
        ws_id = b.get("workshop_id") or None
        if b["mode"] == "in_workshop" and not ws_id:
            raise ApiError(400, "Choose a workshop for In-Workshop bookings")
        if b["mode"] != "in_workshop" and not clean(b.get("address")) and b.get("lat") is None:
            raise ApiError(400, "Location or address is required")
        if ws_id:
            cur.execute("SELECT 1 FROM workshops WHERE id=%s AND status='approved' AND %s = ANY(modes)", (ws_id, b["mode"]))
            if not cur.fetchone():
                raise ApiError(400, "That workshop is not available for this service type")
        for _ in range(5):
            code = new_code()
            cur.execute("SELECT 1 FROM bookings WHERE code=%s", (code,))
            if not cur.fetchone():
                break
        cur.execute(
            "INSERT INTO bookings (code,customer_id,guest_name,guest_phone,vehicle_type,vehicle_model,mode,"
            "service_id,description,address,lat,lng,workshop_id,scheduled_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id,code",
            (code, user["uid"] if user and user["role"] == "customer" else None, name, norm_phone(phone),
             b["vehicle_type"], clean(b.get("vehicle_model"), 80), b["mode"], svc["id"],
             clean(b.get("description"), 600), clean(b.get("address"), 250), b.get("lat"), b.get("lng"),
             ws_id, b.get("scheduled_at") or None),
        )
        row = cur.fetchone()
        log_event(cur, row["id"], "requested")
    return 201, {"code": row["code"], "status": "requested",
                 "message": "Request sent. Keep your booking code and phone number to track it."}


def track(ctx):
    q = ctx["query"]
    with db() as cur:
        b = booking_by_code(cur, q.get("code"), q.get("phone"))
        return 200, full_booking(cur, b, show_workshop_phone=True)


def full_booking(cur, b, show_workshop_phone=False):
    cur.execute("SELECT name FROM services WHERE id=%s", (b["service_id"],))
    s = cur.fetchone()
    w = None
    if b["workshop_id"]:
        cur.execute("SELECT w.name,w.area,w.address,u.phone FROM workshops w JOIN users u ON u.id=w.owner_id WHERE w.id=%s",
                    (b["workshop_id"],))
        w = cur.fetchone()
        if w and not (show_workshop_phone and b["status"] in ("accepted", "in_progress", "completed")):
            w.pop("phone", None)
    cur.execute("SELECT status,note,created_at FROM booking_events WHERE booking_id=%s ORDER BY id", (b["id"],))
    ev = cur.fetchall()
    cur.execute("SELECT id,method,trx_id,amount,status,created_at FROM payments WHERE booking_id=%s ORDER BY created_at", (b["id"],))
    pay = cur.fetchall()
    out = {k: b[k] for k in ("id", "code", "vehicle_type", "vehicle_model", "mode", "description", "address",
                             "status", "quoted_price", "eta_minutes", "workshop_note", "scheduled_at", "created_at")}
    cur.execute("SELECT 1 FROM reviews WHERE booking_id=%s", (b["id"],))
    out.update(service=s["name"] if s else None, workshop=w, events=ev, payments=pay,
               phone=b["guest_phone"], reviewed=bool(cur.fetchone()))
    return out


def my_bookings(ctx):
    with db() as cur:
        cur.execute("SELECT * FROM bookings WHERE customer_id=%s ORDER BY created_at DESC LIMIT 50", (ctx["user"]["uid"],))
        return 200, {"bookings": [full_booking(cur, b, True) for b in cur.fetchall()]}


def customer_accept(ctx):
    b = ctx["body"]
    need(b, "phone")
    with db() as cur:
        bk = booking_by_code(cur, ctx["params"]["code"], b["phone"])
        if bk["status"] != "quoted":
            raise ApiError(409, "There is no quote to accept yet")
        cur.execute("UPDATE bookings SET status='accepted' WHERE id=%s", (bk["id"],))
        log_event(cur, bk["id"], "accepted", "Customer accepted the quote")
    return 200, {"status": "accepted"}


def customer_cancel(ctx):
    b = ctx["body"]
    need(b, "phone")
    with db() as cur:
        bk = booking_by_code(cur, ctx["params"]["code"], b["phone"])
        if bk["status"] in ("in_progress", "completed", "cancelled"):
            raise ApiError(409, "This booking can no longer be cancelled")
        cur.execute("UPDATE bookings SET status='cancelled' WHERE id=%s", (bk["id"],))
        log_event(cur, bk["id"], "cancelled", clean(b.get("reason"), 200) or "Cancelled by customer")
    return 200, {"status": "cancelled"}


def customer_pay(ctx):
    b = ctx["body"]
    need(b, "phone", "method")
    if b["method"] not in ("bkash", "nagad", "cash"):
        raise ApiError(400, "Invalid payment method")
    if b["method"] != "cash" and not clean(b.get("trx_id"), 40):
        raise ApiError(400, "Enter the transaction ID from bKash/Nagad")
    with db() as cur:
        bk = booking_by_code(cur, ctx["params"]["code"], b["phone"])
        if bk["status"] not in ("accepted", "in_progress", "completed") or not bk["quoted_price"]:
            raise ApiError(409, "Payment opens after you accept a quote")
        cur.execute("SELECT 1 FROM payments WHERE booking_id=%s AND status IN ('pending','confirmed')", (bk["id"],))
        if cur.fetchone():
            raise ApiError(409, "A payment is already recorded for this booking")
        cur.execute("INSERT INTO payments (booking_id,method,trx_id,amount) VALUES (%s,%s,%s,%s) RETURNING id",
                    (bk["id"], b["method"], clean(b.get("trx_id"), 40) or None, bk["quoted_price"]))
        pid = cur.fetchone()["id"]
        log_event(cur, bk["id"], bk["status"], f"Payment submitted via {b['method']}")
    return 201, {"payment_id": pid, "status": "pending"}


def customer_review(ctx):
    b = ctx["body"]
    need(b, "phone", "rating")
    rating = int(b["rating"])
    if not 1 <= rating <= 5:
        raise ApiError(400, "Rating must be 1 to 5")
    with db() as cur:
        bk = booking_by_code(cur, ctx["params"]["code"], b["phone"])
        if bk["status"] != "completed" or not bk["workshop_id"]:
            raise ApiError(409, "You can review after the job is completed")
        cur.execute("INSERT INTO reviews (booking_id,workshop_id,rating,comment) VALUES (%s,%s,%s,%s) "
                    "ON CONFLICT (booking_id) DO NOTHING RETURNING id",
                    (bk["id"], bk["workshop_id"], rating, clean(b.get("comment"), 500)))
        if not cur.fetchone():
            raise ApiError(409, "Already reviewed")
        cur.execute("UPDATE workshops SET rating=sub.a, rating_count=sub.c FROM "
                    "(SELECT ROUND(AVG(rating)::numeric,2) a, COUNT(*) c FROM reviews WHERE workshop_id=%s) sub "
                    "WHERE id=%s", (bk["workshop_id"], bk["workshop_id"]))
    return 201, {"message": "Thanks for your review"}


# ---- workshop portal
def ws_bookings(ctx):
    with db() as cur:
        w = my_workshop(cur, ctx["user"])
        cur.execute(
            "SELECT b.*, s.name AS service_name FROM bookings b LEFT JOIN services s ON s.id=b.service_id "
            "WHERE b.workshop_id=%s OR (b.workshop_id IS NULL AND b.status='requested' AND b.mode = ANY(%s)) "
            "ORDER BY b.created_at DESC LIMIT 100", (w["id"], w["modes"]))
        rows = cur.fetchall()
    for r in rows:  # customer phone stays hidden until the customer accepts the quote
        mine = r["workshop_id"] == w["id"] and r["status"] in ("accepted", "in_progress", "completed")
        if not mine:
            r["guest_phone"] = None
    return 200, {"workshop": {k: w[k] for k in ("id", "name", "area", "status", "rating", "rating_count", "modes")},
                 "bookings": rows}


def ws_quote(ctx):
    b = ctx["body"]
    need(b, "price")
    price = num(b["price"], "price")
    if not 0 < price < 1_000_000:
        raise ApiError(400, "Price out of range")
    with db() as cur:
        w = my_workshop(cur, ctx["user"])
        if w["status"] != "approved":
            raise ApiError(403, "Your workshop is awaiting admin approval")
        cur.execute(
            "UPDATE bookings SET workshop_id=%s,status='quoted',quoted_price=%s,eta_minutes=%s,workshop_note=%s "
            "WHERE id=%s AND status IN ('requested','quoted') AND (workshop_id IS NULL OR workshop_id=%s) RETURNING id",
            (w["id"], price, b.get("eta_minutes"), clean(b.get("note"), 300), ctx["params"]["id"], w["id"]))
        r = cur.fetchone()
        if not r:
            raise ApiError(409, "Another workshop already took this request, or it is no longer open")
        log_event(cur, r["id"], "quoted", f"Quote: BDT {price:g}")
    return 200, {"status": "quoted"}


def ws_status(ctx):
    b = ctx["body"]
    need(b, "status")
    flow = {"in_progress": "accepted", "completed": "in_progress"}
    if b["status"] not in flow:
        raise ApiError(400, "Status must be in_progress or completed")
    with db() as cur:
        w = my_workshop(cur, ctx["user"])
        cur.execute("UPDATE bookings SET status=%s WHERE id=%s AND workshop_id=%s AND status=%s RETURNING id",
                    (b["status"], ctx["params"]["id"], w["id"], flow[b["status"]]))
        r = cur.fetchone()
        if not r:
            raise ApiError(409, "Invalid status change")
        log_event(cur, r["id"], b["status"])
    return 200, {"status": b["status"]}


def ws_payments(ctx):
    with db() as cur:
        w = my_workshop(cur, ctx["user"])
        cur.execute("SELECT p.id,p.method,p.trx_id,p.amount,p.platform_fee,p.status,p.created_at,b.code "
                    "FROM payments p JOIN bookings b ON b.id=p.booking_id WHERE b.workshop_id=%s "
                    "ORDER BY p.created_at DESC LIMIT 100", (w["id"],))
        return 200, {"payments": cur.fetchall()}


def _confirm_payment(ctx, workshop_id=None):
    reject = ctx["body"].get("reject") is True
    with db() as cur:
        cur.execute("SELECT p.*, b.workshop_id, b.id AS bid FROM payments p JOIN bookings b ON b.id=p.booking_id "
                    "WHERE p.id=%s FOR UPDATE OF p", (ctx["params"]["id"],))
        p = cur.fetchone()
        if not p or (workshop_id and p["workshop_id"] != workshop_id):
            raise ApiError(404, "Payment not found")
        if p["status"] != "pending":
            raise ApiError(409, "Payment already processed")
        fee = 0 if reject else round(float(p["amount"]) * COMMISSION, 2)
        cur.execute("UPDATE payments SET status=%s, platform_fee=%s, confirmed_by=%s, confirmed_at=now() WHERE id=%s",
                    ("rejected" if reject else "confirmed", fee, ctx["user"]["uid"], p["id"]))
        log_event(cur, p["bid"], "payment_" + ("rejected" if reject else "confirmed"))
    return 200, {"status": "rejected" if reject else "confirmed"}


def ws_confirm_payment(ctx):
    with db() as cur:
        w = my_workshop(cur, ctx["user"])
    return _confirm_payment(ctx, w["id"])


# ---- admin portal
def admin_overview(ctx):
    with db() as cur:
        cur.execute("SELECT status, COUNT(*) n FROM bookings GROUP BY status")
        bk = {r["status"]: r["n"] for r in cur.fetchall()}
        cur.execute("SELECT status, COUNT(*) n FROM workshops GROUP BY status")
        ws = {r["status"]: r["n"] for r in cur.fetchall()}
        cur.execute("SELECT COALESCE(SUM(amount),0) gmv, COALESCE(SUM(platform_fee),0) fees "
                    "FROM payments WHERE status='confirmed'")
        money = cur.fetchone()
    return 200, {"bookings": bk, "workshops": ws, **money}


def admin_workshops(ctx):
    st = ctx["query"].get("status")
    with db() as cur:
        cur.execute("SELECT w.*, u.name AS owner_name, u.email, u.phone FROM workshops w JOIN users u ON u.id=w.owner_id "
                    "WHERE (%s IS NULL OR w.status=%s) ORDER BY w.created_at DESC LIMIT 200", (st, st))
        return 200, {"workshops": cur.fetchall()}


def admin_workshop_status(ctx):
    st = ctx["body"].get("status")
    if st not in ("approved", "suspended", "pending"):
        raise ApiError(400, "Invalid status")
    with db() as cur:
        cur.execute("UPDATE workshops SET status=%s WHERE id=%s RETURNING id", (st, ctx["params"]["id"]))
        if not cur.fetchone():
            raise ApiError(404, "Workshop not found")
    return 200, {"status": st}


def admin_bookings(ctx):
    with db() as cur:
        cur.execute("SELECT b.*, w.name AS workshop_name, s.name AS service_name FROM bookings b "
                    "LEFT JOIN workshops w ON w.id=b.workshop_id LEFT JOIN services s ON s.id=b.service_id "
                    "ORDER BY b.created_at DESC LIMIT 200")
        return 200, {"bookings": cur.fetchall()}


def admin_payments(ctx):
    with db() as cur:
        cur.execute("SELECT p.*, b.code FROM payments p JOIN bookings b ON b.id=p.booking_id "
                    "ORDER BY p.created_at DESC LIMIT 200")
        return 200, {"payments": cur.fetchall()}


def admin_confirm_payment(ctx):
    return _confirm_payment(ctx)


# -------------------------------------------------------------------- router
# (method, regex, handler, required role: None = public, "any" = optional login, or a role)
ROUTES = [
    ("GET", r"/health", health, None),
    ("GET", r"/services", list_services, None),
    ("GET", r"/workshops", list_workshops, None),
    ("POST", r"/auth/register", register, None),
    ("POST", r"/auth/verify-otp", verify_otp, None),
    ("POST", r"/auth/login", login, None),
    ("POST", r"/bookings", create_booking, "any"),
    ("GET", r"/bookings/track", track, None),
    ("GET", r"/me/bookings", my_bookings, "customer"),
    ("POST", r"/bookings/(?P<code>[A-Za-z0-9-]+)/accept", customer_accept, None),
    ("POST", r"/bookings/(?P<code>[A-Za-z0-9-]+)/cancel", customer_cancel, None),
    ("POST", r"/bookings/(?P<code>[A-Za-z0-9-]+)/pay", customer_pay, None),
    ("POST", r"/bookings/(?P<code>[A-Za-z0-9-]+)/review", customer_review, None),
    ("GET", r"/workshop/bookings", ws_bookings, "workshop"),
    ("POST", rf"/workshop/bookings/(?P<id>{UID})/quote", ws_quote, "workshop"),
    ("POST", rf"/workshop/bookings/(?P<id>{UID})/status", ws_status, "workshop"),
    ("GET", r"/workshop/payments", ws_payments, "workshop"),
    ("POST", rf"/workshop/payments/(?P<id>{UID})/confirm", ws_confirm_payment, "workshop"),
    ("GET", r"/admin/overview", admin_overview, "admin"),
    ("GET", r"/admin/workshops", admin_workshops, "admin"),
    ("POST", rf"/admin/workshops/(?P<id>{UID})/status", admin_workshop_status, "admin"),
    ("GET", r"/admin/bookings", admin_bookings, "admin"),
    ("GET", r"/admin/payments", admin_payments, "admin"),
    ("POST", rf"/admin/payments/(?P<id>{UID})/confirm", admin_confirm_payment, "admin"),
]
_compiled = [(m, re.compile("^" + p + "$"), h, r) for m, p, h, r in ROUTES]


def handle(method, path, query=None, body=None, headers=None, ip="-"):
    """Framework-agnostic entry point. Returns (status_code, json_payload)."""
    if not SECRET or len(SECRET) < 16:
        return 500, {"error": "SECRET_KEY is not configured"}
    headers = {k.lower(): v for k, v in (headers or {}).items()}
    if path.startswith(PREFIX):
        path = path[len(PREFIX):]
    path = path.rstrip("/") or "/"
    allowed = False
    for m, rx, fn, role in _compiled:
        match = rx.match(path)
        if not match:
            continue
        allowed = True
        if m != method:
            continue
        user = None
        auth = headers.get("authorization", "")
        if auth.startswith("Bearer "):
            user = read_token(auth[7:])
        try:
            if role not in (None, "any") and (not user or user["role"] != role):
                raise ApiError(401 if not user else 403, "Not allowed")
            q = {k: (v[0] if isinstance(v, list) else v) for k, v in (query or {}).items()}
            return fn({"params": match.groupdict(), "query": q, "body": body or {}, "user": user, "ip": ip})
        except ApiError as e:
            return e.status, {"error": e.message}
        except (psycopg2.Error, ValueError) as e:
            log.exception("request failed")
            return (400, {"error": "Invalid input"}) if isinstance(e, (ValueError, psycopg2.DataError)) else (500, {"error": "Database error"})
        except Exception:
            log.exception("unhandled")
            return 500, {"error": "Server error"}
    return (405, {"error": "Method not allowed"}) if allowed else (404, {"error": "Not found"})


# ---------------------------------------------------------- standalone server
def _json_default(o):
    if hasattr(o, "isoformat"):
        return o.isoformat()
    if isinstance(o, Decimal):
        return float(o)
    return str(o)


PUBLIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "public")
PAGES = {"/": "customer.html", "/portal": "portal.html"}
MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml",
        ".png": "image/png", ".ico": "image/x-icon", ".json": "application/json"}


class Handler(BaseHTTPRequestHandler):
    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", os.environ.get("ALLOWED_ORIGIN", "*"))
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def _static(self, path):
        name = PAGES.get(path.rstrip("/") or "/") or path.lstrip("/")
        full = os.path.realpath(os.path.join(PUBLIC, name))
        if not full.startswith(PUBLIC + os.sep) or not os.path.isfile(full):
            return self._send(404, {"error": "Not found"})
        with open(full, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", MIME.get(os.path.splitext(full)[1], "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def _run(self, method):
        u = urlparse(self.path)
        if method == "GET" and not u.path.startswith(PREFIX):
            return self._static(u.path)
        body = {}
        if method == "POST":
            n = int(self.headers.get("Content-Length") or 0)
            if n > 65536:
                return self._send(413, {"error": "Body too large"})
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return self._send(400, {"error": "Invalid JSON"})
        ip = (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[0].strip()
        status, payload = handle(method, u.path, parse_qs(u.query), body, dict(self.headers), ip)
        self._send(status, payload)

    def _send(self, status, payload):
        data = json.dumps(payload, default=_json_default).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self._cors()
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._run("GET")

    def do_POST(self):
        self._run("POST")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def log_message(self, fmt, *args):
        log.info("%s %s", self.address_string(), fmt % args)


if __name__ == "__main__":
    init_db()
    port = int(os.environ.get("PORT", "8000"))
    log.info("MECH v3 API on :%s", port)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
