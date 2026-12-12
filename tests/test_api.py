"""End-to-end API tests against a real PostgreSQL (CI provides one).
Run locally:  DATABASE_URL=postgresql://... python -m unittest discover -s tests -v
"""
import os
import secrets
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-ci-only-0123456789")
os.environ.setdefault("ADMIN_EMAIL", "admin@mech.test")
os.environ.setdefault("ADMIN_PASSWORD", "admin-password-1")
os.environ["DEV_OTP"] = "1"
import v3_api as api  # noqa: E402

_n = [0]


def call(method, path, body=None, token=None, query=None):
    _n[0] += 1  # a fresh fake IP per call keeps the rate limiter out of the way
    headers = {"Authorization": "Bearer " + token} if token else {}
    return api.handle(method, "/api/v3" + path, query or {}, body or {}, headers, "10.0.0.%d" % _n[0])


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        api.init_db()

    def ok(self, resp, status=200):
        self.assertEqual(resp[0], status, resp[1])
        return resp[1]

    def admin_token(self):
        return self.ok(call("POST", "/auth/login", {"email": os.environ["ADMIN_EMAIL"],
                                                    "password": os.environ["ADMIN_PASSWORD"]}))["token"]

    def sos_service(self):
        return next(s for s in self.ok(call("GET", "/services"))["services"] if s["sos_ok"])

    def test_validation_and_auth(self):
        sos = self.sos_service()
        self.assertEqual(call("POST", "/bookings", {"name": "A", "phone": "123", "vehicle_type": "bike",
                                                    "mode": "sos", "service_id": sos["id"], "address": "x"})[0], 400)
        non_sos = next(s for s in self.ok(call("GET", "/services"))["services"] if not s["sos_ok"])
        self.assertEqual(call("POST", "/bookings", {"name": "A", "phone": "01712345678", "vehicle_type": "bike",
                                                    "mode": "sos", "service_id": non_sos["id"], "address": "x"})[0], 400)
        self.assertEqual(call("GET", "/admin/overview")[0], 401)
        self.assertEqual(call("POST", "/auth/login", {"email": "nobody@mech.test", "password": "wrongpass1"})[0], 401)

    def test_customer_account_and_booking(self):
        email = f"cust{secrets.token_hex(3)}@mech.test"
        r = self.ok(call("POST", "/auth/register", {"name": "Tania", "email": email, "phone": "01822334455",
                                                    "password": "password123"}), 201)
        self.assertEqual(call("POST", "/auth/verify-otp", {"email": email, "code": "000000"})[0], 400)
        tok = self.ok(call("POST", "/auth/verify-otp", {"email": email, "code": r["dev_otp"]}))["token"]
        sos = self.sos_service()
        code = self.ok(call("POST", "/bookings", {"vehicle_type": "car", "mode": "in_home", "service_id": sos["id"],
                                                  "address": "Pallabi"}, token=tok), 201)["code"]
        mine = self.ok(call("GET", "/me/bookings", token=tok))["bookings"]
        self.assertIn(code, [b["code"] for b in mine])

    def test_full_workshop_flow(self):
        suffix = secrets.token_hex(3)
        admin = self.admin_token()
        sos = self.sos_service()
        email = f"ws{suffix}@mech.test"
        r = self.ok(call("POST", "/auth/register", {
            "role": "workshop", "name": "Owner", "phone": "01711000111", "email": email, "password": "password123",
            "workshop_name": "Test Garage " + suffix, "area": "Mirpur", "address": "Road 1",
            "modes": ["sos", "in_workshop"], "service_ids": [sos["id"]]}), 201)
        v = self.ok(call("POST", "/auth/verify-otp", {"email": email, "code": r["dev_otp"]}))
        self.assertEqual(v["role"], "workshop")
        ws_tok = v["token"]

        phone = "01712345678"
        code = self.ok(call("POST", "/bookings", {"name": "Rahim", "phone": phone, "vehicle_type": "bike",
                                                  "mode": "sos", "service_id": sos["id"], "address": "Mirpur 10"}), 201)["code"]
        q = {"code": code, "phone": phone}
        self.assertEqual(self.ok(call("GET", "/bookings/track", query=q))["status"], "requested")
        self.assertEqual(call("GET", "/bookings/track", query={"code": code, "phone": "01999999999"})[0], 404)

        rows = self.ok(call("GET", "/workshop/bookings", token=ws_tok))["bookings"]
        b = next(x for x in rows if x["code"] == code)
        self.assertIsNone(b["guest_phone"], "phone must stay hidden before the quote is accepted")
        self.assertEqual(call("POST", f"/workshop/bookings/{b['id']}/quote", {"price": 900}, token=ws_tok)[0], 403)

        pending = self.ok(call("GET", "/admin/workshops", token=admin, query={"status": "pending"}))["workshops"]
        w = next(x for x in pending if x["email"] == email)
        self.ok(call("POST", f"/admin/workshops/{w['id']}/status", {"status": "approved"}, token=admin))

        self.ok(call("POST", f"/workshop/bookings/{b['id']}/quote", {"price": 900, "eta_minutes": 20}, token=ws_tok))
        t = self.ok(call("GET", "/bookings/track", query=q))
        self.assertEqual((t["status"], float(t["quoted_price"])), ("quoted", 900.0))
        self.assertEqual(call("POST", f"/bookings/{code}/pay", {"phone": phone, "method": "cash"})[0], 409)

        self.ok(call("POST", f"/bookings/{code}/accept", {"phone": phone}))
        rows = self.ok(call("GET", "/workshop/bookings", token=ws_tok))["bookings"]
        self.assertTrue(next(x for x in rows if x["code"] == code)["guest_phone"])

        self.ok(call("POST", f"/bookings/{code}/pay", {"phone": phone, "method": "bkash", "trx_id": "TX123"}), 201)
        pay = next(p for p in self.ok(call("GET", "/workshop/payments", token=ws_tok))["payments"] if p["code"] == code)
        self.ok(call("POST", f"/workshop/payments/{pay['id']}/confirm", {}, token=ws_tok))

        self.ok(call("POST", f"/workshop/bookings/{b['id']}/status", {"status": "in_progress"}, token=ws_tok))
        self.ok(call("POST", f"/workshop/bookings/{b['id']}/status", {"status": "completed"}, token=ws_tok))
        self.ok(call("POST", f"/bookings/{code}/review", {"phone": phone, "rating": 5, "comment": "Fast"}), 201)
        t = self.ok(call("GET", "/bookings/track", query=q))
        self.assertEqual((t["status"], t["reviewed"]), ("completed", True))

        listed = self.ok(call("GET", "/workshops"))["workshops"]
        self.assertEqual(float(next(x for x in listed if str(x["id"]) == str(w["id"]))["rating"]), 5.0)
        ov = self.ok(call("GET", "/admin/overview", token=admin))
        self.assertGreaterEqual(float(ov["fees"]), 90.0)


if __name__ == "__main__":
    unittest.main()
