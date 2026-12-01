from pathlib import Path

import pytest

from teky.config import REPO_ROOT
from teky.preferences import (
    Discovery,
    Preferences,
    PreferencesError,
    load_preferences,
    travel_stance,
)


def test_the_example_file_loads() -> None:
    prefs = load_preferences(REPO_ROOT / "preferences.example.yaml")
    assert "senior" in prefs.excluded_keywords.title
    assert prefs.daily_caps.applications_per_day == 10
    assert prefs.zone.key == "America/New_York"
    assert prefs.tick_terms_boxes is False


def test_preferences_discovery_defaults() -> None:
    prefs = Preferences(titles=["Analyst"])
    assert prefs.discovery == Discovery(companies=[], poll_boards=True, alert_emails=True)


def test_company_lists_default_to_empty() -> None:
    assert Preferences(titles=["Analyst"]).discovery.company_lists == []


def test_alert_emails_can_be_switched_off(tmp_path: Path) -> None:
    path = tmp_path / "preferences.yaml"
    path.write_text("titles: [Analyst]\ndiscovery:\n  alert_emails: false\n")
    discovery = load_preferences(path).discovery
    assert (discovery.alert_emails, discovery.poll_boards) == (False, True)


@pytest.mark.parametrize("zone", ["Asia/Calcutta", "America/New_York"])
def test_zones_the_browser_lists_are_accepted(zone: str) -> None:
    # Browsers still list old names like Asia/Calcutta; the tzdata package keeps them loadable.
    assert Preferences(titles=["Engineer"], timezone=zone).timezone == zone


def test_a_missing_file_says_where_to_start(tmp_path: Path) -> None:
    with pytest.raises(PreferencesError, match=r"copy preferences\.example\.yaml"):
        load_preferences(tmp_path / "preferences.yaml")


@pytest.mark.parametrize(
    "body",
    [
        "titles: []\n",
        "titles: [Engineer]\nmin_fit_score: 1.5\n",
        "titles: [Engineer]\ntimezone: Mars/Olympus\n",
        "titles: [Engineer]\nexclude: [senior]\n",
        "titles: [Engineer\n",
    ],
)
def test_invalid_files_are_rejected(tmp_path: Path, body: str) -> None:
    path = tmp_path / "preferences.yaml"
    path.write_text(body)
    with pytest.raises(PreferencesError, match="is invalid"):
        load_preferences(path)


def test_a_file_that_is_not_utf8_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "preferences.yaml"
    path.write_bytes("titles: [Café Manager]\n".encode("latin-1"))
    with pytest.raises(PreferencesError):
        load_preferences(path)


def test_travel_stance_unset_when_example_copied(tmp_path: Path) -> None:
    assert travel_stance(REPO_ROOT / "preferences.example.yaml") is None
    assert travel_stance(tmp_path / "missing.yaml") is None


@pytest.mark.parametrize(("written", "expected"), [("true", True), ("false", False)])
def test_travel_stance_reads_what_he_set(tmp_path: Path, written: str, expected: bool) -> None:
    path = tmp_path / "preferences.yaml"
    path.write_text(f"titles: [Analyst]\ntravel_ok: {written}\n")
    assert travel_stance(path) is expected
