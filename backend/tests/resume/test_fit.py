import re
from pathlib import Path

import pytest

from teky.resume.compiler import Compiler
from teky.resume.fit import (
    FitError,
    cut_ladder,
    ensure_fits_one_page,
    next_cut,
    sacrifice_order,
)
from teky.resume.models import MasterResume, TailoredResume, load_master
from teky.resume.pdf import extract_text, missing_bullets, page_count
from teky.resume.render import render
from tests.resume.canned import EXPERIENCED
from tests.resume.samples import blank_pdf, full_master, small_master

RELEVANCE = {
    "compiler": 9,
    "add.1": 8,
    "loom": 6,
    "lead.1": 3,
    "engine": 2,
    "shell": 1,
    "add.2": 0,
}


def what_went(before: TailoredResume, after: TailoredResume) -> str:
    kept = {entry.entry_id for entry in after.entries}
    if gone := [entry.entry_id for entry in before.entries if entry.entry_id not in kept]:
        return gone[0]
    if gone := [f for f in before.extras or [] if f not in (after.extras or [])]:
        return gone[0]
    return next(f for f in before.source_fact_ids if f not in after.source_fact_ids)


def every_cut(master: MasterResume, tailored: TailoredResume) -> list[str]:
    ladder = cut_ladder(master, tailored)
    went = []
    while (trimmed := next_cut(ladder, tailored)) is not None:
        went.append(what_went(tailored, trimmed))
        tailored = trimmed
    assert [entry.entry_id for entry in tailored.entries] == ["acme", "globex"]
    assert [len(entry.bullets) for entry in tailored.entries] == [1, 1]
    return went


def test_without_scores_course_projects_go_first_then_extras_from_the_end() -> None:
    master = full_master()
    tailored = TailoredResume.from_master(master)

    assert sacrifice_order(master, tailored) == [
        *("shell", "compiler", "add.2", "add.1", "lead.1", "loom", "engine")
    ]
    assert every_cut(master, tailored) == [
        *("shell", "compiler", "add.2", "add.1", "lead.1"),
        # Two projects stay until there's nothing else, and then one does.
        "loom",
        *("exp.acme.3", "exp.globex.2", "exp.acme.2"),
        "engine",
    ]


def test_the_tailors_scores_decide_what_goes_whatever_the_section() -> None:
    master = full_master()
    tailored = TailoredResume.from_master(master).model_copy(update={"relevance": RELEVANCE})

    assert sacrifice_order(master, tailored) == [
        *("add.2", "shell", "engine", "lead.1", "loom", "add.1", "compiler")
    ]
    assert every_cut(master, tailored) == [
        # Low scorers go before any bullet; a relevant course project outlasts a main project.
        *("add.2", "shell", "engine", "lead.1"),
        *("loom", "add.1"),
        *("exp.acme.3", "proj.compiler.1", "exp.globex.2", "exp.acme.2"),
        "compiler",
    ]


def test_long_entries_are_trimmed_before_relevant_projects_go() -> None:
    master = full_master()
    tailored = TailoredResume.from_master(master)
    acme = tailored.entries[0]
    extra = acme.bullets[0].model_copy(update={"text": "Shipped the widget again"})
    long_acme = acme.model_copy(update={"bullets": [*acme.bullets, extra]})
    tailored = tailored.model_copy(
        update={
            "entries": [long_acme, *tailored.entries[1:]],
            "relevance": {unit: 9 for unit in RELEVANCE},
        }
    )
    ladder = cut_ladder(master, tailored)

    trimmed = next_cut(ladder, tailored)

    assert trimmed is not None
    assert len(trimmed.entries[0].bullets) == 3
    assert trimmed.extras == tailored.extras


def test_projects_well_below_the_best_go_before_the_best_lose_bullets() -> None:
    master = full_master()
    tailored = TailoredResume.from_master(master).model_copy(
        update={"relevance": dict.fromkeys(RELEVANCE, 10) | {"loom": 6, "compiler": 7}}
    )

    assert every_cut(master, tailored)[0] == "loom"


def test_ties_go_to_what_the_tailor_ranked_lower() -> None:
    master = full_master()
    tailored = TailoredResume.from_master(master).model_copy(
        update={"relevance": dict.fromkeys(RELEVANCE, 5)}
    )
    assert sacrifice_order(master, tailored)[:3] == ["add.2", "add.1", "lead.1"]


class FakeCompiler:
    """Pretends the page holds `capacity` bullets and extras items."""

    def __init__(self, tmp_path: Path, capacity: int) -> None:
        self.tmp_path = tmp_path
        self.capacity = capacity
        self.calls = 0

    async def __call__(self, tex: str) -> Path:
        self.calls += 1
        pages = 1 if tex.count("\\item") <= self.capacity else 2
        return blank_pdf(self.tmp_path / f"{self.calls}.pdf", pages)


async def test_already_fitting_resume_is_untouched(tmp_path: Path, template: Path) -> None:
    master = full_master()
    tailored = TailoredResume.from_master(master)
    compiler = FakeCompiler(tmp_path, capacity=20)

    result = await ensure_fits_one_page(master, tailored, template, compiler)

    assert result.tailored == tailored
    assert result.pages == 1
    assert result.dropped_fact_ids == result.dropped_entry_ids == result.dropped_sections == []
    assert compiler.calls == 1


async def test_reports_whole_entries_extras_and_emptied_sections(
    tmp_path: Path, template: Path
) -> None:
    master = full_master()
    compiler = FakeCompiler(tmp_path, capacity=10)

    result = await ensure_fits_one_page(
        master, TailoredResume.from_master(master), template, compiler
    )

    assert result.dropped_entry_ids == ["compiler", "shell"]
    assert result.dropped_fact_ids == [
        "proj.compiler.0",
        "proj.compiler.1",
        "proj.shell.0",
        "add.2",
    ]
    assert result.dropped_sections == ["Course Projects"]
    assert result.pdf_path == tmp_path / "4.pdf"
    assert "Course Projects" not in result.tex
    assert "Lifeguard" not in result.tex
    assert "Barista" in result.tex


async def test_a_smaller_cut_comes_back_when_a_bigger_one_freed_the_room(
    tmp_path: Path, template: Path
) -> None:
    master = full_master()

    result = await ensure_fits_one_page(
        master, TailoredResume.from_master(master), template, FakeCompiler(tmp_path, capacity=12)
    )

    assert result.dropped_entry_ids == ["compiler"]
    assert result.dropped_sections == []
    assert "Unix Shell" in result.tex


async def test_nothing_less_relevant_comes_back_while_something_more_relevant_stays_cut(
    tmp_path: Path, template: Path
) -> None:
    master = full_master()
    relevance = dict.fromkeys(RELEVANCE, 9) | {"shell": 4, "compiler": 6}
    tailored = TailoredResume.from_master(master).model_copy(update={"relevance": relevance})

    result = await ensure_fits_one_page(master, tailored, template, FakeCompiler(tmp_path, 12))

    assert result.dropped_entry_ids == ["compiler", "shell"]


class CharCompiler:
    """Pretends the page holds `capacity` characters of bullet text, so cutting one long bullet
    can free more room than was needed."""

    def __init__(self, tmp_path: Path, capacity: int) -> None:
        self.tmp_path = tmp_path
        self.capacity = capacity
        self.calls = 0

    async def __call__(self, tex: str) -> Path:
        self.calls += 1
        used = sum(len(line) for line in re.findall(r"\\item ([^\n]*)", tex))
        return blank_pdf(self.tmp_path / f"{self.calls}.pdf", 1 if used <= self.capacity else 2)


async def test_leftover_room_goes_back_to_trimmed_job_bullets(
    tmp_path: Path, template: Path
) -> None:
    master = small_master(
        experience=[
            {
                "id": "acme",
                "org": "Acme",
                "role": "Engineer",
                "start": "2024",
                "bullets": [
                    {"id": f"exp.acme.{i}", "text": f"Shipped widget {i}"} for i in range(6)
                ],
            }
        ],
        projects=[
            {
                "id": "loom",
                "name": "Jacquard Loom",
                "bullets": [
                    *({"id": f"proj.loom.{i}", "text": f"Wove pattern {i}"} for i in range(3)),
                    {"id": "proj.loom.3", "text": "Wove " + "a very long pattern " * 10},
                ],
            }
        ],
    )
    tailored = TailoredResume.from_master(master).model_copy(
        update={"relevance": {"acme": 7, "loom": 9}}
    )

    result = await ensure_fits_one_page(master, tailored, template, CharCompiler(tmp_path, 150))

    # Acme was trimmed to 4 before the loom's long bullet went; that freed enough for all six.
    bullets = {entry.entry_id: len(entry.bullets) for entry in result.tailored.entries}
    assert bullets == {"acme": 6, "loom": 3}
    assert result.dropped_fact_ids == ["proj.loom.3"]


async def test_education_experience_and_skills_always_stay(tmp_path: Path, template: Path) -> None:
    master = full_master()
    result = await ensure_fits_one_page(
        master, TailoredResume.from_master(master), template, FakeCompiler(tmp_path, capacity=2)
    )

    assert [(e.entry_id, len(e.bullets)) for e in result.tailored.entries] == [
        ("acme", 1),
        ("globex", 1),
    ]
    assert result.tailored.extras == []
    assert result.dropped_sections == [
        *("Projects", "Course Projects", "Leadership", "Additional Experience")
    ]
    for section in ("Education", "Experience", "Skills"):
        assert f"\\section{{{section}}}" in result.tex


async def test_unset_extras_count_as_all_of_them(tmp_path: Path, template: Path) -> None:
    master = full_master()
    tailored = TailoredResume.from_master(master).model_copy(update={"extras": None})

    result = await ensure_fits_one_page(master, tailored, template, FakeCompiler(tmp_path, 9))

    assert result.dropped_fact_ids[-2:] == ["add.1", "add.2"]
    assert result.tailored.extras == ["lead.1"]


async def test_gives_up_when_nothing_is_left_to_cut(tmp_path: Path, template: Path) -> None:
    master = small_master()
    with pytest.raises(FitError, match="nothing left to cut"):
        await ensure_fits_one_page(
            master, TailoredResume.from_master(master), template, FakeCompiler(tmp_path, 0)
        )


async def test_gives_up_after_max_cuts(tmp_path: Path, template: Path) -> None:
    master = small_master()
    compiler = FakeCompiler(tmp_path, capacity=2)
    with pytest.raises(FitError, match="after 2 cuts"):
        await ensure_fits_one_page(
            master, TailoredResume.from_master(master), template, compiler, max_cuts=2
        )
    assert compiler.calls == 3


@pytest.mark.tectonic
async def test_example_resume_fits_one_page_and_reads_back(
    artifacts_dir: Path, master: MasterResume, template: Path
) -> None:
    compiler = Compiler(artifacts_dir)
    tailored = TailoredResume.from_master(master)
    untrimmed = render(master, tailored, template)
    assert page_count(await compiler(untrimmed)) > 1

    result = await ensure_fits_one_page(master, tailored, template, compiler)

    assert result.pages == 1
    assert result.dropped_fact_ids
    assert result.tex != untrimmed
    assert missing_bullets(extract_text(result.pdf_path), result.tailored.bullets) == []
    assert compiler.path_for(result.tex) == result.pdf_path


async def test_a_resume_with_only_jobs_trims_bullets_and_keeps_every_job(
    tmp_path: Path, template: Path
) -> None:
    master = load_master(EXPERIENCED / "master.yaml")

    result = await ensure_fits_one_page(
        master, TailoredResume.from_master(master), template, FakeCompiler(tmp_path, capacity=6)
    )

    assert [e.entry_id for e in result.tailored.entries] == ["northfield", "calder", "pinecrest"]
    assert result.tailored.extras == []
    assert result.dropped_sections == ["Certifications"]
    assert len(result.tailored.bullets) == 6


@pytest.mark.tectonic
@pytest.mark.parametrize("name", ["default.tex.j2", "jake.tex.j2"])
async def test_an_experienced_resume_fits_one_page_with_experience_first(
    artifacts_dir: Path, template: Path, name: str
) -> None:
    master = load_master(EXPERIENCED / "master.yaml")

    result = await ensure_fits_one_page(
        master,
        TailoredResume.from_master(master),
        template.with_name(name),
        Compiler(artifacts_dir),
    )

    text = extract_text(result.pdf_path)
    assert result.pages == 1
    assert result.dropped_fact_ids == []
    assert text.index("Experience") < text.index("Education")
    assert missing_bullets(text, result.tailored.bullets) == []
