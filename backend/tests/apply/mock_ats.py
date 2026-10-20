import threading
from collections import defaultdict
from dataclasses import dataclass, field
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

PAGES = Path(__file__).parents[1] / "fixtures" / "ats_pages"

_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8"}
# The browser refuses private addresses unless they are allowed, and the mock serves on loopback.
LOCAL = frozenset({"127.0.0.1"})


@dataclass(frozen=True, slots=True)
class Upload:
    filename: str
    content_type: str
    data: bytes


@dataclass(frozen=True, slots=True)
class Submission:
    board: str
    fields: dict[str, list[str]]
    files: dict[str, Upload]

    def value(self, name: str) -> str | None:
        values = self.fields.get(name)
        return values[0] if values else None


@dataclass
class MockATS:
    """Serves the pages under fixtures/ats_pages and records what their forms post.

    GET /<page>           the page, e.g. /greenhouse for greenhouse.html
    POST /submit/<board>  records a Submission, then 303s to /confirmation
    GET /redirect?to=URL  302s to URL, for testing what the browser refuses to follow
    """

    root: Path = PAGES
    submissions: list[Submission] = field(default_factory=list)
    _server: ThreadingHTTPServer | None = None

    @property
    def base_url(self) -> str:
        assert self._server is not None, "MockATS is not running"
        host, port = self._server.server_address[:2]
        return f"http://{host!s}:{port}"

    def url(self, path: str) -> str:
        return f"{self.base_url}/{path.lstrip('/')}"

    def start(self) -> None:
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self))
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def last(self, board: str) -> Submission:
        matching = [s for s in self.submissions if s.board == board]
        assert matching, f"nothing was submitted to {board}"
        return matching[-1]


def _parse(content_type: str, body: bytes) -> tuple[dict[str, list[str]], dict[str, Upload]]:
    if not content_type.startswith("multipart/form-data"):
        return parse_qs(body.decode(), keep_blank_values=True), {}
    message = BytesParser(policy=HTTP).parsebytes(
        f"Content-Type: {content_type}\r\n\r\n".encode() + body
    )
    fields: defaultdict[str, list[str]] = defaultdict(list)
    files: dict[str, Upload] = {}
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        assert isinstance(name, str)
        payload = part.get_payload(decode=True)
        assert isinstance(payload, bytes)
        filename = part.get_filename()
        if filename is None:
            fields[name].append(payload.decode())
        elif filename:
            files[name] = Upload(filename, part.get_content_type(), payload)
    return dict(fields), files


def _handler(ats: MockATS) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            url = urlsplit(self.path)
            if url.path == "/redirect":
                self._redirect(302, parse_qs(url.query)["to"][0])
                return
            name = url.path.strip("/") or "index"
            path = ats.root / (name if Path(name).suffix else f"{name}.html")
            if path.parent != ats.root or not path.is_file():
                self.send_error(404)
                return
            body = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", _TYPES.get(path.suffix, "application/octet-stream"))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            url = urlsplit(self.path)
            if not url.path.startswith("/submit/"):
                self.send_error(404)
                return
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            fields, files = _parse(self.headers.get("Content-Type", ""), body)
            board = url.path.removeprefix("/submit/")
            ats.submissions.append(Submission(board, fields, files))
            self._redirect(303, f"/confirmation?board={board}")

        def _redirect(self, status: int, location: str) -> None:
            self.send_response(status)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    return Handler
