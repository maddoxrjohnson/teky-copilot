import os
import subprocess
import sys
import uuid
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
FILES = ["tests/test_lanes.py", "tests/test_config.py"]

# Loaded into the child pytest with -p: writes the node ids it collected and the ones it ran
# (skipped included), so the checks don't depend on how pytest prints them.
PLUGIN = """
import os


def pytest_collection_finish(session):
    if not os.environ.get("PYTEST_XDIST_WORKER"):
        with open(os.environ["SHARD_LOG"] + ".collected", "w") as f:
            f.writelines(item.nodeid + "\\n" for item in session.items)


def pytest_runtest_logreport(report):
    # xdist's controller gets every worker's reports; the workers' own copies would double them.
    if report.when == "setup" and not os.environ.get("PYTEST_XDIST_WORKER"):
        with open(os.environ["SHARD_LOG"] + ".ran", "a") as f:
            f.write(report.nodeid + "\\n")
"""


def run_pytest(
    tmp_path: Path, *args: str, shard: str | None = None, extra: dict[str, str] | None = None
) -> tuple[int, list[str], list[str]]:
    (tmp_path / "shardlog.py").write_text(PLUGIN)
    log = tmp_path / f"log-{uuid.uuid4().hex}"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "TEKY_TEST_SHARD"))}
    # This run already holds the local test lock; the child would wait on it forever.
    env["TEKY_TEST_LOCK_HELD"] = "1"
    env["SHARD_LOG"] = str(log)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(tmp_path), env.get("PYTHONPATH")]))
    if shard is not None:
        env["TEKY_TEST_SHARD"] = shard
    env.update(extra or {})
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-p", "shardlog", *args, *FILES],
        check=False,
        cwd=BACKEND,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )

    def read(suffix: str) -> list[str]:
        path = Path(f"{log}{suffix}")
        return path.read_text().splitlines() if path.exists() else []

    return done.returncode, read(".collected"), read(".ran")


def test_two_shards_split_the_collection_without_overlap(tmp_path: Path) -> None:
    _, full, _ = run_pytest(tmp_path, "--collect-only", "-q")
    _, one, _ = run_pytest(tmp_path, "--collect-only", "-q", shard="1/2")
    _, two, _ = run_pytest(tmp_path, "--collect-only", "-q", shard="2/2")
    assert len(full) > 10
    assert not set(one) & set(two)
    assert sorted(one + two) == sorted(full)
    assert abs(len(one) - len(two)) <= 1
    # Every other item, so a big file splits evenly.
    assert one == full[0::2]


def test_xdist_workers_agree_on_the_shard(tmp_path: Path) -> None:
    _, one, _ = run_pytest(tmp_path, "--collect-only", "-q", shard="1/2")
    code, _, ran = run_pytest(tmp_path, "-q", "-n", "2", shard="1/2")
    assert code == 0
    assert sorted(ran) == sorted(one)


def test_a_shard_marks_that_it_left_tests_out(tmp_path: Path) -> None:
    _, full, _ = run_pytest(tmp_path, "--collect-only", "-q")
    names = [n.rsplit("::", 1)[1] for n in full]
    # A -k name that picks exactly one test.
    only = next(
        n
        for n in names
        if "[" not in n and sum(n in m for m in names) == 1 and not any(n in f for f in FILES)
    )
    marker = tmp_path / "deselected"
    # Shard 2 of a one-test selection runs nothing, because of the split.
    code, _, _ = run_pytest(
        tmp_path, "-q", "-k", only, shard="2/2", extra={"TEKY_TEST_SHARD_DESELECTED": str(marker)}
    )
    assert code == 5
    assert marker.exists()
    # Nothing selected at all is no split's doing, so no mark.
    marker.unlink()
    code, _, _ = run_pytest(
        tmp_path,
        "-q",
        "-k",
        "no_test_is_called_this",
        shard="2/2",
        extra={"TEKY_TEST_SHARD_DESELECTED": str(marker)},
    )
    assert code == 5
    assert not marker.exists()


def test_a_bad_shard_is_a_usage_error(tmp_path: Path) -> None:
    for spec in ("3/2", "0/2", "1", "a/b", "1/0"):
        code, _, _ = run_pytest(tmp_path, "--collect-only", "-q", shard=spec)
        assert code == 4, spec
