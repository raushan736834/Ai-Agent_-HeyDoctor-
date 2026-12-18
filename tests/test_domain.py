import unittest
from unittest.mock import AsyncMock, patch

import httpx
from pydantic import ValidationError

from models.domain import (
    AppointmentInfo,
    AppointmentPage,
    CancellationPolicy,
    CancellationResult,
    CheckoutResult,
    DoctorInfo,
    SlotInfo,
    SpecialistInfo,
    SpringResult,
)
from models.state import BookingContext, CancellationContext
from services.appointment_manager import AppointmentManager

ROW = dict(
    appointmentId="a1",
    doctorId="d1",
    doctorName="Example",
    appointmentDate="2032-02-29",
    appointmentTime="09:30",
    specialization="ENT",
    status="BOOKED",
)
DOC = dict(
    doctorId="d1",
    firstName="Test",
    lastName="Example",
    professional={
        "specialization": "ENT",
        "yearOfExp": "8 years",
        "consultationFees": 450,
        "license": "hidden",
    },
    clinicInfos={"clinicName": "Example Clinic"},
    email="private@example.org",
    documents=["hidden"],
)


class DomainTest(unittest.TestCase):
    def test_doctor_projection(self):
        doctor = DoctorInfo.model_validate(DOC)
        self.assertEqual(doctor.consultation_fee, 450)
        self.assertEqual(doctor.clinic_name, "Example Clinic")
        self.assertEqual(doctor.experience, "8 years")
        self.assertEqual(doctor.model_dump()["doctorId"], "d1")
        self.assertNotIn("hidden", doctor.model_dump_json())
        self.assertNotIn("email", doctor.model_dump())
        self.assertEqual(
            DoctorInfo.model_validate_json(doctor.model_dump_json()), doctor
        )

    def test_session_roundtrip(self):
        booking = BookingContext(available_doctors=[DOC])
        self.assertIsInstance(
            BookingContext.model_validate_json(
                booking.model_dump_json()
            ).available_doctors[0],
            DoctorInfo,
        )
        cancel = CancellationContext(
            user_appointments=[ROW], selected_appointment_details=ROW
        )
        restored = CancellationContext.model_validate_json(cancel.model_dump_json())
        self.assertIsInstance(restored.selected_appointment_details, AppointmentInfo)
        self.assertEqual(restored.user_appointments[0].specialty, "ENT")
        self.assertEqual(
            restored.model_dump()["user_appointments"][0]["specialization"], "ENT"
        )

    def test_invalid_appointment(self):
        for changes in [
            dict(appointmentId="../other"),
            dict(appointmentDate="2031-02-29"),
            dict(appointmentTime="12:70"),
            dict(status="UNKNOWN"),
            dict(doctorId=None),
        ]:
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                AppointmentInfo.model_validate(ROW | changes)

    def test_pagination(self):
        for total in [False, 0, -1, "1"]:
            with self.assertRaises(ValidationError):
                AppointmentPage.model_validate(dict(content=[ROW], totalElements=total))

    def test_false_success(self):
        for ok in [False, 1, "true", None]:
            with self.assertRaises(ValidationError):
                SpringResult[None].model_validate(dict(success=ok, data=None))
        with self.assertRaises(ValidationError):
            CancellationPolicy.model_validate({"eligible": "false"})

    def test_slot(self):
        self.assertFalse(
            SlotInfo(slotId="s", slotTime="14:00", status="BOOKED").available
        )
        for value in ["24:00", "09:60", "9am", "12:00:00+01:00"]:
            with self.assertRaises(ValidationError):
                SlotInfo(slotId="s", slotTime=value, status="AVAILABLE")

    def test_checkout(self):
        self.assertEqual(
            CheckoutResult(slot_id="slot", doctor_id="doc").model_dump(),
            {
                "action": "CHECKOUT",
                "slotId": "slot",
                "doctorId": "doc",
                "booking_confirmed": False,
            },
        )
        with self.assertRaises(ValidationError):
            CheckoutResult(slot_id="slot", doctor_id="doc", booking_confirmed=True)

    def test_cancellation(self):
        with self.assertRaises(ValidationError):
            CancellationResult(appointmentId="a", status="BOOKED")

    def test_specialist(self):
        with self.assertRaises(ValidationError):
            SpecialistInfo(specialist=" ")


class BoundaryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.manager = AppointmentManager("https://example.invalid")

    def reply(self, data):
        return httpx.Response(
            200,
            json={"success": True, "data": data},
            request=httpx.Request("GET", "https://example.invalid"),
        )

    async def test_bad_slot_never_locked(self):
        self.manager._http_get = AsyncMock(
            return_value=self.reply(
                [dict(slotId="", slotTime="11:00", status="AVAILABLE")]
            )
        )
        self.manager._http_post = AsyncMock()
        with self.assertRaises(ValidationError):
            await self.manager.reserve("d1", "2032-02-29", "11:00", "fixture")
        self.manager._http_post.assert_not_awaited()

    async def test_wrong_page(self):
        self.manager._http_get = AsyncMock(
            return_value=self.reply(dict(content=[ROW], totalElements=1, number=1))
        )
        self.assertFalse(
            (await self.manager.get_user_appointments("fixture", page=0))["success"]
        )

    async def test_wrong_cancellation(self):
        with patch.object(httpx.AsyncClient, "put", new_callable=AsyncMock) as put:
            put.return_value = self.reply(
                dict(appointmentId="other", status="CANCELLED")
            )
            self.assertFalse(
                (await self.manager.cancel_appointment("a1", "fixture"))["success"]
            )
