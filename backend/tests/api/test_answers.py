from pathlib import Path
from typing import Any

import httpx
import pytest

from teky.apply.answers.questionnaire import LATEST, QUESTIONS
from teky.apply.profile import load_profile
from teky.config import REPO_ROOT, Settings
from teky.storage.yaml_files import write_yaml
from tests.clients import client_with

EXAMPLE_PROFILE = REPO_ROOT / "profile.example.yaml"


@pytest.fixture
def blank(tmp_path: Path) -> Path:
    """The example profile with none of the questions answered, as a new install has it."""
    path = tmp_path / "profile.yaml"
    profile = load_profile(EXAMPLE_PROFILE).model_copy(
        update={
            "salary_expectation": None,
            "earliest_start": None,
            "willing_to_relocate": False,
            "answer_bank": [],
        }
    )
    write_yaml(path, profile)
    return path


def on(settings: Settings, path: Path, **update: Any) -> Settings:
    return settings.model_copy(update={"profile_path": path, **update})


def by_id(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {q["id"]: q for q in body["questions"]}


async def test_a_new_install_has_every_question_but_relocation_unanswered(
    settings: Settings, blank: Path
) -> None:
    async with client_with(on(settings, blank)) as c:
        resp = await c.get("/api/answers/questions")
    assert resp.status_code == 200
    assert resp.headers["Cache-Control"] == "no-store"
    body = resp.json()
    assert body["latest"] == LATEST
    assert [q["id"] for q in body["questions"]] == [q.id for q in QUESTIONS]
    assert body["unanswered"] == len(QUESTIONS) - 1
    relocate = by_id(body)["relocate"]
    assert (relocate["status"], relocate["answer"], relocate["can_ask_each_time"]) == (
        "answered",
        "No",
        False,
    )
    assert by_id(body)["former_employee"]["suggested"] == "No"


async def test_saving_an_answer_tags_a_saved_answer(settings: Settings, blank: Path) -> None:
    async with client_with(on(settings, blank)) as c:
        resp = await c.put("/api/answers/former_employee", json={"answer": "No"})
        again = await c.get("/api/answers/questions")
        twice = await c.put("/api/answers/former_employee", json={"answer": "Yes"})
    assert resp.status_code == 200
    assert (resp.json()["status"], resp.json()["answer"]) == ("answered", "No")
    assert again.json()["unanswered"] == len(QUESTIONS) - 2
    assert twice.status_code == 200
    tagged = [e for e in load_profile(blank).answer_bank if e.question == "former_employee"]
    assert [(e.answer, e.kind) for e in tagged] == [("Yes", "choice")]


async def test_ask_each_time_counts_as_handled(settings: Settings, blank: Path) -> None:
    async with client_with(on(settings, blank)) as c:
        await c.put("/api/answers/clearance", json={"answer": "No"})
        resp = await c.put("/api/answers/clearance", json={"ask_each_time": True})
        again = await c.get("/api/answers/questions")
    assert resp.json()["status"] == "ask_each_time"
    assert again.json()["unanswered"] == len(QUESTIONS) - 2
    profile = load_profile(blank)
    assert profile.ask_each_time == ["clearance"]
    assert not [e for e in profile.answer_bank if e.question == "clearance"]


async def test_clearing_leaves_it_unanswered(settings: Settings, blank: Path) -> None:
    async with client_with(on(settings, blank)) as c:
        await c.put("/api/answers/notice_period", json={"ask_each_time": True})
        resp = await c.put("/api/answers/notice_period", json={})
    assert resp.json()["status"] == "unanswered"
    assert load_profile(blank).ask_each_time == []


async def test_the_profile_questions_write_the_profile_fields(
    settings: Settings, blank: Path
) -> None:
    async with client_with(on(settings, blank)) as c:
        salary = await c.put(
            "/api/answers/salary_range", json={"answer": {"min": 80000, "max": 95000}}
        )
        start = await c.put("/api/answers/earliest_start", json={"answer": "2027-01-04"})
        relocate = await c.put("/api/answers/relocate", json={"answer": "Yes"})
    assert salary.json()["answer"] == {"min": 80000, "max": 95000, "currency": "USD"}
    assert start.json()["answer"] == "2027-01-04"
    assert relocate.json()["answer"] == "Yes"
    profile = load_profile(blank)
    assert profile.salary_expectation is not None
    assert profile.salary_expectation.max == 95000
    assert str(profile.earliest_start) == "2027-01-04"
    assert profile.willing_to_relocate is True
    assert profile.answer_bank == []


@pytest.mark.parametrize(
    ("question", "body"),
    [
        ("former_employee", {"answer": "Maybe"}),
        ("notice_period", {"answer": "   "}),
        ("earliest_start", {"answer": "next spring"}),
        ("salary_range", {"answer": "lots"}),
        ("salary_range", {"answer": {"min": 90000, "max": 80000}}),
        ("relocate", {}),
        ("relocate", {"ask_each_time": True}),
        ("clearance", {"answer": "No", "ask_each_time": True}),
    ],
)
async def test_a_bad_answer_is_not_saved(
    settings: Settings, blank: Path, question: str, body: dict[str, Any]
) -> None:
    before = load_profile(blank)
    async with client_with(on(settings, blank)) as c:
        resp = await c.put(f"/api/answers/{question}", json=body)
    assert resp.status_code == 422
    assert load_profile(blank) == before


async def test_an_unknown_question(settings: Settings, blank: Path) -> None:
    async with client_with(on(settings, blank)) as c:
        resp = await c.put("/api/answers/favourite_colour", json={"answer": "Blue"})
    assert resp.status_code == 404


async def test_no_profile_yet(settings: Settings, tmp_path: Path) -> None:
    missing = tmp_path / "profile.yaml"
    async with client_with(on(settings, missing)) as c:
        got = await c.get("/api/answers/questions")
        put = await c.put("/api/answers/clearance", json={"answer": "No"})
    for resp in (got, put):
        assert resp.status_code == 404
        assert resp.json()["code"] == "profile_missing"
    assert not missing.exists()


async def test_the_demo_saves_no_answer(settings: Settings, blank: Path) -> None:
    before = load_profile(blank)
    async with client_with(on(settings, blank, demo=True)) as c:
        resp: httpx.Response = await c.put("/api/answers/clearance", json={"answer": "No"})
    assert resp.status_code == 409
    assert load_profile(blank) == before
