from pathlib import Path
from typing import Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)


class PreferencesError(Exception):
    pass


class PreferencesMissing(PreferencesError):
    pass


class Schema(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ExcludedKeywords(Schema):
    # Kept apart because words like "senior" show up in almost every description ("work with
    # senior engineers"), while "clearance" or "5+ years" only ever matter there.
    title: list[str] = []
    anywhere: list[str] = []


class DailyCaps(Schema):
    applications_per_day: int = Field(10, ge=0)
    # Emails Teky sends for you; LinkedIn notes are sent by hand, so they don't count.
    outreach_per_day: int = Field(5, ge=0)


class Outreach(Schema):
    # Emails go out on weekdays between these local hours (the end is exclusive).
    work_start_hour: int = Field(9, ge=0, le=23)
    work_end_hour: int = Field(17, ge=1, le=24)
    # How long a sent email waits for an answer before its one follow-up is drafted. Threads stop
    # being checked for replies after 45 days, so the wait has to end well before that.
    follow_up_after_business_days: int = Field(5, ge=1, le=20)
    # LinkedIn allows 300 characters in a connection note, but free accounts get 200.
    connection_note_chars: int = Field(200, ge=50, le=300)
    # Once an application is approved or submitted, find people at the company and draft to the
    # best two. The drafts still wait for review.
    auto_suggest: bool = True

    @model_validator(mode="after")
    def _hours_ordered(self) -> Self:
        if self.work_start_hour >= self.work_end_hour:
            raise ValueError("work_start_hour must come before work_end_hour")
        return self


class Discovery(Schema):
    # Companies to watch for new jobs, by name or careers page URL.
    companies: list[str] = []
    # Turn off to stop reading company job boards on a schedule.
    poll_boards: bool = True
    # Turn off to stop reading job-alert emails. Gmail is still used for everything else.
    alert_emails: bool = True
    # Public job lists to read every hour, by name: simplify_new_grad, simplify_internships,
    # speedyapply_new_grad, speedyapply_internships, zapply_new_grad, zapply_internships,
    # vansh_new_grad, vansh_internships, jobright_business_analyst, jobright_consultant,
    # jobright_business_analyst_internships, jobright_consultant_internships, jobicy.
    feeds: list[str] = []
    # Ready-made watch lists, off unless listed: implementation_partners (Workday, Salesforce and
    # ServiceNow partners and IT consultancies; only firms with a verified public board, on
    # Workday, Greenhouse, Lever or Ashby) and swe_ai (software and AI companies with verified
    # public boards).
    company_lists: list[str] = []


class Preferences(Schema):
    titles: list[str] = Field(min_length=1)
    keywords: list[str] = []
    excluded_keywords: ExcludedKeywords = ExcludedKeywords()
    # Most wanted first; the rest are fine, just less so.
    locations: list[str] = []
    remote_ok: bool = True
    travel_ok: bool | None = None
    # Off by default: most searches want full-time, and the scorer caps part-time roles.
    part_time_ok: bool = False
    min_fit_score: float = Field(0.6, ge=0.0, le=1.0)
    daily_caps: DailyCaps = DailyCaps()
    outreach: Outreach = Outreach()
    discovery: Discovery = Discovery()
    # Daily caps reset at local midnight, not UTC midnight.
    timezone: str = "UTC"
    # "as_is" attaches the uploaded PDF unchanged; an application can override it.
    resume_mode: Literal["as_is", "tailored"] = "tailored"
    # Fill the essay answers the model drafts and leave them flagged in review, rather than
    # stopping the application on them. Factual answers still stop below the bar.
    fill_essay_drafts: bool = False
    # Tick plain accept-the-terms and privacy-policy boxes, agree to plain "the information
    # is true" warranties and consent to the company processing his demographic survey; SMS,
    # recording, background-check, arbitration, authorization, liability-release and other
    # certification boxes still stop.
    tick_terms_boxes: bool = False

    @field_validator("timezone")
    @classmethod
    def _known_zone(cls, name: str) -> str:
        try:
            ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone {name!r}") from exc
        return name

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


def load_preferences(path: Path) -> Preferences:
    if not path.is_file():
        raise PreferencesMissing(
            f"no preferences at {path}; copy preferences.example.yaml there and edit it"
        )
    try:
        return Preferences.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValidationError) as exc:
        raise PreferencesError(f"{path} is invalid: {exc}") from exc


def travel_stance(path: Path) -> bool | None:
    # A missing or broken file means no stated stance: the question then goes to a person.
    try:
        return load_preferences(path).travel_ok
    except PreferencesError:
        return None
