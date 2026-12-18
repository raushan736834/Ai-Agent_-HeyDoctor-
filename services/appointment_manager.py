import logging
import re
from datetime import datetime, timedelta
from datetime import time as clock_time
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import httpx

from config.settings import Settings
from llm.base import LLMProvider, ProviderError
from models.domain import (
    AppointmentPage,
    CancellationPolicy,
    CancellationResult,
    DoctorInfo,
    SlotInfo,
    SpecialistInfo,
    SpringResult,
)
from models.llm import KeywordOutput
from prompts import templates


def clinic_now(settings: Settings | None = None):
    return datetime.now(ZoneInfo((settings or Settings()).clinic_zone))


class BackendAccessError(Exception):
    def __init__(self, status):
        self.status = status


def check_access(response):
    if response.status_code in (401, 403):
        raise BackendAccessError(response.status_code)


def requested_page(message):
    match = re.search(r"\bpage\s+([1-9][0-9]{0,5})\b", message, re.I)
    return int(match[1]) - 1 if match else 0


class AppointmentManager:
    """Backend REST client for the HeyDoctor appointment system."""

    def __init__(
        self,
        backend_url: str,
        model: LLMProvider | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.settings = settings or Settings()
        self.backend_url = backend_url.rstrip("/")
        self.logger = logging.getLogger(__name__)
        self.model = model

    # ------------------------------------------------------------------
    # Private HTTP helpers (always async, always fresh client per call)
    # ------------------------------------------------------------------

    async def _http_get(
        self,
        path: str,
        params: Optional[Dict] = None,
        headers: Optional[Dict] = None,
    ) -> httpx.Response:
        async with httpx.AsyncClient(
            timeout=self.settings.backend_timeout_seconds
        ) as client:
            return await client.get(
                f"{self.backend_url}{path}",
                params=params,
                headers=headers or {},
            )

    async def _http_post(
        self,
        path: str,
        json: Optional[Dict] = None,
        headers: Optional[Dict] = None,
    ) -> httpx.Response:
        async with httpx.AsyncClient(
            timeout=self.settings.backend_timeout_seconds
        ) as client:
            return await client.post(
                f"{self.backend_url}{path}",
                json=json,
                headers=headers or {},
            )

    async def search_doctors(self, keyword: str) -> Dict[str, Any]:
        """Search for doctors by keyword (name, specialty, city)."""
        if not keyword or not keyword.strip():
            return {
                "success": False,
                "message": "Search keyword cannot be empty",
                "data": [],
                "error_code": "INVALID_KEYWORD",
            }
        keyword = keyword.strip()
        if len(keyword) < 2:
            return {
                "success": False,
                "message": "Search keyword must be at least 2 characters long",
                "data": [],
                "error_code": "KEYWORD_TOO_SHORT",
            }

        try:
            response = await self._http_get(
                "/api/public/search", params={"keyword": keyword}
            )
            if response.status_code == 200:
                doctors = (
                    SpringResult[list[DoctorInfo]].model_validate(response.json()).data
                )
                return {
                    "success": True,
                    "message": f"Found {len(doctors)} doctor(s)",
                    "data": doctors,
                }
            elif response.status_code == 404:
                return {
                    "success": False,
                    "message": f"No doctors found for '{keyword}'",
                    "data": [],
                    "error_code": "NOT_FOUND",
                }
            return {
                "success": False,
                "message": f"Server error (status {response.status_code})",
                "data": [],
                "error_code": "SERVER_ERROR",
            }
        except httpx.TimeoutException:
            self.logger.error("Timeout searching doctors")
            return {
                "success": False,
                "message": "Request timed out. Please try again.",
                "data": [],
                "error_code": "TIMEOUT",
            }
        except httpx.RequestError as exc:
            self.logger.error("Network error searching doctors: %s", exc)
            return {
                "success": False,
                "message": "Unable to connect to server.",
                "data": [],
                "error_code": "NETWORK_ERROR",
            }
        except Exception as exc:
            self.logger.error("Error searching doctors: %s", exc, exc_info=True)
            return {
                "success": False,
                "message": "An unexpected error occurred.",
                "data": [],
                "error_code": "UNKNOWN_ERROR",
            }

    async def get_doctor_by_id(self, doctor_id: str) -> Dict[str, Any]:
        """Get doctor details by ID."""
        if not isinstance(doctor_id, str) or not re.fullmatch(
            r"[a-zA-Z0-9_-]{1,255}", doctor_id
        ):
            return {
                "success": False,
                "message": "Doctor ID cannot be empty",
                "data": None,
                "error_code": "INVALID_DOCTOR_ID",
            }
        try:
            response = await self._http_get(
                f"/api/public/getDoctor/{doctor_id.strip()}"
            )
            if response.status_code == 200:
                doctor = SpringResult[DoctorInfo].model_validate(response.json()).data
                if doctor.doctor_id != doctor_id:
                    raise ValueError("Mismatched doctor")
                return {
                    "success": True,
                    "message": "Doctor found",
                    "data": doctor,
                }
            elif response.status_code == 404:
                return {
                    "success": False,
                    "message": f"Doctor '{doctor_id}' not found",
                    "data": None,
                    "error_code": "DOCTOR_NOT_FOUND",
                }
            return {
                "success": False,
                "message": f"Server error (status {response.status_code})",
                "data": None,
                "error_code": "SERVER_ERROR",
            }
        except Exception as exc:
            self.logger.error(
                "Error getting doctor %s: %s", doctor_id, exc, exc_info=True
            )
            return {
                "success": False,
                "message": "Error fetching doctor details.",
                "data": None,
                "error_code": "UNKNOWN_ERROR",
            }

    async def get_specialists(self) -> list[SpecialistInfo]:
        """Get list of all specialties."""
        try:
            response = await self._http_get("/api/public/getSpecialist")
            if response.status_code == 200:
                return (
                    SpringResult[list[SpecialistInfo]]
                    .model_validate(response.json())
                    .data
                )
        except Exception as exc:
            self.logger.error("Error getting specialists: %s", exc, exc_info=True)
        return []

    async def get_available_slots(self, doctor_id: str, date: str) -> Dict[str, Any]:
        """Get available time slots for a doctor on a specific date"""
        # Validate inputs
        if not isinstance(doctor_id, str) or not re.fullmatch(
            r"[a-zA-Z0-9_-]{1,255}", doctor_id
        ):
            return {
                "success": False,
                "message": "Doctor ID cannot be empty",
                "data": [],
                "error_code": "INVALID_DOCTOR_ID",
            }

        if not date or not date.strip():
            return {
                "success": False,
                "message": "Date cannot be empty",
                "data": [],
                "error_code": "INVALID_DATE",
            }

        # Validate date format (ISO format YYYY-MM-DD)
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date.strip()):
            return {
                "success": False,
                "message": "Date must be in YYYY-MM-DD format",
                "data": [],
                "error_code": "INVALID_DATE_FORMAT",
            }

        try:
            # Validate date is not in the past
            from datetime import datetime

            date_obj = datetime.strptime(date.strip(), "%Y-%m-%d").date()
            if date_obj < clinic_now(self.settings).date():
                return {
                    "success": False,
                    "message": "Cannot book appointments for past dates",
                    "data": [],
                    "error_code": "PAST_DATE",
                }
        except ValueError:
            return {
                "success": False,
                "message": "Invalid date value",
                "data": [],
                "error_code": "INVALID_DATE_VALUE",
            }

        try:
            response = await self._http_get(
                "/api/slots",
                params={"doctorId": doctor_id.strip(), "date": date.strip()},
            )

            if response.status_code == 200:
                slots = (
                    SpringResult[list[SlotInfo]].model_validate(response.json()).data
                )
                available_slots = [slot.slot_time for slot in slots if slot.available]
                return {
                    "success": True,
                    "message": f"Found {len(available_slots)} available slot(s)",
                    "data": available_slots,
                }
            elif response.status_code == 404:
                return {
                    "success": False,
                    "message": "No slots found for the selected date",
                    "data": [],
                    "error_code": "NO_SLOTS_FOUND",
                }
            else:
                return {
                    "success": False,
                    "message": f"Server error while fetching slots (Status: {response.status_code})",
                    "data": [],
                    "error_code": "SERVER_ERROR",
                }
        except httpx.TimeoutException:
            self.logger.error(
                "Timeout fetching slots for doctor %s on %s", doctor_id, date
            )
            return {
                "success": False,
                "message": "Request timed out. Please try again.",
                "data": [],
                "error_code": "TIMEOUT",
            }
        except httpx.RequestError as exc:
            self.logger.error("Network error fetching slots: %s", exc)
            return {
                "success": False,
                "message": "Unable to connect to server.",
                "data": [],
                "error_code": "NETWORK_ERROR",
            }
        except Exception as e:
            self.logger.error("Error getting slots: %s", e, exc_info=True)
            return {
                "success": False,
                "message": "An unexpected error occurred while fetching available slots",
                "data": [],
                "error_code": "UNKNOWN_ERROR",
            }

    def parse_date_from_text(self, text: str) -> Optional[str]:
        """Parse natural language date into ISO format"""
        text_lower = text.lower()
        today = clinic_now(self.settings).date()

        # Handle relative dates
        if "today" in text_lower:
            return today.isoformat()
        elif "day after tomorrow" in text_lower:
            return (today + timedelta(days=2)).isoformat()
        elif "tomorrow" in text_lower:
            return (today + timedelta(days=1)).isoformat()
        elif "next week" in text_lower:
            return (today + timedelta(days=7)).isoformat()

        # Handle specific days
        days_map = {
            "monday": 0,
            "tuesday": 1,
            "wednesday": 2,
            "thursday": 3,
            "friday": 4,
            "saturday": 5,
            "sunday": 6,
        }

        for day_name, day_num in days_map.items():
            if day_name in text_lower:
                days_ahead = day_num - today.weekday()
                if days_ahead <= 0:
                    days_ahead += 7
                return (today + timedelta(days=days_ahead)).isoformat()

        match = re.search(
            r"\b(\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[-/]\d{1,2}[-/](?:\d{4}|\d{2}))\b", text
        )
        if match:
            raw = match[1].replace("/", "-")
            for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d-%m-%y"):
                try:
                    return datetime.strptime(raw, fmt).date().isoformat()
                except ValueError:
                    continue
        return None

    def parse_time_from_text(self, text: str) -> Optional[str]:
        for match in re.finditer(
            r"(?<![\d:])(\d{1,2})(?::(\d{2})(?::(\d{2}))?)?(?:\s*(am|pm))?(?![\w:])",
            text.lower(),
        ):
            hour, minute, second, suffix = match.groups()
            if minute is None and not suffix:
                continue
            h = int(hour)
            if suffix:
                if not 1 <= h <= 12:
                    return None
                h = h % 12 + (12 if suffix == "pm" else 0)
            try:
                return clock_time(h, int(minute or 0), int(second or 0)).isoformat()
            except ValueError:
                return None
        return None

    def format_available_slots(self, slots: List[str]) -> str:
        """Format available time slots for display"""
        if not slots:
            return "No available slots"

        # Group by AM/PM
        am_slots = [s for s in slots if int(s.split(":")[0]) < 12]
        pm_slots = [s for s in slots if int(s.split(":")[0]) >= 12]

        result = []
        if am_slots:
            formatted_am = [self._format_time_12hr(s) for s in am_slots[:5]]
            result.append(f"Morning: {', '.join(formatted_am)}")

        if pm_slots:
            formatted_pm = [self._format_time_12hr(s) for s in pm_slots[:5]]
            result.append(f"Afternoon/Evening: {', '.join(formatted_pm)}")

        return "\n".join(result)

    def _format_time_12hr(self, time_24hr: str) -> str:
        """Convert 24-hour time to 12-hour format"""
        parts = time_24hr.split(":")
        hour = int(parts[0])
        minute = parts[1] if len(parts) > 1 else "00"

        if hour == 0:
            return f"12:{minute} AM"
        elif hour < 12:
            return f"{hour}:{minute} AM"
        elif hour == 12:
            return f"12:{minute} PM"
        else:
            return f"{hour - 12}:{minute} PM"

    async def _extract_search_keyword(self, message: str) -> str:
        """Extract search keyword (specialty/doctor name) from message using AI with rule-based fallback"""

        # --- AI-Powered Extraction (primary) ---
        if re.fullmatch(
            r"(?:please )?(?:book|schedule|reserve)(?: (?:an? |my )?appointment)?[.!?]?",
            message.strip(),
            re.I,
        ):
            return ""
        if self.model:
            self.logger.info(
                "AI is extracting Specialist or Doctor name from user message"
            )
            try:
                result = await self.model.generate(
                    templates.KEYWORD, {"message": message}, KeywordOutput
                )
                keyword = result.keyword or ""

                # Reject the NONE sentinel, empty responses, and generic blacklisted words
                blacklist = {
                    "none",
                    "doctor",
                    "specialist",
                    "appointment",
                    "booking",
                    "hospital",
                    "clinic",
                    "hi",
                    "hello",
                    "hii",
                    "hey",
                    "ok",
                    "okay",
                    "yes",
                    "no",
                    "thanks",
                    "bye",
                    "book",
                    "find",
                    "search",
                    "need",
                    "want",
                    "show",
                    "get",
                    "check",
                    "",
                }
                if keyword.lower() not in blacklist and len(keyword) <= 50:
                    return keyword
            except ProviderError:
                self.logger.warning(
                    "Keyword extraction unavailable. Using search rules."
                )

        # --- Rule-Based Fallback ---
        message_lower = message.lower()

        # Common specialty keywords
        specialties = [
            "cardiologist",
            "dermatologist",
            "orthopedic",
            "pediatrician",
            "dentist",
            "gynecologist",
            "neurologist",
            "psychiatrist",
            "ophthalmologist",
            "ent",
            "gastroenterologist",
            "general physician",
            "physician",
            "surgeon",
        ]

        for specialty in specialties:
            if re.search(r"\b" + re.escape(specialty) + r"\b", message_lower):
                return specialty

        name = re.search(r"\bdr\.?\s+([\w-]+)", message_lower)
        if name:
            return name[1]
        # Extract quoted text
        quoted = re.search(r'"([^"]+)"', message)
        if quoted:
            return quoted.group(1)

        # Extract word after 'for'
        for_match = re.search(r"\bfor\s+(\w+)", message_lower)
        if for_match and for_match[1] not in {"a", "an", "the", "doctor", "me"}:
            return for_match.group(1)

        # Return last meaningful word
        skip_words = {
            "doctor",
            "specialist",
            "find",
            "search",
            "need",
            "want",
            "book",
            "booking",
            "schedule",
            "appointment",
            "with",
            "for",
            "to",
            "i",
            "a",
            "an",
            "the",
            "me",
            "please",
        }
        words = message.split()
        for word in reversed(words):
            cleaned = word.strip(".,!?").lower()
            if cleaned and cleaned not in skip_words:
                return cleaned

        return ""

    async def cancellation_eligible(self, appointment_id, token):
        try:
            result = await self._http_get(
                f"/appointment/user/appointments/{appointment_id}/cancellation-policy",
                headers={"Authorization": f"Bearer {token}"},
            )
            check_access(result)
            result.raise_for_status()
            return (
                SpringResult[CancellationPolicy]
                .model_validate(result.json())
                .data.eligible
            )
        except (httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError):
            return None

    async def get_user_appointments(
        self, jwt_token: str, status: str = "ALL", page: int = 0
    ) -> Dict:
        selected = "ACTIVE" if status == "UPCOMING" else status
        try:
            result = await self._http_get(
                "/appointment/user/appointments",
                params={"filter": selected, "page": page, "size": 10},
                headers={"Authorization": f"Bearer {jwt_token}"},
            )
            check_access(result)
            result.raise_for_status()
            appointments = (
                SpringResult[AppointmentPage].model_validate(result.json()).data
            )
            if appointments.number is not None and appointments.number != page:
                raise ValueError("Unexpected page")
            return {
                "success": True,
                "data": appointments.content,
                "total": appointments.total_elements,
            }
        except (httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError):
            return {
                "success": False,
                "message": "Could not retrieve your appointments.",
            }

    async def reserve(self, doctor_id, date, time, token):
        headers = {"Authorization": f"Bearer {token}"}
        result = await self._http_get(
            "/api/slots", params={"doctorId": doctor_id, "date": date}
        )
        result.raise_for_status()
        slots = SpringResult[list[SlotInfo]].model_validate(result.json()).data
        selected = datetime.fromisoformat(f"{date}T{time}").time()
        for slot in slots:
            if (
                slot.available
                and datetime.fromisoformat(f"{date}T{slot.slot_time}").time()
                == selected
            ):
                response = await self._http_post(
                    "/api/slots/lock", json={"slotId": slot.slot_id}, headers=headers
                )
                check_access(response)
                response.raise_for_status()
                SpringResult[None].model_validate(response.json())
                return slot.slot_id
        raise ValueError("Slot unavailable")

    async def _change(self, action, payload, token):
        async with httpx.AsyncClient(
            timeout=self.settings.backend_timeout_seconds
        ) as client:
            response = await client.put(
                f"{self.backend_url}/appointment/common/{action}-appointment",
                json=payload,
                headers={"Authorization": f"Bearer {token}"},
            )
        check_access(response)
        if response.is_success:
            try:
                if action == "cancel":
                    cancellation = (
                        SpringResult[CancellationResult]
                        .model_validate(response.json())
                        .data
                    )
                    if cancellation.appointment_id == payload["appointmentId"]:
                        return {"success": True, "data": cancellation}
                else:
                    SpringResult[None].model_validate(response.json())
                    return {"success": True, "data": {}}
            except ValueError:
                self.logger.warning("Invalid appointment change response")
        return {
            "success": False,
            "message": "Unable to confirm the change. Check your appointments before retrying.",
        }

    async def cancel_appointment(self, appointment_id, jwt_token, reason=None):
        return await self._change(
            "cancel", {"appointmentId": appointment_id, "reason": reason}, jwt_token
        )

    async def reschedule_appointment(self, appointment_id, reschedule_data, jwt_token):
        slot = await self.reserve(
            reschedule_data["doctorId"],
            reschedule_data["newDate"],
            reschedule_data["newSlotTime"],
            jwt_token,
        )
        return await self._change(
            "reschedule",
            {"appointmentId": appointment_id, "newSlotId": slot},
            jwt_token,
        )
