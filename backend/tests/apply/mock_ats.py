import json
import re
import secrets
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

PAGES = Path(__file__).parents[1] / "fixtures" / "ats_pages"
# Pages captured from practice runs (`teky practice capture`), one directory each.
CAPTURES = Path(__file__).parents[1] / "fixtures" / "captures"

_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8"}
# The browser refuses private addresses unless they are allowed, and the mock serves on loopback.
LOCAL = frozenset({"127.0.0.1"})
# Workday's InvalidUsernameOrPasswordNew.
LOCKED_OUT = (
    "You may have entered the wrong email address or password or your account might be locked."
)


def _fields_of_study() -> list[str]:
    path = CAPTURES / "workday-field-of-study-flat-list" / "fields-of-study.json"
    return [str(name) for name in json.loads(path.read_text())]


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
class WorkdayTenant:
    """What sits behind fixtures/ats_pages/workday.html: one Workday tenant's candidate
    accounts, the verification mail it "sends", saved drafts and submitted applications.

    The page talks to it the way Workday's own app talks to its servers, with JSON under
    /workday/api/. Tests switch on the variants they need before opening the page.
    """

    # New accounts must open an emailed link before they can sign in.
    verify: bool = True
    captcha: bool = False
    # A required question nothing in the profile answers.
    extra_question: bool = False
    # CVS draws the progress bar a few seconds before the sign-in box under it.
    slow_sign_in: bool = False
    # A new account lands on the tenant's own sign-in page, out of the application, as at CVS;
    # signing in there leads to the candidate's home page rather than back to the job.
    own_sign_in_page: bool = False
    # Workday doesn't say an email already has an account: making it again acts as if that
    # worked and lands on a plain sign-in form, and a wrong password gets its catch-all error,
    # as seen on several tenants.
    quiet_exists: bool = False
    # Seconds the pages after it show Workday's spinner under their title before the
    # questions and footer are drawn; 0 draws them at once.
    slow_step: float = 0
    # Seconds Application Questions shows only its footer before its questions are drawn,
    # with no spinner, as Compassion's did.
    late_questions: float = 0
    # Seconds a language's Reading list shows only "Select One" the first time it opens, as
    # CVS's Speaking list did while its levels were slow to arrive; 0 lists them at once.
    slow_levels: float = 0
    # Search boxes list their finds the way Cisco's do: in a popup of its own at the foot of
    # the page, drawn over the fields below, deaf to Escape and closed by a click elsewhere.
    popup_searches: bool = False
    # With popup_searches, the skills search ticks its only find on Enter, as Abbott's and
    # Cadence's did, its rows say "X checked" or "X not checked", and a click on one toggles it.
    ticks_lone_match: bool = False
    # Field of Study is a search box whose popup lists only "Partial List (First 500 Entries)"
    # and "All", each opening the real list, as at Boeing.
    field_categories: bool = False
    # With field_categories, the opens of Field of Study's popup (counted from 1, the field scan's
    # included) that only spin, their list's request having failed with a 500, as one tenant's did.
    field_list_busy: list[int] = field(default_factory=list)
    # Field of Study is a single-choice popup of the whole stock list (351 entries, from
    # Clark's), drawn a few rows at a time; the list has no "Computer Science".
    field_flat_list: bool = False
    # Times the first page shows Workday's "Something went wrong" before it draws, as CVS once
    # did right after signing in.
    went_wrong: int = 0
    # The tenant's first call answers with this status instead of its config, as Allegion's and
    # Family Dollar's approot did (429).
    rate_limited: int = 0
    # The tenant's pages themselves answer with this status, as Workday's edge can.
    page_limited: int = 0
    # A call the page makes after it has drawn answers with this status; the form still opens.
    stray_limited: int = 0
    # Seconds the emailed link's page takes to hear back that the account is verified; the
    # page loads first and asks after, as Workday's own app does.
    slow_verify: float = 0
    # Seconds a sign-in waits for its answer; the last error stays on the page meanwhile, as on
    # Workday.
    slow_sign_in_answer: float = 0
    # The sign-in box is drawn again, errors as new nodes, while the answer is pending.
    redraw_while_signing_in: bool = False
    # The emailed links are already spent when opened, so the account stays unverified.
    expire_links: bool = False
    # Emailed links older than this are expired when opened; None never expires them by age.
    link_ttl: timedelta | None = None
    # How many times an emailed link's page asked whether it is good.
    verify_calls: int = 0
    # Clicks on Resend Account Verification that reached the tenant, one per call.
    resend_calls: int = 0
    # Resend Account Verification shows a CAPTCHA instead of sending anything.
    resend_captcha: bool = False
    # The verify page already shows a CAPTCHA before anything is clicked.
    resend_captcha_first: bool = False
    # A successful resend says so in an error box, not in the alert.
    resend_sent_as_error: bool = False
    # The verify page has the Resend text but no button, or no email box beside it.
    resend_no_button: bool = False
    resend_no_email_box: bool = False
    # What Resend Account Verification answers instead of sending, as an error.
    resend_error: str | None = None
    # Replaces the "Still can't sign in?" line above the Resend button.
    resend_hint: str | None = None
    # The emails "Forgot your password?" was asked for, in order.
    resets: list[str] = field(default_factory=list)
    # The forgot-password form wants a CAPTCHA solved.
    forgot_captcha: bool = False
    # The forgot-password form says nothing after it's sent, though the email still goes.
    forgot_silent: bool = False
    # Create Account answers with the catch-all sign-in refusal.
    refuse_create: bool = False
    # The emailed reset link's page won't take a new password.
    refuse_new_password: bool = False
    # Every sign-in is refused, the right password's too.
    locked: bool = False
    # Every sign-in tried, whatever came of it.
    sign_in_tries: int = 0
    # Reads an uploaded resume into a Work Experience of its own, where there's none yet.
    parses_resume: bool = False
    # What the last page and its footer button say; tenants word them their own way.
    review_title: str = "Review"
    submit_text: str = "Submit"
    # A line on the review page above the summary, like CVS's thanks for the candidate's interest.
    review_note: str = ""
    # Submit on the review page fails and leaves the candidate there.
    refuse_submit: bool = False
    # The boards "How Did You Hear About Us?" lists under Job Boards, where not the usual ones.
    source_boards: list[str] = field(default_factory=list)
    # Replaces that question's top-level choices, and the lists some of them open, by name.
    source_options: list[str] = field(default_factory=list)
    source_more: dict[str, list[str]] = field(default_factory=dict)
    accounts: dict[str, dict[str, Any]] = field(default_factory=dict)
    # (email, path of the verification or reset link) in the order they were sent.
    mail: list[tuple[str, str]] = field(default_factory=list)
    # When each of them was sent, for an inbox that only reads back so far.
    mail_sent: list[datetime] = field(default_factory=list)
    drafts: dict[str, dict[str, Any]] = field(default_factory=dict)
    submitted: list[dict[str, Any]] = field(default_factory=list)
    created: list[str] = field(default_factory=list)
    sign_ins: list[str] = field(default_factory=list)
    # Clicks on the account Settings menu in the header, outside the application.
    settings_clicks: int = 0
    _tokens: dict[str, str] = field(default_factory=dict)
    _token_sent: dict[str, datetime] = field(default_factory=dict)
    _reset_tokens: dict[str, str] = field(default_factory=dict)

    def reset(self) -> None:
        fresh = WorkdayTenant()
        for name in self.__dataclass_fields__:
            setattr(self, name, getattr(fresh, name))

    def _config(self) -> tuple[int, dict[str, Any]]:
        if self.rate_limited:
            return self.rate_limited, {"error": "Too Many Requests"}
        return 200, {
            "captcha": self.captcha,
            "extra_question": self.extra_question,
            "slow_sign_in": self.slow_sign_in,
            "redraw_while_signing_in": self.redraw_while_signing_in,
            "own_sign_in_page": self.own_sign_in_page,
            "forgot_captcha": self.forgot_captcha,
            "forgot_silent": self.forgot_silent,
            "resend_captcha": self.resend_captcha,
            "resend_captcha_first": self.resend_captcha_first,
            "resend_sent_as_error": self.resend_sent_as_error,
            "resend_no_button": self.resend_no_button,
            "resend_no_email_box": self.resend_no_email_box,
            "resend_hint": self.resend_hint,
            "quiet_exists": self.quiet_exists,
            "slow_step": self.slow_step,
            "late_questions": self.late_questions,
            "slow_levels": self.slow_levels,
            "popup_searches": self.popup_searches,
            "ticks_lone_match": self.ticks_lone_match,
            "field_categories": self.field_categories,
            "field_list_busy": self.field_list_busy,
            "field_flat_list": self.field_flat_list,
            "fields_of_study": _fields_of_study() if self.field_flat_list else [],
            "went_wrong": self.went_wrong,
            "parses_resume": self.parses_resume,
            "source_boards": self.source_boards,
            "source_options": self.source_options,
            "source_more": self.source_more,
            "review_title": self.review_title,
            "submit_text": self.submit_text,
            "review_note": self.review_note,
            "stray_limited": self.stray_limited,
        }

    def handle(self, method: str, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        route = path.removeprefix("/workday/api/")
        if method == "GET" and route == "config":
            return self._config()
        if route == "settings":
            self.settings_clicks += 1
            return 200, {"ok": True}
        open_routes = {
            "create": self._create,
            "signin": self._sign_in,
            "verify": self._verify,
            "forgot": self._forgot,
            "resend": self._resend,
            "newpassword": self._new_password,
            "stray": self._stray,
        }
        if route in open_routes:
            return open_routes[route](body)
        email = body.get("email", "")
        if email not in self.accounts:
            return 401, {"error": "Sign in first."}
        routes = {"draft": self._draft, "save": self._save, "submit": self._submit}
        if route not in routes:
            return 404, {"error": "no such route"}
        return routes[route](email, body)

    def _stray(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return self.stray_limited or 200, {"ok": not self.stray_limited}

    def _draft(self, email: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 200, {"values": self.drafts.get(email, {})}

    def _save(self, email: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        self.drafts[email] = body["values"]
        return 200, {"ok": True}

    def _submit(self, email: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if self.refuse_submit:
            return 500, {"error": "Something went wrong. Try again later."}
        self.submitted.append({"email": email, **body["values"]})
        return 200, {"ok": True}

    def _verify(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        self.verify_calls += 1
        time.sleep(self.slow_verify)
        token = body.get("token", "")
        email = self._tokens.pop(token, None)
        sent = self._token_sent.get(token)
        too_old = (
            self.link_ttl is not None
            and sent is not None
            and (datetime.now(UTC) - sent > self.link_ttl)
        )
        if email is None or self.expire_links or too_old:
            return 400, {"error": "This link has expired."}
        self.accounts[email]["verified"] = True
        return 200, {"ok": True}

    def _resend(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        self.resend_calls += 1
        if self.resend_error:
            return 400, {"error": self.resend_error}
        email = body.get("email", "")
        account = self.accounts.get(email)
        if account is not None and not account["verified"]:
            self._mint_activation(email)
        # Like Workday, the same answer whether or not the email has an account.
        return 200, {"sent": True}

    def _mint_activation(self, email: str) -> None:
        token = secrets.token_urlsafe(12)
        self._tokens[token] = email
        self.mail.append((email, f"/workday/acme/activate/{token}"))
        self.mail_sent.append(datetime.now(UTC))
        self._token_sent[token] = self.mail_sent[-1]

    def _forgot(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        email = body.get("email", "")
        self.resets.append(email)
        # Like Workday, the same answer whether or not the email has an account.
        if email in self.accounts:
            token = secrets.token_urlsafe(12)
            self._reset_tokens[token] = email
            self.mail.append((email, f"/workday/acme/passwordreset/{token}"))
            self.mail_sent.append(datetime.now(UTC))
        return 200, {"sent": True}

    def _new_password(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        email = self._reset_tokens.pop(body.get("token", ""), None)
        if email is None or self.refuse_new_password:
            return 400, {"error": "This link has expired. Request a new one."}
        self.accounts[email]["password"] = body["password"]
        return 200, {"ok": True}

    def _create(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if body.get("website"):
            return 400, {"error": "robot"}
        email, password = body["email"], body["password"]
        if self.refuse_create:
            return 401, {"error": LOCKED_OUT}
        if email in self.accounts and self.quiet_exists:
            return 200, {"ok": True, "quiet": True}
        if email in self.accounts:
            return 409, {"error": "An account with this email address already exists."}
        self.accounts[email] = {
            "password": password,
            "verified": not self.verify,
            "job_alerts": bool(body.get("alerts")),
        }
        self.created.append(email)
        if self.verify:
            self._mint_activation(email)
            return 200, {"verify": True}
        return 200, {"ok": True}

    def _sign_in(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        self.sign_in_tries += 1
        time.sleep(self.slow_sign_in_answer)
        account = self.accounts.get(body["email"])
        if account is None or account["password"] != body["password"] or self.locked:
            if self.quiet_exists:
                return 401, {"error": LOCKED_OUT}
            return 401, {"error": "Wrong email address or password. Try again."}
        if not account["verified"]:
            return 403, {"verify": True}
        self.sign_ins.append(body["email"])
        applied = any(s["email"] == body["email"] for s in self.submitted)
        return 200, {"ok": True, "applied": applied}


@dataclass
class MockATS:
    """Serves the pages under fixtures/ats_pages and records what their forms post.

    GET /<page>           the page, e.g. /greenhouse for greenhouse.html
    POST /submit/<board>  records a Submission, then 303s to /confirmation
    GET /redirect?to=URL  302s to URL, for testing what the browser refuses to follow
    GET /workday/...      the mock Workday tenant's app, whatever the path; its JSON is
                          under /workday/api/ (see WorkdayTenant)
    GET /capture/<name>/page-N  page N of the capture in captures/<name>; its frames are
                          page-N.frame-M.html beside it
    """

    root: Path = PAGES
    captures: Path = CAPTURES
    submissions: list[Submission] = field(default_factory=list)
    workday: WorkdayTenant = field(default_factory=WorkdayTenant)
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

    def capture_pages(self, name: str) -> list[str]:
        """The URLs of a capture's pages, in the order the fill went through them."""
        found = [
            re.fullmatch(r"page-(\d+)\.html", p.name) for p in (self.captures / name).iterdir()
        ]
        numbers = sorted(int(m[1]) for m in found if m)
        return [self.url(f"capture/{name}/page-{n}") for n in numbers]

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
            if url.path.startswith("/workday/api/"):
                self._json(*ats.workday.handle("GET", url.path, {}))
                return
            if url.path.startswith("/capture/"):
                name, _, page = url.path.removeprefix("/capture/").partition("/")
                path = ats.captures / name / (page if page.endswith(".html") else f"{page}.html")
                if path.parent.parent != ats.captures or not path.is_file():
                    self.send_error(404)
                    return
                self._page(path)
                return
            # Like Workday, one app answers every path on the tenant's site.
            name = "workday" if url.path.startswith("/workday/") else url.path.strip("/") or "index"
            if name == "workday" and ats.workday.page_limited:
                self.send_error(ats.workday.page_limited)
                return
            path = ats.root / (name if Path(name).suffix else f"{name}.html")
            if path.parent != ats.root or not path.is_file():
                self.send_error(404)
                return
            self._page(path)

        def do_POST(self) -> None:
            url = urlsplit(self.path)
            if url.path.startswith("/workday/api/"):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                self._json(*ats.workday.handle("POST", url.path, json.loads(body or b"{}")))
                return
            if not url.path.startswith("/submit/"):
                self.send_error(404)
                return
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            fields, files = _parse(self.headers.get("Content-Type", ""), body)
            board = url.path.removeprefix("/submit/")
            ats.submissions.append(Submission(board, fields, files))
            self._redirect(303, f"/confirmation?board={board}")

        def _page(self, path: Path) -> None:
            body = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", _TYPES.get(path.suffix, "application/octet-stream"))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _redirect(self, status: int, location: str) -> None:
            self.send_response(status)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    return Handler
