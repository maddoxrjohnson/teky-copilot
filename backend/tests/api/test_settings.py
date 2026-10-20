from pathlib import Path

import pytest
from pydantic import SecretStr

from teky.api.schemas.settings import SettingsOut
from teky.config import REPO_ROOT, Settings
from teky.preferences import load_preferences
from teky.redaction import is_secret_key
from tests.clients import client_with

EXAMPLE = REPO_ROOT / "preferences.example.yaml"


async def test_preferences(settings: Settings) -> None:
    async with client_with(settings.model_copy(update={"preferences_path": EXAMPLE})) as c:
        resp = await c.get("/api/preferences")
    assert resp.status_code == 200
    assert resp.json() == load_preferences(EXAMPLE).model_dump(mode="json")


async def test_preferences_missing(settings: Settings, tmp_path: Path) -> None:
    missing = tmp_path / "preferences.yaml"
    async with client_with(settings.model_copy(update={"preferences_path": missing})) as c:
        resp = await c.get("/api/preferences")
    assert resp.status_code == 404
    assert resp.json()["code"] == "preferences_missing"
    assert "preferences.example.yaml" in resp.json()["detail"]


async def test_preferences_invalid(settings: Settings, tmp_path: Path) -> None:
    broken = tmp_path / "preferences.yaml"
    broken.write_text("titles: []\n")
    async with client_with(settings.model_copy(update={"preferences_path": broken})) as c:
        resp = await c.get("/api/preferences")
    assert resp.status_code == 500
    assert resp.json()["code"] == "preferences_invalid"


@pytest.mark.db
async def test_settings_show_no_secrets(settings: Settings) -> None:
    keyed = settings.model_copy(
        update={
            "preferences_path": EXAMPLE,
            "anthropic_api_key": SecretStr("sk-ant-secret"),
            "brave_api_key": SecretStr("brave-secret"),
            "hunter_api_key": SecretStr(""),
            "secret_key": SecretStr("fernet-secret"),
            "previous_secret_key": SecretStr("old-fernet-secret"),
        }
    )
    async with client_with(keyed) as c:
        resp = await c.get("/api/settings")
    assert resp.status_code == 200
    body = resp.json()
    assert body == {
        "env": "test",
        "demo": False,
        "apply_dry_run": True,
        "apply_min_confidence": 0.75,
        "digest_hour": keyed.digest_hour,
        "daily_caps": load_preferences(EXAMPLE).daily_caps.model_dump(),
        "outreach": load_preferences(EXAMPLE).outreach.model_dump(),
        "timezone": load_preferences(EXAMPLE).timezone,
        "gmail_alert_label": keyed.gmail_alert_label,
        "gmail_lookback_days": keyed.gmail_lookback_days,
        "ingest_interval_minutes": keyed.ingest_interval_minutes,
        "llm_model_smart": keyed.llm_model_smart,
        "llm_model_fast": keyed.llm_model_fast,
        "llm_configured": True,
        "brave_configured": True,
        "github_configured": False,
        "hunter_configured": False,
        "gmail_send_blocker": (
            "Gmail isn't connected, so outreach email can't be sent; run `teky auth gmail`"
        ),
    }
    assert "secret" not in resp.text
    assert "database_url" not in body


@pytest.mark.db
async def test_settings_without_preferences(settings: Settings, tmp_path: Path) -> None:
    missing = settings.model_copy(update={"preferences_path": tmp_path / "preferences.yaml"})
    async with client_with(missing) as c:
        body = (await c.get("/api/settings")).json()
    assert body["daily_caps"] is None
    assert body["outreach"] is None
    assert body["llm_configured"] is (settings.anthropic_api_key is not None)


def test_no_settings_field_is_named_like_a_secret() -> None:
    # A new field holding a key would have to be named for it, and this catches that name.
    assert [name for name in SettingsOut.model_fields if is_secret_key(name)] == []
