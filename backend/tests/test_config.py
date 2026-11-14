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
