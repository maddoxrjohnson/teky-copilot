"""The security code an ATS emails mid-submit (Greenhouse: "Security code for your application
to Affirm"), read from the applicant's own inbox for an application they approved. Also the
link Workday emails to confirm a new account's address, or to reset its password.

Only mail sent after the submit was clicked (or the account was made), from the ATS's sender
and naming the company, is looked at; neither the code nor the link is ever logged.
"""

import asyncio
import html
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import structlog

from teky.apply.adapters.base import INBOX_SLACK
from teky.domain.jobs import normalize_company_name
from teky.ingest import senders
from teky.ingest.gmail import Mailbox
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
# Oracle Cloud HCM's code mail comes from the employer's own domain, so it is known by its
# subject and wording: "...using the one-time passcode: </span><b>123456</b>".
_ORACLE_SUBJECT = "Confirm your identity"
_ORACLE_CODE = re.compile(r"one-time passcode:\s*(\d{6})\b", re.IGNORECASE)
# The click's time is taken just before the click, so seconds of slack are enough; minutes
# would let the code another prepare asked for a moment earlier pass for this one.
_ORACLE_SLACK = timedelta(seconds=5)


def _oracle(tenant: str) -> bool:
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

    if _oracle(tenant) and not reset:
        return await _wait_for_oracle_code(mailbox, since, timeout_s=timeout_s, poll_s=poll_s)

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


def oracle_code_in(subject: str, text: str, markup: str) -> str | None:
    if subject.strip().casefold() != _ORACLE_SUBJECT.casefold():
        return None
    match = _ORACLE_CODE.search(_TAGS.sub(" ", html.unescape(markup)) if markup else text)
    return str(match.group(1)) if match else None


async def _wait_for_oracle_code(
    mailbox: Mailbox, since: datetime, *, timeout_s: float, poll_s: float
) -> str | None:
    """The one Oracle code sent since the click. Two of them can't be told apart (each names
    neither the job nor the employer reliably), so then none is used and a person finishes."""
    after = int((since - _ORACLE_SLACK).timestamp())
    query = f'after:{after} subject:"{_ORACLE_SUBJECT}" "one-time passcode"'
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        codes: list[str] = []
        for message_id in await mailbox.list_message_ids(query):
            message = await mailbox.get_message(message_id)
            if message.date is None or message.date < since - _ORACLE_SLACK:
                continue
            if code := oracle_code_in(message.subject, message.text or "", message.html or ""):
                codes.append(code)
        if len(codes) > 1:
            log.warning("apply.oracle_codes_ambiguous", count=len(codes))
            return None
        if codes or loop.time() >= deadline:
            log.info("apply.email_verification", tenant="oracle", found=bool(codes), reset=False)
            return codes[0] if codes else None
        await asyncio.sleep(poll_s)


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
