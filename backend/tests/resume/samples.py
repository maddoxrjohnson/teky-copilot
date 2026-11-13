from pathlib import Path

import yaml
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


def _project(id: str, name: str, bullets: int, section: str = "Projects") -> dict[str, object]:
    return {
        "id": id,
        "name": name,
        "section": section,
        "bullets": [{"id": f"proj.{id}.{i}", "text": f"{name} bullet {i}"} for i in range(bullets)],
    }


def full_master() -> MasterResume:
    """small_master with every optional section the fit can cut from."""
    return small_master(
        education=[{"school": "Babbage College", "degree": "B.S. Mathematics", "end": "2022"}],
        projects=[
            _project("engine", "Analytical Engine", 1),
            _project("loom", "Jacquard Loom", 2),
            _project("compiler", "Toy Compiler", 2, "Course Projects"),
            _project("shell", "Unix Shell", 1, "Course Projects"),
        ],
        extras={
            "Leadership": [{"id": "lead.1", "text": "President, Chess Club"}],
            "Additional Experience": [
                {"id": "add.1", "text": "Barista, Corner Cafe"},
                {"id": "add.2", "text": "Lifeguard, City Pool"},
            ],
        },
    )


def write_master(path: Path, master: MasterResume) -> Path:
    path.write_text(yaml.safe_dump(master.model_dump(mode="json")), encoding="utf-8")
    return path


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


def text_pdf(lines: list[str], pages: int = 1) -> bytes:
    """A minimal hand-written PDF whose pages show `lines` in Helvetica; no lines, no text."""
    escaped = [line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") for line in lines]
    shown = "".join(f"({line}) Tj 0 -14 Td " for line in escaped)
    stream = f"BT /F1 11 Tf 72 720 Td {shown}ET".encode() if lines else b""
    font = 3 + 2 * pages
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(pages))
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {pages} >>".encode(),
    ]
    for i in range(pages):
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {4 + 2 * i} 0 R "
            f"/Resources << /Font << /F1 {font} 0 R >> >> >>".encode()
        )
        objects.append(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream))
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return bytes(out)
