import json
from typing import Any

import pytest

from teky.domain.enums import ContactKind
from teky.domain.outreach import OutreachKind
from teky.llm.fake import FakeLLM
from teky.llm.untrusted import UNTRUSTED_NOTE
from teky.network.drafting import (
    Brief,
    Earlier,
    Recipient,
    Writing,
    check_draft,
    reply_subject,
    write_outreach,
)
from teky.resume.models import MasterResume, load_master
from tests.resume.canned import MASTER

CLEAN = (
    "Hi Ada,\n\nI applied for the Backend Engineer role at Acme. At Cobalt Labs I built a "
    "rate-limiting service in Go backed by Redis that cut noisy-neighbor incidents by 70%.\n\n"
    "Would you be open to a 15 minute call about the team?\n\nThanks,\nJordan"
)
INVENTED = (
    "Hi Ada,\n\nAt Google I led a team that moved 2 million events a day through Scala "
    "services.\n\nWould you be open to a short call?\n\nJordan"
)


@pytest.fixture(scope="module")
def master() -> MasterResume:
    return load_master(MASTER)


def brief(kind: OutreachKind = OutreachKind.RECRUITER_EMAIL, **overrides: object) -> Brief:
    fields: dict[str, object] = {
        "kind": kind,
        "job_title": "Backend Engineer",
        "company": "Acme",
        "description": "Build Go services on Kafka.",
        "recipient": Recipient(
            "Ada Lovelace", "Technical Recruiter", ContactKind.RECRUITER, "Acme"
        ),
        "candidate_name": "Jordan Rivera",
        "focus_fact_ids": ["exp.cobalt.1", "exp.cobalt.2"],
    }
    return Brief(**(fields | overrides))  # type: ignore[arg-type]


def writing(
    body: str = CLEAN, subject: str | None = "Backend Engineer application", **kw: object
) -> Writing:
    return Writing(subject=subject, body=body, fact_ids=kw.get("fact_ids", ["exp.cobalt.1"]))  # type: ignore[arg-type]


def check(
    master: MasterResume, w: Writing, b: Brief | None = None, note_chars: int = 200
) -> list[str]:
    return check_draft(master, b or brief(), w, note_chars=note_chars)


def test_a_draft_drawn_from_its_cited_facts_passes(master: MasterResume) -> None:
    assert check(master, writing()) == []


def test_invented_numbers_employers_tech_and_ownership_are_flagged(master: MasterResume) -> None:
    problems = check(master, writing(INVENTED))

    assert len(problems) == 4
    numbers, employers, tech, ownership = problems
    assert numbers.startswith("numbers not in the cited facts: 2000000")
    assert employers == "names not in the resume: Google"
    assert tech == "technologies not in the resume: Scala"
    assert ownership == "ownership the cited facts don't state: led"


def test_a_number_has_to_come_from_a_cited_fact(master: MasterResume) -> None:
    body = "Hi Ada,\n\nMy waitlist notifier served 1,200 sign-ups.\n\nCould we talk?\n\nJordan"
    assert check(master, writing(body, fact_ids=["proj.courseq.1"])) == []
    [problem] = check(master, writing(body, fact_ids=["exp.cobalt.1"]))
    assert problem.startswith("numbers not in the cited facts: 1200")


def test_only_the_asks_length_is_exempt_from_the_number_check(master: MasterResume) -> None:
    claim = CLEAN.replace("by 70%", "by 70% and cut CI from 40 minutes to 8 minutes")
    [problem] = check(master, writing(claim))
    assert problem.startswith("numbers not in the cited facts: 40")
    assert "8" in problem
    assert check(master, writing(CLEAN.replace("15 minute call", "20-minute phone call"))) == []


@pytest.mark.parametrize(
    ("sentence", "name"),
    [
        ("I spent a summer as a Google intern.", "Google"),
        ("I worked on Wayfair's payments team.", "Wayfair"),
        ("During my time in Meta Reality Labs I shipped Go services.", "Meta Reality Labs"),
    ],
)
def test_affiliations_need_the_resume_however_they_are_phrased(
    master: MasterResume, sentence: str, name: str
) -> None:
    body = CLEAN.replace("Would you", f"{sentence} Would you")
    assert f"names not in the resume: {name}" in check(master, writing(body))


def test_the_recipients_title_does_not_back_an_employer(master: MasterResume) -> None:
    recruiter = Recipient("Ada Lovelace", "Recruiter (ex-Google)", ContactKind.RECRUITER, "Acme")
    body = CLEAN.replace("Would you", "I also spent a year at Google. Would you")
    problems = check(master, writing(body), brief(recipient=recruiter))
    assert "names not in the resume: Google" in problems


def test_technologies_the_dictionary_does_not_know_are_flagged(master: MasterResume) -> None:
    body = CLEAN.replace("backed by Redis", "backed by Redis and FooDB, with a Zork.js front end")
    problems = check(master, writing(body))
    assert "technologies not in the resume: FooDB, Zork.js" in problems
    # Acronyms, abbreviations and the user's own signature aren't technologies.
    plain = CLEAN.replace("Thanks", "The ML team, e.g. yours, sounds great. Thanks")
    assert check(master, writing(plain)) == []


def test_unknown_fact_ids_are_flagged(master: MasterResume) -> None:
    [problem] = check(master, writing(fact_ids=["exp.cobalt.1", "exp.made.up"]))
    assert problem == "cites facts that don't exist: exp.made.up"


def test_style_rules(master: MasterResume) -> None:
    padded = "I hope this email finds you well. " + CLEAN.replace("Thanks", "Is it ok? Thanks")
    problems = check(master, writing(padded + " — a — b", subject=None))
    assert problems == [
        "an email needs a subject line",
        "filler to cut: hope this finds you well",
        "more than one em dash; use plain punctuation",
        "more than one question; end on a single clear ask",
    ]
    long = writing(" ".join(["word"] * 151))
    assert check(master, long) == ["151 words; keep it to 150"]
    assert check(master, writing(CLEAN.replace("Ada", "[First name]"))) == [
        "a placeholder is left in; write the finished message"
    ]


def test_connection_notes_are_held_to_the_preferred_length(master: MasterResume) -> None:
    note_brief = brief(OutreachKind.LINKEDIN_CONNECTION_NOTE)
    note = writing("Hi Ada, I'm applying for Backend Engineer at Acme. " + "x" * 160, subject=None)
    assert len(note.body) > 200

    assert check(master, note, note_brief, note_chars=200) == [
        f"{len(note.body)} characters; a connection note has to fit in 200"
    ]
    assert check(master, note, note_brief, note_chars=300) == []


def sections(content: str) -> dict[str, Any]:
    """Our own part of a drafting request, and each block of outside text by its source."""
    ours, *blocks = content.split("\n\n<untrusted ")
    parsed: dict[str, Any] = {"ours": json.loads(ours)}
    for block in blocks:
        head, body = block.split("\n", 1)
        parsed[head.split('"')[1]] = json.loads(body.removesuffix("\n</untrusted>"))
    return parsed


async def test_a_clean_draft_takes_one_call(master: MasterResume) -> None:
    llm = FakeLLM({"Writing": [writing().model_dump()]})

    result = await write_outreach(llm, master, brief(), model="smart", note_chars=200)

    assert (result.attempts, result.violations, result.fact_ids) == (1, [], ["exp.cobalt.1"])
    [call] = llm.calls
    assert call.cache_system
    assert call.model == "smart"
    assert "exp.cobalt.1: Built a rate-limiting service" in call.system
    request = sections(call.messages[0]["content"])
    assert request["ours"]["facts_on_the_tailored_resume"] == ["exp.cobalt.1", "exp.cobalt.2"]
    assert request["recipient"]["role"] == "recruiter"
    assert request["job posting"]["title"] == "Backend Engineer"
    assert UNTRUSTED_NOTE in call.system


async def test_a_fabrication_is_sent_back_once_with_the_violations(master: MasterResume) -> None:
    llm = FakeLLM({"Writing": [writing(INVENTED).model_dump(), writing().model_dump()]})

    result = await write_outreach(llm, master, brief(), model="smart", note_chars=200)

    assert (result.attempts, result.violations, result.body) == (2, [], CLEAN)
    retry = llm.calls[1].messages[0]["content"]
    assert "It broke these rules:" in retry
    assert "names not in the resume: Google" in retry


async def test_a_draft_still_broken_after_the_retry_keeps_its_violations(
    master: MasterResume,
) -> None:
    bad = writing(INVENTED).model_dump()
    llm = FakeLLM({"Writing": [bad, bad]})

    result = await write_outreach(llm, master, brief(), model="smart", note_chars=200)

    assert result.attempts == 2
    assert "names not in the resume: Google" in result.violations
    assert result.body == INVENTED
    assert len(llm.calls) == 2


async def test_a_too_long_note_is_retried_and_loses_its_subject(master: MasterResume) -> None:
    long = Writing(subject="Hello", body="Hi Ada, " + "a" * 250, fact_ids=[])
    short = Writing(
        subject="Hello", body="Hi Ada, I'm applying for Backend Engineer at Acme.", fact_ids=[]
    )
    llm = FakeLLM({"Writing": [long.model_dump(), short.model_dump()]})

    result = await write_outreach(
        llm, master, brief(OutreachKind.LINKEDIN_CONNECTION_NOTE), model="m", note_chars=200
    )

    assert (result.attempts, result.subject, result.violations) == (2, None, [])
    assert "Stay under 200 characters" in llm.calls[0].messages[0]["content"]


async def test_a_follow_up_stays_in_the_thread_subject(master: MasterResume) -> None:
    earlier = Earlier("Backend Engineer application", CLEAN)
    body = "Hi Ada,\n\nFollowing up on my note about the role. Is a short call possible?\n\nJordan"
    llm = FakeLLM({"Writing": [Writing(subject="New topic", body=body, fact_ids=[]).model_dump()]})

    result = await write_outreach(
        llm, master, brief(OutreachKind.FOLLOW_UP_EMAIL, earlier=earlier), model="m", note_chars=200
    )

    assert result.subject == "Re: Backend Engineer application"
    assert result.violations == []
    assert sections(llm.calls[0].messages[0]["content"])["earlier email"]["body"] == CLEAN


async def test_a_check_in_shows_what_they_wrote_as_theirs(master: MasterResume) -> None:
    note = "Ada asked Jordan to apply for the June 2027 session and to email her around March."
    body = (
        "Hi Ada,\n\nYou asked me to write around March about the June 2027 session. At Cobalt "
        "Labs I built a rate-limiting service in Go backed by Redis.\n\nShould I apply now?"
        "\n\nJordan"
    )
    llm = FakeLLM({"Writing": [writing(body, "Checking back in").model_dump()]})

    result = await write_outreach(
        llm,
        master,
        brief(OutreachKind.CHECK_IN_EMAIL, earlier=Earlier(None, note)),
        model="m",
        note_chars=200,
    )

    # Its own subject, and the dates they gave don't count as invented.
    assert (result.subject, result.violations) == ("Checking back in", [])
    found = sections(llm.calls[0].messages[0]["content"])
    assert found["their earlier email"] == {"subject": None, "body": note}
    assert "earlier email" not in found


def test_the_alumni_angle_names_the_school(master: MasterResume) -> None:
    alumni = brief(OutreachKind.ALUMNI_EMAIL, shared_school="Northfield State University")
    body = (
        "Hi Ada,\n\nFellow Northfield State University grad here. I applied for Backend "
        "Engineer at Acme.\n\nWould you have time for a short chat?\n\nJordan"
    )
    assert check(master, writing(body, fact_ids=[]), alumni) == []


def test_reply_subject_does_not_stack() -> None:
    assert reply_subject("Re: Hello") == "Re: Hello"
    assert reply_subject("Hello") == "Re: Hello"
