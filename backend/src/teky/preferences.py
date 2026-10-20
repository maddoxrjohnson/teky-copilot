from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator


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
    outreach_per_day: int = Field(5, ge=0)


class Preferences(Schema):
    titles: list[str] = Field(min_length=1)
    keywords: list[str] = []
    excluded_keywords: ExcludedKeywords = ExcludedKeywords()
    locations: list[str] = []
    remote_ok: bool = True
    min_fit_score: float = Field(0.6, ge=0.0, le=1.0)
    daily_caps: DailyCaps = DailyCaps()
    # Daily caps reset at local midnight, not UTC midnight.
    timezone: str = "UTC"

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
    except (yaml.YAMLError, ValidationError) as exc:
        raise PreferencesError(f"{path} is invalid: {exc}") from exc
