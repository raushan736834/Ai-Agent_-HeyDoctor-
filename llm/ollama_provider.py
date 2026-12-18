import asyncio
import json

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_ollama import ChatOllama
from langsmith import tracing_context

from config.settings import Settings
from llm.base import ProviderError, T


class OllamaProvider:
    def __init__(self, settings: Settings):
        self.timeout = settings.llm_timeout_seconds
        self.chat = ChatOllama(
            model=settings.ollama_model,
            base_url=settings.ollama_base_url,
            temperature=settings.llm_temperature,
            num_predict=settings.llm_max_tokens,
            client_kwargs={"timeout": self.timeout},
        )
        self._chains = {}

    async def generate(self, system: str, inputs: dict, schema: type[T]) -> T:
        messages = [
            SystemMessage(content=system),
            HumanMessage(content=json.dumps(inputs, ensure_ascii=False)),
        ]
        try:
            # Never send patient prompts to LangSmith tracing.
            with tracing_context(enabled=False):
                async with asyncio.timeout(self.timeout):
                    if schema not in self._chains:
                        self._chains[schema] = self.chat.with_structured_output(
                            schema, method="json_schema"
                        )
                    result = await self._chains[schema].ainvoke(messages)
                    return schema.model_validate(result)
        except TimeoutError as exc:
            raise ProviderError("Model deadline exceeded") from exc
        except Exception as exc:
            raise ProviderError("Model request or validation failed") from exc
