import asyncio
import re
import tempfile
from pathlib import Path

from teky.apply.answers.llm import ESSAY_MAX_CONFIDENCE
from teky.apply.sheet import Answer, Documents, FileRef, Unanswered
from teky.resume.compiler import CompileError, compile_tex
from teky.resume.latex import latex_escape

# The one draft a job gets: its text, kept even if the uploaded file is later removed.
SIDECAR = "cover-letter.txt"

_PREAMBLE = (
    "\\documentclass[11pt]{article}\n"
    "\\usepackage[margin=1in]{geometry}\n"
    "\\setlength{\\parindent}{0pt}\n"
    "\\setlength{\\parskip}{1em}\n"
    "\\pagestyle{empty}\n"
    "\\begin{document}\n"
)


def _paragraphs(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]


def _save(target: Path, data: bytes | str) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        target.write_text(data, encoding="utf-8")
    else:
        target.write_bytes(data)
    return target


def _stem(name: str) -> str:
    return re.sub(r"[^\w .-]", "", name).strip() or "Candidate"


def _plain(text: str) -> str:
    return "\n\n".join(_paragraphs(text)) + "\n"


async def write_cover_letter(
    text: str,
    drafts_dir: Path,
    name: str,
    *,
    tectonic_bin: str = "tectonic",
    tectonic_timeout: float = 180.0,
) -> Path:
    """The letter as a PDF named for the candidate. If it can't be compiled to one (a glyph
    tectonic lacks, an error, or the timeout), it is saved as plain text instead."""
    stem = _stem(name)
    body = "\n\n".join(latex_escape(p) for p in _paragraphs(text))
    try:
        with tempfile.TemporaryDirectory(prefix="teky-tex-") as workdir:
            async with asyncio.timeout(tectonic_timeout):
                pdf = await compile_tex(
                    f"{_PREAMBLE}{body}\n\\end{{document}}\n",
                    Path(workdir),
                    tectonic_bin=tectonic_bin,
                )
    except (CompileError, TimeoutError):
        return await asyncio.to_thread(_save, drafts_dir / f"{stem} Cover Letter.txt", _plain(text))
    return await asyncio.to_thread(_save, drafts_dir / f"{stem} Cover Letter.pdf", pdf)


def _upload_for(drafts_dir: Path, name: str) -> Path | None:
    stem = _stem(name)
    for suffix in (".pdf", ".txt"):
        path = drafts_dir / f"{stem} Cover Letter{suffix}"
        if path.is_file():
            return path
    return None


async def letter_answer(
    drafted: Answer | Unanswered, documents: Documents, drafts_dir: Path, name: str
) -> Answer | Unanswered:
    """The model's drafted text, saved as the file the form asks for. The text also goes beside
    it, which is what marks this job's one letter as drafted (the file may be removed later)."""
    if isinstance(drafted, Unanswered) or not isinstance(drafted.value, str):
        return drafted
    path = await write_cover_letter(
        drafted.value,
        drafts_dir,
        name,
        tectonic_bin=documents.tectonic_bin,
        tectonic_timeout=documents.tectonic_timeout,
    )
    await asyncio.to_thread(_save, drafts_dir / SIDECAR, drafted.value)
    ref = FileRef(kind="cover_letter", path=path, text=drafted.value)
    return drafted.model_copy(update={"value": ref})


async def earlier_letter(field_key: str, drafts_dir: Path, name: str) -> Answer | Unanswered | None:
    """What this job's earlier draft left: the same letter again, or a stop if it was removed.
    None when no letter was drafted yet."""

    def read() -> tuple[str, Path | None] | None:
        sidecar = drafts_dir / SIDECAR
        if not sidecar.is_file():
            return None
        return sidecar.read_text(encoding="utf-8"), _upload_for(drafts_dir, name)

    found = await asyncio.to_thread(read)
    if found is None:
        return None
    text, upload = found
    if upload is None:
        return Unanswered(
            field_key=field_key,
            reason="you removed the cover letter Teky drafted; attach your own",
        )
    return Answer(
        field_key=field_key,
        value=FileRef(kind="cover_letter", path=upload, text=text),
        source="llm",
        confidence=ESSAY_MAX_CONFIDENCE,
        rationale="the cover letter Teky drafted for this job earlier",
    )
