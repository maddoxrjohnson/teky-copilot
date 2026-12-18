import json
import logging
from collections import namedtuple

import pytest
import structlog

from teky.logging import configure_logging
from teky.redaction import REDACTED, redact, redact_secrets


def test_secret_keys_are_hidden_at_any_depth() -> None:
    event = redact_secrets(
        None,
        "info",
        {
            "event": "gmail.refreshed",
            "access_token": "ya29.very-secret",
            "Authorization": "Bearer abc.def.ghi",
            "request": {"headers": {"cookie": "session=1"}, "url": "https://x.example"},
            "api_key": "hunter-key",
            "client_secret": "s",
            "password": "p",
        },
    )
    assert event["access_token"] == REDACTED
    assert event["Authorization"] == REDACTED
    assert event["request"] == {"headers": {"cookie": REDACTED}, "url": "https://x.example"}
    assert event["api_key"] == event["client_secret"] == event["password"] == REDACTED
    assert event["event"] == "gmail.refreshed"


def test_counts_under_secret_looking_keys_survive() -> None:
    event = redact_secrets(None, "info", {"event": "llm.call", "input_tokens": 1200})
    assert event["input_tokens"] == 1200


@pytest.mark.parametrize(
    "leak",
    [
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload",
        "key sk-ant-api03-abcdefghijklmnop rejected",
        "token ya29.a0AfH6SMBexampleexample expired",
        "github said ghp_" + "a" * 36,
    ],
)
def test_credentials_inside_messages_are_hidden(leak: str) -> None:
    assert REDACTED in redact(leak)
    assert redact({"error": leak})["error"].count(REDACTED) == 1


def test_configured_logging_redacts(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", json=True)
    try:
        structlog.get_logger().info("auth.saved", refresh_token="1//secret-refresh-token")
        line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    finally:
        structlog.reset_defaults()
        logging.getLogger().handlers.clear()
    assert line["refresh_token"] == REDACTED


def test_secrets_nested_past_the_depth_limit_are_hidden() -> None:
    deep: dict[str, object] = {"password": "deep-secret-value"}
    for level in range(8):
        deep = {f"level{level}": deep}
    event = redact_secrets(
        None,
        "info",
        {"event": "sync.done", "meta": deep, "rows": [[[[[["ya29.deep-token-value"]]]]]]},
    )
    assert "deep-secret-value" not in repr(event)
    assert "ya29.deep-token-value" not in repr(event)
    assert event["event"] == "sync.done"


def test_shallow_values_survive_and_deep_strings_are_still_scrubbed() -> None:
    event = redact_secrets(
        None,
        "info",
        {
            "event": "sync.done",
            "meta": {"a": {"b": {"c": {"d": {"url": "x", "note": "ya29.deep-token-value"}}}}},
            "tags": {"ya29.set-token-value"},
        },
    )
    assert event["meta"]["a"]["b"]["c"]["d"] == {"url": "x", "note": REDACTED}
    assert event["tags"] == [REDACTED]


def test_a_namedtuple_in_a_log_call_does_not_crash_it() -> None:
    Point = namedtuple("Point", "x y")
    assert redact({"point": Point(1, "ya29.tuple-token-value")}) == {"point": (1, REDACTED)}
