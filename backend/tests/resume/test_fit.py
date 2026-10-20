from pathlib import Path

import pytest

from teky.resume.compiler import Compiler
from teky.resume.fit import FitError, drop_lowest_ranked, ensure_fits_one_page
from teky.resume.models import MasterResume, TailoredResume
from teky.resume.pdf import extract_text, missing_bullets, page_count
from teky.resume.render import render
from tests.resume.samples import blank_pdf, small_master


def shape(tailored: TailoredResume) -> list[tuple[str, int]]:
    return [(entry.entry_id, len(entry.bullets)) for entry in tailored.entries]


def test_drops_trailing_bullets_of_the_lowest_ranked_entry_first() -> None:
    tailored = TailoredResume.from_master(small_master())
    steps = []
    current: TailoredResume | None = tailored
    while current is not None:
        steps.append(shape(current))
        current = drop_lowest_ranked(current)

    assert steps == [
        [("acme", 3), ("globex", 2), ("engine", 1)],
        [("acme", 3), ("globex", 1), ("engine", 1)],
        [("acme", 2), ("globex", 1), ("engine", 1)],
        [("acme", 1), ("globex", 1), ("engine", 1)],
        [("acme", 1), ("globex", 1)],
        [("acme", 1)],
    ]


def test_dropping_keeps_the_highest_ranked_bullets() -> None:
    trimmed = drop_lowest_ranked(TailoredResume.from_master(small_master()))
    assert trimmed is not None
    assert trimmed.source_fact_ids == [
        "exp.acme.1",
        "exp.acme.2",
        "exp.acme.3",
        "exp.globex.1",
        "proj.engine.1",
    ]


class FakeCompiler:
    """Pretends the page holds `capacity` bullets."""

    def __init__(self, tmp_path: Path, capacity: int) -> None:
        self.tmp_path = tmp_path
        self.capacity = capacity
        self.calls = 0

    async def __call__(self, tex: str) -> Path:
        self.calls += 1
        pages = 1 if tex.count("\\item") <= self.capacity else 2
        return blank_pdf(self.tmp_path / f"{self.calls}.pdf", pages)


async def test_already_fitting_resume_is_untouched(tmp_path: Path, template: Path) -> None:
    master = small_master()
    tailored = TailoredResume.from_master(master)
    compiler = FakeCompiler(tmp_path, capacity=10)

    result = await ensure_fits_one_page(master, tailored, template, compiler)

    assert result.tailored == tailored
    assert result.pages == 1
    assert result.dropped_fact_ids == result.dropped_entry_ids == []
    assert compiler.calls == 1


async def test_trims_until_it_fits(tmp_path: Path, template: Path) -> None:
    master = small_master()
    compiler = FakeCompiler(tmp_path, capacity=4)

    result = await ensure_fits_one_page(
        master, TailoredResume.from_master(master), template, compiler
    )

    assert shape(result.tailored) == [("acme", 2), ("globex", 1), ("engine", 1)]
    assert result.dropped_fact_ids == ["exp.acme.3", "exp.globex.2"]
    assert result.dropped_entry_ids == []
    assert result.pdf_path == tmp_path / "3.pdf"
    assert "Wrote the docs" not in result.tex


async def test_drops_whole_entries_once_every_entry_is_down_to_one_bullet(
    tmp_path: Path, template: Path
) -> None:
    master = small_master()
    result = await ensure_fits_one_page(
        master, TailoredResume.from_master(master), template, FakeCompiler(tmp_path, capacity=2)
    )
    assert shape(result.tailored) == [("acme", 1), ("globex", 1)]
    assert result.dropped_entry_ids == ["engine"]
    assert "proj.engine.1" in result.dropped_fact_ids


async def test_gives_up_when_nothing_is_left_to_drop(tmp_path: Path, template: Path) -> None:
    master = small_master()
    with pytest.raises(FitError, match="single bullet"):
        await ensure_fits_one_page(
            master, TailoredResume.from_master(master), template, FakeCompiler(tmp_path, 0)
        )


async def test_gives_up_after_max_drops(tmp_path: Path, template: Path) -> None:
    master = small_master()
    compiler = FakeCompiler(tmp_path, capacity=2)
    with pytest.raises(FitError, match="after dropping 2"):
        await ensure_fits_one_page(
            master, TailoredResume.from_master(master), template, compiler, max_drops=2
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
