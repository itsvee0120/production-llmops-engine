"""Typed settings loaded from environment variables (and a local .env, if present)."""

import os
from functools import lru_cache

from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True)

    # Required secrets: startup fails if missing or empty.
    anthropic_api_key: SecretStr = Field(alias="ANTHROPIC_API_KEY")
    langfuse_public_key: SecretStr = Field(alias="LANGFUSE_PUBLIC_KEY")
    langfuse_secret_key: SecretStr = Field(alias="LANGFUSE_SECRET_KEY")

    # Non-secret settings with defaults.
    anthropic_model: str = Field(default="claude-haiku-5-5", alias="ANTHROPIC_MODEL")
    redis_url: str = Field(default="redis://localhost:6379/0", alias="REDIS_URL")
    semantic_cache_threshold: float = Field(default=0.95, gt=0.0, le=1.0, alias="SEMANTIC_CACHE_THRESHOLD")
    langfuse_host: str = Field(default="https://cloud.langfuse.com", alias="LANGFUSE_HOST")

    @field_validator("anthropic_api_key", "langfuse_public_key", "langfuse_secret_key")
    @classmethod
    def _not_empty(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("must not be empty")
        return value

    @property
    def max_cosine_distance(self) -> float:
        """RediSearch returns cosine DISTANCE; a hit needs distance <= 1 - similarity threshold."""
        return 1.0 - self.semantic_cache_threshold


@lru_cache
def get_settings() -> Settings:
    """Load and validate settings once. Raises pydantic.ValidationError on missing/invalid values."""
    load_dotenv(override=False)
    return Settings.model_validate(dict(os.environ))
