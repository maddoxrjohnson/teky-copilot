import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from pydantic import SecretStr
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from teky.api.schemas.settings import SettingsOut
from teky.apply import windows_chrome
from teky.apply.entries import schools
from teky.apply.profile import load_profile
from teky.config import REPO_ROOT, Settings
from teky.db.models import OAuthCredential
from teky.ingest.gmail import LAPSED, PROVIDER
from teky.ingest.tokens import TokenCipher, mark_expired, save_token
from teky.preferences import load_preferences
from teky.redaction import is_secret_key
from teky.resume.models import load_master
from teky.storage.yaml_files import write_yaml
from tests.clients import client_with
from tests.resume.canned import FIXTURES, MASTER

EXAMPLE = REPO_ROOT / "preferences.example.yaml"
EXAMPLE_PROFILE = REPO_ROOT / "profile.example.yaml"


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
async def test_settings_show_no_secrets(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DISPLAY", ":0")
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
        "alert_emails": True,
        "gmail_ats_senders_only": False,
        "gmail_lookback_days": keyed.gmail_lookback_days,
        "ingest_interval_minutes": keyed.ingest_interval_minutes,
        "llm_model_smart": keyed.llm_model_smart,
        "llm_model_fast": keyed.llm_model_fast,
        "llm_configured": True,
        "brave_configured": True,
        "github_configured": False,
        "hunter_configured": False,
        "gmail_send_blocker": (
            "Gmail isn't connected, so outreach email can't be sent; "
            "connect it from Settings in the dashboard"
        ),
        "handoff_available": True,
        "outreach_enabled": True,
        "gmail": {
            "connected": False,
            "connected_at": None,
            "expires_at": None,
            "expired": False,
            "expires_soon": False,
            "connect_url": "http://localhost:8000/api/gmail/connect",
        },
    }
    assert "secret" not in resp.text
    assert "database_url" not in body


@pytest.mark.db
async def test_settings_say_when_no_window_can_be_opened(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DISPLAY", ":0")
    async with client_with(settings.model_copy(update={"demo": True})) as c:
        assert (await c.get("/api/settings")).json()["handoff_available"] is False

    monkeypatch.delenv("DISPLAY")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(windows_chrome, "available", lambda: False)
    async with client_with(settings) as c:
        assert (await c.get("/api/settings")).json()["handoff_available"] is False


@pytest.mark.db
async def test_settings_show_outreach_switched_off(settings: Settings) -> None:
    async with client_with(settings.model_copy(update={"outreach_enabled": False})) as c:
        body = (await c.get("/api/settings")).json()
    assert body["outreach_enabled"] is False


@pytest.mark.db
async def test_settings_without_preferences(settings: Settings, tmp_path: Path) -> None:
    missing = settings.model_copy(update={"preferences_path": tmp_path / "preferences.yaml"})
    async with client_with(missing) as c:
        body = (await c.get("/api/settings")).json()
    assert body["daily_caps"] is None
    assert body["outreach"] is None
    assert body["alert_emails"] is None
    assert body["llm_configured"] is (settings.anthropic_api_key is not None)


@pytest.mark.db
async def test_settings_show_alert_emails_switched_off(settings: Settings, tmp_path: Path) -> None:
    prefs = tmp_path / "preferences.yaml"
    prefs.write_text("titles: [Analyst]\ndiscovery:\n  alert_emails: false\n")
    async with client_with(settings.model_copy(update={"preferences_path": prefs})) as c:
        body = (await c.get("/api/settings")).json()
    assert body["alert_emails"] is False


@pytest.mark.db
async def test_settings_show_when_only_application_senders_are_searched(settings: Settings) -> None:
    async with client_with(settings.model_copy(update={"gmail_ats_senders_only": True})) as c:
        body = (await c.get("/api/settings")).json()
    assert body["gmail_ats_senders_only"] is True


def test_no_settings_field_is_named_like_a_secret() -> None:
    # A new field holding a key would have to be named for it, and this catches that name.
    assert [name for name in SettingsOut.model_fields if is_secret_key(name)] == []


async def connect(db: AsyncSession, settings: Settings, at: datetime) -> None:
    keyed = settings.model_copy(update={"secret_key": SecretStr("a long enough test key")})
    await save_token(db, TokenCipher(keyed), PROVIDER, '{"token": "t"}', ["a"])
    await db.execute(update(OAuthCredential).values(connected_at=at))


@pytest.mark.db
async def test_settings_show_when_gmail_access_runs_out(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    connected = datetime.now(UTC) - timedelta(days=6, hours=2)
    await connect(db, api_settings, connected)

    gmail = (await client.get("/api/settings")).json()["gmail"]

    expires = connected + timedelta(days=api_settings.gmail_token_ttl_days)
    assert gmail == {
        "connected": True,
        "connected_at": connected.isoformat().replace("+00:00", "Z"),
        "expires_at": expires.isoformat().replace("+00:00", "Z"),
        "expired": False,
        "expires_soon": True,
        "connect_url": "http://localhost:8000/api/gmail/connect",
    }


@pytest.mark.db
async def test_settings_report_a_refused_gmail_token(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    await connect(db, api_settings, datetime.now(UTC) - timedelta(hours=1))
    await mark_expired(db, PROVIDER)

    body = (await client.get("/api/settings")).json()

    assert body["gmail"]["expired"] is True
    assert body["gmail"]["expires_soon"] is False
    assert body["gmail_send_blocker"] == LAPSED


def profile_body() -> dict[str, Any]:
    return load_profile(EXAMPLE_PROFILE).model_dump(mode="json")


async def test_profile(settings: Settings) -> None:
    async with client_with(settings.model_copy(update={"profile_path": EXAMPLE_PROFILE})) as c:
        resp = await c.get("/api/profile")
    assert resp.status_code == 200
    assert resp.json() == profile_body()
    assert resp.headers["Cache-Control"] == "no-store"


async def test_profile_missing(settings: Settings, tmp_path: Path) -> None:
    missing = tmp_path / "profile.yaml"
    async with client_with(settings.model_copy(update={"profile_path": missing})) as c:
        resp = await c.get("/api/profile")
    assert resp.status_code == 404
    assert resp.json()["code"] == "profile_missing"


async def test_profile_invalid(settings: Settings, tmp_path: Path) -> None:
    broken = tmp_path / "profile.yaml"
    broken.write_text("email: x\n")
    async with client_with(settings.model_copy(update={"profile_path": broken})) as c:
        resp = await c.get("/api/profile")
    assert resp.status_code == 500
    assert resp.json()["code"] == "profile_invalid"


async def test_save_profile(settings: Settings, tmp_path: Path) -> None:
    path = tmp_path / "profile.yaml"
    body = profile_body() | {"preferred_name": "Jo"}
    async with client_with(settings.model_copy(update={"profile_path": path})) as c:
        resp = await c.put("/api/profile", json=body)
        again = await c.get("/api/profile")
    assert resp.status_code == 200
    assert resp.json() == body
    assert resp.headers["Cache-Control"] == "no-store"
    assert again.json() == body
    assert load_profile(path).preferred_name == "Jo"


async def test_save_profile_declining_every_eeo_question(
    settings: Settings, tmp_path: Path
) -> None:
    path = tmp_path / "profile.yaml"
    declined = dict.fromkeys(
        ["gender", "race", "hispanic_latino", "veteran", "disability"], "decline"
    )
    body = profile_body() | {"eeo": declined}
    async with client_with(settings.model_copy(update={"profile_path": path})) as c:
        resp = await c.put("/api/profile", json=body)
    assert resp.status_code == 200
    assert load_profile(path).eeo.model_dump() == declined


async def test_an_invalid_profile_is_not_saved(settings: Settings, tmp_path: Path) -> None:
    path = tmp_path / "profile.yaml"
    path.write_bytes(EXAMPLE_PROFILE.read_bytes())
    body = profile_body()
    body["legal_name"]["first"] = ""
    async with client_with(settings.model_copy(update={"profile_path": path})) as c:
        resp = await c.put("/api/profile", json=body)
    assert resp.status_code == 422
    assert "body.legal_name.first" in resp.json()["detail"]
    assert path.read_bytes() == EXAMPLE_PROFILE.read_bytes()


async def test_save_preferences(settings: Settings, tmp_path: Path) -> None:
    path = tmp_path / "preferences.yaml"
    body = load_preferences(EXAMPLE).model_dump(mode="json")
    body["discovery"]["alert_emails"] = False
    async with client_with(settings.model_copy(update={"preferences_path": path})) as c:
        resp = await c.put("/api/preferences", json=body)
        again = await c.get("/api/preferences")
    assert resp.status_code == 200
    assert resp.json() == body
    assert again.json() == body
    assert load_preferences(path).discovery.alert_emails is False


async def test_an_unknown_timezone_is_not_saved(settings: Settings, tmp_path: Path) -> None:
    path = tmp_path / "preferences.yaml"
    path.write_bytes(EXAMPLE.read_bytes())
    body = load_preferences(EXAMPLE).model_dump(mode="json") | {"timezone": "Mars/Olympus"}
    async with client_with(settings.model_copy(update={"preferences_path": path})) as c:
        resp = await c.put("/api/preferences", json=body)
    assert resp.status_code == 422
    assert "body.timezone" in resp.json()["detail"]
    assert path.read_bytes() == EXAMPLE.read_bytes()


async def test_the_demo_saves_nothing(settings: Settings, tmp_path: Path) -> None:
    profile, prefs = tmp_path / "profile.yaml", tmp_path / "preferences.yaml"
    profile.write_bytes(EXAMPLE_PROFILE.read_bytes())
    prefs.write_bytes(EXAMPLE.read_bytes())
    demo = settings.model_copy(
        update={"demo": True, "profile_path": profile, "preferences_path": prefs}
    )
    async with client_with(demo) as c:
        saved_profile = await c.put("/api/profile", json=profile_body())
        saved_prefs = await c.put(
            "/api/preferences", json=load_preferences(EXAMPLE).model_dump(mode="json")
        )
    assert saved_profile.status_code == 409
    assert saved_prefs.status_code == 409
    assert profile.read_bytes() == EXAMPLE_PROFILE.read_bytes()
    assert prefs.read_bytes() == EXAMPLE.read_bytes()


SCHOOL = "Northfield State University"


def school_settings(
    settings: Settings, tmp_path: Path, *, education: bool, resume: bool
) -> Settings:
    profile = load_profile(FIXTURES / "profile.yaml")
    if not education:
        profile = profile.model_copy(update={"education": None})
    path = tmp_path / "profile.yaml"
    write_yaml(path, profile)
    return settings.model_copy(
        update={
            "profile_path": path,
            "resume_path": MASTER if resume else tmp_path / "missing-master.yaml",
        }
    )


async def test_school_other_names_never_copy_the_resume_into_the_profile(
    settings: Settings, tmp_path: Path
) -> None:
    cfg = school_settings(settings, tmp_path, education=False, resume=True)
    school = load_master(MASTER).education[0].school
    names = [" NSU ", "", "nsu", "northfield state university", "Northfield State University."]
    async with client_with(cfg) as c:
        resp = await c.put(
            "/api/profile/school-names", json={"school": SCHOOL, "other_names": names}
        )
        again = await c.get("/api/profile/school-names")
    assert resp.status_code == 200
    assert resp.json() == {"school": school, "other_names": ["NSU"]}
    assert again.json() == resp.json()
    assert again.headers["Cache-Control"] == "no-store"
    saved = load_profile(cfg.profile_path)
    assert saved.education is None
    assert saved.school_other_names == {school: ["NSU"]}


async def test_school_other_names_keep_the_profile_education(
    settings: Settings, tmp_path: Path
) -> None:
    cfg = school_settings(settings, tmp_path, education=True, resume=True)
    before = load_profile(cfg.profile_path)
    async with client_with(cfg) as c:
        resp = await c.put(
            "/api/profile/school-names",
            json={"school": SCHOOL, "other_names": ["NSU", "Northfield State"]},
        )
    assert resp.status_code == 200
    after = load_profile(cfg.profile_path)
    assert after.education == before.education
    assert after == before.model_copy(
        update={"school_other_names": {"Northfield State University": ["NSU", "Northfield State"]}}
    )


async def test_school_other_names_follow_a_resume_edit(settings: Settings, tmp_path: Path) -> None:
    cfg = school_settings(settings, tmp_path, education=False, resume=True)
    async with client_with(cfg) as c:
        await c.put("/api/profile/school-names", json={"school": SCHOOL, "other_names": ["NSU"]})
        data = yaml.safe_load(MASTER.read_text(encoding="utf-8"))
        data["education"][0].update(
            school="Lakemont Institute of Technology", degree="B.A. in History", gpa="3.10/4.00"
        )
        edited = tmp_path / "edited-master.yaml"
        edited.write_text(yaml.safe_dump(data), encoding="utf-8")
        cfg.resume_path = edited
        got = await c.get("/api/profile/school-names")
    assert got.json() == {"school": "Lakemont Institute of Technology", "other_names": []}
    profile, master = load_profile(cfg.profile_path), load_master(edited)
    first = schools(profile, master)[0]
    assert first.other_names == ()
    assert (first.degree, first.gpa) == ("B.A. in History", "3.10/4.00")


async def test_school_other_names_refuse_a_school_the_resume_no_longer_lists(
    settings: Settings, tmp_path: Path
) -> None:
    cfg = school_settings(settings, tmp_path, education=False, resume=True)
    before = cfg.profile_path.read_bytes()
    body = {"school": "Lakemont Institute of Technology", "other_names": ["NSU"]}
    async with client_with(cfg) as c:
        resp = await c.put("/api/profile/school-names", json=body)
    assert resp.status_code == 409
    assert cfg.profile_path.read_bytes() == before


async def test_school_other_names_empty_save_removes_them(
    settings: Settings, tmp_path: Path
) -> None:
    cfg = school_settings(settings, tmp_path, education=True, resume=True)
    untouched = load_profile(cfg.profile_path)
    other = {"Lakemont Institute of Technology": ["Lakemont Tech"]}
    write_yaml(cfg.profile_path, untouched.model_copy(update={"school_other_names": other}))
    async with client_with(cfg) as c:
        await c.put("/api/profile/school-names", json={"school": SCHOOL, "other_names": ["NSU"]})
        assert load_profile(cfg.profile_path).school_other_names == {
            **other,
            "Northfield State University": ["NSU"],
        }
        for names in ([], ["  ", ""]):
            await c.put(
                "/api/profile/school-names", json={"school": SCHOOL, "other_names": ["NSU"]}
            )
            resp = await c.put(
                "/api/profile/school-names", json={"school": SCHOOL, "other_names": names}
            )
            assert resp.json()["other_names"] == []
            assert load_profile(cfg.profile_path) == untouched.model_copy(
                update={"school_other_names": other}
            )


async def test_school_other_names_without_a_profile(settings: Settings, tmp_path: Path) -> None:
    cfg = school_settings(settings, tmp_path, education=True, resume=True)
    cfg.profile_path.unlink()
    async with client_with(cfg) as c:
        got = await c.get("/api/profile/school-names")
        resp = await c.put(
            "/api/profile/school-names", json={"school": SCHOOL, "other_names": ["NSU"]}
        )
    assert got.status_code == 404
    assert got.json()["code"] == "profile_missing"
    assert resp.status_code == 404
    assert not cfg.profile_path.exists()


@pytest.mark.parametrize(
    "text", ["education: [unclosed", "education: nope"], ids=["yaml", "schema"]
)
async def test_school_other_names_with_a_malformed_resume(
    settings: Settings, tmp_path: Path, text: str
) -> None:
    cfg = school_settings(settings, tmp_path, education=False, resume=False)
    cfg.resume_path.write_text(text, encoding="utf-8")
    before = cfg.profile_path.read_bytes()
    async with client_with(cfg) as c:
        got = await c.get("/api/profile/school-names")
        resp = await c.put(
            "/api/profile/school-names", json={"school": SCHOOL, "other_names": ["NSU"]}
        )
    assert got.status_code == 200
    assert got.json() == {"school": None, "other_names": []}
    assert resp.status_code == 409
    assert cfg.profile_path.read_bytes() == before


async def test_school_other_names_need_a_school(settings: Settings, tmp_path: Path) -> None:
    cfg = school_settings(settings, tmp_path, education=False, resume=False)
    before = cfg.profile_path.read_bytes()
    async with client_with(cfg) as c:
        got = await c.get("/api/profile/school-names")
        resp = await c.put(
            "/api/profile/school-names", json={"school": SCHOOL, "other_names": ["NSU"]}
        )
    assert got.json() == {"school": None, "other_names": []}
    assert resp.status_code == 409
    assert cfg.profile_path.read_bytes() == before


@pytest.mark.parametrize(
    "names", [[f"name {n}" for n in range(11)], ["a" * 121]], ids=["many", "long"]
)
async def test_school_other_names_past_the_limits_are_refused(
    settings: Settings, tmp_path: Path, names: list[str]
) -> None:
    cfg = school_settings(settings, tmp_path, education=True, resume=True)
    before = cfg.profile_path.read_bytes()
    async with client_with(cfg) as c:
        resp = await c.put(
            "/api/profile/school-names", json={"school": SCHOOL, "other_names": names}
        )
    assert resp.status_code == 422
    assert cfg.profile_path.read_bytes() == before


async def test_school_other_names_refused_in_demo(settings: Settings, tmp_path: Path) -> None:
    cfg = school_settings(settings, tmp_path, education=True, resume=True).model_copy(
        update={"demo": True}
    )
    before = cfg.profile_path.read_bytes()
    async with client_with(cfg) as c:
        resp = await c.put(
            "/api/profile/school-names", json={"school": SCHOOL, "other_names": ["NSU"]}
        )
    assert resp.status_code == 409
    assert cfg.profile_path.read_bytes() == before


@pytest.mark.parametrize("title", ["a\ud800b", "a\x85b"])
async def test_text_that_would_not_read_back_is_not_saved(
    settings: Settings, tmp_path: Path, title: str
) -> None:
    path = tmp_path / "preferences.yaml"
    path.write_bytes(EXAMPLE.read_bytes())
    body = load_preferences(EXAMPLE).model_dump(mode="json") | {"titles": [title]}
    async with client_with(settings.model_copy(update={"preferences_path": path})) as c:
        # Escaped, as a browser sends it; httpx can't encode a lone surrogate itself.
        resp = await c.put(
            "/api/preferences",
            content=json.dumps(body),
            headers={"Content-Type": "application/json"},
        )
        again = await c.get("/api/preferences")
    assert resp.status_code == 422
    assert resp.json()["code"] == "unsavable"
    assert "titles" in resp.json()["detail"]
    assert path.read_bytes() == EXAMPLE.read_bytes()
    assert again.status_code == 200


async def test_a_failed_write_is_reported(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "preferences.yaml"
    path.write_bytes(EXAMPLE.read_bytes())

    def boom(*_: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    body = load_preferences(EXAMPLE).model_dump(mode="json")
    async with client_with(settings.model_copy(update={"preferences_path": path})) as c:
        resp = await c.put("/api/preferences", json=body)
    assert resp.status_code == 500
    assert resp.json()["code"] == "save_failed"
    assert path.read_bytes() == EXAMPLE.read_bytes()
