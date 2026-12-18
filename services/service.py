"""
services/service.py
-------------------
AIAgentService – application entry point and dependency wiring.

NO business logic lives here.  All orchestration is in ConversationOrchestrator.
"""

from __future__ import annotations

import logging
from typing import Optional

from config.settings import Settings
from llm.base import FallbackProvider, model_turn
from llm.factory import create_provider
from models.api import ChatResponse
from services.appointment_manager import AppointmentManager
from services.booking_state_machine import BookingStateMachine
from services.cancellation_state_machine import CancellationStateMachine
from services.conversation_manager import ConversationManager
from services.conversation_orchestrator import (
    ConversationOrchestrator,
    StandaloneHandlers,
)
from services.intent_classifier import IntentClassifier
from services.reschedule_state_machine import ReschedulingStateMachine
from services.symptom_triage import SymptomTriageService
from services.workflow_registry import WorkflowRegistry
from services.workflow_router import WorkflowRouter

logger = logging.getLogger(__name__)


class AIAgentService:
    """
    Application entry point for the HeyDoctor AI Agent.

    Instantiate once at startup (typically in main.py as a module-level singleton).
    Delegates all conversation processing to ConversationOrchestrator.
    """

    def __init__(self, settings: Settings | None = None) -> None:
        settings = settings or Settings()
        provider = create_provider(settings)
        self._model = FallbackProvider(provider) if provider else None

        # Infrastructure
        conversation_manager = self.sessions = ConversationManager(settings)

        # Domain services
        appointment_manager = AppointmentManager(
            backend_url=settings.backend_url,
            settings=settings,
            model=self._model,
        )
        symptom_triage = SymptomTriageService(model=self._model)

        # State machines
        booking_sm = BookingStateMachine(appointment_manager)
        cancellation_sm = CancellationStateMachine(appointment_manager)
        rescheduling_sm = ReschedulingStateMachine(appointment_manager)

        # Architecture components
        intent_classifier = IntentClassifier(model=self._model)
        workflow_router = WorkflowRouter()
        workflow_registry = WorkflowRegistry(
            booking=booking_sm,
            cancellation=cancellation_sm,
            rescheduling=rescheduling_sm,
        )
        standalone_handlers = StandaloneHandlers(
            appointment_manager=appointment_manager,
            symptom_triage=symptom_triage,
            model=self._model,
        )

        self._orchestrator = ConversationOrchestrator(
            conversation_manager=conversation_manager,
            intent_classifier=intent_classifier,
            workflow_router=workflow_router,
            workflow_registry=workflow_registry,
            standalone_handlers=standalone_handlers,
        )

        logger.info("AIAgentService ready.")

    async def process_message(
        self,
        user_id: str,
        message: str,
        jwt_token: Optional[str] = None,
        conversation_id: Optional[str] = None,
    ) -> ChatResponse:
        """Handle one conversation turn. Delegates to ConversationOrchestrator."""
        with model_turn():
            return await self._orchestrator.process_message(
                user_id=user_id,
                message=message,
                jwt_token=jwt_token,
                conversation_id=conversation_id,
            )
