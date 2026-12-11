import asyncio
import dataclasses
from datetime import UTC, datetime, timedelta

import pytest
import structlog

from teky.ingest.message import MailMessage
from teky.services.security_codes import (
    OracleCode,
    code_in,
    code_query,
    verification_in,
    wait_for_code,
    wait_for_oracle_code,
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


# A real one (Lakeview's, scrubbed): sent from the employer's own domain through Oracle's mail.
ORACLE_MARKUP = (
    '<p><span style="font-weight:normal"> Hello ,<br><br>      Just one more step before you get '
    "started.<br><br>      You must confirm your identity using the one-time passcode: </span>"
    "<b>123456</b><br><br>     Note: This code will expire in 10 minutes.<br><br></p>    "
    "<p>Sincerely,<br><br>     Lakeview Career Site Recruiting Team</p>"
)
ORACLE_TENANT = "lkvw.fa.us2.oraclecloud.com"


def oracle_mail(markup: str, *, at: datetime = CLICKED, gmail_id: str = "o1") -> MailMessage:
    return MailMessage(
        gmail_id=gmail_id,
        subject="Confirm your identity",
        sender="no-reply.myexperience@lakeview.example",
        sender_name="Recruiting",
        date=at,
        html=markup,
        text="",
    )


async def oracle_code(*messages: MailMessage) -> str | None:
    found = await wait_for_oracle_code(
        FakeMailbox(*messages), CLICKED, company="Lakeview Health", timeout_s=0
    )
    return found.code


async def test_oracles_code_is_the_one_after_one_time_passcode() -> None:
    assert await oracle_code(oracle_mail(ORACLE_MARKUP)) == "123456"


async def test_oracle_mail_is_looked_for_everywhere_since_the_click_spam_too() -> None:
    mailbox = FakeMailbox(oracle_mail(ORACLE_MARKUP))
    await wait_for_verification(mailbox, ORACLE_TENANT, CLICKED, timeout_s=0)
    assert mailbox.queries[0] == f"in:anywhere after:{int(CLICKED.timestamp()) - 5}"


async def test_no_other_number_passes_for_oracles_code() -> None:
    assert await oracle_code(oracle_mail("<p>Your requisition 191008 is 482913.</p>")) is None
    # Neither Oracle's nor the employer's, and no sign-in wording.
    promo = MailMessage(
        gmail_id="p1",
        subject="Weekend sale",
        sender="deals@shop.example.com",
        sender_name="Shop",
        date=CLICKED,
        html=None,
        text="Use promo code 482913 at checkout.",
    )
    assert await oracle_code(promo) is None


async def test_two_oracle_codes_since_the_click_are_left_for_a_person() -> None:
    later = oracle_mail(
        ORACLE_MARKUP.replace("123456", "654321"), at=CLICKED + timedelta(seconds=30), gmail_id="o2"
    )
    assert await oracle_code(later, oracle_mail(ORACLE_MARKUP)) is None


async def test_an_oracle_code_from_before_the_click_is_not_this_ones() -> None:
    earlier = oracle_mail(
        ORACLE_MARKUP.replace("123456", "654321"), at=CLICKED - timedelta(seconds=40), gmail_id="o2"
    )
    assert await oracle_code(oracle_mail(ORACLE_MARKUP), earlier) == "123456"


def employer_mail(
    subject: str,
    text: str = "",
    *,
    markup: str | None = None,
    sender: str = "careers@acme-robotics.example",
    at: datetime = CLICKED,
    gmail_id: str = "e1",
) -> MailMessage:
    return MailMessage(
        gmail_id=gmail_id,
        subject=subject,
        sender=sender,
        sender_name="Careers",
        date=at,
        html=markup,
        text=text,
    )


async def wait_oracle(
    *messages: MailMessage, company: str = "Acme Robotics", digits: int | None = 6
) -> OracleCode:
    return await wait_for_oracle_code(
        FakeMailbox(*messages), CLICKED, company=company, digits=digits, timeout_s=0
    )


@pytest.mark.parametrize(
    "message",
    [
        employer_mail("Confirm Your Identity", "Enter this code to continue: 482913"),
        employer_mail("Acme Careers: Verify your email", "Your verification code is 482913."),
        employer_mail(
            "Confirm your identity",
            markup=(
                "<style>td {padding: 4px}</style><table><tr><td>Your one-time passcode</td>"
                "<td><b>482913</b></td></tr></table>"
            ),
        ),
        employer_mail("482913 is your verification code", "Thanks for applying."),
        employer_mail("Your PIN", "PIN: 482913", sender="no-reply@globex.fa.us2.oraclecloud.com"),
        employer_mail(
            "Next step at Acme Robotics",
            "Your code &nbsp; 482913 expires soon.",
            sender="no-reply@mail.example",
        ),
        employer_mail(
            "Confirm your identity",
            "Hello, see below.",
            markup="<p>Acme Robotics recruiting: your code is <b>482913</b></p>",
            sender="no-reply@mail.example",
        ),
    ],
    ids=[
        "identity",
        "branded",
        "html-table",
        "in-subject",
        "oracle-sender",
        "company-named",
        "text-and-html",
    ],
)
async def test_oracles_code_is_read_from_mail_tied_to_oracle_or_the_employer(
    message: MailMessage,
) -> None:
    assert (await wait_oracle(message, company="Acme Robotics")).code == "482913"


OTHER_SIGN_INS = [
    employer_mail("Your PIN", "PIN: 482913", sender="no-reply@bank.example"),
    employer_mail(
        "Verify your identity", "Your one-time passcode is 482913.", sender="alerts@bank.example"
    ),
    employer_mail(
        "[GitHub] Please verify your device",
        "Verification code: 482913",
        sender="noreply@github.example",
    ),
    employer_mail(
        "482913 is your Google verification code", "", sender="no-reply@accounts.google.example"
    ),
    employer_mail(
        "Confirm your email",
        "Enter this one-time code to sign in to your careers account: 482913",
        sender="no-reply@eightfold.example",
    ),
]


@pytest.mark.parametrize(
    "message", OTHER_SIGN_INS, ids=["pin", "bank", "github", "google", "eightfold"]
)
async def test_another_sites_sign_in_code_is_never_typed(message: MailMessage) -> None:
    found = await wait_oracle(message)
    assert found.code is None
    assert found.missed


async def test_another_sites_code_never_makes_oracles_ambiguous() -> None:
    oracles = employer_mail("Confirm your identity", "Your code: 731052", gmail_id="mine")
    assert (await wait_oracle(oracles, *OTHER_SIGN_INS[1:2])).code == "731052"


@pytest.mark.parametrize("digits", [6, None])
async def test_years_zips_phones_and_job_ids_are_never_taken_for_the_code(
    digits: int | None,
) -> None:
    message = employer_mail(
        "Confirm your identity",
        "Acme Robotics, 1200 Main St, Springfield 62704. Zip code 627041. "
        "Call (555) 201-4477 or 555.201.4477. Job #482913, REQ482913. (c) 2026",
    )
    found = await wait_oracle(message, digits=digits)
    assert found.code is None
    assert found.missed


async def test_two_different_codes_are_ambiguous_and_the_same_one_twice_is_not() -> None:
    first = employer_mail("Confirm your identity", "Your code: 482913", gmail_id="a")
    other = employer_mail(
        "Confirm your identity",
        "Your code: 731052",
        at=CLICKED + timedelta(seconds=20),
        gmail_id="b",
    )
    again = dataclasses.replace(first, gmail_id="c", date=CLICKED + timedelta(seconds=30))

    ambiguous = await wait_oracle(first, other)
    assert ambiguous.code is None
    assert ambiguous.ambiguous
    assert not ambiguous.missed
    assert (await wait_oracle(first, again)).code == "482913"


async def test_mail_from_before_the_click_is_ignored() -> None:
    old = employer_mail(
        "Confirm your identity", "Your code: 482913", at=CLICKED - timedelta(seconds=30)
    )
    assert (await wait_oracle(old)).missed


class ResendingMailbox(FakeMailbox):
    """Delivers `fresh` once the site is asked for a new code."""

    def __init__(self, *messages: MailMessage, fresh: MailMessage) -> None:
        super().__init__(*messages)
        self.fresh = fresh
        self.asked: list[datetime] = []

    async def resend(self) -> datetime:
        self.asked.append(CLICKED + timedelta(minutes=3))
        self.messages[self.fresh.gmail_id] = self.fresh
        return self.asked[-1]


async def test_a_new_code_is_asked_for_once_and_only_mail_after_it_counts() -> None:
    resent_at = CLICKED + timedelta(minutes=3)
    # The first code turns up late, after the second was asked for: it is void by then, and two
    # codes can't be told apart, so this one was looked for only before the resend.
    mailbox = ResendingMailbox(
        employer_mail("Unrelated", "Hello", gmail_id="n1"),
        fresh=employer_mail(
            "Confirm your identity", "Your code: 731052", at=resent_at + timedelta(seconds=20)
        ),
    )

    found = await wait_for_oracle_code(
        mailbox, CLICKED, company="Acme Robotics", digits=6, resend=mailbox.resend, timeout_s=0
    )

    assert found.code == "731052"
    assert len(mailbox.asked) == 1
    assert mailbox.queries[-1] == f"in:anywhere after:{int(resent_at.timestamp()) - 5}"


async def test_no_second_resend_when_the_new_code_never_comes_either() -> None:
    mailbox = ResendingMailbox(fresh=employer_mail("Unrelated", "Hello", gmail_id="n1"))

    found = await wait_for_oracle_code(
        mailbox, CLICKED, digits=6, resend=mailbox.resend, timeout_s=0
    )

    assert found.missed
    assert len(mailbox.asked) == 1


async def test_ambiguity_is_never_answered_with_a_resend() -> None:
    mailbox = ResendingMailbox(
        employer_mail("Confirm your identity", "Your code: 482913", gmail_id="a"),
        employer_mail("Confirm your identity", "Your code: 731052", gmail_id="b"),
        fresh=employer_mail("Unrelated", "Hello", gmail_id="n1"),
    )
    found = await wait_for_oracle_code(
        mailbox, CLICKED, company="Acme Robotics", resend=mailbox.resend, timeout_s=0
    )
    assert found.ambiguous
    assert mailbox.asked == []


async def test_a_missed_code_logs_what_did_arrive_without_bodies_or_codes() -> None:
    mailbox = FakeMailbox(
        employer_mail(
            "Order 48291 shipped",
            "Secret body 777777",
            sender="ship@store.example",
            at=CLICKED + timedelta(seconds=10),
        ),
        employer_mail(
            "Code XKQ-PLM or A1B2C3 for you",
            "Your verification code is 482913.",
            sender="alerts@bank.example",
            at=CLICKED + timedelta(seconds=20),
            gmail_id="bank",
        ),
        employer_mail("Old", "x", at=CLICKED - timedelta(hours=1), gmail_id="old"),
    )
    with structlog.testing.capture_logs() as logs:
        found = await wait_for_oracle_code(mailbox, CLICKED, digits=6, timeout_s=0)

    assert found.missed
    [missed] = [entry for entry in logs if entry["event"] == "apply.oracle_code_missed"]
    assert missed["messages"] == [
        {
            "from": "store.example",
            "subject": "Order ##### shipped",
            "at": (CLICKED + timedelta(seconds=10)).isoformat(),
        },
        {
            "from": "bank.example",
            "subject": "Code ***-*** or ****** for you",
            "at": (CLICKED + timedelta(seconds=20)).isoformat(),
            "kind": "untied code mail",
        },
    ]
    assert "777777" not in repr(missed)
    assert "482913" not in repr(missed)
    assert "Secret" not in repr(missed)


async def test_a_wait_never_sleeps_past_its_end() -> None:
    loop = asyncio.get_running_loop()
    started = loop.time()
    found = await wait_for_oracle_code(FakeMailbox(), CLICKED, timeout_s=0.05, poll_s=10)
    assert found.missed
    assert loop.time() - started < 1


@pytest.mark.parametrize(
    ("sender", "company", "tied"),
    [
        ("no-reply.myexperience@lakeview.example", "Lakeview Health", True),
        ("careers@acmecorp.com", "Acme Corp", True),
        ("careers@united.com", "United Therapeutics", False),
        ("careers@general.com", "General Dynamics", False),
    ],
)
async def test_the_employers_own_domain_ties_only_its_whole_name_or_a_distinct_first_word(
    sender: str, company: str, tied: bool
) -> None:
    message = employer_mail("Your PIN", "PIN: 482913", sender=sender)
    found = await wait_for_oracle_code(FakeMailbox(message), CLICKED, company=company, timeout_s=0)
    assert (found.code == "482913") is tied
