import pytest

from teky.db.models import Job
from teky.domain.enums import Workplace
from teky.llm.fake import FakeLLM
from teky.llm.untrusted import UNTRUSTED_NOTE
from teky.preferences import ExcludedKeywords, Preferences
from teky.resume.models import load_master
from teky.services.scoring import FitScore, describe_candidate, prefilter, score_fit
from tests.resume.canned import MASTER

PREFS = Preferences(
    titles=["Software Engineer"],
    excluded_keywords=ExcludedKeywords(
        title=["senior", "sr", "staff"], anywhere=["security clearance", "5+ years"]
    ),
    locations=["New York, NY", "Virginia"],
)


def job(
    title: str = "Software Engineer",
    location: str | None = "New York, NY",
    workplace: Workplace = Workplace.ONSITE,
    description: str | None = None,
) -> Job:
    return Job(title=title, location=location, workplace=workplace, description=description)


@pytest.mark.parametrize(
    ("posting", "rejected"),
    [
        (job(), None),
        (job("Senior Software Engineer"), "title mentions 'senior'"),
        (job("Sr. Software Engineer"), "title mentions 'sr'"),
        (job("Staff-level Engineer"), "title mentions 'staff'"),
        # Whole words only, and "senior" in a description is just prose.
        (job("Software Engineer, Srvc Mesh"), None),
        (job(description="Pair with senior engineers from day one."), None),
        (job(description="Requires 5+ years of Go."), "posting mentions '5+ years'"),
        (
            job(description="Active SECURITY CLEARANCE required"),
            "posting mentions 'security clearance'",
        ),
        (job(location="Arlington, VA"), None),
        (job(location="New York City"), None),
        (job(location="Remote", workplace=Workplace.REMOTE), None),
        (job(location=None, workplace=Workplace.UNKNOWN), None),
        (job(location="Denver, CO"), "Denver, CO is not in the preferred locations"),
        (job(location="Phoenix, AZ"), "Phoenix, AZ is not in the preferred locations"),
        (job(location="Denver, CO or Remote", workplace=Workplace.HYBRID), None),
    ],
)
def test_prefilter(posting: Job, rejected: str | None) -> None:
    assert prefilter(PREFS, posting) == rejected


def test_remote_roles_are_rejected_when_remote_is_off() -> None:
    office_only = PREFS.model_copy(update={"remote_ok": False})
    assert prefilter(office_only, job(location="Remote", workplace=Workplace.REMOTE)) == (
        "remote, and remote work is off"
    )


def test_no_preferred_locations_accepts_anywhere() -> None:
    anywhere = PREFS.model_copy(update={"locations": []})
    assert prefilter(anywhere, job(location="Denver, CO")) is None


async def test_score_fit_sends_preferences_candidate_and_posting() -> None:
    master = load_master(MASTER)
    llm = FakeLLM({"FitScore": [FitScore(score=0.7, reasons=["python"], red_flags=[])]})

    fit = await score_fit(
        llm,
        "fast-model",
        prefs=PREFS,
        candidate=describe_candidate(master),
        job=job(description="We use Python."),
        company="Initech",
    )

    assert fit.score == 0.7
    (call,) = llm.calls
    assert (call.model, call.cache_system) == ("fast-model", True)
    assert "Target titles: Software Engineer" in call.system
    assert "Avoids: senior, sr, staff, security clearance, 5+ years" in call.system
    assert "Software Engineering Intern, Platform at Cobalt Labs" in call.system
    assert call.messages[0]["content"].startswith("Title: Software Engineer\nCompany: Initech\n")
    assert "We use Python." in call.messages[0]["content"]
    # The description is the part a stranger wrote, so it is fenced off and flagged as data.
    assert (
        '<untrusted source="job posting">\nWe use Python.\n</untrusted>'
        in (call.messages[0]["content"])
    )
    assert UNTRUSTED_NOTE in call.system
