from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, PostgresDsn, RedisDsn, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ReviewMode = Literal["all", "low_confidence", "none"]

REPO_ROOT = Path(__file__).resolve().parents[3]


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

    resume_path: Path = REPO_ROOT / "resume/master.yaml"
    resume_template: Path = REPO_ROOT / "resume/templates/default.tex.j2"
    artifacts_dir: Path = REPO_ROOT / "var/artifacts"
    tectonic_bin: str = "tectonic"
    # Generous because the first compile on a machine downloads the TeX bundle.
    tectonic_timeout: float = 180.0
    # Caps the whole tailoring (LLM calls plus every compile of the fit loop) below the worker's
    # job timeout, so a slow run still gets recorded as a failure instead of being cancelled.
    tailor_deadline: float = 900.0

    anthropic_api_key: SecretStr | None = None
    llm_model_smart: str = "claude-sonnet-5-5"
    llm_model_fast: str = "claude-haiku-5-5"
    llm_max_retries: int = 3

    @field_validator("resume_path", "resume_template", "artifacts_dir")
    @classmethod
    def _from_repo_root(cls, path: Path) -> Path:
        return path if path.is_absolute() else REPO_ROOT / path


@lru_cache
def get_settings() -> Settings:
    return Settings()
