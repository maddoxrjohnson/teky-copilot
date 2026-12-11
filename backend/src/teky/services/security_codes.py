"""The security code an ATS emails mid-submit (Greenhouse: "Security code for your application
to Affirm"), read from the applicant's own inbox for an application they approved. Also the
link Workday emails to confirm a new account's address, or to reset its password.

Only mail sent after the submit was clicked (or the account was made), from the ATS's sender
and naming the company, is looked at, except for Oracle's code (see below); neither the code
nor the link is ever logged.
"""

import asyncio
import functools
import html
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import structlog

from teky.apply.adapters.base import INBOX_SLACK, RESEND_S
from teky.domain.jobs import normalize_company_name, normalize_text
from teky.ingest import senders
from teky.ingest.gmail import Mailbox
from teky.ingest.message import MailMessage
from teky.network.search import mentions

log = structlog.get_logger()

# "Copy and paste this code into the security code field on your application: gukTkqh1"
CODE = re.compile(r"\bcode\b[^:\n]{0,80}:\s*([A-Za-z0-9]{6,12})\b", re.IGNORECASE)
_TAGS = re.compile(r"<[^>]+>")
# A code sent a moment before the click's timestamp was taken is still this submit's.
SLACK = INBOX_SLACK


def code_query(company: str, since: datetime) -> str:
    after = int((since - SLACK).timestamp())
    allowed = " OR ".join(senders.GREENHOUSE)
    return f'after:{after} from:({allowed}) "security code" "{_named(company)}"'


def code_in(subject: str, body: str, company: str) -> str | None:
    if not mentions(f"{subject} {body}", _named(company)):
        return None
    match = CODE.search(body)
    return match.group(1) if match else None


async def wait_for_code(
    mailbox: Mailbox,
    company: str,
    since: datetime,
    *,
    timeout_s: float = 180.0,
    poll_s: float = 10.0,
) -> str | None:
    """The newest code for this company sent since `since`, waiting for it to arrive."""

    def find(subject: str, text: str, _: str) -> str | None:
        return code_in(subject, text, company)

    code, _ = await _wait(
        mailbox, code_query(company, since), since, find, timeout_s=timeout_s, poll_s=poll_s
    )
    log.info(
        "apply.security_code_found" if code else "apply.security_code_missing", company=company
    )
    return code


def _named(company: str) -> str:
    # Greenhouse names the company without its "Inc." or "LLC": "your application to Datacor".
    return normalize_company_name(company).replace('"', "")


_LINK = re.compile(r"https?://[^\s\"'<>]+")
_VERIFY_PATH = re.compile(r"activat|verif|confirm", re.IGNORECASE)
_RESET_PATH = re.compile(r"reset|passw", re.IGNORECASE)
_VERIFY_CODE = re.compile(
    r"\b(?:verification|confirmation) code\b[^:\n]{0,40}:\s*([A-Za-z0-9]{4,12})\b", re.IGNORECASE
)


# IBMid's sign-in code: "Please use the following verification code: V5331-123456". The
# page shows the "V5331-" part itself and wants only the digits after it.
IBM_TENANT = "login.ibm.com"
_IBM_CODE = re.compile(r"\b[A-Z]\d{4}-(\d{6})\b")
# Oracle Cloud HCM's code mail may come from Oracle or from the employer's own domain, in the
# employer's own words, so every mail since the click is read (Spam too, where mail from a new
# sender can land). Only one from Oracle or naming the employer may supply the code typed; one
# that merely reads like a sign-in code (a bank's, GitHub's) is only listed when none came.
_ORACLE_SENDERS = ("oraclecloud.com", "oracle.com")
_SIGN_IN_WORDS = re.compile(
    r"confirm(?:ing)? (?:your )?identity|verif|pass ?code|one-time", re.IGNORECASE
)
# A code is only taken next to one of these, so a year, ZIP, phone number or job id never is.
_CODE_WORD = re.compile(
    r"(?<!zip )(?<!postal )(?<!area )\b(?:pass ?code|code|verification|one-time|pin)\b", re.I
)
_DIGITS = re.compile(r"(?<![\w\-./+(#$])(\d{4,8})(?![\w\-/)]|[.,]\d)")
_NEAR = 80
_BLOCKS = re.compile(r"<(style|script|head)\b.*?</\1>", re.I | re.S)
# Code-like words a logged subject mustn't show: "XKQ-PLM", "A1B2C3".
_CODE_LIKE = re.compile(
    r"\b[A-Z0-9]{2,}(?:-[A-Z0-9]{2,})+\b|\b(?=[A-Za-z]*\d)(?=\d*[A-Za-z])[A-Za-z0-9]{4,}\b"
)
# The click's time is taken just before the click, so seconds of slack are enough; minutes
# would let the code another prepare asked for a moment earlier pass for this one.
_ORACLE_SLACK = timedelta(seconds=5)
# What a missed code's log line lists of the mail that did come.
_MISSED_LISTED = 20
# Each of the two waits, a new code asked for between them.
ORACLE_WAIT_S = 150.0
ORACLE_POLL_S = 10.0
# A wait checks the inbox once more at its end, which a slow Gmail can stretch by about a poll.
ORACLE_BUDGET_S = 2 * (ORACLE_WAIT_S + ORACLE_POLL_S) + RESEND_S

Resend = Callable[[], Awaitable[datetime | None]]


def oracle_tenant(tenant: str) -> bool:
    return tenant.endswith(".oraclecloud.com")


def verification_query(since: datetime, tenant: str = "") -> str:
    after = int((since - SLACK).timestamp())
    if tenant == IBM_TENANT:
        allowed: tuple[str, ...] = senders.IBM
    else:
        # Only this tenant's own account mail: a newer code from another tenant must not win.
        # wd1.myworkdaysite.com/acme names the tenant after the slash (workday_sign_in.tenant_key).
        host, _, named = tenant.partition("/")
        name = named or host.split(".", maxsplit=1)[0]
        own = tuple(f"{name}@{domain}" for domain in senders.WORKDAY_ACCOUNTS) if name else ()
        allowed = (*senders.WORKDAY, *own)
    return f"after:{after} from:({' OR '.join(allowed)})"


def verification_in(text: str, markup: str, tenant: str, *, reset: bool = False) -> str | None:
    """The link back to the tenant's own site that confirms the address, or else a code; with
    `reset`, only the link that sets a new password."""
    if tenant == IBM_TENANT:
        match = _IBM_CODE.search(text or _TAGS.sub(" ", markup))
        return str(match.group(1)) if match else None
    host = tenant.split("/", maxsplit=1)[0]
    wanted = _RESET_PATH if reset else _VERIFY_PATH
    for raw in _LINK.findall(html.unescape(f"{markup} {text}")):
        url = str(raw).rstrip(").,;")
        parts = urlsplit(url)
        if (parts.hostname or "").lower() == host and wanted.search(url):
            return url
    if reset:
        return None
    match = _VERIFY_CODE.search(text or _TAGS.sub(" ", markup))
    return str(match.group(1)) if match else None


async def wait_for_verification(
    mailbox: Mailbox,
    tenant: str,
    since: datetime,
    *,
    timeout_s: float = 120.0,
    poll_s: float = 10.0,
    reset: bool = False,
) -> str | None:
    """The newest confirmation link (or code) Workday sent for this tenant since `since`, or
    the code IBMid or Oracle sent to finish signing in; with `reset`, the password reset link."""

    if oracle_tenant(tenant) and not reset:
        oracle = await wait_for_oracle_code(mailbox, since, timeout_s=timeout_s, poll_s=poll_s)
        return oracle.code

    def find(_: str, text: str, markup: str) -> str | None:
        return verification_in(text, markup, tenant, reset=reset)

    found, sent = await _wait(
        mailbox, verification_query(since, tenant), since, find, timeout_s=timeout_s, poll_s=poll_s
    )
    age_s = round((datetime.now(UTC) - sent).total_seconds()) if sent else None
    log.info(
        "apply.email_verification",
        tenant=tenant,
        found=found is not None,
        reset=reset,
        age_s=age_s,
    )
    return found


@dataclass(frozen=True, slots=True)
class OracleCode:
    code: str | None
    # Different codes came, and none can be told to be this one.
    ambiguous: bool = False

    @property
    def missed(self) -> bool:
        return self.code is None and not self.ambiguous


def _readable(message: MailMessage) -> str:
    markup = html.unescape(_TAGS.sub(" ", _BLOCKS.sub(" ", message.html or "")))
    return f"{message.subject}\n{message.text or ''}\n{markup}"


def _tied_to_oracle(message: MailMessage, text: str, company: str) -> bool:
    domain = message.sender_domain
    if any(domain == d or domain.endswith(f".{d}") for d in _ORACLE_SENDERS):
        return True
    if not company:
        return False
    named = _named(company)
    return mentions(f"{message.sender_name} {text}", named) or _domain_is(domain, company)


# First words too common to say whose domain it is: united.com isn't United Therapeutics'.
_COMMON_FIRST_WORDS = frozenset(
    {
        "united",
        "general",
        "american",
        "national",
        "first",
        "global",
        "international",
        "new",
        "north",
        "south",
        "east",
        "west",
        "central",
        "standard",
        "advanced",
        "applied",
        "community",
        "city",
        "state",
        "university",
        "health",
        "bank",
        "capital",
        "group",
    }
)


def _domain_is(domain: str, company: str) -> bool:
    """The sender's own domain is the employer's: lakeview.example for "Lakeview Health",
    acmecorp.com for "Acme Corp"."""
    parts = domain.split(".")
    if len(parts) < 2:
        return False
    label = parts[-2].replace("-", "")
    names = {normalize_text(company), normalize_company_name(company)}
    if label in {n.replace(" ", "") for n in names}:
        return True
    words = normalize_company_name(company).split()
    return len(words) > 1 and words[0] not in _COMMON_FIRST_WORDS and label == words[0]


def _codes_near_words(text: str, digits: int | None) -> set[str]:
    words = [m.span() for m in _CODE_WORD.finditer(text)]
    near = {
        m.group(1)
        for m in _DIGITS.finditer(text)
        if any(max(start - m.end(), m.start() - end) <= _NEAR for start, end in words)
    }
    if digits:
        return {c for c in near if len(c) == digits}
    # Oracle's are six digits long.
    return {c for c in near if len(c) == 6} or near


def oracle_codes_in(message: MailMessage, company: str = "", digits: int | None = None) -> set[str]:
    """The codes in a mail from Oracle or naming the employer; with `digits`, only that long."""
    text = _readable(message)
    if not _tied_to_oracle(message, text, company):
        return set()
    return _codes_near_words(text, digits)


def _untied_code(message: MailMessage, company: str, digits: int | None) -> bool:
    """A sign-in code from someone else (a bank, GitHub): never typed, only listed on a miss."""
    text = _readable(message)
    return (
        not _tied_to_oracle(message, text, company)
        and bool(_SIGN_IN_WORDS.search(text))
        and bool(_codes_near_words(text, digits))
    )


async def wait_for_oracle_code(
    mailbox: Mailbox,
    since: datetime,
    *,
    company: str = "",
    digits: int | None = None,
    resend: Resend | None = None,
    timeout_s: float = ORACLE_WAIT_S,
    poll_s: float = ORACLE_POLL_S,
) -> OracleCode:
    """The one code Oracle sent since the click. When none comes, a new one is asked for once
    and only mail after that counts, since asking again voids the first. Two different codes
    can't be told apart (neither names the job), so then none is used and a person finishes."""
    seen: dict[str, MailMessage] = {}
    wait = functools.partial(
        _oracle_wait,
        mailbox,
        company=company,
        digits=digits,
        timeout_s=timeout_s,
        poll_s=poll_s,
    )
    found = await wait(since, seen)
    resent = None
    if found.missed and resend is not None and (resent := await resend()) is not None:
        found = await wait(resent, seen)
    log.info(
        "apply.email_verification",
        tenant="oracle",
        found=found.code is not None,
        reset=False,
        resent=resent is not None,
    )
    if found.missed:
        _log_missed(seen.values(), since, company, digits)
    return found


async def _oracle_wait(
    mailbox: Mailbox,
    since: datetime,
    seen: dict[str, MailMessage],
    *,
    company: str,
    digits: int | None,
    timeout_s: float,
    poll_s: float,
) -> OracleCode:
    after = since - _ORACLE_SLACK
    query = f"in:anywhere after:{int(after.timestamp())}"
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        codes: set[str] = set()
        for message_id in await mailbox.list_message_ids(query):
            if (message := seen.get(message_id)) is None:
                message = seen[message_id] = await mailbox.get_message(message_id)
            if message.date is None or message.date < after:
                continue
            codes |= oracle_codes_in(message, company, digits)
        if len(codes) > 1:
            log.warning("apply.oracle_codes_ambiguous", count=len(codes))
            return OracleCode(None, ambiguous=True)
        left = deadline - loop.time()
        if codes or left <= 0:
            return OracleCode(next(iter(codes), None))
        await asyncio.sleep(min(poll_s, left))


def _masked(subject: str) -> str:
    return re.sub(r"\d", "#", _CODE_LIKE.sub(lambda m: re.sub(r"\w", "*", m.group()), subject))


def _log_missed(
    messages: Iterable[MailMessage], since: datetime, company: str, digits: int | None
) -> None:
    """What did come instead, to tell a code that never came from one Teky couldn't read:
    no body, and nothing code-like even in the subject."""
    arrived = sorted(
        (m for m in messages if m.date is not None and m.date >= since - _ORACLE_SLACK),
        key=lambda m: m.date or since,
    )
    listed = []
    for m in arrived[:_MISSED_LISTED]:
        entry = {
            "from": m.sender_domain,
            "subject": _masked(m.subject),
            "at": m.date.isoformat() if m.date else None,
        }
        if _untied_code(m, company, digits):
            entry["kind"] = "untied code mail"
        listed.append(entry)
    log.warning(
        "apply.oracle_code_missed", since=since.isoformat(), count=len(arrived), messages=listed
    )


async def _wait(
    mailbox: Mailbox,
    query: str,
    since: datetime,
    find: Callable[[str, str, str], str | None],
    *,
    timeout_s: float,
    poll_s: float,
) -> tuple[str | None, datetime | None]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        # Gmail lists the newest first.
        for message_id in await mailbox.list_message_ids(query):
            message = await mailbox.get_message(message_id)
            if message.date is not None and message.date < since - SLACK:
                continue
            text = message.plain_text
            if found := find(message.subject, text, message.html or ""):
                return found, message.date
        if loop.time() >= deadline:
            return None, None
        await asyncio.sleep(poll_s)
