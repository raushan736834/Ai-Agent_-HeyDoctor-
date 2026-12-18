"""Small Ollama adapter. No cloud model or external API key required."""

import os
from types import SimpleNamespace

import httpx


class Ollama:
    def __init__(self):
        self.url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")
        self.model = os.getenv("OLLAMA_MODEL", "gemma4:e2b")

    def invoke(self, prompt):
        reply = httpx.post(
            self.url + "/api/chat",
            timeout=30,
            json={
                "model": self.model,
                "stream": False,
                "options": {"temperature": 0},
                "messages": [{"role": "user", "content": prompt}],
            },
        )
        reply.raise_for_status()
        content = reply.json()["message"]["content"]
        if not isinstance(content, str) or not content.strip():
            raise ValueError("Empty model response")
        return SimpleNamespace(content=content.strip())
