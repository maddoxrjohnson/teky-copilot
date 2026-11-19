import fcntl
import os
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path

# Machine-wide, not per checkout: the limit is WSL's memory, which every lane shares.
TEST_LOCK = Path.home() / ".cache" / "teky" / "test.lock"


def lane_of(root: Path) -> str | None:
    """The lane name when root is a worktree at <repo>/.claude/worktrees/<lane>."""
    if root.parent.name != "worktrees" or root.parent.parent.name != ".claude":
        return None
    return re.sub(r"[^a-z0-9]+", "_", root.name.lower()).strip("_") or None


def database_name(base: str, root: Path, worker: str | None) -> str:
    # The name keeps the _test ending demo seeding wants.
    parts = [base, lane_of(root), worker, "test"]
    return "_".join(part for part in parts if part)


def acquire_test_lock(path: Path, say: Callable[[str], None]) -> int:
    """Blocks until no other local test run holds path; the lock lasts until the fd closes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        holder = path.read_text().strip() or "unknown"
        say(f"waiting for the local test lock ({path}), held by {holder}")
        fcntl.flock(fd, fcntl.LOCK_EX)
    os.ftruncate(fd, 0)
    since = time.strftime("%H:%M:%S")
    os.pwrite(fd, f"pid {os.getpid()} in {os.getcwd()} since {since}: {_command()}\n".encode(), 0)
    return fd


def _command() -> str:
    return " ".join(sys.argv)[:200]
