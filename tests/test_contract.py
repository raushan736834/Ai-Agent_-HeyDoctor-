import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient

from models.state import BookingContext, BookingState
from services.appointment_manager import AppointmentManager
from services.booking_state_machine import BookingStateMachine


class AgentTest(unittest.TestCase):
    def test_chat(self):
        with (
            patch.dict(
                "os.environ",
                {"OLLAMA_ENABLED": "false", "REDIS_ALLOW_FALLBACK": "true"},
            ),
            patch("redis.Redis", side_effect=ConnectionError()),
        ):
            import main

            with TestClient(main.app, base_url="https://testserver") as client:

                def turn(message, headers=None):
                    return client.post(
                        "/ai/chat", json={"message": message}, headers=headers
                    )

                self.assertEqual(
                    turn("book appointment").json()["error_code"], "LOGIN_REQUIRED"
                )
                self.assertEqual(turn("hello").status_code, 200)
                headers = {"Authorization": "Bearer fixture"}
                with patch.object(
                    httpx.AsyncClient, "get", new_callable=AsyncMock
                ) as get:
                    get.return_value = httpx.Response(401)
                    self.assertEqual(turn("hello", headers).status_code, 401)
                    get.return_value = httpx.Response(
                        200,
                        json={"email": "me"},
                        request=httpx.Request("GET", "https://example.org"),
                    )
                    with patch.object(
                        AppointmentManager,
                        "get_user_appointments",
                        new_callable=AsyncMock,
                    ) as fetch:
                        fetch.return_value = {"success": True, "data": [], "total": 0}
                        self.assertEqual(
                            turn("past appointments page 2", headers).status_code, 200
                        )
                        fetch.assert_awaited_once_with("fixture", status="PAST", page=1)


class ReservationTest(unittest.IsolatedAsyncioTestCase):
    async def test_booking_waits_for_checkout(self):
        manager = AppointmentManager("https://example.org")
        manager.reserve = AsyncMock(return_value="slot1")
        ctx = BookingContext(
            state=BookingState.CONFIRMING,
            selected_doctor_id="doc",
            selected_date="2030-01-02",
            selected_time="10:30",
        )
        _, updated, _, data = await BookingStateMachine(manager).process_step(
            "me", "confirm", ctx, "fixture"
        )
        self.assertTrue(updated.is_terminal())
        self.assertFalse(data["booking_confirmed"])
        self.assertEqual(data["slotId"], "slot1")
