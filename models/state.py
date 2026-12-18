# models/state.py – Refactored with Pydantic v2, workflow-switch support,
# unified terminal-state naming, and conversation_id keying.
from __future__ import annotations

import uuid
from datetime import datetime
from enum import Enum
from typing import List, Optional, Union

from pydantic import BaseModel, Field

from models.domain import AppointmentInfo, DoctorInfo

# ============================================================================
# BOOKING FLOW
# ============================================================================


class BookingState(str, Enum):
    """Finite State Machine states for the booking flow."""

    CHECKOUT = "CHECKOUT"
    INITIAL = "INITIAL"
    SELECTING_SPECIALTY = "SELECTING_SPECIALTY"
    SELECTING_DOCTOR = "SELECTING_DOCTOR"
    SELECTING_DATE = "SELECTING_DATE"
    SELECTING_TIME = "SELECTING_TIME"
    CONFIRMING = "CONFIRMING"
    PROCESSING = "PROCESSING"
    COMPLETED = "COMPLETED"  # Terminal – booking succeeded
    CANCELLED = "CANCELLED"  # Terminal – user cancelled the booking *workflow*
    ERROR = "ERROR"  # Terminal – unrecoverable error


class BookingContext(BaseModel):
    """Complete context for the booking flow."""

    state: BookingState = BookingState.INITIAL
    search_keyword: Optional[str] = None
    available_doctors: List[DoctorInfo] = Field(default_factory=list)
    selected_doctor_id: Optional[str] = None
    selected_doctor_name: Optional[str] = None
    selected_date: Optional[str] = None
    available_slots: List[str] = Field(default_factory=list)
    selected_time: Optional[str] = None
    slot_id: Optional[str] = None
    appointment_id: Optional[str] = None
    last_updated: datetime = Field(default_factory=datetime.now)
    retry_count: int = 0
    error_message: Optional[str] = None

    def is_terminal(self) -> bool:
        """Return True when the flow has reached a terminal state."""
        return self.state in (
            BookingState.CHECKOUT,
            BookingState.COMPLETED,
            BookingState.CANCELLED,
            BookingState.ERROR,
        )

    def is_complete(self) -> bool:
        """Return True only when all booking details have been collected."""
        return all([self.selected_doctor_id, self.selected_date, self.selected_time])

    def reset(self) -> None:
        """Reset mutable fields while keeping the context object alive."""
        self.state = BookingState.INITIAL
        self.selected_doctor_id = None
        self.selected_doctor_name = None
        self.selected_date = None
        self.selected_time = None
        self.available_slots = []
        self.available_doctors = []
        self.retry_count = 0
        self.error_message = None


# ============================================================================
# CANCELLATION FLOW
# ============================================================================


class CancellationState(str, Enum):
    """Finite State Machine states for the cancellation flow."""

    INITIAL = "INITIAL"
    FETCHING_APPOINTMENTS = "FETCHING_APPOINTMENTS"
    SELECTING_APPOINTMENT = "SELECTING_APPOINTMENT"
    CONFIRMING_CANCELLATION = "CONFIRMING_CANCELLATION"
    PROCESSING = "PROCESSING"
    COMPLETED = "COMPLETED"  # Terminal – appointment cancelled successfully
    ABORTED = "ABORTED"  # Terminal – user aborted the cancellation *workflow*
    ERROR = "ERROR"


class CancellationContext(BaseModel):
    """Context for the appointment cancellation flow."""

    state: CancellationState = CancellationState.INITIAL
    user_appointments: List[AppointmentInfo] = Field(default_factory=list)
    selected_appointment_id: Optional[str] = None
    selected_appointment_details: Optional[AppointmentInfo] = None
    cancellation_reason: Optional[str] = None
    refund_eligible: bool = False
    refund_amount: Optional[float] = None
    cancellation_id: Optional[str] = None
    last_updated: datetime = Field(default_factory=datetime.now)
    retry_count: int = 0
    error_message: Optional[str] = None

    def is_terminal(self) -> bool:
        return self.state in (
            CancellationState.COMPLETED,
            CancellationState.ABORTED,
            CancellationState.ERROR,
        )

    def reset(self) -> None:
        self.state = CancellationState.INITIAL
        self.selected_appointment_id = None
        self.selected_appointment_details = None
        self.cancellation_reason = None
        self.retry_count = 0
        self.error_message = None


# ============================================================================
# RESCHEDULING FLOW
# ============================================================================


class ReschedulingState(str, Enum):
    """Finite State Machine states for the rescheduling flow."""

    INITIAL = "INITIAL"
    FETCHING_APPOINTMENTS = "FETCHING_APPOINTMENTS"
    SELECTING_APPOINTMENT = "SELECTING_APPOINTMENT"
    SELECTING_NEW_DATE = "SELECTING_NEW_DATE"
    SELECTING_NEW_TIME = "SELECTING_NEW_TIME"
    CONFIRMING_RESCHEDULE = "CONFIRMING_RESCHEDULE"
    PROCESSING = "PROCESSING"
    COMPLETED = "COMPLETED"  # Terminal – rescheduled successfully
    ABORTED = "ABORTED"  # Terminal – user aborted the rescheduling *workflow*
    ERROR = "ERROR"


class ReschedulingContext(BaseModel):
    """Context for the appointment rescheduling flow."""

    state: ReschedulingState = ReschedulingState.INITIAL
    user_appointments: List[AppointmentInfo] = Field(default_factory=list)
    original_appointment_id: Optional[str] = None
    original_appointment_details: Optional[AppointmentInfo] = None
    original_date: Optional[str] = None
    original_time: Optional[str] = None
    new_date: Optional[str] = None
    available_slots: List[str] = Field(default_factory=list)
    new_time: Optional[str] = None
    new_slot_id: Optional[str] = None
    doctor_id: Optional[str] = None
    doctor_name: Optional[str] = None
    last_updated: datetime = Field(default_factory=datetime.now)
    retry_count: int = 0
    error_message: Optional[str] = None

    def is_terminal(self) -> bool:
        return self.state in (
            ReschedulingState.COMPLETED,
            ReschedulingState.ABORTED,
            ReschedulingState.ERROR,
        )

    def reset(self) -> None:
        self.state = ReschedulingState.INITIAL
        self.original_appointment_id = None
        self.new_date = None
        self.new_time = None
        self.available_slots = []
        self.retry_count = 0
        self.error_message = None


# ============================================================================
# FLOW TYPE
# ============================================================================


class FlowType(str, Enum):
    """Which workflow is currently active."""

    NONE = "NONE"
    BOOKING = "BOOKING"
    CANCELLATION = "CANCELLATION"
    RESCHEDULING = "RESCHEDULING"


# ============================================================================
# CONVERSATION SESSION
# ============================================================================


class ConversationSession(BaseModel):
    """
    Session model for a single conversation.

    Keyed by *conversation_id* in Redis so that the same user can run
    multiple simultaneous conversations (different tabs, devices) without them
    colliding.  The *user_id* field allows ownership validation.
    """

    conversation_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_id: str
    session_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    started_at: datetime = Field(default_factory=datetime.now)
    last_activity: datetime = Field(default_factory=datetime.now)

    # Active flow tracking
    active_flow: FlowType = FlowType.NONE

    # Flow contexts (only one is active at a time)
    booking_context: Optional[BookingContext] = None
    cancellation_context: Optional[CancellationContext] = None
    rescheduling_context: Optional[ReschedulingContext] = None

    # Workflow-switch handshake
    pending_flow: Optional[FlowType] = None  # The flow the user wants to switch to
    awaiting_switch_confirmation: bool = False  # Waiting for yes/no confirmation

    # Conversation metadata
    message_count: int = 0
    last_intent: Optional[str] = None
    intent_history: List[str] = Field(default_factory=list)

    # User preferences (populated across turns)
    preferred_specialty: Optional[str] = None
    preferred_city: Optional[str] = None

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def get_active_context(
        self,
    ) -> Optional[Union[BookingContext, CancellationContext, ReschedulingContext]]:
        """Return the context object for the currently active flow, or None."""
        if self.active_flow == FlowType.BOOKING:
            return self.booking_context
        if self.active_flow == FlowType.CANCELLATION:
            return self.cancellation_context
        if self.active_flow == FlowType.RESCHEDULING:
            return self.rescheduling_context
        return None

    def clear_active_flow(self) -> None:
        """
        Clear the context for the active flow and reset active_flow to NONE.

        IMPORTANT: Call this *only* after the state machine has reached a
        terminal state – never in the middle of a workflow.
        """
        if self.active_flow == FlowType.BOOKING:
            self.booking_context = None
        elif self.active_flow == FlowType.CANCELLATION:
            self.cancellation_context = None
        elif self.active_flow == FlowType.RESCHEDULING:
            self.rescheduling_context = None
        self.active_flow = FlowType.NONE

    def clear_switch_pending(self) -> None:
        """Reset the pending-switch handshake fields."""
        self.pending_flow = None
        self.awaiting_switch_confirmation = False
