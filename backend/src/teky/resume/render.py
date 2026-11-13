from pathlib import Path

from teky.resume.latex import make_environment
from teky.resume.models import Experience, MasterResume, Project, TailoredResume
from teky.resume.structure import check_tailored


def render(master: MasterResume, tailored: TailoredResume | None, template: Path) -> str:
    tailored = tailored or TailoredResume.from_master(master)
    check_tailored(master, tailored)

    # Tailored order ranks entries for trimming; on the page they stay in master (chronological)
    # order. Headers always come from the master so the LLM can't touch titles or dates.
    bullets = {
        entry.entry_id: [bullet.text for bullet in entry.bullets] for entry in tailored.entries
    }
    experience: list[tuple[Experience, list[str]]] = [
        (job, bullets[job.id]) for job in master.experience if job.id in bullets
    ]
    projects: list[tuple[Project, list[str]]] = [
        (project, bullets[project.id]) for project in master.projects if project.id in bullets
    ]
    skills = [(category, items) for category, items in tailored.skills.items() if items]
    shown = set(tailored.shown_extras(master))
    extras = {
        title: kept
        for title, facts in master.extras.items()
        if (kept := [fact for fact in facts if fact.id in shown])
    }

    env = make_environment(template.parent)
    return env.get_template(template.name).render(
        contact=master.contact,
        education=master.education,
        education_first=master.education_first,
        experience=experience,
        projects=projects,
        skills=skills,
        extras=extras,
    )
