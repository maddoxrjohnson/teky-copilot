from datetime import UTC, datetime, timedelta

import structlog

from teky.ingest.message import MailMessage
from teky.services.security_codes import (
    code_in,
    code_query,
    verification_in,
    wait_for_code,
    wait_for_verification,
)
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


def test_the_company_is_matched_without_its_legal_suffix() -> None:
    subject = "Security code for your application to Datacor"
    assert code_in(subject, GREENHOUSE, "Datacor, Inc.") == "gukTkqh1"
    assert '"security code" "datacor"' in code_query("Datacor, Inc.", CLICKED)


def test_the_query_asks_only_for_this_companys_codes_since_the_click() -> None:
    query = code_query("Affirm", CLICKED)
    assert '"security code" "affirm"' in query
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


WORKDAY_MAIL = (
    "Please verify your email address by clicking the link below.\n"
    "https://cvshealth.wd1.myworkdayjobs.com/en-US/CVS_Health_Careers/activate/"
    "abc123?redirect=%2Fjob\n"
    "Questions? Visit https://www.cvshealth.com/help"
)


def test_the_verification_link_is_the_one_back_to_the_tenant() -> None:
    tenant = "cvshealth.wd1.myworkdayjobs.com"
    assert verification_in(WORKDAY_MAIL, "", tenant) == (
        "https://cvshealth.wd1.myworkdayjobs.com/en-US/CVS_Health_Careers/activate/"
        "abc123?redirect=%2Fjob"
    )
    # A link to some other host is never taken, however it's worded.
    assert verification_in(WORKDAY_MAIL, "", "initech.wd5.myworkdayjobs.com") is None
    markup = '<a href="https://cvshealth.wd1.myworkdayjobs.com/x/verify?t=1&amp;u=2">Verify</a>'
    assert verification_in("", markup, tenant) == (
        "https://cvshealth.wd1.myworkdayjobs.com/x/verify?t=1&u=2"
    )
    assert verification_in("Your verification code is: 482913", "", tenant) == "482913"


WORKDAY_RESET_MAIL = (
    "We received a request to reset the password for your candidate account.\n"
    "https://initech.wd5.myworkdayjobs.com/en-US/Initech_Careers/passwordreset/"
    "tok456?redirect=%2Fjob\n"
    "If you didn't ask for this, ignore this email."
)


def test_a_reset_link_is_taken_only_when_a_reset_is_waited_for() -> None:
    tenant = "initech.wd5.myworkdayjobs.com"
    assert verification_in(WORKDAY_RESET_MAIL, "", tenant, reset=True) == (
        "https://initech.wd5.myworkdayjobs.com/en-US/Initech_Careers/passwordreset/"
        "tok456?redirect=%2Fjob"
    )
    assert verification_in(WORKDAY_RESET_MAIL, "", tenant) is None
    # An account's confirmation link, or a code, never sets a password.
    activate = WORKDAY_MAIL.replace("cvshealth.wd1", "initech.wd5")
    assert verification_in(activate, "", tenant, reset=True) is None
    assert verification_in("Your verification code is: 482913", "", tenant, reset=True) is None
    assert (
        verification_in(WORKDAY_RESET_MAIL, "", "cvshealth.wd1.myworkdayjobs.com", reset=True)
        is None
    )


async def test_the_newest_verification_mail_is_used() -> None:
    mailbox = FakeMailbox(
        mail("Verify your candidate account", WORKDAY_MAIL, gmail_id="new"),
        mail(
            "Verify your candidate account",
            WORKDAY_MAIL.replace("abc123", "old"),
            at=CLICKED - timedelta(hours=2),
            gmail_id="old",
        ),
    )
    link = await wait_for_verification(
        mailbox, "cvshealth.wd1.myworkdayjobs.com", CLICKED, timeout_s=0
    )
    assert link is not None
    assert "abc123" in link
    assert "from:(myworkday.com OR myworkdayjobs.com OR" in mailbox.queries[0]


async def test_verification_mail_from_before_the_click_is_skipped() -> None:
    mailbox = FakeMailbox(
        mail(
            "Verify your candidate account",
            WORKDAY_MAIL,
            at=CLICKED - timedelta(days=8),
        ),
    )
    assert (
        await wait_for_verification(
            mailbox, "cvshealth.wd1.myworkdayjobs.com", CLICKED, timeout_s=0
        )
        is None
    )


async def test_the_verification_mail_age_is_logged() -> None:
    now = datetime.now(UTC)
    since = now - timedelta(seconds=120)
    found = FakeMailbox(
        mail("Verify your candidate account", WORKDAY_MAIL, at=now - timedelta(seconds=90))
    )
    with structlog.testing.capture_logs() as logs:
        await wait_for_verification(found, "cvshealth.wd1.myworkdayjobs.com", since, timeout_s=0)
        await wait_for_verification(
            FakeMailbox(), "cvshealth.wd1.myworkdayjobs.com", since, timeout_s=0
        )

    [hit, miss] = [e for e in logs if e["event"] == "apply.email_verification"]
    assert hit["found"] is True
    assert 85 <= hit["age_s"] <= 120
    assert miss["found"] is False
    assert miss["age_s"] is None


async def test_workdays_account_mail_from_its_otp_domain_is_searched_too() -> None:
    # "Verify your candidate account" comes from <tenant>@otp.workday.com.
    mailbox = FakeMailbox(mail("Verify your candidate account", WORKDAY_MAIL))
    tenant = "cvshealth.wd1.myworkdayjobs.com"
    assert await wait_for_verification(mailbox, tenant, CLICKED, timeout_s=0) is not None
    # Only this tenant's own address, so another tenant's newer code can't be taken.
    assert (
        "from:(myworkday.com OR myworkdayjobs.com OR cvshealth@otp.workday.com)"
        in mailbox.queries[0]
    )
    await wait_for_verification(mailbox, "wd1.myworkdaysite.com/acme", CLICKED, timeout_s=0)
    assert "OR acme@otp.workday.com)" in mailbox.queries[1]
    await wait_for_verification(mailbox, "login.ibm.com", CLICKED, timeout_s=0)
    assert "otp.workday.com" not in mailbox.queries[2]


IBM_MAIL = (
    "IBM verify code Please use the following verification code: V5331-482913 "
    "You can only use it once and it will expire after 20min."
)


def test_ibm_wants_only_the_digits_after_the_prefix_it_shows() -> None:
    assert verification_in(IBM_MAIL, "", "login.ibm.com") == "482913"
    assert verification_in("", f"<p>{IBM_MAIL}</p>", "login.ibm.com") == "482913"
    # A Workday-style code is not IBM's.
    assert verification_in("Your verification code is: 482913", "", "login.ibm.com") is None


async def test_ibm_codes_are_read_from_ibm_mail() -> None:
    mailbox = FakeMailbox(mail("Verify your identity", IBM_MAIL))
    assert await wait_for_verification(mailbox, "login.ibm.com", CLICKED, timeout_s=0) == "482913"
    assert "from:(iam.ibm.com)" in mailbox.queries[0]
