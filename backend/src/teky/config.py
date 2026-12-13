import re
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, PostgresDsn, RedisDsn, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[3]


_DEMO_FILES = {
    "resume_path": "example.yaml",
    "profile_path": "profile.example.yaml",
    "preferences_path": "preferences.example.yaml",
}

_HOSTNAME = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TEKY_",
        # The repo root's .env wherever a command runs from; one in the cwd overrides it.
        env_file=(REPO_ROOT / ".env", ".env"),
        env_nested_delimiter="__",
        extra="ignore",
    )

    env: Literal["dev", "test", "prod"] = "dev"
    # A click-through on fictional data: no Gmail, no model, no network, nothing submitted.
    demo: bool = False
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_json: bool = False
    # OTLP/HTTP collector base URL, e.g. http://localhost:4318; tracing is off while unset.
    otel_endpoint: str | None = None
    # The worker serves Prometheus metrics here; 0 turns that off.
    worker_metrics_port: int = Field(9101, ge=0, le=65535)
    worker_metrics_host: str = "127.0.0.1"

    database_url: PostgresDsn = Field(
        default=PostgresDsn("postgresql+asyncpg://teky:teky@localhost:5432/teky")
    )
    redis_url: RedisDsn = Field(default=RedisDsn("redis://localhost:6379/0"))

    web_origin: str = "http://localhost:3000"
    # Where browsers reach this API; Google sends them back to <public_url>/api/gmail/callback.
    public_url: str = "http://localhost:8000"
    # Chrome extension ids allowed to call the copilot API; empty allows any extension, which
    # still needs a pairing token from the dashboard.
    copilot_extension_ids: list[str] = []
    # Public hostnames a proxy or tunnel forwards here, like teky.example.com; localhost is
    # always accepted.
    allowed_hosts: list[str] = []
    # A Cloudflare Access service token the extension sends so Access lets it through to a
    # hosted Teky; both go into the extension's connection code.
    access_client_id: str | None = None
    access_client_secret: SecretStr | None = None
    # A second service token, for a practice harness syncing with a hosted Teky. It may reach
    # only /api/harness; unset, nothing can.
    access_harness_client_id: str | None = None
    # On the practice harness: the hosted Teky it syncs accounts and answers with, and that
    # Access token's id and secret.
    harness_remote_url: str | None = None
    harness_client_id: str | None = None
    harness_client_secret: SecretStr | None = None
    # Off for a harness practising as someone other than the hosted Teky's owner, whose answers
    # would replace that persona's own.
    harness_pull_answers: bool = True
    # When set, ATS accounts are made and signed into with this email instead of the profile's;
    # application forms still get the profile's.
    ats_account_email: str | None = None
    # Off keeps Taleo from making accounts at all: they're made for the owner's own host first,
    # and a stack serving someone else must agree to it before it gets any.
    taleo_accounts: bool = False
    # Names the person a harness practises as when it isn't the hosted Teky's owner; its jobs
    # come only from `teky practice seed`, which refuses to run without it.
    practice_persona: str | None = None
    # With both set, every request but /health needs a valid Access token, so a gap in the Access
    # apps can't leave the API open. The team's own host, like myteam.cloudflareaccess.com, and
    # the AUD tag of each Access app for this hostname.
    access_team_domain: str | None = None
    access_audiences: list[str] = []
    # Refuses to start without the two above, so a hosted Teky can't lose its check by accident.
    access_required: bool = False
    # Off on a hosted Teky where nobody drafts or sends cold email: no outreach crons or
    # suggestions, and the dashboard hides it.
    outreach_enabled: bool = True

    resume_path: Path = REPO_ROOT / "resume/master.yaml"
    resume_template: Path = REPO_ROOT / "resume/templates/default.tex.j2"
    # The extension's manifest, whose version is the newest one this Teky hands out.
    copilot_manifest_path: Path = REPO_ROOT / "extension/public/manifest.json"
    artifacts_dir: Path = REPO_ROOT / "var/artifacts"
    practice_dir: Path = REPO_ROOT / "var/practice"
    # Encrypted browser sign-ins a person made once, like the Google login IBM accepts.
    sign_ins_dir: Path = REPO_ROOT / "var/sign-ins"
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

    # Encrypts stored OAuth tokens and ATS passwords. To change it, move the old one to
    # previous_secret_key and run `teky secrets rotate`; without that the tokens are lost (rerun
    # `teky auth gmail`) and so are the ATS passwords (reset them on each tenant).
    secret_key: SecretStr | None = None
    previous_secret_key: SecretStr | None = None
    google_client_secrets: Path = REPO_ROOT / "secrets/google_client.json"
    gmail_alert_label: str = "teky-alerts"
    gmail_lookback_days: int = 14
    # For an everyday inbox: application mail is searched for only among mail from ATS senders
    # and companies applied to, never the whole mailbox.
    gmail_ats_senders_only: bool = False
    # Google expires refresh tokens this many days after consent while the OAuth app is in
    # Testing; 0 for an app published to production, whose tokens don't expire.
    gmail_token_ttl_days: int = Field(7, ge=0)
    # For the practice harness: consent asks only to read (security codes, confirmation links),
    # and notifications go to the log instead of mail.
    gmail_readonly: bool = False

    http_timeout: float = 20.0
    http_max_retries: int = 3
    # Per host, so one slow-to-anger ATS doesn't throttle the others.
    http_requests_per_second: float = 1.0
    http_burst: int = 2
    # Every Workday tenant is its own host but they all see one IP, so Workday gets one slot of its
    # own across all tenants (and, through the pace file, both stacks on the server).
    workday_min_interval_seconds: float = Field(3.0, ge=1.0)
    workday_pace_file: Path | None = None
    http_user_agent: str = "Teky/0.1 (personal job search assistant; low volume, rate limited)"
    # Outbound fetches only reach public addresses; these hosts are let through anyway, for a
    # service you run yourself on a private network.
    http_allowed_private_hosts: list[str] = []

    ats_match_threshold: float = 0.82
    ats_recheck_after_days: int = 7
    # Only for the companies picked for this run's web searches, while they keep posting.
    ats_busy_recheck_after_days: int = Field(2, ge=1)
    # Searches for a job's own title on the ATS sites, with the Brave key, when nothing else finds
    # its board. Capped per ingest run, and by the daily budget below.
    ats_web_searches_per_run: int = Field(10, ge=0)
    # Every Brave search this copy sends in a UTC day: linking, contacts and the weekly board
    # search (spread over the days). The key's monthly quota is shared by every copy, so set
    # each copy's share so that they add up to under it. Low by default, for an unset copy.
    brave_searches_per_day: int = Field(5, ge=0)
    # A practice harness's ATS lookups per ingest run that send a request or run discovery; a dead
    # host can hold one for minutes. Past it, a lookup a board listed this run answers still runs.
    practice_link_lookups_per_run: int = Field(40, ge=0)
    # Weekly searches for the preferred titles on the ATS sites, to find new companies to watch.
    board_search_queries_per_week: int = Field(7, ge=0)
    # Caps new searched boards per run, so they cannot crowd chosen ones out of the poll budget.
    board_search_max_new_per_week: int = Field(20, ge=0)
    # Watched company boards are read this often, at most this many in one hourly run.
    board_poll_interval_hours: int = Field(6, ge=1)
    board_polls_per_run: int = Field(40, ge=0)
    # A huge board's backlog comes in over several polls instead of flooding scoring at once.
    board_max_new_per_poll: int = Field(50, ge=1)
    # Still-listed jobs whose page failed at first get their description again, this many a poll.
    board_max_redescribe_per_poll: int = Field(10, ge=0)
    # Polls in a row that fail before a board comes off the watchlist.
    board_max_failures: int = Field(5, ge=1)
    # Adzuna's job search API, read every two hours; without both keys it's skipped.
    adzuna_app_id: str | None = None
    adzuna_app_key: SecretStr | None = None
    adzuna_queries_per_run: int = Field(10, ge=0)
    adzuna_country: str = "us"
    # A job list read for the first time brings in only what was posted this recently.
    feed_first_run_days: int = Field(7, ge=1)

    preferences_path: Path = REPO_ROOT / "preferences.yaml"
    # Must divide 60: the schedule is a set of minutes past each hour.
    ingest_interval_minutes: int = Field(30, ge=1, le=60)
    # Each scheduled run starts up to this late, so Gmail and the ATS APIs don't see a fixed beat.
    ingest_jitter_seconds: float = 120.0
    # After this long a run starts no new job, so one slow last job, apply and the run record
    # still fit in the worker's 1800 s timeout (which starts after the jitter); le keeps 120 s.
    ingest_budget_seconds: float = Field(1500.0, gt=0, le=1680)

    profile_path: Path = REPO_ROOT / "profile.yaml"
    # Any answer less certain than this sends the application to a human before submitting.
    apply_min_confidence: float = Field(0.75, ge=0.0, le=1.0)
    # Lets a saved answer fill a differently worded question that means the same, once the fast
    # model agrees; off, only the saved wording itself is matched.
    reuse_by_meaning: bool = True
    apply_headless: bool = True
    # While on, a submit refills and checks the form, then stops short of clicking the button.
    apply_dry_run: bool = True
    # Caps one prepare or submit run (browser, LLM answers, confirmation wait) below the worker's
    # job timeout, so a hung page is recorded as a failure instead of being cancelled.
    apply_deadline: float = 300.0
    # How many prepares may drive a browser at once. A day's batch is queued together at midnight
    # on one small shared server, and ten Chromiums at once starve each other into timeouts.
    prepare_slots: int = Field(2, ge=1)
    # Teky applies to a role again by itself only this long after the last submit, or this long
    # after one the company turned down. Applying again by hand is never held back.
    reapply_after_days: int = Field(90, ge=0)
    reapply_after_rejection_days: int = Field(30, ge=0)

    # Contact discovery. Each key is optional; without one that source (or Hunter verification)
    # is skipped.
    brave_api_key: SecretStr | None = None
    github_token: SecretStr | None = None
    hunter_api_key: SecretStr | None = None
    contacts_max_pages: int = Field(8, ge=0)
    contacts_github_max_users: int = Field(30, ge=0)
    # Hunter bills per verification, so only the best-ranked guesses get one each run.
    contacts_hunter_verify_limit: int = Field(5, ge=0)

    # Where notifications go; unset means the email in profile.yaml.
    notify_email: str | None = None
    # Local hour (in the preferences timezone) the daily digest goes out.
    digest_hour: int = Field(8, ge=0, le=23)
    # Alerts (needs you, replies) queued within this many minutes of the first one go out
    # together, as one email.
    notify_batch_minutes: int = Field(10, ge=0, le=120)
    # At most one email a day: alerts are kept back and folded into the next digest.
    notify_digest_only: bool = False

    @field_validator("ingest_interval_minutes")
    @classmethod
    def _divides_the_hour(cls, minutes: int) -> int:
        if 60 % minutes:
            raise ValueError("ingest_interval_minutes must divide 60")
        return minutes

    @field_validator("allowed_hosts")
    @classmethod
    def _named_hosts_only(cls, hosts: list[str]) -> list[str]:
        hosts = [h.strip() for h in hosts]
        # Starlette reads "*" as any Host at all, which would undo the DNS-rebinding guard.
        if "*" in hosts:
            raise ValueError("allowed_hosts must name hosts; '*' would accept any Host")
        return hosts

    @field_validator("access_team_domain")
    @classmethod
    def _bare_hostname(cls, domain: str | None) -> str | None:
        if domain is None:
            return None
        domain = domain.strip().lower()
        if not _HOSTNAME.fullmatch(domain):
            raise ValueError(
                "access_team_domain must be a bare hostname, like t.cloudflareaccess.com"
            )
        return domain

    @model_validator(mode="after")
    def _access_check_complete(self) -> "Settings":
        if bool(self.access_team_domain) != bool(self.access_audiences):
            raise ValueError(
                "set both TEKY_ACCESS_TEAM_DOMAIN and TEKY_ACCESS_AUDIENCES, or neither"
            )
        if self.access_required and not self.access_check:
            raise ValueError(
                "TEKY_ACCESS_REQUIRED needs TEKY_ACCESS_TEAM_DOMAIN and TEKY_ACCESS_AUDIENCES"
            )
        if self.access_harness_client_id and (
            self.access_harness_client_id == self.access_client_id
        ):
            raise ValueError(
                "TEKY_ACCESS_HARNESS_CLIENT_ID must be its own service token, not the "
                "extension's TEKY_ACCESS_CLIENT_ID"
            )
        return self

    @property
    def access_check(self) -> bool:
        return bool(self.access_team_domain and self.access_audiences)

    @model_validator(mode="after")
    def _demo_is_harmless(self) -> "Settings":
        if not self.demo:
            return self
        if self.env == "prod":
            raise ValueError("TEKY_DEMO can't run against a prod environment")
        # After validation, so no environment variable or .env can turn these back on.
        self.apply_dry_run = True
        self.notify_email = None
        # The fictional example beside each personal file, so a demo never shows real details.
        for name, example in _DEMO_FILES.items():
            path: Path = getattr(self, name)
            setattr(self, name, path.with_name(example))
        return self

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper(cls, level: object) -> object:
        return level.upper() if isinstance(level, str) else level

    @field_validator(
        "resume_path",
        "resume_template",
        "copilot_manifest_path",
        "artifacts_dir",
        "practice_dir",
        "sign_ins_dir",
        "google_client_secrets",
        "preferences_path",
        "profile_path",
    )
    @classmethod
    def _from_repo_root(cls, path: Path) -> Path:
        return path if path.is_absolute() else REPO_ROOT / path


def secret_value(secret: SecretStr | None) -> str | None:
    """The key itself, or None when it is unset or blank."""
    return (secret.get_secret_value() or None) if secret is not None else None


@lru_cache
def get_settings() -> Settings:
    return Settings()
