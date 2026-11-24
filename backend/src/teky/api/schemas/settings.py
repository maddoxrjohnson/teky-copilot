import uuid
from datetime import datetime

from pydantic import BaseModel

from teky.api.schemas.common import ORMModel
from teky.domain.enums import AtsProvider
from teky.preferences import DailyCaps, Outreach


class GmailStatusOut(BaseModel):
    connected: bool
    connected_at: datetime | None
    # When Google is expected to drop the token; null when it doesn't expire on a schedule.
    expires_at: datetime | None
    # Google refused the token, or its expiry passed; only connecting Gmail again brings it back.
    expired: bool
    expires_soon: bool
    # Where the browser goes to connect or reconnect Gmail, on the API's public address.
    connect_url: str


class SettingsOut(BaseModel):
    """An allowlist of settings safe to show; keys and secrets are never added here."""

    env: str
    # Fictional data with every outside service switched off; the dashboard shows a banner.
    demo: bool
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
    # Whether job-alert emails are read, from preferences.yaml; null when it is missing or invalid.
    alert_emails: bool | None
    # True when application mail is only looked for among mail from ATS senders and companies
    # applied to; false when the whole inbox is searched for it.
    gmail_ats_senders_only: bool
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
    # Whether "Finish in a window" can open a form on this machine's screen; false on a server
    # or in the demo, so the dashboard leaves the button out.
    handoff_available: bool
    # False on a hosted Teky: the dashboard hides Outreach and the people on an application.
    outreach_enabled: bool
    gmail: GmailStatusOut


class AtsAccountOut(ORMModel):
    """An account Teky made on a company's ATS. The password is only ever sent on its own,
    when someone asks to see it."""

    id: uuid.UUID
    # The company's Workday site, like cvshealth.wd1.myworkdayjobs.com.
    tenant: str
    provider: AtsProvider
    email: str
    created_at: datetime
    verified_at: datetime | None
    last_used_at: datetime | None
    password_reset_at: datetime | None
    # A reset that didn't get Teky signed in; it stays off the site until this is cleared.
    reset_failed_at: datetime | None


class AtsPasswordOut(BaseModel):
    password: str
