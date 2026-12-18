import re
from collections.abc import Mapping
from typing import Any

from structlog.types import EventDict, WrappedLogger

REDACTED = "[redacted]"

# Matched against log keys, so `gmail_token`, `api_key` and `Authorization` are all caught.
_SECRET_KEY = re.compile(
    r"token|secret|api[_-]?key|authorization|password|passwd|cookie|credential|private[_-]?key",
    re.IGNORECASE,
)
# Values that look like credentials wherever they turn up, an exception message included.
_SECRET_VALUE = re.compile(
    r"(?i)\bbearer\s+[\w.~+/=-]{8,}"
    r"|\bsk-ant-[\w-]{8,}"
    r"|\bya29\.[\w.-]{8,}"
    r"|\b1//[\w-]{20,}"
    r"|\bgh[pousr]_\w{20,}"
)
_MAX_DEPTH = 4


def is_secret_key(key: str) -> bool:
    return bool(_SECRET_KEY.search(key))


def redact_text(text: str) -> str:
    return _SECRET_VALUE.sub(REDACTED, text)


def _hide(key: object, value: Any) -> bool:
    # Numbers under a secret-looking key are counts like input_tokens, not credentials.
    return (
        isinstance(key, str)
        and is_secret_key(key)
        and not isinstance(value, int | float | bool | None)
    )


def redact(value: Any, depth: int = 0) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping | list | tuple | set | frozenset) and depth > _MAX_DEPTH:
        # Masked rather than passed through unread, so deep nesting can't hide a secret.
        return REDACTED
    if isinstance(value, Mapping):
        return {k: REDACTED if _hide(k, v) else redact(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list | set | frozenset):
        return [redact(item, depth + 1) for item in value]
    if isinstance(value, tuple):
        # A plain tuple: a namedtuple can't be rebuilt from one iterable.
        return tuple(redact(item, depth + 1) for item in value)
    return value


def redact_secrets(_: WrappedLogger, __: str, event_dict: EventDict) -> EventDict:
    # Runs after format_exc_info, so tracebacks are scrubbed too.
    return {
        key: REDACTED if key != "event" and _hide(key, value) else redact(value)
        for key, value in event_dict.items()
    }
