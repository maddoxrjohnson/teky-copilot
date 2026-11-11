import json

import pytest
from pydantic import ValidationError

from teky.apply.answers import DraftAnswers
from teky.config import REPO_ROOT, Settings
from teky.ingest.gmail import GmailAuthError
from teky.ingest.service import open_gmail
from teky.llm.base import LLMUnavailable
from teky.llm.demo import DemoLLM
from teky.llm.untrusted import untrusted
from teky.network.drafting import JOB_SOURCE, RECIPIENT_SOURCE, Writing
from teky.resume.tailor import JobRequirements
from teky.services.notifications import LogNotifier, open_notifier
from teky.worker import applications as application_jobs
from tests.clients import client_with


def test_demo_forces_dry_run_and_the_fictional_files() -> None:
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None, demo=True, apply_dry_run=False, notify_email="me@real.example"
    )
    assert settings.apply_dry_run
    assert settings.notify_email is None
    assert settings.resume_path == REPO_ROOT / "resume/example.yaml"
    assert settings.profile_path == REPO_ROOT / "profile.example.yaml"
    assert settings.preferences_path == REPO_ROOT / "preferences.example.yaml"


def test_demo_refuses_prod() -> None:
    with pytest.raises(ValidationError, match="prod"):
        Settings(_env_file=None, demo=True, env="prod")  # type: ignore[call-arg]


async def test_demo_never_opens_gmail(settings: Settings) -> None:
    demo = settings.model_copy(update={"demo": True})
    with pytest.raises(GmailAuthError, match="demo"):
        async with open_gmail(None, demo):  # type: ignore[arg-type]
            pass
    async with open_notifier(None, demo) as notifier:  # type: ignore[arg-type]
        assert isinstance(notifier, LogNotifier)


async def test_demo_worker_never_starts_a_browser(settings: Settings) -> None:
    ctx = {"settings": settings.model_copy(update={"demo": True})}
    assert (
        await application_jobs.prepare_application(ctx, "00000000-0000-0000-0000-000000000000")
        is None
    )
    assert (
        await application_jobs.submit_application(ctx, "00000000-0000-0000-0000-000000000000")
        == "demo"
    )


async def test_demo_llm_drafts_outreach_from_the_brief() -> None:
    # Shaped like drafting.request: our part first, then the outside text fenced off.
    content = "\n\n".join(
        [
            json.dumps({"message": "Write a recruiter email.", "candidate": "Jordan Rivera"}),
            untrusted(json.dumps({"name": "Dana Whitfield"}), source=RECIPIENT_SOURCE),
            untrusted(
                json.dumps({"title": "Platform Engineer", "company": "Pinecrest Logistics"}),
                source=JOB_SOURCE,
            ),
        ]
    )
    writing = await DemoLLM().structured(
        system="",
        messages=[{"role": "user", "content": content}],
        schema=Writing,
        model="demo",
    )
    assert writing.body.startswith("Hi Dana,")
    assert "Pinecrest Logistics" in writing.body
    answers = await DemoLLM().structured(system="", messages=[], schema=DraftAnswers, model="demo")
    assert answers.answers == []


async def test_demo_llm_is_unavailable_for_everything_else() -> None:
    with pytest.raises(LLMUnavailable):
        await DemoLLM().structured(system="", messages=[], schema=JobRequirements, model="demo")


@pytest.mark.db
async def test_the_dashboard_learns_it_is_a_demo(settings: Settings) -> None:
    async with client_with(settings.model_copy(update={"demo": True})) as c:
        resp = await c.get("/api/settings")
    assert resp.json()["demo"] is True
    assert resp.json()["apply_dry_run"] is True
