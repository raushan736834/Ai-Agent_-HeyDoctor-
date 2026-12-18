import json
import logging
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from time import monotonic
from typing import Dict, List, Optional

import redis

from config.settings import Settings
from models.state import ConversationSession

logger = logging.getLogger(__name__)

MAX_HISTORY_ITEMS = 50


class ConversationManager:
    """
    Manages conversation sessions and history.

    Redis keys::

        chat_session:{conversation_id}  ->  JSON ConversationSession
        chat_history:{conversation_id}  ->  Redis list of JSON messages

    Set REDIS_ALLOW_FALLBACK=false in production to disable in-memory fallback.
    """

    def __init__(self, settings: Settings | None = None) -> None:
        settings = settings or Settings()
        self._busy = set()
        self._expiry = {}
        self.session_hours = settings.session_ttl_hours
        self.history_hours = settings.history_ttl_hours
        redis_host = settings.redis_host
        redis_port = settings.redis_port
        redis_password = (
            settings.redis_password.get_secret_value()
            if settings.redis_password
            else None
        )
        allow_fallback = settings.redis_allow_fallback

        try:
            self._redis = redis.Redis(
                host=redis_host,
                port=redis_port,
                password=redis_password,
                username=settings.redis_username or None,
                decode_responses=True,
                socket_connect_timeout=settings.redis_timeout_seconds,
                socket_timeout=settings.redis_timeout_seconds,
            )
            self._redis.ping()
            self._use_redis = True
            logger.info(
                "ConversationManager: connected to Redis at %s:%s",
                redis_host,
                redis_port,
            )
        except Exception as exc:
            if not allow_fallback:
                raise RuntimeError(
                    f"Redis connection failed and REDIS_ALLOW_FALLBACK is not set: {exc}"
                ) from exc
            logger.warning(
                "ConversationManager: Redis unavailable (%s). Using in-memory fallback "
                "(NOT suitable for production).",
                exc,
            )
            self._use_redis = False
            self._memory: Dict[str, str] = {}

    # ------------------------------------------------------------------
    # Redis key helpers  (keyed on conversation_id, NOT user_id)
    # ------------------------------------------------------------------

    @staticmethod
    def _session_key(conversation_id: str) -> str:
        return f"chat_session:{conversation_id}"

    @staticmethod
    def _history_key(conversation_id: str) -> str:
        return f"chat_history:{conversation_id}"

    def _load_session(self, conversation_id: str) -> Optional[ConversationSession]:
        """Load and deserialise a session. Returns None on miss or parse error."""
        key = self._session_key(conversation_id)
        raw = self._redis.get(key) if self._use_redis else self._memory.get(key)
        if not raw:
            return None
        try:
            return ConversationSession.model_validate_json(raw)
        except Exception:
            logger.warning("Discarding corrupt session")
            return None

    # ------------------------------------------------------------------
    # Session CRUD
    # ------------------------------------------------------------------

    def get_session(
        self,
        user_id: str,
        conversation_id: Optional[str] = None,
    ) -> ConversationSession:
        """
        Return an existing session or create a fresh one.

        Validates that the loaded session belongs to *user_id*.
        If there is an ownership mismatch, a new session is created.
        """
        if not self._use_redis:
            now = monotonic()
            for cid in [k for k, v in self._expiry.items() if v <= now]:
                self._expiry.pop(cid)
                self._memory.pop(self._session_key(cid), None)
                self._memory.pop(self._history_key(cid), None)
        if conversation_id:
            session = self._load_session(conversation_id)
            if session is not None:
                if session.user_id != user_id:
                    logger.warning(
                        "Session owner changed. Starting a fresh conversation."
                    )
                    conversation_id = None  # never reuse conflicting ID
                else:
                    return session

        new_conv_id = str(uuid.uuid4())
        session = ConversationSession(conversation_id=new_conv_id, user_id=user_id)
        self.save_session(session)
        return session

    def save_session(self, session: ConversationSession) -> None:
        """Persist session to the store."""
        session.last_activity = datetime.now()
        key = self._session_key(session.conversation_id)
        data = session.model_dump_json()
        if self._use_redis:
            self._redis.setex(key, timedelta(hours=self.session_hours), data)
        else:
            self._memory[key] = data

            self._expiry[session.conversation_id] = (
                monotonic() + self.session_hours * 3600
            )

    @contextmanager
    def turn(self, conversation_id):
        """Allow a single in-flight turn per conversation across workers."""
        if not conversation_id:
            yield True
            return
        if not self._use_redis:
            if conversation_id in self._busy:
                yield False
                return
            self._busy.add(conversation_id)
            try:
                yield True
            finally:
                self._busy.discard(conversation_id)
            return
        key = "chat_turn:" + conversation_id
        owner = uuid.uuid4().hex
        if not self._redis.set(key, owner, nx=True, ex=180):
            yield False
            return
        try:
            yield True
        finally:
            # A worker whose lease elapsed must never remove a newer lease.
            with self._redis.pipeline() as pipe:
                try:
                    pipe.watch(key)
                    if pipe.get(key) == owner:
                        pipe.multi()
                        pipe.delete(key)
                        pipe.execute()
                except redis.WatchError:
                    pass

    def add_message(
        self,
        conversation_id: str,
        role: str,
        content: str,
        metadata: Optional[Dict] = None,
    ) -> None:
        """Append a message to the conversation history."""
        message = {
            "role": role,
            "content": content,
            "timestamp": datetime.now().isoformat(),
            "metadata": metadata or {},
        }
        history_key = self._history_key(conversation_id)

        if self._use_redis:
            self._redis.lpush(history_key, json.dumps(message))
            self._redis.ltrim(history_key, 0, MAX_HISTORY_ITEMS - 1)
            self._redis.expire(history_key, timedelta(hours=self.history_hours))
        else:
            raw = self._memory.get(history_key, "[]")
            try:
                history: List[Dict] = json.loads(raw)
            except json.JSONDecodeError:
                history = []
            history.insert(0, message)
            self._memory[history_key] = json.dumps(history[:MAX_HISTORY_ITEMS])

    def get_conversation_history(
        self, conversation_id: str, limit: int = 10
    ) -> List[Dict]:
        """Return recent messages, newest first."""
        history_key = self._history_key(conversation_id)

        if self._use_redis:
            messages = self._redis.lrange(history_key, 0, limit - 1)
            result = []
            for m in messages:
                try:
                    result.append(json.loads(m))
                except json.JSONDecodeError:
                    logger.warning("Skipping malformed history item")
            return result
        raw = self._memory.get(history_key)
        if raw:
            try:
                return json.loads(raw)[:limit]
            except json.JSONDecodeError:
                return []
        return []

    def get_context_string(self, conversation_id: str, limit: int = 6) -> str:
        """Return recent history as plain text for LLM context."""
        history = list(reversed(self.get_conversation_history(conversation_id, limit)))
        if not history:
            return ""
        lines = [
            f"{'User' if m['role'] == 'user' else 'Assistant'}: {m['content']}"
            for m in history
        ]
        return "\n".join(lines)
