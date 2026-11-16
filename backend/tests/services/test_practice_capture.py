import json
import os
import uuid
import zipfile
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy.ext.asyncio import AsyncSession

from teky.apply.browser import artifacts_for
from teky.db.models import PreparedForm
from teky.domain.applications import ApplicationStatus
from teky.services import practice_capture as pc
from teky.services.practice import NotPractice
from tests.factories import make_application, make_job

FIXTURES = Path(__file__).parents[1] / "fixtures"
PERSONA_PROFILE = yaml.safe_load((FIXTURES / "profile.yaml").read_text())
PERSONA_RESUME = yaml.safe_load((FIXTURES / "master.yaml").read_text())

# A made-up "real" person, standing in for the profile the capture hides.
REAL_PROFILE: dict[str, Any] = {
    "legal_name": {"first": "Quillon", "last": "Brackenridge"},
    "email": "quillon.brack@fakemail.test",
    "phone": "(617) 555-0199",
    "address": {"street": "88 Tidewater Lane", "city": "Marblehead", "state": "MA"},
    "links": {"linkedin": "https://www.linkedin.com/in/quillon-brack-x"},
    "education": {"school": "Harborview Polytechnic"},
    "eeo": {"gender": "decline", "race": "two_or_more"},
    "work_authorization": {"authorized_us": True, "clearance": "TS-SCI Poly"},
    "answer_bank": [
        {"patterns": ["Why us?"], "answer": "I sailed past your harbor office daily."},
        {"patterns": ["Heard about us?"], "answer": "Company careers page", "kind": "choice"},
    ],
}
REAL_RESUME: dict[str, Any] = {
    "contact": {"name": "Quillon Brackenridge", "email": "quillon.brack@fakemail.test"},
    "experience": [
        {"id": "z", "org": "Zephyrine Robotics", "location": "Salem, MA", "start": "May 2025"}
    ],
    "skills": {"Languages": ["Python"]},
}
REAL_VALUES = [
    "Quillon",
    "Brackenridge",
    "quillon.brack",
    "617",
    "Tidewater",
    "Marblehead",
    "quillon-brack-x",
    "Harborview",
    "Zephyrine",
    "harbor office",
]

HEAD = [
    "HEAD",
    {},
    ["TITLE", {}, "Apply at Ats"],
    ["META", {"name": "csrf-token", "content": "tok-meta-123"}],
    ["SCRIPT", {}, "window.csrf = 'tok-script-456'"],
]
# Post-order: title text, TITLE, META, script text, SCRIPT, HEAD.
HEAD_INDEX = 5


def _scrubber(profile: dict[str, Any] | None = None) -> pc.Scrubber:
    return pc.Scrubber.from_docs(
        profile or REAL_PROFILE, REAL_RESUME, PERSONA_PROFILE, PERSONA_RESUME
    )


def _snap(
    frame: str,
    url: str,
    html: Any,
    *,
    main: bool = True,
    call: str = "",
    phase: str = "",
) -> dict[str, Any]:
    return {
        "type": "frame-snapshot",
        "snapshot": {
            "frameId": frame,
            "frameUrl": url,
            "html": html,
            "isMainFrame": main,
            "callId": call,
            "phase": phase,
        },
    }


def _before(call: str, method: str) -> dict[str, Any]:
    return {"type": "before", "callId": call, "class": "Frame", "method": method}


def _zip(path: Path, events: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("trace.trace", "\n".join(json.dumps(e) for e in events) + "\n")
        z.writestr("resources/abc.css", "body {}")
    return path


def _rendered(*parts: Path) -> list[str]:
    return [pc.render(p.tree, _scrubber()) for p in pc.trace_pages(list(parts))]


def _write_trace(path: Path) -> Path:
    apply = "https://ats.test/apply"
    step_one = [
        "BODY",
        {"onload": "track()"},
        ["P", {}, "Hello Quillon Brackenridge, call (617) 555-0199 or quillon.brack@fakemail.test"],
        ["P", {}, "Formerly of Zephyrine Robotics in Marblehead"],
        ["P", {}, "Attached: Quillon_Brackenridge_Resume.pdf"],
        ["INPUT", {"id": "first", "__playwright_value_": "Quillon"}],
        ["INPUT", {"id": "email", "data-session": "a1B2c3D4e5F6g7H8i9J0k1L2"}],
        ["INPUT", {"type": "hidden", "name": "state", "value": "opaque-77-xyz"}],
        ["A", {"href": "https://www.linkedin.com/in/quillon-brack-x?trk=abc"}, "Profile"],
    ]
    return _zip(
        path,
        [
            _snap("main", "about:blank", ["HTML", {}]),
            # Clicking Apply on the job's page makes it a page of its own.
            _before("c@1", "click"),
            _snap(
                "main",
                "https://ats.test/job/1",
                [
                    "HTML",
                    {},
                    [
                        "BODY",
                        {},
                        ["H1", {}, "Engineer"],
                        ["A", {"href": "https://ats.test/apply?session=s3cr3t"}, "Apply"],
                    ],
                ],
                call="c@1",
                phase="before",
            ),
            _snap("main", apply, ["HTML", {}, HEAD, step_one]),
            # A child frame keeps its own list, so it doesn't shift the main frame's
            # back-references.
            _snap(
                "child", "https://widget.test/", ["HTML", {}, ["BODY", {}, "widget"]], main=False
            ),
            _snap(
                "main",
                apply,
                ["HTML", {}, [[1, HEAD_INDEX]], [*step_one, ["P", {}, "Step one, saved"]]],
            ),
            # Loading between steps.
            _snap("main", apply, ["HTML", {}, [[2, HEAD_INDEX]], ["BODY", {}, "Loading"]]),
            _snap(
                "main",
                apply,
                [
                    "HTML",
                    {},
                    [[3, HEAD_INDEX]],
                    [
                        "BODY",
                        {},
                        ["LABEL", {}, "Upload resume"],
                        ["INPUT", {"id": "resume", "type": "file"}],
                        ["TEXTAREA", {"id": "why"}, "I sailed past your harbor office daily."],
                    ],
                ],
            ),
        ],
    )


def test_pages_are_each_steps_final_dom_in_order(tmp_path: Path) -> None:
    rendered = _rendered(_write_trace(tmp_path / "trace.zip"))

    assert len(rendered) == 3
    assert "Engineer" in rendered[0]
    assert "Step one, saved" in rendered[1]
    assert "Loading" not in "".join(rendered)
    assert "Upload resume" in rendered[2]
    # Resolved from a snapshot three back.
    assert "<title>Apply at Ats</title>" in rendered[2]
    assert "widget" not in "".join(rendered)


def test_a_page_without_controls_is_a_step_until_a_form_appears(tmp_path: Path) -> None:
    url = "https://ats.test/job/2"
    form = ["INPUT", {"id": "first"}]
    trace = _zip(
        tmp_path / "trace.zip",
        [
            _snap("main", url, ["HTML", {}, ["BODY", {}, "About the job"]]),
            _before("c@1", "click"),
            _snap(
                "main",
                url,
                ["HTML", {}, ["BODY", {}, "About the job", ["BUTTON", {}, "Apply"]]],
                call="c@1",
                phase="before",
            ),
            _snap("main", url, ["HTML", {}, ["BODY", {}, form]]),
            _snap("main", url, ["HTML", {}, ["BODY", {}, "Loading"]]),
            _snap("main", url, ["HTML", {}, ["BODY", {}, form, "Saved"]]),
        ],
    )

    pages = _rendered(trace)

    assert len(pages) == 2
    assert "Apply</button>" in pages[0]
    assert "Saved" in pages[1]


def test_a_form_that_grows_is_one_page_and_a_review_after_it_is_another(tmp_path: Path) -> None:
    url = "https://ats.test/apply"

    def inputs(*ids: str) -> list[Any]:
        return [["INPUT", {"id": i}] for i in ids]

    trace = _zip(
        tmp_path / "trace.zip",
        [
            _snap("main", url, ["HTML", {}, ["BODY", {}, *inputs("a", "b")]]),
            # Questions revealed by earlier answers; most of the old ones are still there.
            _snap("main", url, ["HTML", {}, ["BODY", {}, *inputs("a", "b", "c", "d", "e")]]),
            _snap("main", url, ["HTML", {}, ["BODY", {}, "Review your application"]]),
        ],
    )

    pages = _rendered(trace)

    assert len(pages) == 2
    assert 'id="e"' in pages[0]
    assert "Review your application" in pages[1]


def test_each_page_is_taken_just_before_teky_starts_filling_it(tmp_path: Path) -> None:
    url = "https://ats.test/apply"
    blank = ["BODY", {}, ["INPUT", {"id": "gender"}], ["DIV", {"class": "single-value"}, "Select"]]
    chosen = [
        "BODY",
        {},
        ["INPUT", {"id": "gender"}],
        ["DIV", {"class": "single-value"}, "Prefer to self-describe"],
    ]
    trace = _zip(
        tmp_path / "trace.zip",
        [
            _before("c@1", "waitForSelector"),
            _snap("main", url, ["HTML", {}, ["BODY", {}, ["INPUT", {"id": "gender"}]]]),
            # Opening a form's own pop-up isn't filling it yet.
            _before("c@2", "click"),
            _snap("main", url, ["HTML", {}, blank], call="c@2", phase="before"),
            _before("c@3", "fill"),
            _snap("main", url, ["HTML", {}, blank], call="c@3", phase="before"),
            _snap("main", url, ["HTML", {}, chosen], call="c@3", phase="after"),
        ],
    )

    (page,) = _rendered(trace)

    assert ">Select</div>" in page
    assert "self-describe" not in page


def test_a_page_answered_only_by_clicks_is_taken_before_the_first_click(tmp_path: Path) -> None:
    url = "https://ats.test/apply"

    def body(*extra: Any) -> list[Any]:
        return ["HTML", {}, ["BODY", {}, ["INPUT", {"id": "search"}], *extra]]

    form = [["INPUT", {"id": f"q{n}", "type": "radio"}] for n in range(4)]
    trace = _zip(
        tmp_path / "trace.zip",
        [
            # Apply reveals the form: the page before it has hardly any of it.
            _before("c@1", "click"),
            _snap("main", url, body(["BUTTON", {}, "Apply"]), call="c@1", phase="before"),
            _snap("main", url, body(*form), call="c@1", phase="after"),
            _before("c@2", "click"),
            _snap(
                "main", url, body(*form, ["P", {}, "Nothing picked"]), call="c@2", phase="before"
            ),
            _snap("main", url, body(*form, ["P", {}, "Picked: Prefer not to say"]), call="c@2"),
        ],
    )

    pages = pc.trace_pages([trace])

    assert len(pages) == 1
    assert pages[0].pre_input
    page = pc.render(pages[0].tree, _scrubber())
    assert "Nothing picked" in page
    assert 'id="q3"' in page


def test_typed_values_and_textarea_text_are_dropped() -> None:
    tree = [
        "BODY",
        {},
        ["INPUT", {"id": "why", "type": "text", "value": "Because of the harbor views"}],
        ["INPUT", {"id": "plain", "value": "typed into an input with no type"}],
        ["INPUT", {"type": "radio", "name": "q", "value": "opt-1"}],
        ["TEXTAREA", {"id": "cover"}, "A cover letter the model wrote"],
    ]

    page = pc.render(tree, _scrubber())

    assert "harbor views" not in page
    assert "no type" not in page
    assert "cover letter" not in page
    assert 'value="opt-1"' in page


def test_links_keep_only_their_path(tmp_path: Path) -> None:
    page = pc.render(["A", {"href": "https://ats.test/jobs/7?session=x#top"}, "Job"], _scrubber())

    assert 'href="/jobs/7"' in page


def test_child_frames_with_a_form_get_files_of_their_own(tmp_path: Path) -> None:
    url = "https://careers.test/job"
    trace = _zip(
        tmp_path / "trace.zip",
        [
            _snap(
                "main",
                url,
                [
                    "HTML",
                    {},
                    [
                        "BODY",
                        {},
                        ["IFRAME", {"src": "/snapshot/frame@form"}],
                        ["IFRAME", {"src": "/snapshot/frame@ad"}],
                    ],
                ],
            ),
            _snap(
                "frame@form",
                "https://boards.embed.test/acme?token=abc",
                ["HTML", {}, ["BODY", {}, ["INPUT", {"id": "first_name"}]]],
                main=False,
            ),
            _snap("frame@ad", "https://ads.test/", ["HTML", {}, ["P", {}, "ad"]], main=False),
        ],
    )

    pages = pc.trace_pages([trace])

    assert len(pages) == 1
    page = pages[0]

    assert list(page.frames) == ["frame@form"]
    assert page.frames["frame@form"].host == "boards.embed.test"
    main = pc.render(page.tree, _scrubber(), {"frame@form": "page-1.frame-1.html"})
    assert '<iframe src="page-1.frame-1.html">' in main
    assert main.count("src=") == 1
    assert 'id="first_name"' in pc.render(page.frames["frame@form"].tree, _scrubber())


def test_every_part_of_the_newest_prepare_run_is_read_in_order(tmp_path: Path) -> None:
    app_id = uuid.uuid4()
    folder = artifacts_for(tmp_path, app_id)

    def part(name: str, text: str, when: int) -> None:
        url = f"https://ats.test/{text}"
        snap = _snap("main", url, ["HTML", {}, ["BODY", {}, text]], call="c@1", phase="before")
        path = _zip(folder / name, [_before("c@1", "click"), snap])
        os.utime(path, (when, when))

    part("trace-prepare-20261101T000000Z.zip", "old", 100)
    part("trace-prepare-20261102T000000Z.zip", "first", 200)
    part("trace-prepare-20261102T000000Z-10.zip", "third", 300)
    part("trace-prepare-20261102T000000Z-2.zip", "second", 250)
    part("trace-submit-20261103T000000Z.zip", "submit", 400)

    parts = pc.trace_parts(tmp_path, app_id)

    assert [p.name for p in parts] == [
        "trace-prepare-20261102T000000Z.zip",
        "trace-prepare-20261102T000000Z-2.zip",
        "trace-prepare-20261102T000000Z-10.zip",
    ]
    pages = _rendered(*parts)
    assert ["first" in pages[0], "second" in pages[1], "third" in pages[2]] == [True] * 3


def test_persona_values_replace_the_real_ones(tmp_path: Path) -> None:
    page = _rendered(_write_trace(tmp_path / "trace.zip"))[1]

    assert "Hello Jordan Rivera, call (555) 014-2290 or jordan.rivera@example.com" in page
    assert "Formerly of Cobalt Labs in Columbus" in page
    assert "Attached: Jordan_Rivera_Resume.pdf" in page
    assert 'href="/in/jordan-rivera-example"' in page
    for value in REAL_VALUES:
        assert value.casefold() not in page.casefold()


def test_the_leak_check_looks_wider_than_the_swaps() -> None:
    scrub = _scrubber()

    assert scrub.leak("Worked at Zephyrine for a year") == "resume.experience[0].org"
    assert scrub.leak("Based near Salem these days") == "resume.experience[0].location"
    assert scrub.leak("race: two_or_more") == "profile.eeo.race"
    assert scrub.leak("Clearance: TS-SCI Poly") == "profile.work_authorization.clearance"
    # Generic words of the same values don't fail a capture.
    assert scrub.leak("Robotics team at a State University, MA") is None
    # Nor does a word the site shows itself, in the job's text or the form's own options.
    assert scrub.leak("Worked at Zephyrine", site="Zephyrine Robotics is hiring") is None
    assert scrub.leak("Lives in Marblehead", site="Marblehead office") == "profile.address.city"


def test_scripts_tokens_and_typed_values_are_stripped(tmp_path: Path) -> None:
    pages = _rendered(_write_trace(tmp_path / "t.zip"))
    text = "".join(pages)

    assert "<script" not in text
    assert "<meta" not in text
    assert "tok-" not in text
    assert "onload" not in text
    assert "a1B2c3D4e5F6g7H8i9J0k1L2" not in text
    assert "opaque-77-xyz" not in text
    assert "s3cr3t" not in text
    assert "trk=" not in text
    assert "__playwright" not in text
    assert "harbor office" not in text
    assert 'href="/apply"' in pages[0]


def test_short_and_common_values_are_left_alone() -> None:
    scrub = _scrubber()

    assert (
        scrub.text("State: MA. Gender: decline. Python.") == "State: MA. Gender: decline. Python."
    )
    assert scrub.text("Company careers page") == "Company careers page"


async def _practice_app(db: AsyncSession, artifacts: Path, *, practice: bool = True) -> uuid.UUID:
    job = await make_job(db, company="Capture Co")
    job.apply_url = "https://ats.test/job/1?ref=x"
    app = await make_application(db, job, ApplicationStatus.NEEDS_HUMAN, practice=practice)
    app.failure_reason = "Why us?: no answer"
    db.add(
        PreparedForm(
            application_id=app.id,
            adapter="generic",
            form_url="https://ats.test/apply",
            fields=[
                {"key": "#first", "label": "First name", "kind": "text", "required": True},
                {"key": "#city", "label": "City", "kind": "select", "options": ["Marblehead"]},
                {"key": "#resume", "label": "Resume", "kind": "file"},
                {
                    "key": "#race",
                    "label": "Race / Ethnicity",
                    "kind": "select",
                    "options": ["Asian", "Two or more races"],
                },
                {"key": "#why", "label": "Why us?", "kind": "textarea"},
                {"key": "#years", "label": "Years of Go", "kind": "select", "options": ["1", "2"]},
            ],
            answers=[
                {"field_key": "#first", "value": "Quillon", "source": "profile", "confidence": 1},
                {
                    "field_key": "#resume",
                    "value": {"kind": "resume", "path": "/x/Quillon Brackenridge Resume.pdf"},
                    "source": "profile",
                    "confidence": 1,
                },
                {
                    "field_key": "#race",
                    "value": "Two or more races",
                    "source": "profile",
                    "confidence": 1,
                },
                {"field_key": "#why", "value": "Harbor views.", "source": "llm", "confidence": 1},
                {"field_key": "#years", "value": "2", "source": "llm", "confidence": 1},
            ],
            unanswered=[{"field_key": "#city", "reason": "no option"}],
            blockers=[
                {"reason": "required_unanswered", "detail": "Why us?: no answer", "field_key": None}
            ],
            fill_report=[
                {
                    "field_key": "#first",
                    "label": "First name",
                    "expected": "Quillon",
                    "ok": False,
                    "error": "'Quillon' didn't stick",
                },
                {
                    "field_key": "#race",
                    "label": "Race / Ethnicity",
                    "expected": "Two or more races",
                    "actual": "Two or more races",
                    "ok": False,
                    "error": "'Two or more races' isn't one of ['Asian']",
                },
            ],
            prepared_at=job.created_at,
        )
    )
    await db.flush()
    _write_trace(artifacts_for(artifacts, app.id) / "trace-prepare-20261116T000000Z.zip")
    return app.id


async def test_capture_writes_scrubbed_pages_and_fields(db: AsyncSession, tmp_path: Path) -> None:
    app_id = await _practice_app(db, tmp_path / "artifacts")

    got = await pc.capture(
        db,
        app_id,
        artifacts_dir=tmp_path / "artifacts",
        out_root=tmp_path / "out",
        scrub=_scrubber(),
    )

    assert got.pages == 3
    assert sorted(p.name for p in got.out_dir.iterdir()) == [
        "fields.json",
        "page-1.html",
        "page-2.html",
        "page-3.html",
    ]
    fields = json.loads((got.out_dir / "fields.json").read_text())
    assert fields["adapter"] == "generic"
    assert fields["apply_host"] == "ats.test"
    assert fields["stops"] == ["Why us?: no answer"]
    assert fields["blockers"][0]["reason"] == "required_unanswered"
    assert fields["pages"] == ["page-1.html", "page-2.html", "page-3.html"]
    assert fields["frames"] == []
    first, city, resume, race, why, years = fields["fields"]
    # Typed answers say only how long they were.
    assert (first["key"], first["answer"], first["fill"]["expected"]) == (
        "#first",
        "<typed, 7 chars>",
        "<typed, 7 chars>",
    )
    assert race["options"] == ["Asian", "Two or more races"]
    assert (race["answer"], race["fill"]["expected"], race["fill"]["actual"]) == (
        "<withheld>",
        "<withheld>",
        "<withheld>",
    )
    assert first["fill"]["error"] == race["fill"]["error"] == "<withheld>"
    assert why["answer"] == "<typed, 13 chars>"
    assert years["answer"] == "<llm, 1 chars>"
    assert city["options"] == ["Columbus"]
    assert city["unanswered"] == "no option"
    assert resume["answer"] == {"file": "resume"}
    everything = "".join(p.read_text() for p in got.out_dir.iterdir())
    for value in REAL_VALUES:
        assert value.casefold() not in everything.casefold()


async def test_a_leak_deletes_the_capture_and_names_the_field(
    db: AsyncSession, tmp_path: Path
) -> None:
    app_id = await _practice_app(db, tmp_path / "artifacts")
    # The persona's city still contains the real one, so swapping can't hide it.
    persona = {**PERSONA_PROFILE, "address": {"city": "Marblehead Neck"}}
    scrub = pc.Scrubber.from_docs(REAL_PROFILE, REAL_RESUME, persona, PERSONA_RESUME)

    with pytest.raises(pc.Leaked) as leaked:
        await pc.capture(
            db, app_id, artifacts_dir=tmp_path / "artifacts", out_root=tmp_path / "out", scrub=scrub
        )

    assert leaked.value.field == "profile.address.city"
    assert "Marblehead" not in str(leaked.value)
    assert not (tmp_path / "out" / str(app_id)).exists()


async def test_only_practice_applications_are_captured(db: AsyncSession, tmp_path: Path) -> None:
    app_id = await _practice_app(db, tmp_path / "artifacts", practice=False)

    with pytest.raises(NotPractice):
        await pc.capture(
            db,
            app_id,
            artifacts_dir=tmp_path / "artifacts",
            out_root=tmp_path / "out",
            scrub=_scrubber(),
        )
    assert not (tmp_path / "out").exists()


REAL_TRACES = Path(__file__).parents[3] / "var" / "artifacts"


def _real_trace(app_id: str, stamp: str = "") -> list[Path]:
    parts = pc.trace_parts(REAL_TRACES, uuid.UUID(app_id))
    if stamp:
        # Pinned to one run: later practice runs of the same application add newer traces.
        found = pc.artifacts_for(REAL_TRACES, uuid.UUID(app_id)).glob(f"trace-prepare-{stamp}*.zip")
        parts = sorted(found, key=lambda p: (len(p.name), p.name))
    if not parts:
        pytest.skip("needs that run's trace from var/artifacts")
    return parts


def test_a_real_workday_run_is_one_page_per_step() -> None:
    pages = pc.trace_pages(_real_trace("bb0a8cb5-6b28-4449-8882-74bd72967f75"))

    # The job, signing in, then its two steps, each as it was before Teky touched it.
    assert len(pages) == 4
    assert [p.pre_input for p in pages[2:]] == [True, True]


def test_a_real_embedded_greenhouse_form_is_kept_from_its_frame() -> None:
    pages = pc.trace_pages(_real_trace("3b5f13cd-969c-4241-8cb8-c049f4c2f719", "20261116T170828"))

    hosts = [f.host for page in pages for f in page.frames.values()]
    assert len(hosts) == 1
    assert "greenhouse" in hosts[0]


async def test_no_trace_is_refused(db: AsyncSession, tmp_path: Path) -> None:
    app_id = await _practice_app(db, tmp_path / "artifacts")

    with pytest.raises(pc.NoTrace):
        await pc.capture(
            db,
            app_id,
            artifacts_dir=tmp_path / "elsewhere",
            out_root=tmp_path / "out",
            scrub=_scrubber(),
        )


@pytest.mark.parametrize(
    "label",
    [
        "Are you legally eligible to work in the US?",
        "Do you have the right to work in the UK?",
        "Are you a U.S. person under ITAR?",
        "Export control status",
        "Do you identify as LGBTQ+?",
        "Sexual orientation",
        "What is your age?",
        "Date of birth",
        "Your pronouns",
    ],
)
def test_personal_questions_are_withheld(label: str) -> None:
    field = {"label": label, "kind": "select", "options": ["A", "B"]}

    assert pc._withheld("A", field, "profile") == "<withheld>"


def test_ordinary_questions_keep_their_picked_option() -> None:
    field = {"label": "Which page did you come from?", "kind": "select", "options": ["A"]}

    assert pc._withheld("A", field, "profile") == "A"
