from functools import lru_cache
from typing import Literal

from pydantic import Field, PostgresDsn, RedisDsn
from pydantic_settings import BaseSettings, SettingsConfigDict

ReviewMode = Literal["all", "low_confidence", "none"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TEKY_", env_file=".env", env_nested_delimiter="__", extra="ignore"
    )

    env: Literal["dev", "test", "prod"] = "dev"
    log_level: str = "INFO"
    log_json: bool = False

    database_url: PostgresDsn = Field(
        default=PostgresDsn("postgresql+asyncpg://teky:teky@localhost:5432/teky")
    )
    redis_url: RedisDsn = Field(default=RedisDsn("redis://localhost:6379/0"))

    web_origin: str = "http://localhost:3000"

    # Everything goes through a human until there is enough history to trust it.
    review_mode_apply: ReviewMode = "all"
    review_mode_email: ReviewMode = "all"
    review_mode_linkedin: ReviewMode = "all"


@lru_cache
def get_settings() -> Settings:
    return Settings()
