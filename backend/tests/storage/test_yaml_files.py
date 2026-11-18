import os
import stat
import threading
from datetime import date
from pathlib import Path

import pytest

from teky.apply.profile import Profile, WorkPeriod, load_profile
from teky.config import REPO_ROOT
from teky.preferences import Discovery, Preferences, load_preferences
from teky.storage.yaml_files import SaveFailed, locked, write_yaml

EXAMPLE_PROFILE = REPO_ROOT / "profile.example.yaml"
EXAMPLE_PREFERENCES = REPO_ROOT / "preferences.example.yaml"


def dated_profile() -> Profile:
    return load_profile(EXAMPLE_PROFILE).model_copy(
        update={
            "earliest_start": date(2027, 1, 4),
            "work_history": [
                WorkPeriod(entry="Example Co", start=date(2024, 6, 1), end=date(2024, 8, 30)),
                WorkPeriod(entry="Example Co", start=date(2025, 6, 2)),
            ],
        }
    )


def test_a_profile_reads_back_the_same(tmp_path: Path) -> None:
    profile = dated_profile()
    path = tmp_path / "profile.yaml"
    write_yaml(path, profile)
    assert load_profile(path) == profile


def test_preferences_read_back_the_same(tmp_path: Path) -> None:
    prefs = load_preferences(EXAMPLE_PREFERENCES).model_copy(
        update={"discovery": Discovery(alert_emails=False)}
    )
    path = tmp_path / "preferences.yaml"
    write_yaml(path, prefs)
    assert load_preferences(path) == prefs


def test_defaults_are_left_out(tmp_path: Path) -> None:
    path = tmp_path / "preferences.yaml"
    write_yaml(path, Preferences(titles=["Analyst"]))
    assert path.read_text() == "titles:\n- Analyst\n"


def test_a_failed_write_leaves_the_old_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "preferences.yaml"
    path.write_text("titles: [Old]\n")
    before = path.read_bytes()

    def boom(*_: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(SaveFailed, match="disk full"):
        write_yaml(path, Preferences(titles=["New"]))
    assert path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["preferences.yaml"]


def test_a_symlink_keeps_pointing_at_the_real_file(tmp_path: Path) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    real = real_dir / "preferences.yaml"
    real.write_text("titles: [Old]\n")
    link = tmp_path / "preferences.yaml"
    link.symlink_to(real)

    write_yaml(link, Preferences(titles=["New"]))

    assert link.is_symlink()
    assert load_preferences(real).titles == ["New"]
    assert sorted(p.name for p in real_dir.iterdir()) == ["preferences.yaml"]


def test_only_the_owner_can_read_the_file(tmp_path: Path) -> None:
    path = tmp_path / "profile.yaml"
    write_yaml(path, dated_profile())
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_readers_never_see_a_half_written_file(tmp_path: Path) -> None:
    path = tmp_path / "preferences.yaml"
    versions = [Preferences(titles=[f"Title {i}"] * (1 + 400 * i)) for i in range(6)]
    write_yaml(path, versions[0])
    done = threading.Event()
    seen: list[object] = []

    def read() -> None:
        while not done.is_set():
            try:
                seen.append(load_preferences(path))
            except Exception as exc:
                seen.append(exc)

    def write(prefs: Preferences) -> None:
        for _ in range(20):
            write_yaml(path, prefs)

    reader = threading.Thread(target=read)
    reader.start()
    writers = [threading.Thread(target=write, args=(v,)) for v in versions]
    for t in writers:
        t.start()
    for t in writers:
        t.join()
    done.set()
    reader.join()

    assert seen
    assert [s for s in seen if s not in versions] == []
    assert load_preferences(path) in versions
    assert sorted(p.name for p in tmp_path.iterdir()) == ["preferences.yaml"]


def test_a_save_waits_while_another_reads_and_writes_the_file(tmp_path: Path) -> None:
    path = tmp_path / "profile.yaml"
    write_yaml(path, dated_profile())
    other = threading.Thread(target=write_yaml, args=(path, load_profile(EXAMPLE_PROFILE)))
    with locked(path):
        other.start()
        other.join(timeout=0.2)
        assert other.is_alive()
        # The holder can still write, which a plain lock would deadlock on.
        write_yaml(path, dated_profile())
    other.join(timeout=5)
    assert not other.is_alive()
    assert load_profile(path) == load_profile(EXAMPLE_PROFILE)
