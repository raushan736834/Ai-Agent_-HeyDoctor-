"""Exercise the real ChatOllama adapter with a simulated HTTP transport."""

import asyncio
import json
import unittest
from unittest.mock import patch

import httpx
from pydantic import ValidationError

from config.settings import Settings
from llm.base import ProviderError
from llm.factory import create_provider
from models.llm import AnswerOutput, TriageOutput
from prompts import templates
from services.appointment_manager import AppointmentManager
from services.conversation_orchestrator import StandaloneHandlers
from services.intent_classifier import IntentClassifier
from services.symptom_triage import SymptomTriageService


class ProviderTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = Settings(
            _env_file=None,
            ollama_enabled=True,
            llm_provider="ollama",
            ollama_base_url="http://ollama.invalid",
            ollama_model="fixture",
        )
        self.calls = []
        self.answer = {"answer": "Hello"}

        async def send(transport, request):
            self.calls.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "model": "fixture",
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(self.answer),
                    },
                    "done": True,
                },
                request=request,
            )

        self.enterContext(
            patch.object(httpx.AsyncHTTPTransport, "handle_async_request", send)
        )
        self.provider = create_provider(self.settings)

    async def test_model(self):
        result = await self.provider.generate(
            templates.GENERAL, {"message": "Hi"}, AnswerOutput
        )
        self.assertEqual(result.answer, "Hello")
        req = self.calls[0]
        self.assertEqual(req["model"], "fixture")
        self.assertEqual([m["role"] for m in req["messages"]], ["system", "user"])
        self.assertIn("answer", req["format"]["properties"])

    async def test_intent(self):
        self.answer = {"intent": "SEARCH_DOCTOR", "entities": {"specialty": "ENT"}}
        result = await IntentClassifier(self.provider).classify(
            "where can I get my ears checked?"
        )
        self.assertEqual(result.entities["specialty"], "ENT")
        self.assertEqual(result.intent, "SEARCH_DOCTOR")

    async def test_invalid_intent_falls_back(self):
        self.answer = {"intent": "UNSUPPORTED"}
        result = await IntentClassifier(self.provider).classify("find dentist")
        self.assertEqual(result.intent, "SEARCH_DOCTOR")
        self.assertTrue(self.calls)

    async def test_keyword(self):
        self.answer = {"keyword": "Rao"}
        am = AppointmentManager("http://example.invalid", self.provider)
        self.assertEqual(await am._extract_search_keyword("find Dr Rao"), "Rao")

    async def test_triage(self):
        self.answer = {
            "urgency": "URGENT",
            "recommended_specialty": "ENT",
            "advice": "Seek care promptly.",
        }
        result = await SymptomTriageService(self.provider).analyze_symptoms("earache")
        self.assertEqual(result["urgency"], "URGENT")
        self.assertEqual(result["recommended_specialty"], "ENT")
        self.assertIn("automated", result["disclaimer"])

    async def test_bad_model(self):
        self.answer = {"urgency": "ROUTINE"}
        result = await SymptomTriageService(self.provider).analyze_symptoms(
            "high fever"
        )
        self.assertEqual(result["urgency"], "URGENT")

    async def test_no_model_disclaimer_override(self):
        self.answer = {
            "urgency": "URGENT",
            "recommended_specialty": "ENT",
            "advice": "Seek care",
            "disclaimer": "untrusted",
        }
        with self.assertRaises(ProviderError):
            await self.provider.generate(templates.TRIAGE, {}, TriageOutput)

    async def test_emergency_with_model(self):
        result = await SymptomTriageService(self.provider).analyze_symptoms(
            "chest pain"
        )
        self.assertEqual(result["urgency"], "EMERGENCY")
        self.assertFalse(self.calls)

    async def test_deadline(self):
        async def wait(*args, **kwargs):
            await asyncio.sleep(10)

        self.provider.timeout = 0.02
        with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", wait):
            with self.assertRaisesRegex(ProviderError, "deadline"):
                await asyncio.wait_for(
                    self.provider.generate("test", {}, AnswerOutput), 1
                )

    async def test_cancellation_propagates(self):
        entered = asyncio.Event()

        async def pending(*args, **kwargs):
            entered.set()
            await asyncio.sleep(10)

        with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", pending):
            task = asyncio.create_task(self.provider.generate("test", {}, AnswerOutput))
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_transport_interruption(self):
        with patch.object(
            httpx.AsyncHTTPTransport,
            "handle_async_request",
            side_effect=asyncio.CancelledError,
        ):
            with self.assertRaises(ProviderError):
                await self.provider.generate("test", {}, AnswerOutput)

    async def test_turn_recovery(self):
        import fakeredis

        from services.service import AIAgentService

        with patch(
            "redis.Redis", return_value=fakeredis.FakeRedis(decode_responses=True)
        ):
            service = AIAgentService(self.settings)
        with patch.object(
            httpx.AsyncHTTPTransport,
            "handle_async_request",
            side_effect=httpx.ConnectError("offline"),
        ) as send:
            response = await service.process_message(
                "guest:fixture", "What are your hours?"
            )
            self.assertTrue(response.success)
            self.assertEqual(send.await_count, 1)
        responses = iter(
            [{"intent": "PATIENT_QUERY"}, {"answer": "Please contact the clinic."}]
        )

        async def restored(transport, req):
            return httpx.Response(
                200,
                json={
                    "model": "fixture",
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(next(responses)),
                    },
                    "done": True,
                },
                request=req,
            )

        with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", restored):
            response = await service.process_message(
                "guest:fixture",
                "What are your hours?",
                conversation_id=response.conversation_id,
            )
            self.assertEqual(response.response, "Please contact the clinic.")

    async def test_outage(self):
        with patch.object(
            httpx.AsyncHTTPTransport,
            "handle_async_request",
            side_effect=httpx.ConnectError("offline"),
        ):
            am = AppointmentManager("https://example.invalid", self.provider)
            self.assertEqual(
                await am._extract_search_keyword("find a dentist"), "dentist"
            )
            text, _, _ = await StandaloneHandlers(
                am, None, self.provider
            ).handle_general_query("hours?", None)
            self.assertIn("finding doctors", text)

    def test_configuration(self):
        self.assertIsNone(
            create_provider(Settings(_env_file=None, ollama_enabled=False))
        )
        self.assertIsNone(
            create_provider(Settings(_env_file=None, llm_provider="disabled"))
        )
        for bad in [
            {"llm_timeout_seconds": 0},
            {"llm_provider": "unknown"},
            {"clinic_zone": "Bad/Zone"},
        ]:
            with self.assertRaises(ValidationError):
                Settings(_env_file=None, **bad)
