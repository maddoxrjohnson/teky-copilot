from pathlib import Path

import pytest
from pypdf import PdfReader

from teky.resume.compiler import CompileError, Compiler
from teky.resume.models import (
    MasterResume,
    TailoredBullet,
    TailoredEntry,
    TailoredResume,
    load_master,
)
from teky.resume.pdf import extract_text, missing_bullets
from teky.resume.render import render
from teky.resume.structure import TailoringError
from teky.resume.tailor import to_tailored
from tests.resume.canned import EXPERIENCED, FIXTURES, draft
from tests.resume.conftest import JAKE_TEMPLATE
from tests.resume.samples import full_master, small_master


def bullets(entry_id: str, *pairs: tuple[str, str]) -> TailoredEntry:
    return TailoredEntry(
        entry_id=entry_id, bullets=[TailoredBullet(fact_id=f, text=t) for f, t in pairs]
    )


# Captured before resumes could put Experience first: the student layout must not move a byte.
@pytest.mark.parametrize("name", ["default", "jake"])
@pytest.mark.parametrize("tailored", [False, True])
def test_the_student_resume_renders_as_it_always_has(
    master: MasterResume, template: Path, name: str, tailored: bool
) -> None:
    tailoring = to_tailored(master, draft(master), None) if tailored else None
    golden = FIXTURES / "resume_golden" / f"{name}{'-tailored' if tailored else ''}.tex"

    tex = render(master, tailoring, template.with_name(f"{name}.tex.j2"))

    assert tex == golden.read_text()


@pytest.mark.parametrize("name", ["default.tex.j2", "jake.tex.j2"])
def test_a_forms_only_school_start_is_never_printed(
    master: MasterResume, template: Path, name: str
) -> None:
    undated = master.education[0].model_copy(update={"start": None})
    without = master.model_copy(update={"education": [undated, *master.education[1:]]})
    form_only = undated.model_copy(update={"form_start": "Sep 2019"})
    with_form = master.model_copy(update={"education": [form_only, *master.education[1:]]})

    tex = render(with_form, None, template.with_name(name))

    assert "Sep 2019" not in tex
    assert tex == render(without, None, template.with_name(name))


@pytest.mark.parametrize("name", ["default.tex.j2", "jake.tex.j2"])
def test_experience_can_come_before_education(template: Path, name: str) -> None:
    master = load_master(EXPERIENCED / "master.yaml")
    assert not master.education_first

    tex = render(master, None, template.with_name(name))
    first = render(
        master.model_copy(update={"education_first": True}), None, template.with_name(name)
    )

    assert tex.count("\\section{Education}") == tex.count("\\section{Experience}") == 1
    assert tex.index("\\section{Experience}") < tex.index("\\section{Education}")
    assert tex.index("\\section{Education}") < tex.index("Skills}")
    assert first.index("\\section{Education}") < first.index("\\section{Experience}")
    assert sorted(filter(str.strip, tex.splitlines())) == sorted(
        filter(str.strip, first.splitlines())
    )


def test_untailored_render_includes_every_fact(master: MasterResume, template: Path) -> None:
    tex = render(master, None, template)

    assert tex.startswith("\\documentclass")
    assert tex.rstrip().endswith("\\end{document}")
    for job in master.experience:
        assert f"\\entry{{{job.org}}}" in tex
    for fact in master.facts.values():
        assert fact.text.split()[0] in tex
    assert "by 70\\%" in tex


def test_tailored_render_uses_selected_bullets_only(template: Path) -> None:
    master = small_master()
    tailored = TailoredResume(
        entries=[
            bullets("engine", ("proj.engine.1", "Computed Bernoulli numbers on brass gears")),
            bullets(
                "acme",
                ("exp.acme.3", "Wrote the docs & tutorials"),
                ("exp.acme.1", "Shipped the widget"),
            ),
        ],
        skills={"Tools": ["Docker"], "Languages": ["Rust", "Python"]},
    )
    tex = render(master, tailored, template)

    assert "Globex" not in tex
    assert "Fixed the gadget" not in tex
    assert "Wrote the docs \\& tutorials" in tex
    assert "on brass gears" in tex
    # Bullets keep their ranked order; entries keep the master's order on the page.
    assert tex.index("Wrote the docs") < tex.index("Shipped the widget")
    assert tex.index("\\entry{Acme}") < tex.index("Analytical Engine")
    assert tex.index("\\textbf{Tools:} Docker") < tex.index("\\textbf{Languages:} Rust, Python")
    assert "Go" not in tex.split("\\section{Skills}")[1]


def test_headers_come_from_the_master(template: Path) -> None:
    master = small_master()
    tailored = TailoredResume(
        entries=[bullets("acme", ("exp.acme.1", "Shipped it"))], skills=master.skills
    )
    tex = render(master, tailored, template)
    assert "\\entry{Acme}{}{Engineer}{2024 -- 2025}" in tex


def test_empty_skill_categories_are_left_out(template: Path) -> None:
    master = small_master()
    tailored = TailoredResume(
        entries=[bullets("acme", ("exp.acme.1", "Shipped it"))],
        skills={"Languages": [], "Tools": ["Git"]},
    )
    tex = render(master, tailored, template)
    assert "Languages" not in tex


def test_invalid_tailoring_is_refused(template: Path) -> None:
    tailored = TailoredResume(
        entries=[bullets("acme", ("exp.globex.1", "Invented a whole new job"))], skills={}
    )
    with pytest.raises(TailoringError):
        render(small_master(), tailored, template)


def test_contact_fields_are_escaped(template: Path) -> None:
    master = small_master(
        contact={
            "name": "Ana_Maria O'Neil",
            "email": "ana@example.com",
            "links": [{"label": "site", "url": "https://example.com/#me"}],
        }
    )
    tex = render(master, None, template)
    assert "Ana\\_Maria O'Neil" in tex
    assert "\\href{https://example.com/\\#me}{site}" in tex


def test_projects_go_under_their_own_sections_with_dates(template: Path) -> None:
    master = small_master(
        projects=[
            {
                "id": "engine",
                "name": "Analytical Engine",
                "end": "1843",
                "bullets": [{"id": "proj.engine.1", "text": "Computed Bernoulli numbers"}],
            },
            {
                "id": "loom",
                "name": "Jacquard Loom",
                "section": "Course Projects",
                "start": "1801",
                "end": "Present",
                "bullets": [{"id": "proj.loom.1", "text": "Wove punched cards"}],
            },
        ]
    )
    for tex in (render(master, None, template), render(master, None, JAKE_TEMPLATE)):
        assert tex.count("\\section{Projects}") == tex.count("\\section{Course Projects}") == 1
        assert tex.index("Analytical Engine") < tex.index("{Course Projects}")
        assert tex.index("{Course Projects}") < tex.index("Jacquard Loom")
        assert "1801 -- Present" in tex
        assert "1843" in tex


@pytest.mark.parametrize("name", ["default.tex.j2", "jake.tex.j2"])
def test_only_the_chosen_extras_show_in_master_order(template: Path, name: str) -> None:
    master = full_master()
    tailored = TailoredResume.from_master(master).model_copy(update={"extras": ["add.2", "add.1"]})

    tex = render(master, tailored, template.with_name(name))

    assert "Leadership" not in tex
    assert "Chess Club" not in tex
    assert tex.index("Barista") < tex.index("Lifeguard")


def test_unknown_extras_are_refused(template: Path) -> None:
    master = full_master()
    tailored = TailoredResume.from_master(master).model_copy(update={"extras": ["exp.acme.1"]})

    with pytest.raises(TailoringError, match="not an extras item"):
        render(master, tailored, template)


def test_code_spans_render_monospace(template: Path) -> None:
    master = small_master(
        projects=[
            {
                "id": "shell",
                "name": "Shell",
                "bullets": [{"id": "proj.shell.1", "text": "Reaped jobs with `posix_spawn`"}],
            }
        ]
    )

    tex = render(master, None, template)

    assert "Reaped jobs with \\texttt{posix\\_spawn}" in tex


def test_the_jake_template_bolds_each_extra_up_to_its_first_comma(master: MasterResume) -> None:
    tex = render(master, None, JAKE_TEMPLATE)

    assert "\\textbf{Vice President}{, NSU ACM chapter: organized" in tex
    for job in master.experience:
        assert f"{{{job.role}}}{{{job.start} -- {job.end}}}" in tex
    for fact in master.facts.values():
        assert fact.text.split()[0] in tex


@pytest.mark.tectonic
@pytest.mark.parametrize("name", ["default.tex.j2", "jake.tex.j2"])
async def test_special_characters_survive_a_real_compile(
    tmp_path: Path, template: Path, name: str
) -> None:
    template = template.with_name(name)
    nasty = [
        "R&D at 100% of $5 for C# and snake_case {braces}",
        "Paths like ~/bin and C:\\Users, x^2, a<b>c, a|b and `backticks`",
        "Code spans like `posix_spawn`, `a&b%c` and a lone ` backtick",
        "\u201cQuoted\u201d \u2018text\u2019 \u2014 2020\u20132024\u2026 caf\u00e9 na\u00efve",
        "\\textbf{not bold} \\input{/etc/passwd} %not a comment",
    ]
    master = small_master(
        projects=[
            {
                "id": "nasty",
                "name": "Nasty & Co",
                "link": {"label": "50% off", "url": "https://example.com/a b?x=1&y=2#frag"},
                "bullets": [{"id": f"proj.nasty.{i}", "text": t} for i, t in enumerate(nasty)],
            }
        ]
    )
    tailored = TailoredResume.from_master(master)
    pdf = await Compiler(tmp_path)(render(master, tailored, template))

    text = extract_text(pdf)
    assert missing_bullets(text, tailored.bullets) == []
    assert "\\textbf{not bold}" in text
    assert "passwd" in text
    links = [annot.get_object()["/A"]["/URI"] for annot in PdfReader(pdf).pages[0]["/Annots"]]
    assert "https://example.com/a%20b?x=1&y=2#frag" in links


@pytest.mark.tectonic
async def test_control_characters_and_blank_lines_still_compile(
    tmp_path: Path, template: Path
) -> None:
    master = small_master(
        contact={
            "name": "Ada\n\nLovelace",
            "email": "ada@example.com",
            "links": [{"label": "git\n\nhub", "url": "https://example.com"}],
        },
        experience=[
            {
                "id": "acme",
                "org": "Acme\n\nCorp",
                "role": "Engineer\r\n\r\nII",
                "start": "2024",
                "bullets": [
                    {"id": "exp.acme.1", "text": "Shipped\x00 the\x07 widget\x0b\x0c\x1b\x7f"},
                    {"id": "exp.acme.2", "text": "Fixed the gadget\n\nin one paragraph"},
                ],
            }
        ],
    )
    tailored = TailoredResume.from_master(master)

    pdf = await Compiler(tmp_path)(render(master, tailored, template))

    text = extract_text(pdf)
    assert missing_bullets(text, tailored.bullets) == []
    assert "Acme Corp" in text


@pytest.mark.tectonic
async def test_math_symbols_render_and_missing_glyphs_fail(tmp_path: Path, template: Path) -> None:
    def with_bullet(text: str) -> str:
        master = small_master(projects=[], experience=[_one_job(text)])
        return render(master, None, template)

    pdf = await Compiler(tmp_path)(with_bullet("Kept ≥99.9% uptime at ≤2 ms → fast"))
    assert "99.9%" in extract_text(pdf)

    with pytest.raises(CompileError, match="no glyph for ✓"):
        await Compiler(tmp_path)(with_bullet("Shipped it ✓"))


def _one_job(text: str) -> dict[str, object]:
    return {
        "id": "acme",
        "org": "Acme",
        "role": "Engineer",
        "start": "2024",
        "bullets": [{"id": "exp.acme.1", "text": text}],
    }
