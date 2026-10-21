from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI

from teky.api.deps import SessionDep


class RecordingSession:
    def __init__(self, order: list[str]) -> None:
        self.order = order

    async def commit(self) -> None:
        self.order.append("commit")

    async def rollback(self) -> None:
        self.order.append("rollback")


async def test_the_session_commits_before_the_response_goes_out() -> None:
    # A client that acts on a response (the dashboard refetching after a save) must find the write.
    order: list[str] = []

    @asynccontextmanager
    async def sessionmaker() -> Any:
        yield RecordingSession(order)

    app = FastAPI()
    app.state.sessionmaker = sessionmaker

    @app.post("/write")
    async def write(session: SessionDep) -> dict[str, bool]:
        order.append("endpoint")
        return {"ok": True}

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            order.append("response")

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "path": "/write",
        "raw_path": b"/write",
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 80),
        "scheme": "http",
        "root_path": "",
        "app": app,
    }
    await app(scope, receive, send)

    assert order == ["endpoint", "commit", "response"]
