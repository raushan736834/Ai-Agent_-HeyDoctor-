from config.settings import Settings
from llm.base import LLMProvider


def create_provider(settings: Settings) -> LLMProvider | None:
    if settings.llm_provider == "disabled" or not settings.ollama_enabled:
        return None
    if settings.llm_provider == "ollama":
        from llm.ollama_provider import OllamaProvider

        return OllamaProvider(settings)
    raise ValueError("Unsupported model provider")
