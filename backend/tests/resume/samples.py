from pathlib import Path

from pypdf import PdfWriter

from teky.resume.models import MasterResume


def small_master(**overrides: object) -> MasterResume:
    data: dict[str, object] = {
        "contact": {"name": "Ada Lovelace", "email": "ada@example.com"},
        "experience": [
            {
                "id": "acme",
                "org": "Acme",
                "role": "Engineer",
                "start": "2024",
                "end": "2025",
                "bullets": [
                    {"id": "exp.acme.1", "text": "Shipped the widget"},
                    {"id": "exp.acme.2", "text": "Fixed the gadget"},
                    {"id": "exp.acme.3", "text": "Wrote the docs"},
                ],
            },
            {
                "id": "globex",
                "org": "Globex",
                "role": "Intern",
                "start": "2023",
                "end": "2023",
                "bullets": [
                    {"id": "exp.globex.1", "text": "Answered the phones"},
                    {"id": "exp.globex.2", "text": "Sorted the mail"},
                ],
            },
        ],
        "projects": [
            {
                "id": "engine",
                "name": "Analytical Engine",
                "tech": ["Brass"],
                "bullets": [{"id": "proj.engine.1", "text": "Computed Bernoulli numbers"}],
            }
        ],
        "skills": {"Languages": ["Python", "Go", "Rust"], "Tools": ["Git", "Docker"]},
    }
    data.update(overrides)
    return MasterResume.model_validate(data)


def blank_pdf(path: Path, pages: int) -> Path:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=612, height=792)
    writer.write(path)
    return path


_PARSE_ARGS = """\
#!/usr/bin/env bash
echo "$@" >> {calls}
while [ $# -gt 1 ]; do
  [ "$1" = --outdir ] && outdir=$2
  shift
done
name=$(basename "$1" .tex)
"""


def fake_tectonic(tmp_path: Path, body: str) -> tuple[str, Path]:
    """Runs `body` with $outdir and $name set; returns the script and the file logging its calls."""
    calls = tmp_path / "calls"
    calls.touch()
    script = tmp_path / "tectonic"
    script.write_text(_PARSE_ARGS.format(calls=calls) + body)
    script.chmod(0o755)
    return str(script), calls


def tectonic_copying(tmp_path: Path, pdf: Path) -> str:
    return fake_tectonic(tmp_path, f'cp {pdf} "$outdir/$name.pdf"\n')[0]
