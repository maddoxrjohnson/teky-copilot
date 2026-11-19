import os
import threading
from pathlib import Path

from tests.lanes import acquire_test_lock, database_name, lane_of


def test_main_checkout_has_no_lane(tmp_path: Path) -> None:
    assert lane_of(tmp_path / "teky") is None
    assert database_name("teky", tmp_path / "teky", None) == "teky_test"
    assert database_name("teky", tmp_path / "teky", "gw1") == "teky_gw1_test"


def test_worktree_lane_gets_its_own_database(tmp_path: Path) -> None:
    root = tmp_path / "teky" / ".claude" / "worktrees" / "Sources-2"
    assert lane_of(root) == "sources_2"
    assert database_name("teky", root, None) == "teky_sources_2_test"
    assert database_name("teky_fix", root, "gw0") == "teky_fix_sources_2_gw0_test"


def test_a_folder_named_worktrees_elsewhere_is_not_a_lane(tmp_path: Path) -> None:
    assert lane_of(tmp_path / "worktrees" / "scoring") is None


def test_second_run_waits_for_the_first_and_says_who_holds_it(tmp_path: Path) -> None:
    lock = tmp_path / "test.lock"
    first = acquire_test_lock(lock, say=lambda _: None)
    said: list[str] = []
    got: list[int] = []
    waiter = threading.Thread(target=lambda: got.append(acquire_test_lock(lock, said.append)))
    waiter.start()
    waiter.join(0.5)
    assert waiter.is_alive()
    assert not got
    assert len(said) == 1
    assert f"pid {os.getpid()}" in said[0]

    os.close(first)
    waiter.join(5)
    assert got
    assert f"pid {os.getpid()}" in lock.read_text()
    os.close(got[0])


def test_free_lock_is_taken_silently(tmp_path: Path) -> None:
    said: list[str] = []
    fd = acquire_test_lock(tmp_path / "nested" / "test.lock", said.append)
    os.close(fd)
    assert said == []
