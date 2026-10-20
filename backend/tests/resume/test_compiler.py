import os
from pathlib import Path

import pytest

from teky.resume.compiler import CompileError, Compiler, compile_tex
from teky.resume.pdf import extract_text, page_count
from tests.resume.samples import blank_pdf, fake_tectonic


@pytest.fixture
def succeeding(tmp_path: Path) -> tuple[str, Path]:
    pdf = blank_pdf(tmp_path / "fixture.pdf", 1)
    return fake_tectonic(
        tmp_path, f'echo log > "$outdir/$name.log"\ncp {pdf} "$outdir/$name.pdf"\n'
    )


async def test_compile_tex_runs_untrusted_and_drops_logs_on_success(
    tmp_path: Path, succeeding: tuple[str, Path]
) -> None:
    binary, calls = succeeding
    workdir = tmp_path / "work"
    workdir.mkdir()

    pdf = await compile_tex("\\documentclass{article}", workdir, tectonic_bin=binary)

    assert pdf.startswith(b"%PDF")
    assert (workdir / "resume.tex").read_text() == "\\documentclass{article}"
    assert not (workdir / "resume.log").exists()
    args = calls.read_text().split()
    assert args[:3] == ["-X", "compile", "--untrusted"]
    assert "--keep-logs" in args
    assert "--shell-escape" not in args


async def test_failure_reports_the_tex_error_from_the_log(tmp_path: Path) -> None:
    log = "\n".join([*(f"noise {i}" for i in range(50)), "! Undefined control sequence.", "l.3"])
    binary, _ = fake_tectonic(
        tmp_path, f'cat > "$outdir/$name.log" <<EOF\n{log}\nEOF\necho boom >&2\nexit 1\n'
    )

    with pytest.raises(CompileError) as exc:
        await compile_tex("x", tmp_path, tectonic_bin=binary)

    assert exc.value.log_tail == "! Undefined control sequence.\nl.3"
    assert "exited with 1" in str(exc.value)


async def test_failure_without_a_log_falls_back_to_stderr(tmp_path: Path) -> None:
    binary, _ = fake_tectonic(tmp_path, "echo 'error: bundle unreachable' >&2\nexit 2\n")
    with pytest.raises(CompileError, match="bundle unreachable"):
        await compile_tex("x", tmp_path, tectonic_bin=binary)


async def test_missing_binary(tmp_path: Path) -> None:
    with pytest.raises(CompileError, match="can't run tectonic"):
        await compile_tex("x", tmp_path, tectonic_bin=str(tmp_path / "nope"))


async def test_binary_that_cant_be_executed(tmp_path: Path) -> None:
    binary = tmp_path / "tectonic"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o644)
    with pytest.raises(CompileError, match="Permission denied"):
        await compile_tex("x", tmp_path, tectonic_bin=str(binary))


async def test_glyphs_missing_from_the_font_fail_the_compile(tmp_path: Path) -> None:
    pdf = blank_pdf(tmp_path / "fixture.pdf", 1)
    log = "Missing character: There is no \u2713 (U+2713) in font [lmroman10-regular.otf]/OT:sc!"
    binary, _ = fake_tectonic(
        tmp_path, f'echo "{log}" > "$outdir/$name.log"\ncp {pdf} "$outdir/$name.pdf"\n'
    )
    with pytest.raises(CompileError, match="no glyph for \u2713"):
        await compile_tex("x", tmp_path, tectonic_bin=str(binary))


async def test_cache_reuses_the_pdf_for_identical_tex(
    tmp_path: Path, succeeding: tuple[str, Path]
) -> None:
    binary, calls = succeeding
    compiler = Compiler(tmp_path / "artifacts", tectonic_bin=binary)

    first = await compiler("same")
    second = await compiler("same")
    other = await compiler("different")

    assert first == second != other
    assert first.parent == tmp_path / "artifacts" / "resumes"
    assert len(calls.read_text().splitlines()) == 2
    assert sorted(p.name for p in first.parent.iterdir()) == sorted([first.name, other.name])


async def test_failed_compiles_are_not_cached(tmp_path: Path) -> None:
    binary, calls = fake_tectonic(tmp_path, "exit 1\n")
    compiler = Compiler(tmp_path / "artifacts", tectonic_bin=binary)
    for _ in range(2):
        with pytest.raises(CompileError):
            await compiler("x")
    assert len(calls.read_text().splitlines()) == 2


async def test_timeout_kills_tectonic(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    binary, _ = fake_tectonic(tmp_path, f"echo $$ > {pid_file}\nexec sleep 30\n")
    # Room for a loaded machine to start the shell and write its pid before the timeout.
    compiler = Compiler(tmp_path / "artifacts", tectonic_bin=binary, timeout=3)

    with pytest.raises(CompileError, match="timed out"):
        await compiler("x")

    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


@pytest.mark.tectonic
async def test_real_compile(tmp_path: Path) -> None:
    tex = "\\documentclass{article}\\begin{document}Hello, Tectonic.\\end{document}"
    pdf = await Compiler(tmp_path)(tex)
    assert page_count(pdf) == 1
    assert "Hello, Tectonic." in extract_text(pdf)


@pytest.mark.tectonic
async def test_real_compile_error(tmp_path: Path) -> None:
    tex = "\\documentclass{article}\\begin{document}\\nosuchmacro\\end{document}"
    with pytest.raises(CompileError) as exc:
        await Compiler(tmp_path)(tex)
    assert "Undefined control sequence" in exc.value.log_tail


@pytest.mark.tectonic
async def test_untrusted_mode_blocks_shell_escape(tmp_path: Path) -> None:
    marker = tmp_path / "pwned"
    tex = (
        "\\documentclass{article}\\begin{document}"
        f"\\immediate\\write18{{touch {marker}}}ok\\end{{document}}"
    )
    await Compiler(tmp_path)(tex)
    assert not marker.exists()
