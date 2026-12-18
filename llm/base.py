from contextlib import contextmanager
from contextvars import ContextVar
from typing import Protocol, TypeVar

from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)


class ProviderError(Exception):
    """The model was unavailable or returned an invalid answer."""


class LLMProvider(Protocol):
    async def generate(self, system: str, inputs: dict, schema: type[T]) -> T:
        """Return validated output or raise ProviderError."""
        ...


# A failed classifier should not make the same turn wait on a second model call.
_failed: ContextVar[bool | None] = ContextVar("model_failed_this_turn", default=None)


@contextmanager
def model_turn():
    token = _failed.set(False)
    try:
        yield
    finally:
        _failed.reset(token)


class FallbackProvider:
    """Keep failures local to a request. Callers supply task-specific rules."""

    def __init__(self, provider: LLMProvider):
        self.provider = provider

    async def generate(self, system: str, inputs: dict, schema: type[T]) -> T:
        if _failed.get():
            raise ProviderError("Model already failed this turn")
        try:
            return await self.provider.generate(system, inputs, schema)
        except ProviderError:
            if _failed.get() is not None:
                _failed.set(True)
            raise
