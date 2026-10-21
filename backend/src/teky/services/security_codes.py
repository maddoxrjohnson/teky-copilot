"""The security code an ATS emails mid-submit (Greenhouse: "Security code for your application
to Affirm"), read from the applicant's own inbox for an application they approved.

Only mail sent after the submit was clicked, from the ATS's sender and naming the company, is
looked at; the code is never logged.
"""

import asyncio
import re
from datetime import datetime, timedelta

import structlog

from teky.ingest.gmail import Mailbox
from teky.network.search import mentions

log = structlog.get_logger()

SENDERS = ("greenhouse-mail.io", "greenhouse.io")
# "Copy and paste this code into the security code field on your application: gukTkqh1"
CODE = re.compile(r"\bcode\b[^:\n]{0,80}:\s*([A-Za-z0-9]{6,12})\b", re.IGNORECASE)
_TAGS = re.compile(r"<[^>]+>")
# A code sent a moment before the click's timestamp was taken is still this submit's.
SLACK = timedelta(minutes=2)


def code_query(company: str, since: datetime) -> str:
    after = int((since - SLACK).timestamp())
    company = company.replace('"', "")
    return f'after:{after} from:({" OR ".join(SENDERS)}) "security code" "{company}"'


def code_in(subject: str, body: str, company: str) -> str | None:
    if not mentions(f"{subject} {body}", company):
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
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        # Gmail lists the newest first.
        for message_id in await mailbox.list_message_ids(code_query(company, since)):
            message = await mailbox.get_message(message_id)
            if message.date is not None and message.date < since - SLACK:
                continue
            body = message.text or _TAGS.sub(" ", message.html or "")
            if code := code_in(message.subject, body, company):
                log.info("apply.security_code_found", company=company)
                return code
        if loop.time() >= deadline:
            log.info("apply.security_code_missing", company=company)
            return None
        await asyncio.sleep(poll_s)
