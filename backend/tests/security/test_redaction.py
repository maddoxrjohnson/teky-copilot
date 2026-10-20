import json
import logging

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
