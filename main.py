import hashlib
import logging
import secrets
from typing import Optional

import httpx
from fastapi import Cookie, FastAPI, Header, HTTPException, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import ValidationError as PydanticValidationError
from redis.exceptions import RedisError

from config.settings import Settings
from models.api import ChatRequest, ChatResponse, ValidationError
from services.appointment_manager import BackendAccessError
from services.service import AIAgentService

settings = Settings()
logger = logging.getLogger(__name__)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
)

logging.getLogger("httpx").setLevel(logging.WARNING)
app = FastAPI(
    title="HeyDoctor AI Agent",
    description="Intelligent AI agent for medical appointment booking and patient assistance",
    version="2.0.0",
)

# CORS – never combine wildcard origins with allow_credentials=True
# (browsers reject such responses with a CORS error).
frontend_url = settings.frontend_url
_allowed_origins = [frontend_url]
if settings.allow_all_origins:
    # Development convenience – disable in production!
    _allowed_origins = ["*"]
    logger.warning(
        "ALLOW_ALL_ORIGINS=true – CORS is open to all origins. Do NOT use in production."
    )

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials="*"
    not in _allowed_origins,  # credentials only when origins are explicit
    allow_methods=["POST", "GET", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

agent_service = AIAgentService(settings)


# Custom exception handler for validation errors
@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request, exc):
    """Handle Pydantic validation errors"""
    errors = []
    for error in exc.errors():
        errors.append(
            {
                "field": ".".join(str(loc) for loc in error["loc"]),
                "message": error["msg"],
                "error_code": "VALIDATION_ERROR",
            }
        )

    return JSONResponse(
        status_code=422,
        content={
            "success": False,
            "message": "Invalid request data",
            "validation_errors": errors,
        },
    )


@app.post("/ai/chat", response_model=ChatResponse)
async def chat_endpoint(
    request: ChatRequest,
    browser: Response,
    guest_id: Optional[str] = Cookie(None),
    authorization: Optional[str] = Header(None),
):
    """
    Main chat endpoint.

    The ``conversation_id`` field in the request body lets the frontend
    maintain separate chat threads per user.  On first message omit it and
    the server creates a new conversation; echo it back in all subsequent
    requests to resume the same thread.
    """
    jwt_token = None
    if authorization is None:
        if not guest_id:
            guest_id = secrets.token_urlsafe(32)
            browser.set_cookie(
                "guest_id",
                guest_id,
                httponly=True,
                samesite="lax",
                secure=settings.cookie_secure,
            )
        user_id = "guest:" + hashlib.sha256(guest_id.encode()).hexdigest()
    else:
        backend = settings.backend_url
        try:
            async with httpx.AsyncClient(
                timeout=settings.identity_timeout_seconds
            ) as client:
                identity = await client.get(
                    backend + "/api/v1/auth/me",
                    headers={"Authorization": authorization},
                )
            if identity.status_code in (401, 403):
                raise HTTPException(identity.status_code, "Please sign in again")
            identity.raise_for_status()
            email = identity.json()["email"]
            if not isinstance(email, str) or not email.strip():
                raise ValueError("Invalid identity")
            user_id = "patient:" + hashlib.sha256(email.encode()).hexdigest()
            jwt_token = authorization.split(None, 1)[1]
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
            raise HTTPException(503, "Identity service unavailable") from exc

    try:
        with agent_service.sessions.turn(request.conversation_id) as ready:
            if not ready:
                raise HTTPException(
                    409, "Wait for the previous reply before continuing."
                )
            return await agent_service.process_message(
                user_id=user_id,
                message=request.message,
                jwt_token=jwt_token,
                conversation_id=request.conversation_id,
            )
    except HTTPException:
        raise
    except BackendAccessError as exc:
        raise HTTPException(
            exc.status, "Please sign in again" if exc.status == 401 else "Access denied"
        ) from exc
    except RedisError as exc:
        raise HTTPException(
            503, "Chat storage unavailable. Check booking status before retrying."
        ) from exc
    except PydanticValidationError as exc:
        validation_errors = [
            ValidationError(
                field=str((err.get("loc") or ["general"])[0]),
                message=err.get("msg", "Validation error"),
                error_code="VALIDATION_ERROR",
            )
            for err in exc.errors()
        ]
        return ChatResponse(
            response="Please check your input and try again",
            success=False,
            validation_errors=validation_errors,
        )
    except ValueError:
        return ChatResponse(
            response="Please check your input.",
            success=False,
            validation_errors=[
                ValidationError(
                    field="general",
                    message="Please check your input.",
                    error_code="VALUE_ERROR",
                )
            ],
        )
    except Exception:
        logger.error("Unhandled chat error")
        return JSONResponse(
            status_code=500,
            content={
                "success": False,
                "response": "An unexpected error occurred. Please try again later.",
                "intent": "UNKNOWN",
                "data": None,
                "suggestions": None,
            },
        )


@app.get("/health")
def health_check():
    """Lightweight health check – does NOT instantiate the LLM."""
    return {
        "status": "ok",
        "service": "HeyDoctor AI Agent",
        "version": "2.0.0",
    }


if __name__ == "__main__":
    import uvicorn

    port = settings.port
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
