# services/intent_classifier.py
"""
IntentClassifier – detects user intent and extracts entities.

Design decisions
----------------
* Uses the shared LangChain chat model (Ollama/Gemma).
* Uses a Pydantic schema for constrained model output.
* Falls back to a deterministic rule-based classifier when the model fails.
* Never trusts raw LLM output for backend operations – it only classifies.
* Avoids classifying workflow-continuation messages as new workflow starts when
  an active flow is already running (the router handles that distinction).
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, Optional

from llm.base import LLMProvider, ProviderError
from models.enum import IntentType
from models.llm import IntentOutput
from models.state import FlowType
from prompts import templates
from services.workflow_router import INTENT_TO_FLOW

logger = logging.getLogger(__name__)

# Map of intent string values that represent workflow-start intents
WORKFLOW_INTENTS: frozenset[str] = frozenset(
    {
        IntentType.BOOK_APPOINTMENT.value,
        IntentType.CANCEL_APPOINTMENT.value,
        IntentType.RESCHEDULE_APPOINTMENT.value,
    }
)

# Keywords the rule-based fallback uses to detect cancel-*policy* vs
# cancel-*appointment* (important distinction – one starts a workflow).
_POLICY_PHRASES = ("policy", "refund", "how to cancel", "cancellation policy")


class ClassificationResult:
    """Value object returned by the classifier."""

    __slots__ = ("intent", "entities", "raw_response")

    def __init__(
        self,
        intent: str,
        entities: Optional[Dict[str, Any]] = None,
        raw_response: str = "",
    ) -> None:
        self.intent = intent
        self.entities: Dict[str, Any] = entities or {}
        self.raw_response = raw_response

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"ClassificationResult(intent={self.intent!r}, entities={self.entities!r})"
        )


class IntentClassifier:
    """
    Classifies user intent using a LangChain chat model with rule-based fallback.

    Parameters
    ----------
    model:
        An asynchronous LLMProvider, or None for deterministic rules.
    """

    def __init__(self, model: LLMProvider | None) -> None:
        self._model = model

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def classify(
        self,
        message: str,
        conversation_history: str = "",
        active_flow: FlowType = FlowType.NONE,
    ) -> ClassificationResult:
        """
        Classify *message* and extract entities.

        Parameters
        ----------
        message:
            The raw user message.
        conversation_history:
            Recent turns formatted as plain text (used as LLM context).
        active_flow:
            The currently active workflow.  When a workflow is active the
            classifier biases *away* from starting a new workflow so that
            ordinary responses inside a flow are not misclassified.
        """
        ml = message.strip("✅❌ ").lower().rstrip("?!.")
        if ml in {"hello", "hey", "hi", "hii"}:
            return ClassificationResult(intent=IntentType.GREETING.value)
        if re.fullmatch(
            r"(?:show |view |list )?(?:my )?(?:all |past |active |expired |completed |canceled |cancelled |upcoming )?(?:appointments|bookings)(?: page [1-9][0-9]*)?[?.!]?",
            message.strip(),
            re.I,
        ):
            return ClassificationResult(intent=IntentType.VIEW_APPOINTMENTS.value)
        if active_flow != FlowType.NONE and ml in {
            "confirm",
            "confirm cancellation",
            "confirm reschedule",
            "go back",
            "back",
            "change time",
            "change date",
            "exit",
            "stop",
            "cancel",
            "abort",
        }:
            return ClassificationResult(
                intent=next(k for k, v in INTENT_TO_FLOW.items() if v == active_flow)
            )
        if active_flow != FlowType.NONE and re.fullmatch(
            r"(?:yes|no|confirm|tomorrow|today|[0-9]+|[0-9]{1,2}:[0-9]{2}(?: am| pm)?)",
            message.strip(),
            re.I,
        ):
            return ClassificationResult(
                intent=next(
                    intent
                    for intent, flow in INTENT_TO_FLOW.items()
                    if flow == active_flow
                )
            )
        if active_flow != FlowType.NONE and re.fullmatch(
            r"(?:doctor |appointment |cancel |reschedule )?#?\d{1,2}|(?:first|second|third|fourth|fifth)(?: one)?|(?:yes, )?(?:confirm |cancel |change )?(?:booking|cancellation|reschedule|time|date|cancel|it|book)|day after tomorrow|next week|\d{4}-\d{2}-\d{2}|\d{1,2}(?::\d{2}){0,2}\s*(?:am|pm)?",
            ml,
        ):
            return ClassificationResult(
                intent=next(k for k, v in INTENT_TO_FLOW.items() if v == active_flow)
            )
        if re.match(
            r"^(?:please )?(?:book|cancel|reschedule|reserve|schedule)\b", ml
        ) or ml in {
            "check symptoms",
            "find doctor",
            "find specialist",
            "my appointment",
        }:
            return self._rule_based(message, active_flow)
        if (
            active_flow == FlowType.BOOKING
            and re.fullmatch(r"[a-zA-Z -]{2,40}", ml)
            and ml
            in {
                "dentist",
                "cardiologist",
                "dermatologist",
                "pediatrician",
                "general physician",
                "ent",
                "neurologist",
                "orthopedic",
            }
        ):
            return ClassificationResult(intent=IntentType.BOOK_APPOINTMENT.value)
        if (
            ml in {"check symptoms", "symptoms"}
            or re.search(r"\b(fever|pain|cough|nausea|headache|rash|vomiting)\b", ml)
            and not ml.startswith(("find ", "search "))
        ):
            return ClassificationResult(intent=IntentType.SYMPTOM_CHECK.value)
        if not self._model:
            return self._rule_based(message, active_flow)

        try:
            result = await self._model.generate(
                templates.INTENT,
                {
                    "message": message,
                    "recent_history": conversation_history,
                    "active_flow": active_flow.value,
                },
                IntentOutput,
            )
            return ClassificationResult(
                intent=result.intent.value,
                entities=result.entities.model_dump(exclude_none=True),
            )
        except ProviderError:
            logger.warning("Intent classification unavailable. Using rules.")
            return self._rule_based(message, active_flow)

    def _rule_based(
        self, message: str, active_flow: FlowType = FlowType.NONE
    ) -> ClassificationResult:
        """Deterministic keyword-based classifier."""
        ml = message.lower()

        if ml.strip(" !.") in (
            "hi",
            "hello",
            "hii",
            "hey",
            "good morning",
            "good evening",
            "good afternoon",
        ):
            return ClassificationResult(intent=IntentType.GREETING.value)

        if any(w in ml for w in ("bye", "goodbye", "see you", "take care")) and any(
            w in ml for w in ("bye", "goodbye", "see you", "later")
        ):
            return ClassificationResult(intent=IntentType.FAREWELL.value)

        if any(
            term in ml
            for term in (
                "my appointments",
                "show appointments",
                "list appointments",
                "view appointments",
                "my bookings",
                "show my bookings",
            )
        ) and not ml.startswith(("cancel ", "reschedule ")):
            return ClassificationResult(intent=IntentType.VIEW_APPOINTMENTS.value)

        # Distinguish cancel-policy from cancel-appointment
        if "cancel" in ml or "refund" in ml or "policy" in ml:
            if any(p in ml for p in _POLICY_PHRASES):
                return ClassificationResult(intent=IntentType.CANCEL_POLICY.value)
            if any(w in ml for w in ("cancel", "cancell")):
                return ClassificationResult(intent=IntentType.CANCEL_APPOINTMENT.value)

        if any(
            w in ml
            for w in (
                "reschedule",
                "change appointment",
                "move appointment",
                "different time",
                "another time",
            )
        ):
            return ClassificationResult(intent=IntentType.RESCHEDULE_APPOINTMENT.value)

        if ml.strip("?.!") in {"my appointment", "my booking", "show my appointment"}:
            return ClassificationResult(intent=IntentType.VIEW_APPOINTMENTS.value)
        if any(
            w in ml
            for w in (
                "book",
                "schedule",
                "appointment",
                "reserve",
                "fix an appointment",
            )
        ):
            return ClassificationResult(intent=IntentType.BOOK_APPOINTMENT.value)

        if any(
            w in ml
            for w in (
                "pain",
                "fever",
                "sick",
                "symptom",
                "ache",
                "hurt",
                "cough",
                "cold",
                "headache",
                "nausea",
            )
        ):
            return ClassificationResult(intent=IntentType.SYMPTOM_CHECK.value)

        if active_flow == FlowType.BOOKING and not ml.startswith(("find ", "search ")):
            return ClassificationResult(intent=IntentType.BOOK_APPOINTMENT.value)
        if any(
            w in ml
            for w in (
                "doctor",
                "specialist",
                "find",
                "search",
                "cardiologist",
                "dermatologist",
                "dentist",
            )
        ):
            return ClassificationResult(intent=IntentType.SEARCH_DOCTOR.value)

        if any(
            w in ml
            for w in (
                "my appointment",
                "view appointment",
                "show appointment",
                "list appointment",
                "appointments",
            )
        ):
            return ClassificationResult(intent=IntentType.VIEW_APPOINTMENTS.value)

        for intent, flow in INTENT_TO_FLOW.items():
            if active_flow == flow:
                return ClassificationResult(intent=intent)
        return ClassificationResult(intent=IntentType.PATIENT_QUERY.value)
