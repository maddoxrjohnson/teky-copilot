from pathlib import Path

import pytest

from teky.config import REPO_ROOT, Settings


def test_the_repo_root_env_file_loads_from_any_directory() -> None:
    env_file = Settings.model_config["env_file"]
    assert isinstance(env_file, tuple)
    assert env_file[0] == REPO_ROOT / ".env"


def test_an_env_file_in_the_cwd_overrides_the_root_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root.env"
    root.write_text("TEKY_DIGEST_HOUR=7\nTEKY_GMAIL_LOOKBACK_DAYS=3\n")
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend/.env").write_text("TEKY_DIGEST_HOUR=9\n")
    monkeypatch.chdir(tmp_path / "backend")

    settings = Settings(_env_file=(root, ".env"))  # type: ignore[call-arg]

    assert (settings.digest_hour, settings.gmail_lookback_days) == (9, 3)


def test_the_log_level_ignores_case() -> None:
    settings = Settings(_env_file=None, log_level="debug")  # type: ignore[call-arg]
    assert settings.log_level == "DEBUG"


def test_the_resume_template_is_picked_by_a_repo_relative_path() -> None:
    assert Settings(_env_file=None).resume_template.name == "default.tex.j2"  # type: ignore[call-arg]
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        resume_template=Path("resume/templates/jake.tex.j2"),
    )
    assert settings.resume_template == REPO_ROOT / "resume/templates/jake.tex.j2"
    assert settings.resume_template.is_file()


@pytest.mark.parametrize("host", ["*", " * "])
def test_allowed_hosts_refuses_a_bare_wildcard(host: str) -> None:
    # Starlette reads "*" as any Host at all, which would undo the DNS-rebinding guard.
    with pytest.raises(ValueError, match="allowed_hosts"):
        Settings(allowed_hosts=[host], _env_file=None)  # type: ignore[call-arg]


def test_allowed_hosts_keeps_named_hosts() -> None:
    settings = Settings(allowed_hosts=["teky.example.com"], _env_file=None)  # type: ignore[call-arg]
    assert settings.allowed_hosts == ["teky.example.com"]


def _settings(**values: object) -> Settings:
    return Settings(**values, _env_file=None)  # type: ignore[arg-type]


def test_the_access_check_is_off_by_default() -> None:
    settings = _settings()
    assert settings.access_team_domain is None
    assert not settings.access_check


def test_the_access_check_is_on_with_a_team_domain_and_audiences() -> None:
    settings = _settings(access_team_domain="myteam.cloudflareaccess.com", access_audiences=["a"])
    assert settings.access_check


@pytest.mark.parametrize(
    "domain",
    [
        "https://myteam.cloudflareaccess.com",
        "myteam.cloudflareaccess.com/cdn-cgi",
        "myteam.cloudflareaccess.com:443",
        "user@myteam.cloudflareaccess.com",
        "my team.cloudflareaccess.com",
        "",
    ],
)
def test_the_access_team_domain_must_be_a_bare_hostname(domain: str) -> None:
    with pytest.raises(ValueError, match="access_team_domain"):
        _settings(access_team_domain=domain, access_audiences=["a"])


@pytest.mark.parametrize(
    "values",
    [
        {"access_team_domain": "myteam.cloudflareaccess.com"},
        {"access_audiences": ["a"]},
    ],
)
def test_the_access_check_needs_both_the_domain_and_audiences(values: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="TEKY_ACCESS_TEAM_DOMAIN"):
        _settings(**values)


def test_requiring_access_without_its_settings_refuses_to_start() -> None:
    with pytest.raises(ValueError, match="TEKY_ACCESS_REQUIRED"):
        _settings(access_required=True)


def test_requiring_access_with_its_settings_starts() -> None:
    settings = _settings(
        access_required=True,
        access_team_domain="myteam.cloudflareaccess.com",
        access_audiences=["a"],
    )
    assert settings.access_check


def test_the_harness_cannot_share_the_extensions_service_token() -> None:
    with pytest.raises(ValueError, match="TEKY_ACCESS_HARNESS_CLIENT_ID"):
        _settings(access_client_id="t.access", access_harness_client_id="t.access")


def test_the_harness_has_its_own_service_token() -> None:
    settings = _settings(access_client_id="t.access", access_harness_client_id="h.access")
    assert settings.access_harness_client_id == "h.access"
