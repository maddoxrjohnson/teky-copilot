import uuid

import pytest
from pydantic import ValidationError

from teky.config import REPO_ROOT
from teky.resume.models import (
    Education,
    TailoredBullet,
    TailoredEntry,
    TailoredResume,
    load_master,
)
from teky.resume.structure import TailoringError, check_tailored
from tests.resume.samples import small_master


def test_example_resume_loads() -> None:
    master = load_master(REPO_ROOT / "resume" / "example.yaml")
    assert master.contact.name
    assert len(master.experience) == 3
    assert len(master.projects) == 3
    assert "exp.cobalt.1" in master.facts
    assert master.entries_by_id["tinykv"].bullets[0].id == "proj.tinykv.1"


def test_duplicate_fact_ids_are_rejected() -> None:
    project = {
        "id": "dup",
        "name": "Dup",
        "bullets": [{"id": "exp.acme.1", "text": "Same id as an experience bullet"}],
    }
    with pytest.raises(ValidationError, match=r"duplicate fact ids: exp\.acme\.1"):
        small_master(projects=[project])


def test_duplicate_fact_ids_across_coursework_are_rejected() -> None:
    school = {
        "school": "U",
        "degree": "BS",
        "end": "2026",
        "coursework": [{"id": "exp.acme.2", "text": "Algorithms"}],
    }
    with pytest.raises(ValidationError, match="duplicate fact ids"):
        small_master(education=[school])


def test_duplicate_entry_ids_are_rejected() -> None:
    project = {"id": "acme", "name": "Acme", "bullets": [{"id": "proj.x", "text": "x"}]}
    with pytest.raises(ValidationError, match="duplicate entry ids: acme"):
        small_master(projects=[project])


def test_unknown_fields_are_rejected_to_catch_typos() -> None:
    with pytest.raises(ValidationError, match="extra"):
        small_master(skils={"Languages": ["Python"]})


@pytest.mark.parametrize("written", ["08/2023", "2023-08", "August, 2023", "Fall 2023"])
def test_a_forms_only_start_must_be_a_month_and_year(written: str) -> None:
    with pytest.raises(ValidationError, match="form_start"):
        Education(school="Example U", degree="B.S.", end="May 2027", form_start=written)


@pytest.mark.parametrize("written", ["Aug 2023", "August 2023", "Sept 2023"])
def test_a_forms_only_start_takes_the_month_spelled_out(written: str) -> None:
    Education(school="Example U", degree="B.S.", end="May 2027", form_start=written)


def test_from_master_keeps_everything_in_master_order() -> None:
    master = small_master()
    job_id = uuid.uuid4()
    tailored = TailoredResume.from_master(master, job_id)

    assert tailored.job_id == job_id
    assert [e.entry_id for e in tailored.entries] == ["acme", "globex", "engine"]
    assert tailored.source_fact_ids == [
        "exp.acme.1",
        "exp.acme.2",
        "exp.acme.3",
        "exp.globex.1",
        "exp.globex.2",
        "proj.engine.1",
    ]
    assert tailored.skills == master.skills
    check_tailored(master, tailored)


def entry(entry_id: str, *fact_ids: str) -> TailoredEntry:
    return TailoredEntry(
        entry_id=entry_id, bullets=[TailoredBullet(fact_id=f, text="rephrased") for f in fact_ids]
    )


@pytest.mark.parametrize(
    ("entries", "skills", "problem"),
    [
        ([entry("initech", "x")], {}, "unknown entry 'initech'"),
        ([entry("acme", "exp.acme.1"), entry("acme", "exp.acme.2")], {}, "appears twice"),
        ([entry("acme", "exp.globex.1")], {}, "not a bullet of 'acme'"),
        ([entry("acme", "exp.acme.1", "exp.acme.1")], {}, "used twice"),
        ([], {"Hobbies": ["Chess"]}, "unknown skill category 'Hobbies'"),
        ([], {"Languages": ["Python", "COBOL"]}, "skills not in 'Languages': COBOL"),
        ([], {"Languages": ["Go", "Go"]}, "duplicate skills"),
    ],
)
def test_check_tailored_rejects_anything_not_in_the_master(
    entries: list[TailoredEntry], skills: dict[str, list[str]], problem: str
) -> None:
    tailored = TailoredResume(entries=entries, skills=skills)
    with pytest.raises(TailoringError, match=problem):
        check_tailored(small_master(), tailored)


def test_check_tailored_reports_every_problem() -> None:
    tailored = TailoredResume(
        entries=[entry("initech", "x"), entry("acme", "exp.globex.1")], skills={"Hobbies": []}
    )
    with pytest.raises(TailoringError) as exc:
        check_tailored(small_master(), tailored)
    assert len(exc.value.problems) == 3


def test_tailored_entries_need_a_bullet() -> None:
    with pytest.raises(ValidationError):
        TailoredEntry(entry_id="acme", bullets=[])
