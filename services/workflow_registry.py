# services/workflow_registry.py
"""
WorkflowRegistry – maps FlowType → state-machine instance.

This is the single place where FlowType values are associated with their
concrete handlers.  The orchestrator asks the registry for a handler instead
of maintaining its own mapping.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Protocol, Tuple

from models.state import (
    FlowType,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# StateMachine Protocol (structural typing – avoids circular imports)
# ---------------------------------------------------------------------------


class StateMachine(Protocol):
    """Minimal interface that every workflow state machine must implement."""

    async def process_step(
        self,
        user_id: str,
        message: str,
        context: Any,
        jwt_token: Optional[str],
    ) -> Tuple[str, Any, List[str], Optional[Dict[str, Any]]]:
        """Process one turn of the workflow. Returns (response, context, suggestions, data)."""
        ...  # pragma: no cover


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


class WorkflowRegistry:
    """
    Holds references to the three workflow state machines.

    Usage::

        registry = WorkflowRegistry(booking_sm, cancellation_sm, rescheduling_sm)
        handler = registry.get(FlowType.BOOKING)
        response, ctx, suggestions, data = await handler.process_step(...)
    """

    def __init__(
        self,
        booking: StateMachine,
        cancellation: StateMachine,
        rescheduling: StateMachine,
    ) -> None:
        self._registry: dict[FlowType, StateMachine] = {
            FlowType.BOOKING: booking,
            FlowType.CANCELLATION: cancellation,
            FlowType.RESCHEDULING: rescheduling,
        }

    def get(self, flow_type: FlowType) -> Optional[StateMachine]:
        """Return the state machine for *flow_type*, or None if not found."""
        sm = self._registry.get(flow_type)
        if sm is None:
            logger.error("No state machine registered for FlowType=%r", flow_type)
        return sm
