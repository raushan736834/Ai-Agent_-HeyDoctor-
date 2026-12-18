import importlib
import json
import os
import unittest
from datetime import timedelta
from unittest.mock import patch

import fakeredis
import httpx
from fastapi.testclient import TestClient

from services.appointment_manager import AppointmentManager, clinic_now


class Chat(unittest.TestCase):
    def setUp(self):
        self.cache = fakeredis.FakeRedis(decode_responses=True)
        with (
            patch.dict(
                os.environ,
                {
                    "OLLAMA_ENABLED": "false",
                    "BACKEND_URL": "https://java.invalid",
                    "COOKIE_SECURE": "true",
                },
            ),
            patch("redis.Redis", return_value=self.cache),
        ):
            self.main = importlib.import_module("main")
            from services.service import AIAgentService

            self.enterContext(
                patch.object(self.main, "agent_service", AIAgentService())
            )
        self.client = self.enterContext(
            TestClient(self.main.app, base_url="https://testserver")
        )
        self.calls = []
        self.cid = None
        self.email = "person@example.org"
        self.status = 200
        self.lock = True
        self.changed = True
        self.rows = [
            dict(
                appointmentId="a1",
                doctorId="d1",
                doctorName="Example",
                appointmentDate="2031-02-02",
                appointmentTime="11:00:00",
                specialization="Dentist",
                status="BOOKED",
            )
        ]
        self.policy = True
        self.enterContext(patch.object(httpx.AsyncClient, "send", self.send))

    async def send(self, req, **kwargs):
        path = req.url.path
        self.calls.append(req)
        if path == "/api/v1/auth/me":
            return httpx.Response(self.status, json={"email": self.email}, request=req)
        doc = dict(
            doctorId="d1",
            firstName="Test",
            lastName="Example",
            professional=dict(specialization="Dentist", consultationFees=500),
            documents=["private"],
        )
        responses = {
            "/api/public/getSpecialist": [{"specialist": "Dentist"}],
            "/api/public/search": [doc],
            "/api/public/getDoctor/d1": doc,
            "/api/slots": [
                dict(slotId="s1", slotTime="15:30:00", status="AVAILABLE"),
                dict(slotId="s2", slotTime="15:00:00", status="BOOKED"),
            ],
            "/api/slots/lock": None,
            "/appointment/user/appointments": dict(
                content=self.rows, totalElements=len(self.rows)
            ),
            "/appointment/user/appointments/a1/cancellation-policy": dict(
                eligible=self.policy
            ),
            "/appointment/common/cancel-appointment": dict(
                appointmentId="a1", status="CANCEL_PENDING"
            ),
            "/appointment/common/reschedule-appointment": None,
        }
        ok = (
            self.lock
            if path.endswith("/lock")
            else self.changed
            if req.method == "PUT"
            else True
        )
        return httpx.Response(
            200, json={"success": ok, "data": responses[path]}, request=req
        )

    def turn(self, msg, guest=False):
        response = self.client.post(
            "/ai/chat",
            json={"message": msg, "conversation_id": self.cid},
            headers={} if guest else {"Authorization": "Bearer fixture"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.cid = body["conversation_id"]
        return body

    def test_login(self):
        for msg in (
            "book appointment",
            "reschedule appointment",
            "cancel appointment",
            "my appointments",
        ):
            self.assertEqual(self.turn(msg, True)["error_code"], "LOGIN_REQUIRED")
        self.assertFalse(self.calls)

    def test_doctor_json(self):
        doctor = self.turn("find dentist", True)["data"]["doctors"][0]
        self.assertEqual(doctor["doctorId"], "d1")
        self.assertEqual(doctor["consultationFee"], 500)
        self.assertEqual(doctor["specialist"], "Dentist")
        self.assertNotIn("doctor_id", doctor)
        self.assertNotIn("documents", doctor)

    def test_appointment_json(self):
        self.rows[0]["internalNote"] = "private"
        apt = self.turn("my appointments")["data"]["appointments"][0]
        self.assertEqual(apt["appointmentId"], "a1")
        self.assertEqual(apt["specialization"], "Dentist")
        self.assertEqual(apt["specialty"], "Dentist")
        self.assertNotIn("internalNote", apt)

    def test_reject_invalid_appointment(self):
        self.rows[0]["appointmentTime"] = "29:00"
        result = self.turn("cancel appointment")
        self.assertIsNone(result["data"])
        self.turn("1")
        self.turn("confirm")
        self.assertFalse(any(req.method == "PUT" for req in self.calls))

    def test_guest(self):
        self.assertIn("Example", self.turn("find dentist", True)["response"])
        self.assertNotIn("private", str(self.turn("find dentist", True)))
        self.assertTrue(self.turn("what are your hours?", True)["success"])
        self.assertEqual(self.turn("I have a fever", True)["intent"], "SYMPTOM_CHECK")
        self.assertTrue(all("authorization" not in r.headers for r in self.calls))

    def test_isolation(self):
        first = self.turn("hello", True)
        self.assertEqual(
            self.turn("hello", True)["conversation_id"], first["conversation_id"]
        )
        owned = self.turn("book appointment")["conversation_id"]
        self.assertNotEqual(owned, first["conversation_id"])
        self.email = "another@example.org"
        self.assertNotEqual(self.turn("hello")["conversation_id"], owned)
        self.assertNotIn("fixture", str(self.cache.get("chat_session:" + owned)))

    def test_expired(self):
        self.status = 401
        self.assertEqual(
            self.client.post(
                "/ai/chat",
                json={"message": "book"},
                headers={"Authorization": "Bearer fixture"},
            ).status_code,
            401,
        )
        self.assertEqual(len(self.calls), 1)

    def test_invalid(self):
        for msg in (" ", "a" * 5001):
            self.assertEqual(
                self.client.post("/ai/chat", json={"message": msg}).status_code, 422
            )

    def test_filters(self):
        for filt in ["cancelled", "completed", "expired", "active", "past", "all"]:
            self.turn(filt + " appointments page 2?")
            self.assertEqual(
                dict(self.calls[-1].url.params),
                dict(filter=filt.upper(), page="1", size="10"),
            )
            self.assertEqual(self.calls[-1].headers["Authorization"], "Bearer fixture")

    def booking(self):
        for msg, want in [
            ("book appointment", "Dentist"),
            ("Dentist", "Example"),
            ("Doctor 1", "date"),
            ("tomorrow", "15:30"),
            ("3:30 PM", "confirm"),
        ]:
            body = self.turn(msg)
            self.assertIn(want.lower(), str(body).lower(), msg)
        self.assertFalse(any(r.method == "POST" for r in self.calls))
        return self.turn("confirm")

    def test_checkout(self):
        body = self.booking()
        self.assertEqual(body["data"]["action"], "CHECKOUT")
        self.assertFalse(body["data"]["booking_confirmed"])
        self.assertEqual(json.loads(self.calls[-1].content), {"slotId": "s1"})

    def test_lock_failure(self):
        self.lock = False
        self.assertFalse(self.booking()["requires_action"])

    def test_cancel(self):
        self.turn("cancel appointment")
        self.turn("0")
        self.assertFalse(any("policy" in r.url.path for r in self.calls))
        self.turn("1")
        self.assertFalse(any(r.method == "PUT" for r in self.calls))
        body = self.turn("confirm")
        self.assertEqual(body["data"]["cancellation"]["status"], "CANCEL_PENDING")
        self.assertEqual(json.loads(self.calls[-1].content)["appointmentId"], "a1")

    def test_denied(self):
        self.policy = False
        for msg in ["cancel appointment", "1", "confirm"]:
            self.turn(msg)
        self.assertFalse(any(r.method == "PUT" for r in self.calls))

    def test_failed_change(self):
        self.changed = False
        for msg in ["cancel appointment", "1", "confirm"]:
            body = self.turn(msg)
        self.assertNotIn("is cancelled", body["response"])
        self.assertEqual(self.calls[-1].method, "PUT")

    def test_reschedule(self):
        for msg in ["reschedule appointment", "1", "tomorrow", "15:30:00", "confirm"]:
            body = self.turn(msg)
        self.assertTrue(body["data"] and body["data"].get("rescheduled"), body)
        self.assertEqual(
            json.loads(self.calls[-1].content),
            {"appointmentId": "a1", "newSlotId": "s1"},
        )

    def test_emergency(self):
        self.turn("cancel appointment")
        self.turn("1")
        self.assertEqual(self.turn("I can’t breathe")["data"]["urgency"], "EMERGENCY")
        self.turn("confirm")
        self.assertFalse(any(r.method == "PUT" for r in self.calls))

    def test_empty(self):
        self.rows = []
        self.turn("reschedule appointment")
        self.assertIn("Dentist", str(self.turn("book appointment")))

    def test_abort(self):
        self.turn("cancel appointment")
        self.turn("1")
        self.turn("stop")
        self.turn("confirm")
        self.assertFalse(any(r.method == "PUT" for r in self.calls))

    def test_busy(self):
        self.turn("cancel appointment")
        self.turn("1")
        with self.main.agent_service.sessions.turn(self.cid) as ready:
            self.assertTrue(ready)
            r = self.client.post(
                "/ai/chat",
                json={"message": "confirm", "conversation_id": self.cid},
                headers={"Authorization": "Bearer fixture"},
            )
            self.assertEqual(r.status_code, 409)
        self.assertFalse(any(r.method == "PUT" for r in self.calls))

    def test_switch(self):
        self.turn("book appointment")
        self.assertIn("switch", self.turn("cancel appointment")["response"])
        self.assertIn("continue", self.turn("no")["response"])
        self.turn("cancel appointment")
        self.assertIn("appointments", self.turn("yes")["data"])
        self.assertFalse(any(r.method == "PUT" for r in self.calls))

    def test_corrupt_session(self):
        cid = self.turn("hello")["conversation_id"]
        self.cache.set("chat_session:" + cid, "not json")
        self.assertNotEqual(cid, self.turn("hello")["conversation_id"])

    def test_expired_session(self):
        cid = self.turn("cancel appointment")["conversation_id"]
        self.cache.delete("chat_session:" + cid)
        self.assertNotEqual(cid, self.turn("confirm")["conversation_id"])
        self.assertFalse(any(r.method == "PUT" for r in self.calls))

    def test_cancel_page_two(self):
        self.turn("cancel appointment page 2")
        self.assertEqual(self.calls[-1].url.params["page"], "1")

    def test_repeat_confirmation(self):
        for msg in [
            "cancel appointment",
            "Cancel #1",
            "✅ Confirm cancellation",
            "confirm",
        ]:
            self.turn(msg)
        self.assertEqual(sum(r.method == "PUT" for r in self.calls), 1)

    def test_change_date(self):
        for msg in [
            "book appointment",
            "Dentist",
            "1",
            "tomorrow",
            "15:30",
            "Change date",
            "day after tomorrow",
        ]:
            body = self.turn(msg)
        self.assertEqual(
            body["data"]["date"], str(clinic_now().date() + timedelta(days=2))
        )

    def test_forbidden_write(self):
        self.turn("cancel appointment")
        self.turn("1")

        async def deny(req, **kwargs):
            if req.method == "PUT":
                return httpx.Response(403, request=req)
            return await self.send(req)

        with patch.object(httpx.AsyncClient, "send", staticmethod(deny)):
            r = self.client.post(
                "/ai/chat",
                json={"message": "confirm", "conversation_id": self.cid},
                headers={"Authorization": "Bearer fixture"},
            )
            self.assertEqual(r.status_code, 403)

    def test_unavailable_identity(self):
        self.status = 503
        r = self.client.post(
            "/ai/chat",
            json={"message": "my appointments"},
            headers={"Authorization": "Bearer fixture"},
        )
        self.assertEqual(r.status_code, 503)

    def test_invalid_selection(self):
        self.turn("reschedule appointment")
        for msg in ["0", "-1", "99"]:
            body = self.turn(msg)
            self.assertIsNone(body["data"])
        self.assertFalse(any(r.method == "PUT" for r in self.calls))


class Helpers(unittest.TestCase):
    def test_times(self):
        am = AppointmentManager("https://java.invalid")
        for raw, want in [
            ("3:30pm", "15:30:00"),
            ("12 am", "00:00:00"),
            ("12pm", "12:00:00"),
            ("10:15:00", "10:15:00"),
            ("24:01", None),
            ("13pm", None),
            ("12:99", None),
        ]:
            self.assertEqual(am.parse_time_from_text(raw), want, raw)

    def test_dates(self):
        am = AppointmentManager("https://java.invalid")
        self.assertEqual(
            am.parse_date_from_text("day after tomorrow"),
            str(clinic_now().date() + timedelta(days=2)),
        )
        self.assertEqual(am.parse_date_from_text("2031-12-01"), "2031-12-01")
        self.assertIsNone(am.parse_date_from_text("2031-02-29"))
