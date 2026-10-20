import asyncio
import base64
import itertools
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.message import EmailMessage
from typing import Any

import httplib2
from googleapiclient.errors import HttpError

from teky.ingest.gmail import SentMessage, ThreadMessage

_ids = itertools.count(1)


def incoming(
    sender: str = "Ada Lovelace <ada@acme.dev>",
    subject: str = "Re: Backend Engineer",
    *,
    snippet: str = "Thanks for reaching out, happy to talk.",
    received_at: datetime | None = None,
    **headers: str,
) -> ThreadMessage:
    names = {"From": sender, "Subject": subject} | {
        name.replace("_", "-"): value for name, value in headers.items()
    }
    return ThreadMessage(
        id=f"in-{next(_ids)}",
        headers={name.lower(): value for name, value in names.items()},
        labels=frozenset({"INBOX"}),
        snippet=snippet,
        received_at=received_at or datetime(2026, 10, 21, 15, tzinfo=UTC),
    )


@dataclass
class FakeGmail:
    """Records what was sent and keeps threads the way Gmail would show them."""

    sent: list[tuple[EmailMessage, str | None]] = field(default_factory=list)
    threads: dict[str, list[ThreadMessage]] = field(default_factory=dict)
    fail_with: Exception | None = None
    thread_reads: list[str] = field(default_factory=list)
    # Threads whose read fails, as Gmail does on a 5xx or a quota error.
    broken_threads: set[str] = field(default_factory=set)
    # Mailbox search: message ids returned for any query containing the key.
    found: dict[str, list[str]] = field(default_factory=dict)
    searches: list[str] = field(default_factory=list)
    search_fails: bool = False

    async def send(self, message: EmailMessage, *, thread_id: str | None = None) -> SentMessage:
        # Lets a concurrent sender run in between, as a real network call would.
        await asyncio.sleep(0)
        if self.fail_with is not None:
            raise self.fail_with
        n = next(_ids)
        thread = thread_id or f"thread-{n}"
        self.sent.append((message, thread_id))
        own = ThreadMessage(
            id=f"msg-{n}",
            headers={
                "from": "Jordan Rivera <jordan@example.com>",
                "subject": str(message["Subject"]),
                "message-id": f"<sent-{n}@mail.gmail.com>",
            },
            labels=frozenset({"SENT"}),
        )
        self.threads.setdefault(thread, []).append(own)
        return SentMessage(id=own.id, thread_id=thread)

    async def get_thread(self, thread_id: str) -> list[ThreadMessage]:
        self.thread_reads.append(thread_id)
        if thread_id in self.broken_threads:
            raise TimeoutError("gmail timed out")
        return list(self.threads.get(thread_id, []))

    async def list_message_ids(self, query: str) -> list[str]:
        self.searches.append(query)
        if self.search_fails:
            raise TimeoutError("gmail timed out")
        return [i for key, ids in self.found.items() if key in query for i in ids]

    def reply(self, thread_id: str, message: ThreadMessage | None = None) -> None:
        self.threads[thread_id].append(message or incoming())


def http_error(status: int, reason: str = "") -> HttpError:
    error = {"code": status, "message": reason, "errors": [{"reason": reason}]}
    return HttpError(httplib2.Response({"status": status}), json.dumps({"error": error}).encode())


class _Request:
    def __init__(self, run: Any) -> None:
        self._run = run

    def execute(self, num_retries: int = 0) -> dict[str, Any]:
        result: dict[str, Any] = self._run()
        return result


class RawMailService:
    def __init__(self, raw: dict[str, bytes], failures: list[Exception] | None = None) -> None:
        self.raw = raw
        # Raised by the next gets, one each, the way Gmail refuses a burst.
        self.failures = list(failures or [])
        self.gets: list[str] = []

    def users(self) -> "RawMailService":
        return self

    def messages(self) -> "RawMailService":
        return self

    def list(self, **kwargs: Any) -> _Request:
        return _Request(lambda: {"messages": [{"id": i} for i in self.raw]})

    def get(self, *, userId: str, id: str, format: str) -> _Request:
        def run() -> dict[str, Any]:
            self.gets.append(id)
            if self.failures:
                raise self.failures.pop(0)
            return {"raw": base64.urlsafe_b64encode(self.raw[id]).decode()}

        return _Request(run)
