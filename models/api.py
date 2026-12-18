from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, field_validator


class ValidationError(BaseModel):
    """Validation error details"""

    field: str
    message: str
    error_code: Optional[str] = None


class ErrorResponse(BaseModel):
    """Standardized error response"""

    success: bool = False
    message: str
    error_code: Optional[str] = None
    validation_errors: Optional[List[ValidationError]] = None
    data: Optional[Dict[str, Any]] = None


class ChatRequest(BaseModel):
    """Request body for the /ai/chat endpoint."""

    message: str = Field(
        ...,
        min_length=1,
        max_length=5000,
        description="User message",
    )
    # Optional: lets the frontend maintain separate chat threads per user.
    # When absent the server creates a new conversation automatically.
    conversation_id: Optional[str] = Field(
        default=None,
        pattern=r"^[a-zA-Z0-9_-]{1,128}$",
        description="Opaque conversation ID. If absent a new conversation is started.",
    )

    @field_validator("message")
    @classmethod
    def message_not_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("Message cannot be empty or whitespace only")
        return v.strip()


class ChatResponse(BaseModel):
    """Response body returned by the /ai/chat endpoint."""

    response: str
    success: bool = True
    intent: Optional[str] = None
    conversation_id: Optional[str] = None  # Echo back so the client can re-use it
    data: Optional[Dict[str, Any]] = None
    suggestions: Optional[List[str]] = None
    requires_action: Optional[bool] = False
    error_code: Optional[str] = None
    validation_errors: Optional[List[ValidationError]] = None
