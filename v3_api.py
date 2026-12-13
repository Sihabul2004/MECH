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
import math
import threading
import json
import logging
import os
import re
import secrets
import smtplib
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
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
MODE_LABEL = {"sos": "SOS roadside", "in_home": "In-Home", "in_workshop": "In-Workshop"}
SOS_RADIUS_KM = 25
UID = r"[0-9a-fA-F-]{36}"


# ----------------------------------------------------------------- database
_pool = None


def _get_pool():
    global _pool
    if _pool is None:
        # keepalives + connect_timeout help with Neon, which drops idle connections when its compute sleeps
        _pool = psycopg2.pool.ThreadedConnectionPool(
            1, 8, os.environ["DATABASE_URL"], connect_timeout=15,
            keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=3)
    return _pool


def _checkout():
    """Get a live connection; silently replace any that the server closed while idle."""
    pool = _get_pool()
    for attempt in range(4):
        conn = pool.getconn()
        try:
            if conn.closed:
                raise psycopg2.OperationalError("closed")
            with conn.cursor() as c:
                c.execute("SELECT 1")
            conn.rollback()
            return pool, conn
        except (psycopg2.OperationalError, psycopg2.InterfaceError):
            pool.putconn(conn, close=True)
            if attempt == 3:
                raise
    raise psycopg2.OperationalError("no database connection")


@contextmanager
def db():
    """Yield a dict cursor; commit on success, rollback on error."""
    pool, conn = _checkout()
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


def send_email(to, subject, text):
    host = os.environ.get("SMTP_HOST")
    if not host:
        log.warning("SMTP not configured. Email to %s | %s | %s", to, subject, text.replace("\n", " ")[:240])
        return
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ.get("SMTP_FROM", os.environ.get("SMTP_USER", "no-reply@mech.local"))
    msg["To"] = to
    msg.set_content(text)
    with smtplib.SMTP(host, int(os.environ.get("SMTP_PORT", "587")), timeout=15) as srv:
        srv.starttls()
        srv.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"])
        srv.send_message(msg)


def notify(to, subject, text):
    """Fire-and-forget email so a slow mail server never slows a request."""
    if not to:
        return

    def run():
        try:
            send_email(to, subject, text)
        except Exception:
            log.exception("notification email failed")
    threading.Thread(target=run, daemon=True).start()


def send_otp_email(to, name, code, purpose="verify"):
    what = "reset your MECH password" if purpose == "reset" else "verify your MECH account"
    send_email(to, "Your MECH code: " + code,
               f"Hi {name},\n\nUse this code to {what}: {code}\nIt expires in 10 minutes. If this was not you, ignore this email.\n")


def issue_otp(cur, uid, purpose):
    code = f"{secrets.randbelow(10 ** 6):06d}"
    cur.execute("UPDATE email_otps SET used=true WHERE user_id=%s AND purpose=%s AND NOT used", (uid, purpose))
    cur.execute("INSERT INTO email_otps (user_id,code_hash,purpose,expires_at) "
                "VALUES (%s,%s,%s,now()+interval '10 minutes')", (uid, hash_otp(uid, code), purpose))
    return code


def check_otp(cur, uid, code, purpose):
    cur.execute("SELECT * FROM email_otps WHERE user_id=%s AND purpose=%s AND NOT used "
                "ORDER BY id DESC LIMIT 1 FOR UPDATE", (uid, purpose))
    o = cur.fetchone()
    if not o or o["attempts"] >= 5:
        raise ApiError(400, "Code expired. Request a new one.")
    cur.execute("SELECT now() > %s AS expired", (o["expires_at"],))
    if cur.fetchone()["expired"]:
        raise ApiError(400, "Code expired. Request a new one.")
    if not hmac.compare_digest(o["code_hash"], hash_otp(uid, clean(str(code), 10))):
        cur.execute("UPDATE email_otps SET attempts=attempts+1 WHERE id=%s", (o["id"],))
        cur.connection.commit()
        raise ApiError(400, "Invalid code")
    cur.execute("UPDATE email_otps SET used=true WHERE id=%s", (o["id"],))


# ------------------------------------------------------------------- helpers
class ApiError(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message


def coords(b):
    lat, lng = b.get("lat"), b.get("lng")
    if lat in (None, "") or lng in (None, ""):
        return None, None
    lat, lng = num(lat, "lat"), num(lng, "lng")
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        raise ApiError(400, "Invalid location")
    return lat, lng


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


def haversine(lat1, lng1, lat2, lng2):
    if None in (lat1, lng1, lat2, lng2):
        return None
    p1, p2 = math.radians(lat1), math.radians(lat2)
    h = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lng2 - lng1) / 2) ** 2
    return round(12742 * math.asin(math.sqrt(h)), 1)


def parse_when(v):
    if not v:
        return None
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        raise ApiError(400, "Invalid date and time")
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone(timedelta(hours=6)))  # Dhaka
    now = datetime.now(timezone.utc)
    if d < now - timedelta(minutes=5) or d > now + timedelta(days=60):
        raise ApiError(400, "Choose a time within the next 60 days")
    return d


def expire_stale(cur):
    """Open requests nobody answered are closed: SOS after 3 hours, others after 3 days."""
    cur.execute("UPDATE bookings SET status='cancelled', updated_at=now() WHERE status IN ('requested','quoted') AND "
                "((mode='sos' AND created_at < now() - interval '3 hours') OR created_at < now() - interval '3 days') RETURNING id")
    for r in cur.fetchall():
        cur.execute("INSERT INTO booking_events (booking_id,status,note) VALUES (%s,'cancelled','Closed automatically: no one confirmed in time')", (r["id"],))


def booking_by_code(cur, code, phone):
    expire_stale(cur)
    cur.execute("SELECT * FROM bookings WHERE code=%s", (clean(code, 20).upper(),))
    b = cur.fetchone()
    if not b or norm_phone(b["guest_phone"]) != norm_phone(phone):
        raise ApiError(404, "Booking not found. Check the code and phone number.")
    return b


def notify_workshops(code, mode, service, lat, lng, place):
    try:
        with db() as cur:
            cur.execute("SELECT w.lat,w.lng,u.email FROM workshops w JOIN users u ON u.id=w.owner_id "
                        "WHERE w.status='approved' AND w.available AND %s = ANY(w.modes)", (mode,))
            rows = cur.fetchall()
    except Exception:
        log.exception("could not look up workshops to notify")
        return
    sent = 0
    for r in rows:
        d = haversine(lat, lng, r["lat"], r["lng"])
        if mode == "sos" and d is not None and d > SOS_RADIUS_KM:
            continue
        notify(r["email"], f"New {MODE_LABEL[mode]} request: {service}",
               f"A customer needs {service} ({MODE_LABEL[mode]}){' near ' + place if place else ''}"
               f"{f', about {d} km from you' if d is not None else ''}.\nOpen the MECH staff portal to send a quote.\n")
        sent += 1
        if sent >= 15:
            break


# ------------------------------------------------------------------ handlers
def config(ctx):
    return 200, {"support_email": os.environ.get("SUPPORT_EMAIL", ""), "commission_pct": round(COMMISSION * 100, 2) % 1 and round(COMMISSION * 100, 2) or int(round(COMMISSION * 100))}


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
           "FROM workshops WHERE status='approved' AND available")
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
            sids = [int(x) for x in b.get("service_ids", [])][:40]
            lat, lng = coords(b)
            cur.execute(
                "INSERT INTO workshops (owner_id,name,area,address,lat,lng,modes,service_ids) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (uid, clean(b["workshop_name"], 100), clean(b["area"], 60), clean(b["address"], 200), lat, lng, modes, sids),
            )
        code = issue_otp(cur, uid, "verify")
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
        check_otp(cur, u["id"], b["code"], "verify")
        cur.execute("UPDATE users SET email_verified=true WHERE id=%s", (u["id"],))
    return 200, {"token": make_token(u["id"], u["role"]), "role": u["role"], "name": u["name"], "phone": u["phone"]}


def _send_code(ctx, purpose, verified):
    b = ctx["body"]
    need(b, "email")
    email = clean(b["email"], 120).lower()
    rate_limit(purpose + ":" + email, 5, 3600)
    rate_limit(purpose + "-ip:" + ctx["ip"], 20, 3600)
    code = None
    with db() as cur:
        cur.execute("SELECT id,name,email_verified FROM users WHERE email=%s", (email,))
        u = cur.fetchone()
        if u and u["email_verified"] == verified:
            code = issue_otp(cur, u["id"], "reset" if verified else "verify")
    if code:
        try:
            send_otp_email(email, u["name"], code, "reset" if verified else "verify")
        except Exception:
            log.exception("OTP email failed")
    out = {"message": "If that email can use a code, a new one is on its way."}
    if code and os.environ.get("DEV_OTP") == "1":
        out["dev_otp"] = code
    return 200, out


def resend_otp(ctx):
    return _send_code(ctx, "resend", False)


def forgot_password(ctx):
    return _send_code(ctx, "forgot", True)


def reset_password(ctx):
    b = ctx["body"]
    need(b, "email", "code", "password")
    if len(b["password"]) < 8:
        raise ApiError(400, "Password must be at least 8 characters")
    email = clean(b["email"], 120).lower()
    rate_limit("reset:" + email, 8)
    with db() as cur:
        cur.execute("SELECT id FROM users WHERE email=%s", (email,))
        u = cur.fetchone()
        if not u:
            raise ApiError(400, "Invalid code")
        check_otp(cur, u["id"], b["code"], "reset")
        cur.execute("UPDATE users SET password_hash=%s, email_verified=true WHERE id=%s", (hash_password(b["password"]), u["id"]))
    return 200, {"message": "Password changed. You can log in now."}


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
    email = clean(b.get("email"), 120).lower() or None
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise ApiError(400, "Invalid email")
    lat, lng = coords(b)
    when = parse_when(b.get("scheduled_at")) if b["mode"] != "sos" else None
    with db() as cur:
        if user and user["role"] == "customer":
            cur.execute("SELECT name,phone,email FROM users WHERE id=%s", (user["uid"],))
            u = cur.fetchone()
            name, phone, email = name or u["name"], phone or (u["phone"] or ""), email or u["email"]
        if not name or not valid_phone(phone):
            raise ApiError(400, "A name and a valid Bangladesh phone number are required")
        rate_limit("book:" + ctx["ip"], 15, 3600)
        cur.execute("SELECT id,name,sos_ok FROM services WHERE id=%s AND active", (b["service_id"],))
        svc = cur.fetchone()
        if not svc:
            raise ApiError(400, "Unknown service")
        if b["mode"] == "sos" and not svc["sos_ok"]:
            raise ApiError(400, "That service is not available as SOS")
        ws_id = b.get("workshop_id") or None
        if b["mode"] == "in_workshop" and not ws_id:
            raise ApiError(400, "Choose a workshop for In-Workshop bookings")
        if b["mode"] != "in_workshop" and not clean(b.get("address")) and lat is None:
            raise ApiError(400, "Location or address is required")
        if ws_id:
            cur.execute("SELECT 1 FROM workshops WHERE id=%s AND status='approved' AND available AND %s = ANY(modes)", (ws_id, b["mode"]))
            if not cur.fetchone():
                raise ApiError(400, "That workshop is not available for this service type")
        for _ in range(5):
            code = new_code()
            cur.execute("SELECT 1 FROM bookings WHERE code=%s", (code,))
            if not cur.fetchone():
                break
        cur.execute(
            "INSERT INTO bookings (code,customer_id,guest_name,guest_phone,guest_email,vehicle_type,vehicle_model,mode,"
            "service_id,description,address,lat,lng,workshop_id,scheduled_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id,code",
            (code, user["uid"] if user and user["role"] == "customer" else None, name, norm_phone(phone), email,
             b["vehicle_type"], clean(b.get("vehicle_model"), 80), b["mode"], svc["id"],
             clean(b.get("description"), 600), clean(b.get("address"), 250), lat, lng, ws_id, when),
        )
        row = cur.fetchone()
        log_event(cur, row["id"], "requested")
        service_name = svc["name"]
    if not ws_id:
        threading.Thread(target=notify_workshops, daemon=True,
                         args=(row["code"], b["mode"], service_name, lat, lng, clean(b.get("address"), 80))).start()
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
    quotes = []
    if b["status"] in ("requested", "quoted"):
        cur.execute("SELECT q.id,q.price,q.eta_minutes,q.note,w.name,w.area,w.rating,w.rating_count,w.lat,w.lng "
                    "FROM quotes q JOIN workshops w ON w.id=q.workshop_id WHERE q.booking_id=%s AND q.status='active' "
                    "ORDER BY q.price, q.created_at", (b["id"],))
        for r in cur.fetchall():
            quotes.append({"id": r["id"], "price": r["price"], "eta_minutes": r["eta_minutes"], "note": r["note"],
                           "distance_km": haversine(b["lat"], b["lng"], r["lat"], r["lng"]),
                           "workshop": {"name": r["name"], "area": r["area"], "rating": r["rating"], "rating_count": r["rating_count"]}})
    out = {k: b[k] for k in ("id", "code", "vehicle_type", "vehicle_model", "mode", "description", "address",
                             "status", "quoted_price", "eta_minutes", "workshop_note", "scheduled_at", "created_at")}
    cur.execute("SELECT 1 FROM reviews WHERE booking_id=%s", (b["id"],))
    out.update(service=s["name"] if s else None, workshop=w, events=ev, payments=pay, quotes=quotes,
               phone=b["guest_phone"], reviewed=bool(cur.fetchone()))
    return out


def my_bookings(ctx):
    with db() as cur:
        cur.execute("SELECT * FROM bookings WHERE customer_id=%s ORDER BY created_at DESC LIMIT 50", (ctx["user"]["uid"],))
        return 200, {"bookings": [full_booking(cur, b, True) for b in cur.fetchall()]}


def customer_accept(ctx):
    """Customer picks one of the quotes (quote_id), or the only quote if there is just one."""
    b = ctx["body"]
    need(b, "phone")
    with db() as cur:
        bk = booking_by_code(cur, ctx["params"]["code"], b["phone"])
        cur.execute("SELECT * FROM bookings WHERE id=%s FOR UPDATE", (bk["id"],))
        bk = cur.fetchone()
        if bk["status"] != "quoted":
            raise ApiError(409, "There is no quote to accept yet")
        cur.execute("SELECT q.*, w.name AS wname, u.email AS wemail FROM quotes q JOIN workshops w ON w.id=q.workshop_id "
                    "JOIN users u ON u.id=w.owner_id WHERE q.booking_id=%s AND q.status='active' ORDER BY q.price", (bk["id"],))
        qs = cur.fetchall()
        qid = b.get("quote_id")
        q = next((x for x in qs if str(x["id"]) == str(qid)), None) if qid else (qs[0] if len(qs) == 1 else None)
        if not q:
            raise ApiError(400, "Choose one of the quotes")
        cur.execute("UPDATE bookings SET workshop_id=%s,status='accepted',quoted_price=%s,eta_minutes=%s,workshop_note=%s WHERE id=%s",
                    (q["workshop_id"], q["price"], q["eta_minutes"], q["note"], bk["id"]))
        cur.execute("UPDATE quotes SET status=CASE WHEN id=%s THEN 'chosen' ELSE 'declined' END WHERE booking_id=%s AND status='active'",
                    (q["id"], bk["id"]))
        log_event(cur, bk["id"], "accepted", f"Customer chose {q['wname']}")
    notify(q["wemail"], f"Quote accepted: {bk['code']}", f"The customer accepted your quote of BDT {float(q['price']):g}. Open the staff portal to see their phone number and start the job.\n")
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
        expire_stale(cur)
        cur.execute(
            "SELECT b.*, s.name AS service_name, q.price AS my_price, q.eta_minutes AS my_eta, "
            "(SELECT COUNT(*) FROM quotes qq WHERE qq.booking_id=b.id AND qq.status='active') AS quote_count "
            "FROM bookings b LEFT JOIN services s ON s.id=b.service_id "
            "LEFT JOIN quotes q ON q.booking_id=b.id AND q.workshop_id=%s AND q.status='active' "
            "WHERE b.workshop_id=%s OR (%s AND b.workshop_id IS NULL AND b.status IN ('requested','quoted') AND b.mode = ANY(%s)) "
            "ORDER BY b.created_at DESC LIMIT 100", (w["id"], w["id"], bool(w["available"]), w["modes"]))
        rows = cur.fetchall()
    out = []
    for r in rows:
        mine = r["workshop_id"] == w["id"]
        d = haversine(r["lat"], r["lng"], w["lat"], w["lng"])
        if not mine and r["mode"] == "sos" and d is not None and d > SOS_RADIUS_KM:
            continue
        r["distance_km"] = d
        if not (mine and r["status"] in ("accepted", "in_progress", "completed")):
            r["guest_phone"] = None  # stays hidden until the customer chooses this workshop
        r.pop("guest_email", None)
        out.append(r)
    return 200, {"workshop": {k: w[k] for k in ("id", "name", "area", "status", "rating", "rating_count", "modes",
                                                  "available", "lat", "lng")}, "bookings": out}


def ws_quote(ctx):
    b = ctx["body"]
    need(b, "price")
    price = num(b["price"], "price")
    if not 0 < price < 1_000_000:
        raise ApiError(400, "Price out of range")
    eta = b.get("eta_minutes")
    if eta not in (None, "") and not 0 < int(eta) < 100000:
        raise ApiError(400, "Arrival time out of range")
    with db() as cur:
        w = my_workshop(cur, ctx["user"])
        if w["status"] != "approved":
            raise ApiError(403, "Your workshop is awaiting admin approval")
        cur.execute("SELECT * FROM bookings WHERE id=%s FOR UPDATE", (ctx["params"]["id"],))
        bk = cur.fetchone()
        if not bk:
            raise ApiError(404, "Request not found")
        if bk["status"] not in ("requested", "quoted"):
            raise ApiError(409, "This request is no longer open")
        if bk["workshop_id"] and bk["workshop_id"] != w["id"]:
            raise ApiError(409, "The customer picked another workshop for this request")
        if bk["mode"] not in w["modes"]:
            raise ApiError(403, "Your workshop does not offer this type of service")
        cur.execute(
            "INSERT INTO quotes (booking_id,workshop_id,price,eta_minutes,note) VALUES (%s,%s,%s,%s,%s) "
            "ON CONFLICT (booking_id,workshop_id) DO UPDATE SET price=EXCLUDED.price, eta_minutes=EXCLUDED.eta_minutes, "
            "note=EXCLUDED.note, status='active', created_at=now()",
            (bk["id"], w["id"], price, int(eta) if eta not in (None, "") else None, clean(b.get("note"), 300)))
        cur.execute("UPDATE bookings SET status='quoted' WHERE id=%s", (bk["id"],))
        log_event(cur, bk["id"], "quoted", f"{w['name']} quoted BDT {price:g}")
    notify(bk["guest_email"], f"New quote for {bk['code']}", f"{w['name']} quoted BDT {price:g}. Open MECH, choose Track, and enter your code {bk['code']} to compare quotes.\n")
    return 200, {"status": "quoted"}


def ws_status(ctx):
    b = ctx["body"]
    need(b, "status")
    flow = {"in_progress": "accepted", "completed": "in_progress"}
    if b["status"] not in flow:
        raise ApiError(400, "Status must be in_progress or completed")
    with db() as cur:
        w = my_workshop(cur, ctx["user"])
        cur.execute("UPDATE bookings SET status=%s WHERE id=%s AND workshop_id=%s AND status=%s RETURNING id,code,guest_email",
                    (b["status"], ctx["params"]["id"], w["id"], flow[b["status"]]))
        r = cur.fetchone()
        if not r:
            raise ApiError(409, "Invalid status change")
        log_event(cur, r["id"], b["status"])
    notify(r["guest_email"], f"Update on {r['code']}", "Your job has started." if b["status"] == "in_progress"
           else "Your job is completed. Open MECH and track the booking to pay and leave a review.")
    return 200, {"status": b["status"]}


def ws_profile(ctx):
    with db() as cur:
        w = my_workshop(cur, ctx["user"])
        cur.execute("SELECT r.rating,r.comment,r.created_at,s.name AS service FROM reviews r JOIN bookings b ON b.id=r.booking_id "
                    "LEFT JOIN services s ON s.id=b.service_id WHERE r.workshop_id=%s ORDER BY r.created_at DESC LIMIT 10", (w["id"],))
        reviews = cur.fetchall()
        cur.execute("SELECT COUNT(*) FILTER (WHERE b.status='completed') AS jobs_done FROM bookings b WHERE b.workshop_id=%s", (w["id"],))
        jobs = cur.fetchone()["jobs_done"]
        cur.execute("SELECT COALESCE(SUM(p.amount) FILTER (WHERE p.status='confirmed'),0) AS earned, "
                    "COALESCE(SUM(p.platform_fee) FILTER (WHERE p.status='confirmed' AND p.fee_settled_at IS NULL),0) AS fees_due, "
                    "COALESCE(SUM(p.platform_fee) FILTER (WHERE p.status='confirmed' AND p.fee_settled_at IS NOT NULL),0) AS fees_paid "
                    "FROM payments p JOIN bookings b ON b.id=p.booking_id WHERE b.workshop_id=%s", (w["id"],))
        money = cur.fetchone()
    return 200, {"workshop": w, "reviews": reviews, "jobs_done": jobs, **money}


def ws_update_profile(ctx):
    b = ctx["body"]
    fields, args = [], []
    for key, mx in (("name", 100), ("area", 60), ("address", 200)):
        if key in b:
            v = clean(b[key], mx)
            if not v:
                raise ApiError(400, f"{key} cannot be empty")
            fields.append(f"{key}=%s")
            args.append(v)
    if "modes" in b:
        modes = [m for m in b["modes"] if m in MODES]
        if not modes:
            raise ApiError(400, "Pick at least one way you work")
        fields.append("modes=%s")
        args.append(modes)
    if "service_ids" in b:
        fields.append("service_ids=%s")
        args.append([int(x) for x in b["service_ids"]][:40])
    if "available" in b:
        fields.append("available=%s")
        args.append(bool(b["available"]))
    if "lat" in b or "lng" in b:
        lat, lng = coords(b)
        fields += ["lat=%s", "lng=%s"]
        args += [lat, lng]
    if not fields:
        raise ApiError(400, "Nothing to update")
    with db() as cur:
        w = my_workshop(cur, ctx["user"])
        cur.execute("UPDATE workshops SET " + ", ".join(fields) + " WHERE id=%s", args + [w["id"]])
    return 200, {"message": "Saved"}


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
        cur.execute("SELECT COALESCE(SUM(amount),0) gmv, COALESCE(SUM(platform_fee),0) fees, "
                    "COALESCE(SUM(platform_fee) FILTER (WHERE fee_settled_at IS NULL),0) fees_due "
                    "FROM payments WHERE status='confirmed'")
        money = cur.fetchone()
    return 200, {"bookings": bk, "workshops": ws, **money}


def admin_dues(ctx):
    with db() as cur:
        cur.execute("SELECT w.id,w.name,w.area, COALESCE(SUM(p.amount) FILTER (WHERE p.status='confirmed'),0) AS earned, "
                    "COALESCE(SUM(p.platform_fee) FILTER (WHERE p.status='confirmed' AND p.fee_settled_at IS NULL),0) AS fees_due "
                    "FROM workshops w LEFT JOIN bookings b ON b.workshop_id=w.id LEFT JOIN payments p ON p.booking_id=b.id "
                    "GROUP BY w.id ORDER BY fees_due DESC, w.name LIMIT 200")
        return 200, {"workshops": cur.fetchall()}


def admin_settle(ctx):
    with db() as cur:
        cur.execute("UPDATE payments SET fee_settled_at=now() WHERE status='confirmed' AND fee_settled_at IS NULL AND "
                    "booking_id IN (SELECT id FROM bookings WHERE workshop_id=%s) RETURNING platform_fee", (ctx["params"]["id"],))
        rows = cur.fetchall()
    return 200, {"settled": sum(float(r["platform_fee"]) for r in rows), "payments": len(rows)}


def admin_services(ctx):
    with db() as cur:
        cur.execute("SELECT id,name,category,vehicle,sos_ok,base_price,active FROM services ORDER BY category,name")
        return 200, {"services": cur.fetchall()}


def _service_fields(b, creating):
    f = {}
    if creating or "name" in b:
        f["name"] = clean(b.get("name"), 80)
        if not f["name"]:
            raise ApiError(400, "Service name is required")
    if creating or "category" in b:
        f["category"] = clean(b.get("category"), 40) or "General"
    if "vehicle" in b or creating:
        f["vehicle"] = b.get("vehicle", "both")
        if f["vehicle"] not in ("car", "bike", "both"):
            raise ApiError(400, "vehicle must be car, bike or both")
    if "sos_ok" in b:
        f["sos_ok"] = bool(b["sos_ok"])
    if "active" in b:
        f["active"] = bool(b["active"])
    if "base_price" in b:
        f["base_price"] = None if b["base_price"] in (None, "") else num(b["base_price"], "base_price")
    return f


def admin_service_create(ctx):
    f = _service_fields(ctx["body"], True)
    with db() as cur:
        cur.execute("INSERT INTO services (" + ",".join(f) + ") VALUES (" + ",".join(["%s"] * len(f)) + ") "
                    "ON CONFLICT (name) DO NOTHING RETURNING id", list(f.values()))
        r = cur.fetchone()
        if not r:
            raise ApiError(409, "A service with that name already exists")
    return 201, {"id": r["id"]}


def admin_service_update(ctx):
    f = _service_fields(ctx["body"], False)
    if not f:
        raise ApiError(400, "Nothing to update")
    with db() as cur:
        cur.execute("UPDATE services SET " + ",".join(k + "=%s" for k in f) + " WHERE id=%s RETURNING id",
                    list(f.values()) + [ctx["params"]["id"]])
        if not cur.fetchone():
            raise ApiError(404, "Service not found")
    return 200, {"message": "Saved"}


def admin_cancel_booking(ctx):
    with db() as cur:
        cur.execute("UPDATE bookings SET status='cancelled' WHERE id=%s AND status NOT IN ('completed','cancelled') RETURNING id",
                    (ctx["params"]["id"],))
        r = cur.fetchone()
        if not r:
            raise ApiError(409, "This booking cannot be cancelled")
        log_event(cur, r["id"], "cancelled", clean(ctx["body"].get("reason"), 200) or "Cancelled by admin")
    return 200, {"status": "cancelled"}


def admin_refund(ctx):
    with db() as cur:
        cur.execute("UPDATE payments SET status='refunded', platform_fee=0 WHERE id=%s AND status='confirmed' RETURNING booking_id",
                    (ctx["params"]["id"],))
        r = cur.fetchone()
        if not r:
            raise ApiError(409, "Only confirmed payments can be refunded")
        log_event(cur, r["booking_id"], "payment_refunded", "Refunded by admin")
    return 200, {"status": "refunded"}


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
    ("GET", r"/config", config, None),
    ("GET", r"/services", list_services, None),
    ("GET", r"/workshops", list_workshops, None),
    ("POST", r"/auth/register", register, None),
    ("POST", r"/auth/verify-otp", verify_otp, None),
    ("POST", r"/auth/login", login, None),
    ("POST", r"/auth/resend-otp", resend_otp, None),
    ("POST", r"/auth/forgot", forgot_password, None),
    ("POST", r"/auth/reset", reset_password, None),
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
    ("GET", r"/workshop/profile", ws_profile, "workshop"),
    ("POST", r"/workshop/profile", ws_update_profile, "workshop"),
    ("GET", r"/workshop/payments", ws_payments, "workshop"),
    ("POST", rf"/workshop/payments/(?P<id>{UID})/confirm", ws_confirm_payment, "workshop"),
    ("GET", r"/admin/overview", admin_overview, "admin"),
    ("GET", r"/admin/workshops", admin_workshops, "admin"),
    ("POST", rf"/admin/workshops/(?P<id>{UID})/status", admin_workshop_status, "admin"),
    ("GET", r"/admin/bookings", admin_bookings, "admin"),
    ("POST", rf"/admin/bookings/(?P<id>{UID})/cancel", admin_cancel_booking, "admin"),
    ("GET", r"/admin/dues", admin_dues, "admin"),
    ("POST", rf"/admin/workshops/(?P<id>{UID})/settle", admin_settle, "admin"),
    ("GET", r"/admin/services", admin_services, "admin"),
    ("POST", r"/admin/services", admin_service_create, "admin"),
    ("POST", r"/admin/services/(?P<id>\d+)", admin_service_update, "admin"),
    ("POST", rf"/admin/payments/(?P<id>{UID})/refund", admin_refund, "admin"),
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
PAGES = {"/": "customer.html", "/portal": "portal.html", "/terms": "legal.html", "/privacy": "legal.html", "/policies": "legal.html"}
MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml",
        ".png": "image/png", ".ico": "image/x-icon", ".json": "application/json"}


class Handler(BaseHTTPRequestHandler):
    def _security(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("X-Frame-Options", "DENY")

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
        self._security()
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
        self._security()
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
