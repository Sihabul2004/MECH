"""End-to-end API tests against a real PostgreSQL (CI provides one).
Run locally:  DATABASE_URL=postgresql://... python -m unittest discover -s tests -v
"""
import os
import secrets
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-ci-only-0123456789")
os.environ.setdefault("ADMIN_EMAIL", "admin@mech.test")
os.environ.setdefault("ADMIN_PASSWORD", "admin-password-1")
os.environ["DEV_OTP"] = "1"
import v3_api as api  # noqa: E402

_n = [0]
PHONE = "01712345678"


def call(method, path, body=None, token=None, query=None):
    _n[0] += 1  # a fresh fake IP per call keeps the rate limiter out of the way
    headers = {"Authorization": "Bearer " + token} if token else {}
    return api.handle(method, "/api/v3" + path, query or {}, body or {}, headers, "10.1.%d.%d" % (_n[0] // 250, _n[0] % 250))


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        api.init_db()
        api.init_db()  # the schema must be safe to apply twice

    def ok(self, resp, status=200):
        self.assertEqual(resp[0], status, resp[1])
        return resp[1]

    def admin_token(self):
        return self.ok(call("POST", "/auth/login", {"email": os.environ["ADMIN_EMAIL"],
                                                    "password": os.environ["ADMIN_PASSWORD"]}))["token"]

    def services(self):
        return self.ok(call("GET", "/services"))["services"]

    def sos_service(self):
        return next(s for s in self.services() if s["sos_ok"])

    def make_workshop(self, admin, label, modes=("sos", "in_workshop", "in_home"), lat=23.81, lng=90.41, approve=True):
        suffix = secrets.token_hex(3)
        email = f"{label}{suffix}@mech.test"
        r = self.ok(call("POST", "/auth/register", {
            "role": "workshop", "name": "Owner " + label, "phone": "01711000111", "email": email, "password": "password123",
            "workshop_name": f"{label} Garage {suffix}", "area": "Mirpur", "address": "Road 1",
            "modes": list(modes), "service_ids": [self.sos_service()["id"]], "lat": lat, "lng": lng}), 201)
        v = self.ok(call("POST", "/auth/verify-otp", {"email": email, "code": r["dev_otp"]}))
        pending = self.ok(call("GET", "/admin/workshops", token=admin, query={"status": "pending"}))["workshops"]
        w = next(x for x in pending if x["email"] == email)
        if approve:
            self.ok(call("POST", f"/admin/workshops/{w['id']}/status", {"status": "approved"}, token=admin))
        return {"token": v["token"], "id": w["id"], "email": email, "name": w["name"]}

    def book(self, **kw):
        body = {"name": "Rahim", "phone": PHONE, "vehicle_type": "bike", "mode": "sos",
                "service_id": self.sos_service()["id"], "address": "Mirpur 10", "lat": 23.8103, "lng": 90.4125}
        body.update(kw)
        return self.ok(call("POST", "/bookings", body), 201)["code"]

    def row(self, token, code):
        rows = self.ok(call("GET", "/workshop/bookings", token=token))["bookings"]
        return next((x for x in rows if x["code"] == code), None)

    # ------------------------------------------------------------------ basics
    def test_config(self):
        c = self.ok(call("GET", "/config"))
        self.assertEqual(c["commission_pct"], 10)
        self.assertIn("support_email", c)

    def test_validation_and_auth(self):
        sos = self.sos_service()
        base = {"name": "A", "phone": PHONE, "vehicle_type": "bike", "mode": "sos", "service_id": sos["id"], "address": "x"}
        self.assertEqual(call("POST", "/bookings", {**base, "phone": "123"})[0], 400)
        non_sos = next(s for s in self.services() if not s["sos_ok"])
        self.assertEqual(call("POST", "/bookings", {**base, "service_id": non_sos["id"]})[0], 400)
        self.assertEqual(call("POST", "/bookings", {**base, "mode": "in_home", "scheduled_at": "2020-01-01T10:00"})[0], 400)
        self.assertEqual(call("POST", "/bookings", {**base, "email": "nope"})[0], 400)
        self.assertEqual(call("GET", "/admin/overview")[0], 401)
        self.assertEqual(call("POST", "/auth/login", {"email": "nobody@mech.test", "password": "wrongpass1"})[0], 401)

    def test_customer_account_reset_and_resend(self):
        email = f"cust{secrets.token_hex(3)}@mech.test"
        r = self.ok(call("POST", "/auth/register", {"name": "Tania", "email": email, "phone": "01822334455",
                                                    "password": "password123"}), 201)
        self.assertEqual(call("POST", "/auth/verify-otp", {"email": email, "code": "000000"})[0], 400)
        again = self.ok(call("POST", "/auth/resend-otp", {"email": email}))
        self.assertNotEqual(again["dev_otp"], None)
        self.assertEqual(call("POST", "/auth/verify-otp", {"email": email, "code": r["dev_otp"]})[0], 400, "old code must stop working")
        tok = self.ok(call("POST", "/auth/verify-otp", {"email": email, "code": again["dev_otp"]}))["token"]
        code = self.ok(call("POST", "/bookings", {"vehicle_type": "car", "mode": "in_home", "service_id": self.sos_service()["id"],
                                                  "address": "Pallabi"}, token=tok), 201)["code"]
        self.assertIn(code, [b["code"] for b in self.ok(call("GET", "/me/bookings", token=tok))["bookings"]])
        # forgot / reset
        self.assertNotIn("dev_otp", self.ok(call("POST", "/auth/forgot", {"email": "ghost@mech.test"})))
        f = self.ok(call("POST", "/auth/forgot", {"email": email}))
        self.assertEqual(call("POST", "/auth/reset", {"email": email, "code": "111111", "password": "newpassword1"})[0], 400)
        self.ok(call("POST", "/auth/reset", {"email": email, "code": f["dev_otp"], "password": "newpassword1"}))
        self.assertEqual(call("POST", "/auth/login", {"email": email, "password": "password123"})[0], 401)
        self.ok(call("POST", "/auth/login", {"email": email, "password": "newpassword1"}))

    # --------------------------------------------------------- the main flow
    def test_competing_quotes_and_full_flow(self):
        admin = self.admin_token()
        near = self.make_workshop(admin, "near")
        far = self.make_workshop(admin, "far", lat=24.9, lng=91.9)  # more than 25 km from the SOS pin
        pend = self.make_workshop(admin, "pend", approve=False)
        code = self.book()
        q = {"code": code, "phone": PHONE}
        self.assertEqual(self.ok(call("GET", "/bookings/track", query=q))["status"], "requested")
        self.assertEqual(call("GET", "/bookings/track", query={"code": code, "phone": "01999999999"})[0], 404)

        b = self.row(near["token"], code)
        self.assertIsNone(b["guest_phone"], "phone must stay hidden before the customer chooses")
        self.assertLess(b["distance_km"], 2)
        self.assertIsNone(self.row(far["token"], code), "SOS far outside the radius is not shown")
        self.assertEqual(call("POST", f"/workshop/bookings/{b['id']}/quote", {"price": 900}, token=pend["token"])[0], 403)

        self.ok(call("POST", f"/workshop/bookings/{b['id']}/quote", {"price": 900, "eta_minutes": 20}, token=near["token"]))
        # a second workshop in range competes
        near2 = self.make_workshop(admin, "near2")
        self.ok(call("POST", f"/workshop/bookings/{b['id']}/quote", {"price": 700, "eta_minutes": 35, "note": "cheaper"}, token=near2["token"]))
        self.ok(call("POST", f"/workshop/bookings/{b['id']}/quote", {"price": 850, "eta_minutes": 20}, token=near["token"]))  # update
        t = self.ok(call("GET", "/bookings/track", query=q))
        self.assertEqual(t["status"], "quoted")
        self.assertEqual([float(x["price"]) for x in t["quotes"]], [700.0, 850.0], "sorted by price, quote updated")
        self.assertEqual(self.row(near["token"], code)["quote_count"], 2)
        self.assertEqual(call("POST", f"/bookings/{code}/pay", {"phone": PHONE, "method": "cash"})[0], 409)
        self.assertEqual(call("POST", f"/bookings/{code}/accept", {"phone": PHONE})[0], 400, "must choose when there are two quotes")

        self.ok(call("POST", f"/bookings/{code}/accept", {"phone": PHONE, "quote_id": str(t["quotes"][0]["id"])}))
        t = self.ok(call("GET", "/bookings/track", query=q))
        self.assertEqual((t["status"], float(t["quoted_price"]), t["workshop"]["name"]), ("accepted", 700.0, t["workshop"]["name"]))
        self.assertTrue(t["workshop"]["name"].startswith("near2"))
        self.assertIsNone(self.row(near["token"], code), "the losing workshop no longer sees it")
        self.assertEqual(call("POST", f"/workshop/bookings/{b['id']}/quote", {"price": 100}, token=near["token"])[0], 409)
        self.assertTrue(self.row(near2["token"], code)["guest_phone"])

        self.ok(call("POST", f"/bookings/{code}/pay", {"phone": PHONE, "method": "bkash", "trx_id": "TX123"}), 201)
        self.assertEqual(call("POST", f"/bookings/{code}/pay", {"phone": PHONE, "method": "cash"})[0], 409)
        pay = next(p for p in self.ok(call("GET", "/workshop/payments", token=near2["token"]))["payments"] if p["code"] == code)
        self.assertEqual(call("POST", f"/workshop/payments/{pay['id']}/confirm", {}, token=near["token"])[0], 404)
        self.ok(call("POST", f"/workshop/payments/{pay['id']}/confirm", {}, token=near2["token"]))
        self.ok(call("POST", f"/workshop/bookings/{b['id']}/status", {"status": "in_progress"}, token=near2["token"]))
        self.ok(call("POST", f"/workshop/bookings/{b['id']}/status", {"status": "completed"}, token=near2["token"]))
        self.ok(call("POST", f"/bookings/{code}/review", {"phone": PHONE, "rating": 5, "comment": "Fast"}), 201)
        t = self.ok(call("GET", "/bookings/track", query=q))
        self.assertEqual((t["status"], t["reviewed"]), ("completed", True))

        prof = self.ok(call("GET", "/workshop/profile", token=near2["token"]))
        self.assertEqual((prof["jobs_done"], len(prof["reviews"]), float(prof["earned"]), float(prof["fees_due"])), (1, 1, 700.0, 70.0))

        # fee settlement and refund
        dues = self.ok(call("GET", "/admin/dues", token=admin))["workshops"]
        self.assertEqual(float(next(d for d in dues if str(d["id"]) == str(near2["id"]))["fees_due"]), 70.0)
        self.assertGreaterEqual(float(self.ok(call("GET", "/admin/overview", token=admin))["fees_due"]), 70.0)
        s = self.ok(call("POST", f"/admin/workshops/{near2['id']}/settle", {}, token=admin))
        self.assertEqual(s["settled"], 70.0)
        self.assertEqual(float(self.ok(call("GET", "/workshop/profile", token=near2["token"]))["fees_due"]), 0.0)
        self.ok(call("POST", f"/admin/payments/{pay['id']}/refund", {}, token=admin))
        self.assertEqual(call("POST", f"/admin/payments/{pay['id']}/refund", {}, token=admin)[0], 409)

    def test_in_workshop_single_quote_and_scheduling(self):
        admin = self.admin_token()
        w = self.make_workshop(admin, "solo")
        other = self.make_workshop(admin, "other")
        when = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
        code = self.book(mode="in_workshop", workshop_id=str(w["id"]), scheduled_at=when, email="rahim@mech.test", address="")
        b = self.row(w["token"], code)
        self.assertIsNotNone(b["scheduled_at"])
        self.assertNotIn("guest_email", b)
        self.assertIsNone(self.row(other["token"], code), "a direct booking is private to the chosen workshop")
        self.assertEqual(call("POST", f"/workshop/bookings/{b['id']}/quote", {"price": 2800}, token=other["token"])[0], 409)
        self.ok(call("POST", f"/workshop/bookings/{b['id']}/quote", {"price": 2800}, token=w["token"]))
        self.ok(call("POST", f"/bookings/{code}/accept", {"phone": PHONE}))  # single quote needs no quote_id
        cancel = self.ok(call("POST", f"/bookings/{code}/cancel", {"phone": PHONE}))
        self.assertEqual(cancel["status"], "cancelled")

    def test_profile_availability_and_expiry(self):
        admin = self.admin_token()
        w = self.make_workshop(admin, "prof")
        code = self.book()
        self.assertIsNotNone(self.row(w["token"], code))
        self.ok(call("POST", "/workshop/profile", {"available": False, "name": "Renamed Garage", "modes": ["in_workshop"], "lat": 23.7, "lng": 90.4}, token=w["token"]))
        self.assertIsNone(self.row(w["token"], code), "unavailable workshops get no new open requests")
        self.assertNotIn("Renamed Garage", [x["name"] for x in self.ok(call("GET", "/workshops"))["workshops"]])
        self.assertEqual(call("POST", "/workshop/profile", {"modes": []}, token=w["token"])[0], 400)
        # stale SOS requests close themselves
        with api.db() as cur:
            cur.execute("UPDATE bookings SET created_at = now() - interval '4 hours' WHERE code=%s", (code,))
        t = self.ok(call("GET", "/bookings/track", query={"code": code, "phone": PHONE}))
        self.assertEqual(t["status"], "cancelled")

    def test_admin_tools(self):
        admin = self.admin_token()
        name = "Test service " + secrets.token_hex(3)
        sid = self.ok(call("POST", "/admin/services", {"name": name, "category": "Test", "vehicle": "car", "base_price": 1234}, token=admin), 201)["id"]
        self.assertEqual(call("POST", "/admin/services", {"name": name}, token=admin)[0], 409)
        self.ok(call("POST", f"/admin/services/{sid}", {"base_price": 1500, "active": False}, token=admin))
        listed = {s["id"]: s for s in self.ok(call("GET", "/admin/services", token=admin))["services"]}
        self.assertEqual((float(listed[sid]["base_price"]), listed[sid]["active"]), (1500.0, False))
        self.assertNotIn(sid, [s["id"] for s in self.services()], "inactive services are hidden from customers")
        code = self.book()
        bid = next(b["id"] for b in self.ok(call("GET", "/admin/bookings", token=admin))["bookings"] if b["code"] == code)
        self.ok(call("POST", f"/admin/bookings/{bid}/cancel", {"reason": "duplicate"}, token=admin))
        self.assertEqual(call("POST", f"/admin/bookings/{bid}/cancel", {}, token=admin)[0], 409)
        self.assertEqual(call("GET", "/admin/dues", token=self.make_workshop(admin, "x")["token"])[0], 403)


if __name__ == "__main__":
    unittest.main()
