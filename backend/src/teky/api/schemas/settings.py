from pydantic import BaseModel

from teky.config import ReviewMode
from teky.preferences import DailyCaps


class SettingsOut(BaseModel):
    """An allowlist of settings safe to show; keys and secrets are never added here."""

    env: str
    review_mode_apply: ReviewMode
    review_mode_email: ReviewMode
    review_mode_linkedin: ReviewMode
    # From preferences.yaml; null when it is missing or invalid.
    daily_caps: DailyCaps | None
    gmail_alert_label: str
    gmail_lookback_days: int
    ingest_interval_minutes: int
    llm_model_smart: str
    llm_model_fast: str
    llm_configured: bool
