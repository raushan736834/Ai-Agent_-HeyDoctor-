# services/conversation_orchestrator.py
"""
ConversationOrchestrator – coordinates every conversation turn.

Responsibilities (in order)
----------------------------
1. Load conversation session from ConversationManager.
2. Append the incoming user message to history.
3. Retrieve recent conversation context for the classifier.
4. Classify intent via IntentClassifier.
5. Ask WorkflowRouter for a routing decision.
6. Execute the appropriate handler (workflow SM or standalone).
7. Update session state (active_flow, context, intent_history, …).
8. Persist session.
9. Append assistant response to history.
10. Return ChatResponse.

The orchestrator deliberately does NOT contain business logic for individual
intents or workflow steps – those live in the state machines and standalone
handlers.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from fastapi.encoders import jsonable_encoder

from llm.base import LLMProvider, ProviderError
from models.api import ChatResponse
from models.enum import IntentType
from models.llm import AnswerOutput
from models.state import (
    BookingContext,
    CancellationContext,
    ConversationSession,
    FlowType,
    ReschedulingContext,
)
from prompts import templates
from services.appointment_manager import requested_page
from services.conversation_manager import ConversationManager
from services.intent_classifier import IntentClassifier
from services.symptom_triage import emergency
from services.workflow_registry import WorkflowRegistry
from services.workflow_router import RoutingAction, WorkflowRouter

logger = logging.getLogger(__name__)


class ConversationOrchestrator:
    """
    Central turn coordinator for the HeyDoctor AI agent.

    All dependencies are injected via the constructor so the class is fully
    testable without an HTTP server.
    """

    def __init__(
        self,
        conversation_manager: ConversationManager,
        intent_classifier: IntentClassifier,
        workflow_router: WorkflowRouter,
        workflow_registry: WorkflowRegistry,
        standalone_handlers: "StandaloneHandlers",  # forward reference – defined below
    ) -> None:
        self._cm = conversation_manager
        self._classifier = intent_classifier
        self._router = workflow_router
        self._registry = workflow_registry
        self._standalone = standalone_handlers

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def process_message(
        self,
        user_id: str,
        message: str,
        jwt_token: Optional[str] = None,
        conversation_id: Optional[str] = None,
    ) -> ChatResponse:
        """
        Handle one turn of the conversation and return a ChatResponse.

        Parameters
        ----------
        user_id:
            Verified user identity from the JWT / auth context.
        message:
            Raw user message text.
        jwt_token:
            Forwarded to backend APIs for authenticated operations.
        conversation_id:
            Optional – if provided, resume an existing conversation;
            otherwise start a new one.
        """
        # 1. Load session
        session = self._cm.get_session(user_id=user_id, conversation_id=conversation_id)

        # Emergency signals take priority over an unfinished workflow.
        if emergency(message):
            text, _, data = await self._standalone.handle_symptom_check(
                message, session
            )
            session.clear_active_flow()
            session.clear_switch_pending()
            self._cm.save_session(session)
            return ChatResponse(
                response=text,
                intent="SYMPTOM_CHECK",
                data=data,
                conversation_id=session.conversation_id,
                suggestions=[],
            )

        # 3. Get conversation context
        context_str = self._cm.get_context_string(session.conversation_id, limit=6)

        # Append only after reading history so the current turn appears once.
        self._cm.add_message(session.conversation_id, "user", message)
        classification = await self._classifier.classify(
            message=message,
            conversation_history=context_str,
            active_flow=session.active_flow,
        )
        intent = classification.intent
        logger.info(
            "turn intent=%s active_flow=%s",
            intent,
            session.active_flow.value,
        )

        # 5. Ask router for routing decision
        routing = self._router.route(intent=intent, message=message, session=session)
        logger.info(
            "routing action=%s target_flow=%s",
            routing.action.value,
            routing.target_flow.value,
        )

        # 6. Execute handler
        needs_login = not jwt_token and (
            routing.action == RoutingAction.START
            or intent == IntentType.VIEW_APPOINTMENTS.value
        )
        if needs_login:
            response_text = "Please log in to continue with your appointment."
            suggestions = ["Login"]
            action_data = {"action": "LOGIN_REQUIRED"}
        else:
            response_text, suggestions, action_data = await self._execute(
                routing=routing,
                session=session,
                message=message,
                intent=intent,
                jwt_token=jwt_token,
                entities=classification.entities,
            )

        # 7. Update session metadata
        session.message_count += 1
        session.last_intent = intent
        if intent not in (session.intent_history or []):
            if session.intent_history is None:
                session.intent_history = []
            session.intent_history.append(intent)

        # 8. Persist session
        self._cm.save_session(session)

        # 9. Append assistant response
        self._cm.add_message(session.conversation_id, "assistant", response_text)

        # 10. Return ChatResponse
        return ChatResponse(
            response=response_text,
            requires_action=needs_login
            or bool(action_data and action_data.get("action") == "CHECKOUT"),
            error_code="LOGIN_REQUIRED" if needs_login else None,
            intent=intent,
            conversation_id=session.conversation_id,
            data=jsonable_encoder(action_data, by_alias=True),
            suggestions=suggestions[:4] if suggestions else None,
        )

    # ------------------------------------------------------------------
    # Execution dispatcher
    # ------------------------------------------------------------------

    async def _execute(
        self,
        routing: Any,
        session: ConversationSession,
        message: str,
        intent: str,
        jwt_token: Optional[str],
        entities: Dict[str, Any],
    ) -> Tuple[str, List[str], Optional[Dict[str, Any]]]:
        """Dispatch to the right handler based on the routing result."""

        action = routing.action

        # ---------------------------------------------------------------
        # START – begin a new workflow
        # ---------------------------------------------------------------
        if action == RoutingAction.START:
            return await self._start_workflow(
                target_flow=routing.target_flow,
                session=session,
                message=message,
                jwt_token=jwt_token,
            )

        # ---------------------------------------------------------------
        # CONTINUE – feed message to the active state machine
        # ---------------------------------------------------------------
        if action == RoutingAction.CONTINUE:
            return await self._continue_workflow(
                session=session,
                message=message,
                jwt_token=jwt_token,
            )

        # ---------------------------------------------------------------
        # SWITCH – propose a workflow switch and wait for confirmation
        # ---------------------------------------------------------------
        if action == RoutingAction.SWITCH:
            session.pending_flow = routing.target_flow
            session.awaiting_switch_confirmation = True
            current_label = session.active_flow.value.lower()
            proposed_label = routing.target_flow.value.lower()
            return (
                f"You are currently in the middle of {current_label}. "
                f"Would you like to stop that and switch to {proposed_label} instead? "
                f"(Reply 'Yes' to switch or 'No' to continue {current_label}.)",
                ["Yes, switch", f"No, continue {current_label}"],
                None,
            )

        # ---------------------------------------------------------------
        # SWITCH_CONFIRMED – abort current flow, start new one
        # ---------------------------------------------------------------
        if action == RoutingAction.SWITCH_CONFIRMED:
            previous_flow = session.active_flow
            session.clear_active_flow()
            session.clear_switch_pending()
            logger.info(
                "Switching from %s to %s",
                previous_flow.value,
                routing.target_flow.value,
            )
            return await self._start_workflow(
                target_flow=routing.target_flow,
                session=session,
                message="book appointment"
                if routing.target_flow == FlowType.BOOKING
                else message,
                jwt_token=jwt_token,
            )

        if action == RoutingAction.SWITCH_DECLINED:
            session.clear_switch_pending()
            return (
                f"We'll continue {session.active_flow.value.lower()}. "
                "Please reply to the last question in that workflow.",
                [],
                None,
            )

        # ---------------------------------------------------------------
        # ABORT – clear the active workflow without affecting appointments
        # ---------------------------------------------------------------
        if action == RoutingAction.ABORT:
            aborted_flow = session.active_flow.value.lower()
            session.clear_active_flow()
            session.clear_switch_pending()
            return (
                f"✅ I've stopped the {aborted_flow} process. "
                "No changes were made to your appointments. "
                "How can I help you?",
                ["Book appointment", "Find doctor", "My appointments"],
                None,
            )

        # ---------------------------------------------------------------
        # CLARIFY – ambiguous switch confirmation
        # ---------------------------------------------------------------
        if action == RoutingAction.CLARIFY:
            current_label = session.active_flow.value.lower()
            proposed_label = (session.pending_flow or routing.target_flow).value.lower()
            return (
                f"I didn't quite understand. Please say **'Yes'** to switch to "
                f"{proposed_label} or **'No'** to continue with {current_label}.",
                [f"Yes, switch to {proposed_label}", f"No, continue {current_label}"],
                None,
            )

        # ---------------------------------------------------------------
        # HANDLE_STANDALONE – dispatch to the appropriate standalone handler
        # ---------------------------------------------------------------
        if action == RoutingAction.HANDLE_STANDALONE:
            return await self._handle_standalone(
                intent=intent,
                message=message,
                session=session,
                jwt_token=jwt_token,
                entities=entities,
            )

        # Fallback – should never reach here
        logger.error("Unhandled routing action: %s", action)
        return ("I'm not sure how to handle that. How can I help you?", [], None)

    # ------------------------------------------------------------------
    # Workflow helpers
    # ------------------------------------------------------------------

    async def _start_workflow(
        self,
        target_flow: FlowType,
        session: ConversationSession,
        message: str,
        jwt_token: Optional[str],
    ) -> Tuple[str, List[str], Optional[Dict[str, Any]]]:
        """Initialize a new workflow context and process the first step."""
        if target_flow == FlowType.BOOKING:
            session.booking_context = BookingContext()
            session.active_flow = FlowType.BOOKING
        elif target_flow == FlowType.CANCELLATION:
            session.cancellation_context = CancellationContext()
            session.active_flow = FlowType.CANCELLATION
        elif target_flow == FlowType.RESCHEDULING:
            session.rescheduling_context = ReschedulingContext()
            session.active_flow = FlowType.RESCHEDULING
        else:
            return ("I can't start that workflow.", [], None)

        return await self._continue_workflow(
            session=session, message=message, jwt_token=jwt_token
        )

    async def _continue_workflow(
        self,
        session: ConversationSession,
        message: str,
        jwt_token: Optional[str],
    ) -> Tuple[str, List[str], Optional[Dict[str, Any]]]:
        """Feed message to the active state machine."""
        flow = session.active_flow
        context = session.get_active_context()

        if context is None:
            logger.error("Active flow %s but context is None – resetting.", flow.value)
            session.clear_active_flow()
            return ("Something went wrong. Let's start over. How can I help?", [], None)

        sm = self._registry.get(flow)
        if sm is None:
            session.clear_active_flow()
            return ("I encountered an internal error. Please try again.", [], None)

        response_text, updated_ctx, suggestions, action_data = await sm.process_step(
            user_id=session.user_id,
            message=message,
            context=context,
            jwt_token=jwt_token,
        )

        # Write updated context back to session
        if flow == FlowType.BOOKING:
            session.booking_context = updated_ctx
        elif flow == FlowType.CANCELLATION:
            session.cancellation_context = updated_ctx
        elif flow == FlowType.RESCHEDULING:
            session.rescheduling_context = updated_ctx

        # Clear flow only after terminal state confirmed
        if updated_ctx.is_terminal():
            logger.info(
                "Workflow %s reached terminal state %s – clearing.",
                flow.value,
                updated_ctx.state,
            )
            session.clear_active_flow()

        return response_text, suggestions or [], action_data

    # ------------------------------------------------------------------
    # Standalone handler dispatcher
    # ------------------------------------------------------------------

    async def _handle_standalone(
        self,
        intent: str,
        message: str,
        session: ConversationSession,
        jwt_token: Optional[str],
        entities: Dict[str, Any],
    ) -> Tuple[str, List[str], Optional[Dict[str, Any]]]:
        """Route to the appropriate standalone handler method."""
        handlers = {
            IntentType.GREETING.value: self._standalone.handle_greeting,
            IntentType.FAREWELL.value: self._standalone.handle_farewell,
            IntentType.SYMPTOM_CHECK.value: self._standalone.handle_symptom_check,
            IntentType.SEARCH_DOCTOR.value: self._standalone.handle_doctor_search,
            IntentType.VIEW_APPOINTMENTS.value: self._standalone.handle_view_appointments,
            IntentType.CANCEL_POLICY.value: self._standalone.handle_cancel_policy,
        }

        handler = handlers.get(intent)
        if handler:
            return await handler(
                message=message, session=session, jwt_token=jwt_token, entities=entities
            )

        # General patient query fallback
        return await self._standalone.handle_general_query(
            message=message, session=session, jwt_token=jwt_token, entities=entities
        )


# ---------------------------------------------------------------------------
# StandaloneHandlers – extracted from the old AIAgentService._handle_* methods
# ---------------------------------------------------------------------------


class StandaloneHandlers:
    """
    Handles all non-workflow intents.

    Kept separate from the orchestrator to respect single-responsibility.
    """

    def __init__(
        self, appointment_manager: Any, symptom_triage: Any, model: LLMProvider | None
    ) -> None:
        self._am = appointment_manager
        self._triage = symptom_triage
        self._model = model

    # ---------------------------------------------------------------
    # Greeting
    # ---------------------------------------------------------------

    async def handle_greeting(
        self, message: str, session: ConversationSession, **_: Any
    ) -> Tuple[str, List[str], None]:
        """Handle greeting messages."""
        response = (
            "Hello! 👋 I'm your AI medical appointment assistant.\n"
            "I can help you with:\n"
            "• Finding and booking doctors\n"
            "• Checking doctor availability\n"
            "• Analyzing symptoms\n"
            "• Viewing, cancelling, or rescheduling appointments\n\n"
            "How can I assist you today?"
        )
        return response, ["Find doctor", "Book appointment", "My appointments"], None

    # ---------------------------------------------------------------
    # Farewell
    # ---------------------------------------------------------------

    async def handle_farewell(
        self, message: str, session: ConversationSession, **_: Any
    ) -> Tuple[str, List[str], None]:
        """Handle farewell messages. Does NOT delete the session here."""
        return (
            "Thank you for using HeyDoctor! Take care and feel better soon. 👋\n"
            "If you need assistance in the future, I'm always here to help!",
            [],
            None,
        )

    # ---------------------------------------------------------------
    # Symptom check
    # ---------------------------------------------------------------

    async def handle_symptom_check(
        self, message: str, session: ConversationSession, **_: Any
    ) -> Tuple[str, List[str], Optional[Dict[str, Any]]]:
        """Provide symptom triage – never diagnoses or prescribes."""
        result = await self._triage.analyze_symptoms(message)

        response = "**Symptom Analysis:**\n\n"
        response += f"🔍 Urgency: **{result['urgency']}**\n"
        response += f"👨‍⚕️ Recommended Specialty: {result['recommended_specialty']}\n"
        response += f"💡 Advice: {result['advice']}\n\n"
        response += f"_{result['disclaimer']}_\n\n"

        if result["urgency"] == "EMERGENCY":
            response += (
                "⚠️ **If this is a medical emergency, please call local emergency services immediately "
                "or go to the nearest emergency room. Do not wait.**"
            )
        else:
            response += (
                "Would you like help finding a specialist or booking an appointment?"
            )

        suggestions = (
            []
            if result["urgency"] == "EMERGENCY"
            else ["Find specialist", "Book appointment"]
        )
        return response, suggestions, result

    # ---------------------------------------------------------------
    # Doctor search
    # ---------------------------------------------------------------

    async def handle_doctor_search(
        self,
        message: str,
        session: ConversationSession,
        jwt_token: Optional[str] = None,
        entities: Optional[Dict[str, Any]] = None,
        **_: Any,
    ) -> Tuple[str, List[str], Optional[Dict[str, Any]]]:
        """Handle doctor search queries."""
        entities = entities or {}
        keyword = (
            entities.get("specialty")
            or entities.get("doctor_name")
            or await self._am._extract_search_keyword(message)
        )

        if not keyword:
            return (
                "I'd be happy to help you find a doctor. Could you please tell me:\n"
                "• What specialty are you looking for? (e.g., Cardiologist, Dermatologist)\n"
                "• Or which doctor's name?",
                [],
                None,
            )

        search_result = await self._am.search_doctors(keyword)

        if not search_result.get("success"):
            error_code = search_result.get("error_code")
            if error_code == "NOT_FOUND":
                specialists = await self._am.get_specialists()
                specialist_names = [s.specialist for s in specialists[:10]]
                return (
                    f"No doctors found for '{keyword}'.\n\n"
                    "Available specialties:\n"
                    + "\n".join(f"• {s}" for s in specialist_names[:6])
                    + "\n\nWhich specialty would you like?",
                    specialist_names[:4],
                    {"specialists": specialists},
                )
            return (
                search_result.get("message", "Unable to search for doctors"),
                ["Try again"],
                None,
            )

        doctors = search_result.get("data", [])
        if not doctors:
            return "No doctors found. Please try again.", [], None

        response = f"Found **{len(doctors)}** doctor(s) for '{keyword}':\n\n"
        for i, doc in enumerate(doctors[:5], 1):
            response += (
                f"**{i}. Dr. {doc.first_name} {doc.last_name if doc.last_name is not None else ''}**\n"
                f"   • Specialty: {doc.specialist if doc.specialist is not None else 'N/A'}\n"
                f"   • Experience: {doc.experience if doc.experience is not None else 'N/A'} years\n"
                f"   • Fee: ₹{doc.consultation_fee if doc.consultation_fee is not None else 'N/A'}\n"
                f"   • Location: {doc.city if doc.city is not None else 'N/A'}\n\n"
            )
        if len(doctors) > 5:
            response += f"_...and {len(doctors) - 5} more._\n\n"
        response += "Would you like to book an appointment with any of these doctors?"

        suggestions = [
            f"Book with Dr. {d.last_name if d.last_name is not None else ''}"
            for d in doctors[:3]
        ]
        return response, suggestions, {"doctors": doctors[:5]}

    # ---------------------------------------------------------------
    # View appointments
    # ---------------------------------------------------------------

    async def handle_view_appointments(
        self,
        message: str,
        session: ConversationSession,
        jwt_token: Optional[str] = None,
        **_: Any,
    ) -> Tuple[str, List[str], Optional[Dict[str, Any]]]:
        """Fetch and display the user's appointments via AppointmentManager."""
        if not jwt_token:
            return "Please log in to view your appointments.", ["Login"], None

        filters = {
            "cancelled": "CANCELLED",
            "canceled": "CANCELLED",
            "completed": "COMPLETED",
            "expired": "EXPIRED",
            "past": "PAST",
            "all": "ALL",
        }
        words = re.findall(r"[a-z]+", message.lower())
        selected = next(
            (value for word, value in filters.items() if word in words), "ACTIVE"
        )
        page = requested_page(message)
        result = await self._am.get_user_appointments(
            jwt_token, status=selected, page=page
        )
        if not result.get("success"):
            return (
                result.get("message", "Unable to fetch appointments."),
                ["Try again"],
                None,
            )

        appointments = result.get("data", [])
        if not appointments and page:
            return (
                "That page has no appointments.",
                [f"{selected.title()} appointments"],
                {"appointments": [], "page": page, "total": result["total"]},
            )
        if not appointments:
            return (
                "You have no matching appointments.\n\nWould you like to book one?",
                ["Book appointment"],
                None,
            )

        response = f"📋 **Your {selected.title()} Appointments:**\n\n"
        for i, apt in enumerate(appointments[:10], 1):
            response += (
                f"**{i}. Dr. {apt.doctor_name}**\n"
                f"   📅 {apt.appointment_date} at {apt.appointment_time}\n"
                f"   🏥 {apt.specialty if apt.specialty is not None else 'N/A'} • {apt.status}\n\n"
            )
        suffix = f" page {page + 1}" if page else ""
        suggestions = (
            ["Cancel appointment" + suffix, "Reschedule appointment" + suffix]
            if selected == "ACTIVE"
            else []
        )
        if result["total"] > (page + 1) * 10:
            suggestions.append(f"{selected.title()} appointments page {page + 2}")
        return (
            response,
            suggestions,
            {"appointments": appointments, "page": page, "total": result["total"]},
        )

    # ---------------------------------------------------------------
    # Cancellation policy
    # ---------------------------------------------------------------

    async def handle_cancel_policy(self, **_: Any) -> Tuple[str, List[str], None]:
        """Return the cancellation policy – does NOT cancel any appointment."""
        return (
            "**Cancellation Policy:**\n\n"
            "Patient cancellations require at least 24 hours notice. "
            "Online refunds are processed separately.\n\n"
            "Would you like to cancel or reschedule an existing appointment?",
            ["Cancel appointment", "Reschedule appointment"],
            None,
        )

    # ---------------------------------------------------------------
    # General query
    # ---------------------------------------------------------------

    async def handle_general_query(
        self,
        message: str,
        session: ConversationSession,
        jwt_token: Optional[str] = None,
        entities: Optional[Dict[str, Any]] = None,
        **_: Any,
    ) -> Tuple[str, List[str], None]:
        """Generate a response for general patient queries using the LLM."""
        if not self._model:
            return (
                "I'm here to help with booking appointments, finding doctors, and checking symptoms. "
                "How can I assist you?",
                ["Book appointment", "Find doctor", "My appointments"],
                None,
            )

        try:
            answer = await self._model.generate(
                templates.GENERAL, {"message": message}, AnswerOutput
            )
            text = answer.answer
            return text, ["Book appointment", "Find doctor", "My appointments"], None
        except ProviderError:
            logger.warning("General query model unavailable.")
            return (
                "I'm here to help you with booking appointments and finding doctors. "
                "Is there anything specific I can assist you with?",
                ["Book appointment", "Find doctor"],
                None,
            )
