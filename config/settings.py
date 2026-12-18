"""Runtime settings. Environment variables take precedence over .env."""

from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, HttpUrl, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
        hide_input_in_errors=True,
    )
    backend_url: str = "http://localhost:8080"
    frontend_url: str = "http://localhost:5173"
    allow_all_origins: bool = False
    cookie_secure: bool = True
    port: int = Field(8000, ge=1, le=65535)
    clinic_zone: str = "Asia/Kolkata"
    backend_timeout_seconds: float = Field(10, gt=0, le=60)
    identity_timeout_seconds: float = Field(5, gt=0, le=60)
    redis_host: str = "localhost"
    redis_port: int = Field(6379, ge=1, le=65535)
    redis_username: str | None = None
    redis_password: SecretStr | None = None
    redis_allow_fallback: bool = True
    redis_timeout_seconds: float = Field(3, gt=0, le=30)
    session_ttl_hours: int = Field(2, gt=0)
    history_ttl_hours: int = Field(24, gt=0)
    llm_provider: Literal["ollama", "disabled"] = "ollama"
    ollama_enabled: bool = True
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = Field("gemma4:e2b", pattern=r"\S")
    llm_timeout_seconds: float = Field(30, gt=0, le=45)
    llm_temperature: float = Field(0, ge=0, le=2)
    llm_max_tokens: int = Field(512, ge=64, le=8192)

    @field_validator("backend_url", "frontend_url", "ollama_base_url")
    @classmethod
    def base_url(cls, value):
        url = HttpUrl(value)
        if url.username or url.password or url.query or url.fragment:
            raise ValueError("Use a base URL without credentials, query or fragment")
        return str(url).rstrip("/")

    @field_validator("clinic_zone")
    @classmethod
    def timezone(cls, value):
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("Unknown clinic timezone") from exc
        return value
