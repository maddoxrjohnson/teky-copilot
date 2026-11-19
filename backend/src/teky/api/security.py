import re

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# The dashboard's own routes: pairing tokens, marking things submitted, and the passwords of
# the ATS accounts Teky made.
DASHBOARD_ONLY = (
    "/api/copilot/pairings",
    "/api/copilot/waiting",
    "/api/copilot/extension",
    "/api/settings/ats-accounts",
)
_UNSAFE = frozenset({"POST", "PUT", "PATCH", "DELETE"})
# The one write that can't be JSON: a file from the dashboard.
UPLOAD_ROUTE = "/api/resume/upload"


def is_extension_route(path: str) -> bool:
    """The routes the browser extension may call: the copilot's, minus the dashboard's own."""
    return path.startswith("/api/copilot/") and not path.startswith(DASHBOARD_ONLY)


def is_harness_route(path: str) -> bool:
    """The routes the practice harness's service token may call, and no others."""
    return path == "/api/harness" or path.startswith("/api/harness/")


class SecurityHeaders:
    """Headers for every response. JSON and PDFs only, so nothing needs sniffing, and only
    the dashboard may frame them (it shows the resume PDF in an iframe)."""

    def __init__(self, app: ASGIApp, web_origin: str) -> None:
        self.app = app
        self.headers = {
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": f"frame-ancestors {web_origin}",
        }

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in self.headers.items():
                    headers.setdefault(name, value)
            await send(message)

        await self.app(scope, receive, send_with_headers)


def extension_origins(extension_ids: list[str]) -> str:
    ids = "|".join(map(re.escape, extension_ids)) or "[a-p]{32}"
    return f"chrome-extension://(?:{ids})"


class SameOrigin:
    """Refuses browser requests to the API from anywhere but the dashboard.

    The API has no login, and CORS only stops a page reading responses, so without this any
    site the user visits could post a form to localhost:8000 and start an ingest run or approve
    something. Browsers always send Origin on cross-origin requests and extensions send theirs,
    so only a missing Origin (curl, the CLI) or one of ours gets through. Writes must be JSON,
    which no plain form can send without a preflight; the resume upload alone is a form, and
    the Origin check is what guards it. The extension may only call its own routes.
    """

    def __init__(self, app: ASGIApp, *, web_origin: str, extension_ids: list[str]) -> None:
        self.app = app
        self.web_origin = web_origin
        self.extension = re.compile(extension_origins(extension_ids))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path: str = scope.get("path", "")
        if scope["type"] != "http" or not path.startswith("/api/") or scope["method"] == "OPTIONS":
            await self.app(scope, receive, send)
            return
        if problem := self._refuse(path, scope["method"], Headers(scope=scope)):
            status, code, detail = problem
            await JSONResponse({"detail": detail, "code": code}, status)(scope, receive, send)
            return
        await self.app(scope, receive, send)

    def _refuse(self, path: str, method: str, headers: Headers) -> tuple[int, str, str] | None:
        origin = headers.get("origin")
        allowed = origin in (None, self.web_origin) or (
            is_extension_route(path) and self.extension.fullmatch(origin or "") is not None
        )
        if not allowed:
            return 403, "forbidden", "only the Teky dashboard can do this"
        if method not in _UNSAFE:
            return None
        content_type = headers.get("content-type", "").split(";")[0].strip().lower()
        has_body = headers.get("content-length", "0") != "0" or "transfer-encoding" in headers
        dashboard_post = path.startswith(DASHBOARD_ONLY) and method == "POST"
        needs_json = bool(content_type) or has_body or dashboard_post
        if path == UPLOAD_ROUTE and method == "POST":
            if content_type != "multipart/form-data":
                return 415, "unsupported_media_type", "send multipart/form-data"
            return None
        if needs_json and content_type != "application/json":
            return 415, "unsupported_media_type", "send application/json"
        return None
