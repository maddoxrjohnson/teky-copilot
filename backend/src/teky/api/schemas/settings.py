from pydantic import BaseModel

from teky.config import ReviewMode
from teky.preferences import DailyCaps, Outreach


class SettingsOut(BaseModel):
    """An allowlist of settings safe to show; keys and secrets are never added here."""

    env: str
    review_mode_apply: ReviewMode
    review_mode_email: ReviewMode
    review_mode_linkedin: ReviewMode
    # While true, an approved application is filled and checked but never actually submitted.
    apply_dry_run: bool
    # Answers below this go to a person before the form can be submitted.
    apply_min_confidence: float
    digest_hour: int
    # From preferences.yaml; null when it is missing or invalid.
    daily_caps: DailyCaps | None
    # Sending hours, follow-up timing and suggestions, also from preferences.yaml.
    outreach: Outreach | None
    timezone: str | None
    gmail_alert_label: str
    gmail_lookback_days: int
    ingest_interval_minutes: int
    llm_model_smart: str
    llm_model_fast: str
    llm_configured: bool
    # Whether each optional key is set, never the key itself.
    brave_configured: bool
    github_configured: bool
    hunter_configured: bool
    # Why outreach email can't go out right now (Gmail not connected or not allowed to send).
    gmail_send_blocker: str | None
