from datetime import UTC, datetime, timedelta

from teky.ingest.message import MailMessage
from teky.services.security_codes import code_in, code_query, wait_for_code
from tests.ingest.samples import FakeMailbox

CLICKED = datetime(2026, 10, 21, 17, 45, tzinfo=UTC)
GREENHOUSE = (
    "Copy and paste this code into the security code field on your application: gukTkqh1 "
    "After you enter the code, resubmit your application."
)


def mail(subject: str, text: str, *, at: datetime = CLICKED, gmail_id: str = "m1") -> MailMessage:
    return MailMessage(
        gmail_id=gmail_id,
        subject=subject,
        sender="no-reply@us.greenhouse-mail.io",
        sender_name="Greenhouse",
        date=at,
        html=None,
        text=text,
    )


def test_the_code_is_read_from_greenhouses_email() -> None:
    subject = "Security code for your application to Affirm"
    assert code_in(subject, GREENHOUSE, "Affirm") == "gukTkqh1"
    assert code_in(subject, GREENHOUSE, "Runpod") is None
    assert code_in(subject, "Thanks for applying!", "Affirm") is None


def test_the_query_asks_only_for_this_companys_codes_since_the_click() -> None:
    query = code_query("Affirm", CLICKED)
    assert '"security code" "Affirm"' in query
    assert "from:(greenhouse-mail.io OR greenhouse.io)" in query
    assert f"after:{int((CLICKED - timedelta(minutes=2)).timestamp())}" in query


async def test_an_older_code_is_skipped_for_the_new_one() -> None:
    mailbox = FakeMailbox(
        mail(
            "Security code for your application to Affirm",
            GREENHOUSE.replace("gukTkqh1", "OLDcode1"),
            at=CLICKED - timedelta(hours=1),
            gmail_id="old",
        ),
        mail("Security code for your application to Affirm", GREENHOUSE, gmail_id="new"),
    )
    assert await wait_for_code(mailbox, "Affirm", CLICKED, timeout_s=0) == "gukTkqh1"


async def test_no_code_in_time_is_none() -> None:
    mailbox = FakeMailbox()
    assert await wait_for_code(mailbox, "Affirm", CLICKED, timeout_s=0, poll_s=0) is None
    assert len(mailbox.queries) == 1
