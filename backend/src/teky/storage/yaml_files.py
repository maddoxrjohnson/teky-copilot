import os
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ValidationError

# A fixed shape, so .gitignore and the forbidden-files check can keep a stray copy of a file
# holding personal data out of history.
TEMP_PREFIX = ".teky-save-"
TEMP_SUFFIX = ".tmp"

# Reentrant, so a read-modify-write can hold a file's lock around the write that takes it too.
_locks: dict[Path, threading.RLock] = {}
_locks_guard = threading.Lock()


class UnsavableText(Exception):
    pass


class SaveFailed(Exception):
    pass


def _lock_for(path: Path) -> threading.RLock:
    with _locks_guard:
        return _locks.setdefault(path, threading.RLock())


@contextmanager
def locked(path: Path) -> Iterator[None]:
    """Holds off other saves of the file, for reading it, changing it and writing it back."""
    with _lock_for(path.resolve()):
        yield


def _leaves(data: Any, where: str = "") -> Iterator[tuple[str, Any]]:
    if not isinstance(data, dict | list) or not data:
        yield where, data
        return
    items = data.items() if isinstance(data, dict) else enumerate(data)
    for key, value in items:
        yield from _leaves(value, f"{where}.{key}" if where else str(key))


def _encodes(value: Any) -> bool:
    try:
        str(value).encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _first_bad_text(data: Any, reread: Any) -> str | None:
    theirs = dict(_leaves(reread))
    for where, value in _leaves(data):
        if not _encodes(value) or where not in theirs or theirs[where] != value:
            return where or "the file"
    return None


def _checked_dump(model: BaseModel) -> str:
    # Some text (a lone surrogate, U+0085) dumps fine but reads back different or can't be sent
    # back as JSON, which would break every later read of the file.
    data = model.model_dump(mode="json", exclude_defaults=True)
    text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    try:
        reread = yaml.safe_load(text)
        bad = _first_bad_text(data, reread)
        if bad is None and type(model).model_validate(reread) != model:
            bad = "the file"
    except (yaml.YAMLError, ValidationError):
        bad = "the file"
    if bad is not None:
        raise UnsavableText(f"the text in {bad} can't be saved as written; remove odd characters")
    return text


def write_yaml(path: Path, model: BaseModel) -> None:
    write_bytes(path, _checked_dump(model).encode("utf-8"))


def write_bytes(path: Path, data: bytes) -> None:
    # Resolved, so a symlinked file stays a symlink and the new file lands beside its target.
    target = path.resolve()
    with _lock_for(target):
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            _replace(target, data)
        except OSError as exc:
            raise SaveFailed(f"couldn't save {target.name}: {exc}") from exc


def _replace(target: Path, data: bytes) -> None:
    # mkstemp makes the file 0600, which the profile wants anyway.
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=TEMP_PREFIX, suffix=TEMP_SUFFIX)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    # So the rename itself survives a crash, not just the file's contents.
    dir_fd = os.open(target.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
