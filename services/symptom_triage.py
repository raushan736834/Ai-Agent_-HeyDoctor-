import logging
from enum import Enum
from typing import Dict, List, Optional

from llm.base import LLMProvider, ProviderError
from models.domain import SymptomAnalysisResult
from models.llm import TriageOutput
from prompts import templates

logger = logging.getLogger(__name__)


class UrgencyLevel(Enum):
    EMERGENCY = "EMERGENCY"
    URGENT = "URGENT"
    ROUTINE = "ROUTINE"


class SymptomTriageService:
    """Analyzes symptoms and provides triage recommendations."""

    def __init__(self, model: LLMProvider | None = None) -> None:
        """
        Parameters
        ----------
        model:
            Shared chat model.  When None the service falls back
            to deterministic rule-based triage.
        """
        self.model = model

    async def analyze_symptoms(
        self, symptoms: str, additional_info: Optional[str] = None
    ) -> Dict:
        """Keep the existing chat payload for both model and fallback results."""
        return SymptomAnalysisResult.model_validate(
            await self._analyze(symptoms, additional_info)
        ).model_dump()

    async def _analyze(
        self, symptoms: str, additional_info: Optional[str] = None
    ) -> Dict:
        """
        Analyze symptoms and provide triage recommendation

        Args:
            symptoms: Description of symptoms from user
            additional_info: Additional context (duration, severity, etc.)

        Returns:
            Dict with urgency level, recommended specialty, and advice
        """
        if emergency(symptoms) or not self.model:
            return self._fallback_triage(symptoms)

        try:
            parsed = await self.model.generate(
                templates.TRIAGE,
                {"symptoms": symptoms, "additional_info": additional_info},
                TriageOutput,
            )
            result = parsed.model_dump()
            result["disclaimer"] = (
                "This is an automated assessment and does not replace professional medical diagnosis. Please consult a healthcare provider."
            )
            fallback = self._fallback_triage(symptoms)
            if fallback["urgency"] == "URGENT" and result["urgency"] == "ROUTINE":
                return fallback

            if result["urgency"] == UrgencyLevel.EMERGENCY.value:
                result["advice"] = (
                    f"⚠️ EMERGENCY: {result['advice']} Call emergency services immediately."
                )
            return result

        except ProviderError:
            logger.warning(
                "Invalid or unavailable model response. Using triage fallback."
            )
            return self._fallback_triage(symptoms)

    def _fallback_triage(self, symptoms: str) -> Dict:
        """Fallback triage using rule-based system"""
        symptoms_lower = symptoms.lower()

        # Urgent keywords
        urgent_keywords = [
            "high fever",
            "severe pain",
            "vomiting",
            "can't eat",
            "severe",
            "acute",
        ]

        if emergency(symptoms):
            return {
                "urgency": UrgencyLevel.EMERGENCY.value,
                "recommended_specialty": "Emergency Medicine",
                "advice": "⚠️ EMERGENCY: Call emergency services immediately.",
                "disclaimer": "This is an automated assessment. When in doubt, seek immediate medical attention.",
            }
        elif any(kw in symptoms_lower for kw in urgent_keywords):
            return {
                "urgency": UrgencyLevel.URGENT.value,
                "recommended_specialty": "General Practice",
                "advice": "Please schedule an appointment within 24 hours.",
                "disclaimer": "This is an automated assessment and does not replace professional medical diagnosis.",
            }
        else:
            return {
                "urgency": UrgencyLevel.ROUTINE.value,
                "recommended_specialty": "General Practice",
                "advice": "Please schedule a regular appointment to discuss your symptoms.",
                "disclaimer": "This is an automated assessment and does not replace professional medical diagnosis.",
            }

    def get_specialty_keywords(self) -> Dict[str, List[str]]:
        """Map symptoms to potential specialties"""
        return {
            "Cardiology": [
                "chest pain",
                "heart",
                "palpitation",
                "irregular heartbeat",
                "shortness of breath",
            ],
            "Dermatology": ["skin", "rash", "acne", "mole", "itching", "eczema"],
            "Orthopedics": [
                "bone",
                "joint",
                "fracture",
                "sprain",
                "back pain",
                "knee pain",
            ],
            "ENT": ["ear", "nose", "throat", "sinus", "hearing", "tinnitus"],
            "Gastroenterology": [
                "stomach",
                "digestion",
                "abdominal pain",
                "diarrhea",
                "constipation",
            ],
            "Neurology": ["headache", "migraine", "dizziness", "numbness", "tingling"],
            "Ophthalmology": ["eye", "vision", "blurry", "eye pain"],
            "Psychiatry": [
                "anxiety",
                "depression",
                "stress",
                "mental health",
                "sleep problems",
            ],
        }


def emergency(text):
    text = " ".join(text.lower().replace("’", "'").split())
    return any(
        term in text
        for term in (
            "chest pain",
            "difficulty breathing",
            "shortness of breath",
            "can't breathe",
            "cannot breathe",
            "cant breathe",
            "trouble breathing",
            "severe bleeding",
            "stroke",
            "unconscious",
            "seizure",
            "severe headache",
            "suicide",
            "suicidal",
            "overdose",
            "severe burn",
            "choking",
            "heart attack",
            "not breathing",
        )
    )
