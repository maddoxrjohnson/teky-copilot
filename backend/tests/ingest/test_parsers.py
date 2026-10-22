import base64
import gzip
import json
import re
from urllib.parse import quote

import pytest

from teky.domain.enums import JobSource, Workplace
from teky.ingest.message import MailMessage, parse_rfc822
from teky.ingest.parsers import handshake, hiringcafe, indeed, linkedin, parser_for
from teky.ingest.parsers.common import candidate_urls, clean, details, find_cards
from tests.ingest.samples import EMAILS, load_email, mail

type Row = tuple[str, str, str, str | None, Workplace]


def rows(name: str) -> list[Row]:
    message = load_email(name)
    parser = parser_for(message)
    assert parser is not None
    return [
        (p.external_id, p.title, p.company_name, p.location, p.workplace)
        for p in parser.parse(message)
    ]


def test_linkedin_alert() -> None:
    assert rows("linkedin") == [
        (
            "4012345678",
            "Senior Backend Engineer",
            "Northwind Robotics",
            "San Francisco, CA",
            Workplace.HYBRID,
        ),
        ("4019876543", "Software Engineer, Platform", "Contoso", "United States", Workplace.REMOTE),
        (
            "4011112222",
            "Machine Learning Engineer \u2013 Search",
            "Fabrikam, Inc.",
            "New York, NY",
            Workplace.ONSITE,
        ),
    ]


def test_linkedin_keeps_badges_and_salary_but_drops_tracking() -> None:
    first, promoted, _ = linkedin.parse(load_email("linkedin"))
    assert first.url == first.apply_url == "https://www.linkedin.com/jobs/view/4012345678/"
    assert first.source is JobSource.LINKEDIN
    assert first.raw["salary"] == "$165K-$210K / year"
    assert first.raw["badges"] == ["Actively recruiting", "Easy Apply"]
    assert first.raw["confidence"] == "high"
    assert promoted.raw["badges"] == ["Promoted"]


def test_indeed_alert() -> None:
    assert rows("indeed") == [
        (
            "1a2b3c4d5e6f7a8b",
            "Backend Software Engineer (Python)",
            "Contoso Analytics",
            "Austin, TX 78701",
            Workplace.UNKNOWN,
        ),
        # Reached through a base64-wrapped click-tracker link.
        ("9f8e7d6c5b4a3210", "Platform Engineer", "Litware", "Remote", Workplace.REMOTE),
        (
            "0f1e2d3c4b5a6978",
            "Junior Data Engineer",
            "Proseware",
            "Denver, CO 80202",
            Workplace.HYBRID,
        ),
    ]


def test_indeed_skips_ads_without_a_job_key() -> None:
    titles = [p.title for p in indeed.parse(load_email("indeed"))]
    assert "Get Hired Faster with Indeed Resume" not in titles


def test_linkedin_saved_job_reminder() -> None:
    assert rows("linkedin_saved") == [
        (
            "4400000101",
            "Software Engineer (Full-Stack)",
            "Northwind Traders",
            "United States",
            Workplace.UNKNOWN,
        ),
        (
            "4400000102",
            "Backend Developer",
            "Contoso",
            "Austin, Texas, United States",
            Workplace.UNKNOWN,
        ),
        (
            "4400000103",
            "Software Engineer (Cyber) - Intern",
            "Fabrikam, Inc.",
            "King County, Washington, United States",
            Workplace.UNKNOWN,
        ),
    ]


def test_linkedin_recommendations_wrap_each_card_in_one_link() -> None:
    assert rows("linkedin_recommended") == [
        ("4400000201", "Junior Software Engineer", "Contoso", "United States", Workplace.REMOTE),
        ("4400000202", "Software Engineer I", "Tailspin Toys", "United States", Workplace.REMOTE),
        (
            "4400000203",
            "Associate Software Engineer - Java",
            "Litware",
            "Denver, CO",
            Workplace.UNKNOWN,
        ),
        ("4400000204", "Software Developer", "Proseware", "Boston, MA", Workplace.HYBRID),
    ]
    first = linkedin.parse(load_email("linkedin_recommended"))[0]
    assert (first.raw["salary"], first.raw["badges"]) == ("$80K-$105K / year", ["Easy Apply"])


def test_linkedin_hiring_manager_pitch_takes_its_job_from_the_subject() -> None:
    assert rows("linkedin_hiring") == [
        ("4400000301", "Lead DevOps Engineer", "Wingtip Analytics", None, Workplace.UNKNOWN)
    ]


def test_linkedin_nudges_without_job_links_are_not_alerts() -> None:
    html = (
        '<p>Let job opportunities find you</p><a href="https://www.linkedin.com/comm/'
        'profile-opportunities/job-opportunities">Get started</a>'
        '<a href="https://www.linkedin.com/comm/jobs/search-results/">Search for jobs</a>'
    )
    assert (
        parser_for(mail("jobs-noreply@linkedin.com", "Jordan, looking for a new job?", html))
        is None
    )
    # The dedicated alert sender stays detected, so a redesigned alert still reaches the LLM.
    assert parser_for(mail("jobalerts-noreply@linkedin.com", "Software Engineer", html)) is linkedin


def test_indeed_job_match() -> None:
    (posting,) = indeed.parse(load_email("indeed_match"))
    assert (posting.external_id, posting.title, posting.company_name) == (
        "5c3d2e1f0a9b8c7d",
        "Junior Data Engineer",
        "Proseware",
    )
    assert (posting.location, posting.workplace) == ("Denver, CO 80202", Workplace.HYBRID)
    assert posting.url == "https://www.indeed.com/viewjob?jk=5c3d2e1f0a9b8c7d"
    assert posting.raw["salary"] == "$68,000 - $76,000 a year"
    assert posting.raw["employment_type"] == "Full-time"


def cts_link(target: str) -> str:
    packed = gzip.compress(json.dumps({"u": target, "m": {"clickType": "viewjob"}}).encode())
    return "https://cts.indeed.com/v3/" + base64.urlsafe_b64encode(packed).decode().rstrip("=")


def test_indeed_click_links_unzip_to_the_job() -> None:
    target = "https://www.indeed.com/rc/clk?jk=0123456789abcdef&from=jobi2a"
    assert list(candidate_urls(cts_link(target)))[-1] == target
    assert list(candidate_urls("https://cts.indeed.com/v3/H4sIbroken")) == [
        "https://cts.indeed.com/v3/H4sIbroken"
    ]


def test_sponsored_indeed_match_without_a_job_key_still_parses() -> None:
    ad = cts_link("https://www.indeed.com/pagead/clk?ad=opaque&from=jobi2a_jobsourcer")
    html = f"""<table>
      <tr><td><a href="{ad}">View job</a></td></tr>
      <tr><td><a href="{ad}">Data Analyst</a></td></tr><tr><td>Litware</td></tr>
      <tr><td>Remote</td></tr><tr><td>Salary</td></tr><tr><td>$60,000 a year</td></tr>
      <tr><td>Work setting</td></tr><tr><td>Remote</td></tr>
      <tr><td>Job description preview</td></tr><tr><td>Salary is great here</td></tr></table>"""
    message = mail("donotreply@match.indeed.com", "Data Analyst @ Litware", html)

    (posting,) = indeed.parse(message)

    assert posting.external_id.startswith("match-")
    assert posting.url == "https://mail.google.com/mail/u/0/#all/m1"
    assert (posting.title, posting.company_name, posting.location) == (
        "Data Analyst",
        "Litware",
        "Remote",
    )
    assert (posting.workplace, posting.raw["salary"]) == (Workplace.REMOTE, "$60,000 a year")


def test_indeed_match_subject_may_name_an_application_role() -> None:
    message = mail("donotreply@match.indeed.com", "Application Developer (Entry Level) @ Litware")
    assert parser_for(message) is indeed


def test_forwarded_handshake_alert_is_detected_by_its_sender() -> None:
    raw = (EMAILS / "handshake.synthetic.eml").read_bytes()
    # A Gmail filter forward from the school account keeps From; only the routing changes.
    forwarded = re.sub(
        rb"^To: .*$",
        b"To: jordan.rivera@example.com\r\n"
        b"X-Forwarded-To: jordan.rivera@example.com\r\n"
        b"X-Forwarded-For: jrivera@school.example.edu jordan.rivera@example.com\r\n"
        b"Delivered-To: jrivera@school.example.edu",
        raw.replace(b"\r\n", b"\n"),
        count=1,
        flags=re.MULTILINE,
    )
    assert forwarded != raw
    message = parse_rfc822(forwarded, gmail_id="fwd")
    assert parser_for(message) is handshake
    assert len(handshake.parse(message)) == 2


def test_handshake_alert_with_an_unfamiliar_subject_counts_by_its_job_links() -> None:
    message = load_email("handshake")
    renamed = mail(
        message.sender, "Tailspin Toys and 4 other employers are hiring", message.html or ""
    )
    assert parser_for(renamed) is handshake
    assert (
        parser_for(mail(message.sender, "Tailspin Toys and 4 other employers are hiring")) is None
    )


def test_handshake_alert() -> None:
    assert rows("handshake") == [
        (
            "9234567",
            "Software Engineering Intern, Summer 2027",
            "Tailspin Toys",
            "Seattle, WA",
            Workplace.UNKNOWN,
        ),
        ("9234999", "Associate Data Analyst", "Wingtip Analytics", "Remote", Workplace.REMOTE),
    ]
    intern = handshake.parse(load_email("handshake"))[0]
    assert intern.raw["employment_type"] == "Internship"
    assert intern.url == "https://app.joinhandshake.com/jobs/9234567"


def test_hiringcafe_digest_with_only_tracking_links() -> None:
    digest = load_email("hiringcafe_digest", gmail_id="1a15fa51")
    postings = hiringcafe.parse(digest)
    # The job repeated under a second saved search comes through once.
    assert [(p.title, p.company_name, p.location, p.workplace) for p in postings] == [
        (
            "Full-Stack Engineer Training Program - June 2027 Cohort",
            "Pinecrest Logistics",
            "Northfield",
            Workplace.REMOTE,
        ),
        ("Junior Data Engineer", "Halcyon Robotics", "Richmond, VA", Workplace.UNKNOWN),
    ]
    first = postings[0]
    assert first.external_id.startswith("digest-")
    assert first.raw["salary"] == "$64,890 \u2013 $120,000 / year"
    # The tracking redirect is never kept; the job points back at its email.
    assert first.url == first.apply_url == "https://mail.google.com/mail/u/0/#all/1a15fa51"
    assert all("sendgrid" not in p.url for p in postings)
    assert hiringcafe.parse(load_email("hiringcafe_digest"))[0].external_id == first.external_id


def test_hiringcafe_alert() -> None:
    assert rows("hiringcafe") == [
        (
            "k3x9q2m7p1",
            "Senior Software Engineer, Infrastructure",
            "Fabrikam",
            "Denver, CO",
            Workplace.REMOTE,
        ),
        ("a8b7c6d5e4", "Backend Engineer (Go)", "Adventure Works", "Boston, MA", Workplace.HYBRID),
    ]
    assert hiringcafe.parse(load_email("hiringcafe"))[0].url == (
        "https://hiring.cafe/viewjob/k3x9q2m7p1"
    )


@pytest.mark.parametrize(
    ("name", "source"),
    [
        ("linkedin", JobSource.LINKEDIN),
        ("linkedin_saved", JobSource.LINKEDIN),
        ("linkedin_recommended", JobSource.LINKEDIN),
        ("linkedin_hiring", JobSource.LINKEDIN),
        ("indeed", JobSource.INDEED),
        ("indeed_match", JobSource.INDEED),
        ("handshake", JobSource.HANDSHAKE),
        ("hiringcafe", JobSource.HIRINGCAFE),
    ],
)
def test_every_fixture_is_detected_by_its_own_parser(name: str, source: JobSource) -> None:
    parser = parser_for(load_email(name))
    assert parser is not None
    assert parser.SOURCE is source
    for posting in parser.parse(load_email(name)):
        assert "?" not in posting.url or posting.url.endswith(f"jk={posting.external_id}")


@pytest.mark.parametrize(
    ("sender", "subject"),
    [
        ("jobs-noreply@linkedin.com", "Your application was sent to Contoso"),
        ("jobs-noreply@linkedin.com", "Jordan, your application was sent to Contoso"),
        ("editors-noreply@linkedin.com", "Marketing's hottest new job title"),
        ("invitations@linkedin.com", "See Ada's and other people's connections, jobs and more"),
        ("no-reply@indeed.com", "These architecture and engineering firms are hiring now"),
        ("donotreply@match.indeed.com", "Your weekly profile tips"),
        ("messages-noreply@linkedin.com", "Ada sent you a message"),
        ("indeedapply@indeed.com", "Indeed Application: Backend Engineer"),
        ("notifications@mail.joinhandshake.com", "Contoso is hosting an event near you"),
        ("jobalerts@linkedin.com.evil.example", "New jobs for you"),
        ("jobalerts@notlinkedin.com", "New jobs for you"),
        ("alert@fakeindeed.com", "20 new jobs for software engineer"),
        ("jobs@nothiring.cafe", "New job alert"),
        ("jobs@notjoinhandshake.com", "New jobs for you"),
        ("news@example.com", "10 new jobs for software engineer"),
    ],
)
def test_non_alerts_are_not_detected(sender: str, subject: str) -> None:
    assert parser_for(mail(sender, subject)) is None


@pytest.mark.parametrize(
    ("finder", "url", "expected"),
    [
        (linkedin.job_id, "https://www.linkedin.com/comm/jobs/view/4012345678/?trk=x", "4012345678"),  # noqa: E501
        (linkedin.job_id, "https://linkedin.com/jobs/view/backend-at-acme-4012345678", "4012345678"),  # noqa: E501
        (linkedin.job_id, "https://www.linkedin.com/jobs/search?currentJobId=4012345678", None),
        (linkedin.job_id, "https://notlinkedin.com/jobs/view/4012345678/", None),
        (indeed.job_id, "https://www.indeed.com/rc/clk?jk=ABCDEF0123456789&from=ja", "abcdef0123456789"),  # noqa: E501
        (indeed.job_id, "https://www.indeed.com/viewjob?jk=nothex", None),
        (handshake.job_id, "https://nsu.joinhandshake.com/jobs/123?ref=email", "123"),
        (handshake.job_id, "https://app.joinhandshake.com/stu/employers/55120", None),
        (hiringcafe.job_id, "https://hiring.cafe/viewjob/k3x9q2m7p1?utm_source=x", "k3x9q2m7p1"),
        (hiringcafe.job_id, "https://hiring.cafe/?searchState=%7B%7D", None),
    ],
)  # fmt: skip
def test_job_ids_come_from_the_url(finder: object, url: str, expected: str | None) -> None:
    assert callable(finder)
    assert finder(url) == expected


def test_candidate_urls_unwrap_trackers_without_following_them() -> None:
    target = "https://app.joinhandshake.com/jobs/7?utm_source=email"
    wrapped = f"https://click.example.com/ls/click?upn=abc&url={quote(target, safe='')}"
    assert list(candidate_urls(wrapped)) == [wrapped, target]
    assert list(candidate_urls("mailto:someone@example.com")) == []


def test_cards_ignore_links_that_are_not_jobs() -> None:
    html = """
    <table><tr><td><a href="https://www.linkedin.com/jobs/view/1234567/">Data Engineer</a>
      <p>Acme &middot; Remote</p></td></tr>
    <tr><td><a href="https://www.linkedin.com/comm/feed/">Home</a></td></tr></table>"""
    cards = find_cards(html, linkedin.job_id)
    assert [(c.external_id, c.title, c.after) for c in cards] == [
        ("1234567", "Data Engineer", ["Acme \u00b7 Remote"])
    ]


def test_a_card_keeps_its_own_company_link() -> None:
    card = """
    <div class="card"><div><h3><a href="https://www.linkedin.com/jobs/view/{id}/">{title}</a></h3>
      <p>Acme</p></div>
    <div><p><a href="https://www.linkedin.com/company/acme">See company</a></p>
      <p>Austin, TX</p></div></div>"""
    html = card.format(id="1234567", title="Data Engineer") + card.format(
        id="7654321", title="Data Analyst"
    )
    cards = find_cards(html, linkedin.job_id)
    assert [c.title for c in cards] == ["Data Engineer", "Data Analyst"]
    for card in cards:
        found = details(card.after)
        assert (found.company, found.location) == ("Acme", "Austin, TX")


def test_preheader_padding_is_invisible() -> None:
    assert clean("Jobs\u034f\u200c\u00a0 for\u200b you") == "Jobs for you"


def test_details_split_company_and_location() -> None:
    found = details(["Acme \u00b7 Austin, TX (Hybrid)", "$120K/yr", "Easy Apply", "2 days ago"])
    assert (found.company, found.location, found.salary, found.badges) == (
        "Acme",
        "Austin, TX (Hybrid)",
        "$120K/yr",
        ["Easy Apply"],
    )


def test_plain_text_prefers_the_text_part_and_strips_tags_otherwise() -> None:
    html_only = mail("a@b.com", "Hi", "<p>Thanks for <b>applying</b></p>")
    assert html_only.plain_text.split() == ["Thanks", "for", "applying"]
    both = MailMessage(
        gmail_id="m2",
        subject="Hi",
        sender="a@b.com",
        sender_name="",
        date=None,
        html="<p>ignored</p>",
        text="the text part",
    )
    assert both.plain_text == "the text part"
