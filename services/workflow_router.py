# services/workflow_router.py
"""
WorkflowRouter – deterministic routing engine.

Responsibilities
----------------
* Decides what action to take given an intent and the current session state.
* Never modifies session state – it only *recommends* a routing action.
* Provides the single, authoritative intent → FlowType mapping used by the
  entire application.

Routing outcomes
----------------
START              – Begin a new workflow (no active workflow).
CONTINUE           – Continue the currently active workflow.
SWITCH             – Ask the user to confirm switching to a different workflow.
SWITCH_CONFIRMED   – User confirmed the switch; execute it.
SWITCH_DECLINED    – Keep the current workflow at its existing step.
ABORT              – User explicitly asked to stop the current workflow.
HANDLE_STANDALONE  – Handle as a standalone (non-workflow) intent.
CLARIFY            – Need more information before routing.
"""

from __future__ import annotations

import logging
from enum import Enum

from models.enum import IntentType
from models.state import ConversationSession, FlowType

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Routing result
# ---------------------------------------------------------------------------


class RoutingAction(str, Enum):
    """Possible routing decisions."""

    START = "START"
    CONTINUE = "CONTINUE"
    SWITCH = "SWITCH"  # Prompt user to confirm switch
    SWITCH_CONFIRMED = "SWITCH_CONFIRMED"  # User said yes
    SWITCH_DECLINED = "SWITCH_DECLINED"
    ABORT = "ABORT"
    HANDLE_STANDALONE = "HANDLE_STANDALONE"
    CLARIFY = "CLARIFY"


class RoutingResult:
    """Immutable result produced by the router."""

    __slots__ = ("action", "target_flow", "reason")

    def __init__(
        self,
        action: RoutingAction,
        target_flow: FlowType = FlowType.NONE,
        reason: str = "",
    ) -> None:
        self.action = action
        self.target_flow = target_flow
        self.reason = reason

    def __repr__(self) -> str:  # pragma: no cover
        return f"RoutingResult(action={self.action.value!r}, target_flow={self.target_flow.value!r})"


# ---------------------------------------------------------------------------
# Intent → FlowType mapping (single source of truth)
# ---------------------------------------------------------------------------

INTENT_TO_FLOW: dict[str, FlowType] = {
    IntentType.BOOK_APPOINTMENT.value: FlowType.BOOKING,
    IntentType.CANCEL_APPOINTMENT.value: FlowType.CANCELLATION,
    IntentType.RESCHEDULE_APPOINTMENT.value: FlowType.RESCHEDULING,
}

# Intents that are always handled standalone (never start a workflow)
STANDALONE_INTENTS: frozenset[str] = frozenset(
    {
        IntentType.GREETING.value,
        IntentType.FAREWELL.value,
        IntentType.SYMPTOM_CHECK.value,
        IntentType.SEARCH_DOCTOR.value,
        IntentType.VIEW_APPOINTMENTS.value,
        IntentType.CANCEL_POLICY.value,
        IntentType.CHECK_AVAILABILITY.value,
        IntentType.PATIENT_QUERY.value,
        IntentType.INSURANCE_QUERY.value,
        IntentType.UNKNOWN.value,
    }
)

# User messages that signal they want to stop the active workflow
_ABORT_PHRASES = (
    "stop",
    "abort",
    "quit",
    "exit",
    "cancel this",
    "never mind",
    "forget it",
    "start over",
    "i don't want",
    "i changed my mind",
)


class WorkflowRouter:
    """
    Pure routing engine – no I/O, no side-effects, no session mutations.

    Call :meth:`route` to receive a :class:`RoutingResult` that tells the
    orchestrator what to do next.
    """

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def route(
        self,
        intent: str,
        message: str,
        session: ConversationSession,
    ) -> RoutingResult:
        """
        Determine the routing action for this turn.

        Parameters
        ----------
        intent:
            The classified intent string (e.g. ``"BOOK_APPOINTMENT"``).
        message:
            The raw user message (used for abort-phrase detection).
        session:
            The current conversation session (read-only from the router's POV).

        Returns
        -------
        RoutingResult
        """
        active_flow = session.active_flow
        message_lower = message.lower()

        # ---------------------------------------------------------------
        # Phase 0: awaiting switch confirmation from a previous turn
        # ---------------------------------------------------------------
        if (
            session.awaiting_switch_confirmation
            and session.pending_flow is not None
            and not self._is_abort(message_lower)
        ):
            return self._handle_switch_confirmation(message_lower, session)

        # ---------------------------------------------------------------
        # Phase 1: explicit abort
        # ---------------------------------------------------------------
        if active_flow != FlowType.NONE and self._is_abort(message_lower):
            return RoutingResult(
                action=RoutingAction.ABORT,
                target_flow=active_flow,
                reason="User requested to stop the active workflow.",
            )

        # ---------------------------------------------------------------
        # Phase 2: no active workflow
        # ---------------------------------------------------------------
        if active_flow == FlowType.NONE:
            return self._route_no_active_flow(intent, message_lower)

        # ---------------------------------------------------------------
        # Phase 3: active workflow exists
        # ---------------------------------------------------------------
        return self._route_with_active_flow(intent, message_lower, active_flow)

    # ------------------------------------------------------------------
    # Private routing helpers
    # ------------------------------------------------------------------

    def _route_no_active_flow(self, intent: str, message_lower: str) -> RoutingResult:
        """Route when no workflow is currently active."""
        if intent in INTENT_TO_FLOW:
            target = INTENT_TO_FLOW[intent]
            return RoutingResult(
                action=RoutingAction.START,
                target_flow=target,
                reason=f"Starting new {target.value} workflow for intent {intent!r}.",
            )
        return RoutingResult(
            action=RoutingAction.HANDLE_STANDALONE,
            reason=f"Standalone intent {intent!r} – no workflow needed.",
        )

    def _route_with_active_flow(
        self,
        intent: str,
        message_lower: str,
        active_flow: FlowType,
    ) -> RoutingResult:
        """Route when a workflow is already running."""
        target_flow = INTENT_TO_FLOW.get(intent)

        # Standalone intents (greetings, queries) – handle without disrupting workflow
        if intent in STANDALONE_INTENTS:
            return RoutingResult(
                action=RoutingAction.HANDLE_STANDALONE,
                target_flow=active_flow,
                reason=f"Standalone intent {intent!r} during active {active_flow.value} – pass-through.",
            )

        # Same workflow requested again – continue
        if target_flow is not None and target_flow == active_flow:
            return RoutingResult(
                action=RoutingAction.CONTINUE,
                target_flow=active_flow,
                reason=f"Same workflow {active_flow.value} requested again – continuing.",
            )

        # Different workflow requested – ask for confirmation before switching
        if target_flow is not None and target_flow != active_flow:
            return RoutingResult(
                action=RoutingAction.SWITCH,
                target_flow=target_flow,
                reason=(
                    f"User requested {target_flow.value} while {active_flow.value} is active. "
                    "Awaiting switch confirmation."
                ),
            )

        # Unknown / unrelated message – continue active workflow
        return RoutingResult(
            action=RoutingAction.CONTINUE,
            target_flow=active_flow,
            reason=f"No conflicting intent – continuing active {active_flow.value} workflow.",
        )

    def _handle_switch_confirmation(
        self,
        message_lower: str,
        session: ConversationSession,
    ) -> RoutingResult:
        """Interpret the user's yes/no when a switch was proposed."""
        reply = message_lower.strip().replace("’", "'").rstrip(".!?")
        decline_replies = {
            "no",
            "nope",
            "no thanks",
            "no, thanks",
            "no thank you",
            "don't switch",
            "do not switch",
            "keep",
            "continue",
            "stay",
            f"continue {session.active_flow.value.lower()}",
            f"no, continue {session.active_flow.value.lower()}",
        }
        if reply in decline_replies:
            return RoutingResult(
                action=RoutingAction.SWITCH_DECLINED,
                target_flow=session.active_flow,
                reason="User declined the proposed switch.",
            )

        target = session.pending_flow
        if target is not None and reply in {
            "yes",
            "yeah",
            "sure",
            "ok",
            "okay",
            "proceed",
            "switch",
            "go ahead",
            "yes please",
            "yes, please",
            "yes, switch",
            f"switch to {target.value.lower()}",
            f"yes, switch to {target.value.lower()}",
        }:
            return RoutingResult(
                action=RoutingAction.SWITCH_CONFIRMED,
                target_flow=target,
                reason="User confirmed workflow switch.",
            )

        # Ambiguous – ask again
        return RoutingResult(
            action=RoutingAction.CLARIFY,
            target_flow=session.pending_flow,  # type: ignore[arg-type]
            reason="Ambiguous switch confirmation – asking user to clarify.",
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _is_abort(message_lower: str) -> bool:
        """Return True if the message contains an explicit stop/abort phrase."""
        return message_lower.strip(" .!?") in (
            *_ABORT_PHRASES,
            "cancel",
            "stop booking",
            "abort booking",
            "never mind",
            "exit booking",
        )
