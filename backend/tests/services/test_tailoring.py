import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.profile import load_profile
from teky.config import Settings
from teky.db.models import Application, Job, Notification, ResumeVersion
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import (
    ApplicationChannel,
    DescriptionSource,
    ResumeMode,
    ReviewKind,
    ReviewStatus,
)
from teky.domain.state import InvalidTransition
from teky.llm.base import LLMError
from teky.llm.fake import FakeLLM
from teky.resume.importer import original_pdf
from teky.resume.models import MasterResume, TailoredBullet, TailoredSnapshot, load_master
from teky.resume.pdf import extract_text, missing_bullets
from teky.services import tailoring
from teky.services.applying.target import _target
from teky.services.tailoring import attach_original, tailor_application
from teky.services.workflow import transition_application
from tests.factories import events_for, make_application, make_job, reviews_for
from tests.fakes import FakeQueue
from tests.resume.canned import JOB_DESCRIPTION, MASTER, REWRITES, draft, fake_llm
from tests.resume.samples import blank_pdf, fake_tectonic, tectonic_copying

pytestmark = pytest.mark.db


@dataclass
class Harness:
    db: AsyncSession
    sessions: async_sessionmaker[AsyncSession]
    settings: Settings
    master: MasterResume
    queue: FakeQueue

    async def application(
        self,
        status: ApplicationStatus = ApplicationStatus.MATCHED,
        channel: ApplicationChannel = ApplicationChannel.ATS,
    ) -> Application:
        job = await make_job(self.db, "Backend Engineer, Platform (New Grad)", company="Lumen")
        job.description = JOB_DESCRIPTION
        return await make_application(self.db, job, status, channel=channel)

    def llm(self) -> FakeLLM:
        return fake_llm(draft(self.master))

    async def run(
        self, app: Application, llm: FakeLLM | None = None, **settings: object
    ) -> ResumeVersion | None:
        version = await tailor_application(
            self.sessions,
            app.id,
            llm=llm or self.llm(),
            master=self.master,
            settings=self.settings.model_copy(update=settings),
            queue=self.queue,
        )
        await self.db.refresh(app)
        return version

    def upload(self, data: bytes) -> None:
        path = original_pdf(self.settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    async def attach(self, app: Application, **settings: object) -> ResumeVersion | None:
        version = await attach_original(
            self.sessions,
            app.id,
            settings=self.settings.model_copy(update=settings),
            queue=self.queue,
        )
        await self.db.refresh(app)
        return version

    async def payloads(self, app: Application, kind: str) -> list[dict[str, Any]]:
        return [event.payload for event in await events_for(self.db, app.id) if event.kind == kind]


@pytest.fixture(scope="module")
def master() -> MasterResume:
    return load_master(MASTER)


@pytest.fixture
def harness(db: AsyncSession, settings: Settings, master: MasterResume, tmp_path: Path) -> Harness:
    # Each transaction the service opens becomes a savepoint on the test's rolled-back connection.
    sessions = async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    isolated = settings.model_copy(
        update={
            "artifacts_dir": tmp_path / "artifacts",
            # Its folder holds the uploaded original.pdf, which no test may read for real.
            "resume_path": tmp_path / "resume" / "master.yaml",
        }
    )
    return Harness(db, sessions, isolated, master, FakeQueue())


@pytest.fixture
def one_page(tmp_path: Path) -> str:
    return tectonic_copying(tmp_path, blank_pdf(tmp_path / "one.pdf", 1))


@pytest.fixture
def readable(monkeypatch: pytest.MonkeyPatch, master: MasterResume) -> None:
    # The fake tectonic makes a blank PDF; read it back as if every bullet were on it.
    text = "\n".join([*(fact.text for fact in master.facts.values()), *REWRITES.values()])
    monkeypatch.setattr(tailoring, "extract_text", lambda _: text)


@pytest.mark.tectonic
async def test_tailors_compiles_and_stores_a_verified_resume(
    harness: Harness, artifacts_dir: Path
) -> None:
    app = await harness.application()

    version = await harness.run(app, artifacts_dir=artifacts_dir)

    assert version is not None
    assert app.status is ApplicationStatus.TAILORED
    assert version.verified
    assert version.pdf_path is not None
    pdf = Path(version.pdf_path)
    assert pdf.is_relative_to(artifacts_dir)
    rewrite = TailoredBullet(fact_id="exp.cobalt.1", text=REWRITES["exp.cobalt.1"])
    assert missing_bullets(extract_text(pdf), [rewrite]) == []


@pytest.mark.usefixtures("readable")
async def test_a_tailored_ats_application_waits_for_its_form(
    harness: Harness, one_page: str
) -> None:
    app = await harness.application()

    version = await harness.run(app, tectonic_bin=one_page)

    assert version is not None
    assert app.status is ApplicationStatus.TAILORED
    assert app.resume_version_id == version.id
    stored = await harness.db.get_one(ResumeVersion, version.id)
    assert stored.job_id == app.job_id
    assert stored.verified
    assert stored.tex_source.startswith("\\documentclass")
    assert stored.source_fact_ids[0] == "exp.cobalt.1"
    assert stored.tailored is not None
    snapshot = TailoredSnapshot.model_validate(stored.tailored)
    assert snapshot.resume.source_fact_ids == stored.source_fact_ids
    assert snapshot.resume.job_id == app.job_id
    assert (snapshot.dropped_fact_ids, snapshot.dropped_entry_ids) == ([], [])
    first = snapshot.bullets[0]
    assert (first.entry_id, first.fact_id, first.text) == (
        "cobalt",
        "exp.cobalt.1",
        REWRITES["exp.cobalt.1"],
    )
    assert first.rewritten
    assert first.fact_text == harness.master.facts["exp.cobalt.1"].text
    assert first.fallback_reason is None
    # Review waits for the filled-in form, which is prepared next.
    assert await reviews_for(harness.db, app.id, ReviewStatus.PENDING) == []
    assert harness.queue.jobs == {f"prepare:{app.id}": ("prepare_application", (str(app.id),))}

    [report] = await harness.payloads(app, "resume_tailored")
    assert report["resume_version_id"] == str(version.id)
    assert report["verified"] is True
    assert report["reverted"] == []
    assert report["missing_from_pdf"] == []
    assert sorted(report["rewritten"]) == sorted(f for f in REWRITES if f in stored.source_fact_ids)
    moves = [(e["from"], e["to"]) for e in await harness.payloads(app, "status_changed")]
    assert moves == [("matched", "tailored")]


@pytest.mark.usefixtures("readable")
async def test_a_tailored_copilot_application_goes_straight_to_review(
    harness: Harness, one_page: str
) -> None:
    app = await harness.application(channel=ApplicationChannel.COPILOT)

    assert await harness.run(app, tectonic_bin=one_page) is not None

    assert app.status is ApplicationStatus.PENDING_REVIEW
    [review] = await reviews_for(harness.db, app.id, ReviewStatus.PENDING)
    assert review.kind is ReviewKind.APPLICATION
    assert harness.queue.jobs == {}


@pytest.mark.usefixtures("readable")
async def test_the_snapshot_records_fallbacks_and_cuts(harness: Harness, tmp_path: Path) -> None:
    # Two pages on the first compile, one after that, so the fit cuts the least relevant thing on
    # the page: the leadership extra, and with it the whole section.
    one, two = blank_pdf(tmp_path / "one.pdf", 1), blank_pdf(tmp_path / "two.pdf", 2)
    marker = tmp_path / "compiled-once"
    tectonic, _ = fake_tectonic(
        tmp_path,
        f'if [ -f {marker} ]; then cp {one} "$outdir/$name.pdf"; '
        f'else touch {marker}; cp {two} "$outdir/$name.pdf"; fi\n',
    )
    drafts = [draft(harness.master) for _ in range(3)]
    llm = fake_llm(*drafts, rejected=("exp.cobalt.2",))
    app = await harness.application()

    version = await harness.run(app, llm, tectonic_bin=tectonic)

    assert version is not None
    assert version.tailored is not None
    snapshot = TailoredSnapshot.model_validate(version.tailored)
    assert (snapshot.dropped_fact_ids, snapshot.dropped_entry_ids) == (["extra.acm.1"], [])
    assert snapshot.dropped_sections == ["Leadership"]
    assert snapshot.resume.extras == []
    bullets = {b.fact_id: b for b in snapshot.bullets}
    assert "proj.tinykv.1" in bullets
    reverted = bullets["exp.cobalt.2"]
    assert reverted.text == reverted.fact_text == harness.master.facts["exp.cobalt.2"].text
    assert not reverted.rewritten
    assert reverted.fallback_reason is not None
    assert reverted.fallback_reason.startswith("unsupported: ")
    assert bullets["exp.cobalt.1"].rewritten
    assert bullets["exp.cobalt.1"].fallback_reason is None
    assert not bullets["exp.cobalt.5"].rewritten


@pytest.mark.usefixtures("readable")
async def test_retailoring_takes_the_application_out_of_review_for_a_new_form(
    harness: Harness, one_page: str
) -> None:
    app = await harness.application(ApplicationStatus.TAILORED)
    await transition_application(harness.db, app, ApplicationStatus.PENDING_REVIEW)
    old_resume = app.resume_version_id
    [old_review] = await reviews_for(harness.db, app.id)

    version = await harness.run(app, tectonic_bin=one_page)

    assert version is not None
    assert app.status is ApplicationStatus.TAILORED
    assert app.resume_version_id == version.id != old_resume
    await harness.db.refresh(old_review)
    assert old_review.status is ReviewStatus.DISMISSED
    assert f"prepare:{app.id}" in harness.queue.jobs


@pytest.mark.usefixtures("readable")
async def test_an_application_needing_a_human_can_be_tailored_again(
    harness: Harness, one_page: str
) -> None:
    app = await harness.application()
    flaky = harness.llm()
    flaky.replies["JobRequirements"].appendleft(LLMError("overloaded"))

    assert await harness.run(app, flaky, tectonic_bin=one_page) is None
    assert app.status is ApplicationStatus.NEEDS_HUMAN

    version = await harness.run(app, flaky, tectonic_bin=one_page)

    assert version is not None
    assert app.status is ApplicationStatus.TAILORED
    assert app.failure_reason is None
    assert await reviews_for(harness.db, app.id, ReviewStatus.PENDING) == []


async def test_a_resume_the_ats_cant_read_needs_a_human(harness: Harness, one_page: str) -> None:
    app = await harness.application()

    assert await harness.run(app, tectonic_bin=one_page) is None
    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason is not None
    assert "can't be read back from the PDF" in app.failure_reason
    stored = await harness.db.get_one(ResumeVersion, app.resume_version_id)
    assert not stored.verified
    [review] = await reviews_for(harness.db, app.id, ReviewStatus.PENDING)
    assert review.kind is ReviewKind.NEEDS_HUMAN


async def test_an_unreadable_retailoring_leaves_the_resume_in_review(
    harness: Harness, one_page: str
) -> None:
    app = await harness.application(ApplicationStatus.TAILORED)
    await transition_application(harness.db, app, ApplicationStatus.PENDING_REVIEW)
    old_resume = app.resume_version_id
    [old_review] = await reviews_for(harness.db, app.id)

    assert await harness.run(app, tectonic_bin=one_page) is None
    assert app.status is ApplicationStatus.PENDING_REVIEW
    assert app.resume_version_id == old_resume
    [report] = await harness.payloads(app, "resume_tailored")
    assert report["verified"] is False
    assert report["resume_version_id"] != str(old_resume)
    [failed] = await harness.payloads(app, "tailoring_failed")
    assert "can't be read back" in failed["reason"]
    pending = await reviews_for(harness.db, app.id, ReviewStatus.PENDING)
    assert [review.id for review in pending] == [old_review.id]


async def test_a_compile_error_needs_a_human(harness: Harness, tmp_path: Path) -> None:
    tectonic, _ = fake_tectonic(
        tmp_path, 'printf "! Undefined control sequence.\\nl.3\\n" > "$outdir/$name.log"\nexit 1\n'
    )
    app = await harness.application()

    assert await harness.run(app, tectonic_bin=tectonic) is None
    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == "the tailored resume did not compile: tectonic exited with 1"
    assert app.resume_version_id is None
    [failed] = await harness.payloads(app, "tailoring_failed")
    assert "Undefined control sequence" in failed["log_tail"]


async def test_a_resume_that_never_fits_needs_a_human(harness: Harness, tmp_path: Path) -> None:
    tectonic = tectonic_copying(tmp_path, blank_pdf(tmp_path / "two.pdf", 2))
    app = await harness.application()

    assert await harness.run(app, tectonic_bin=tectonic) is None
    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason is not None
    assert app.failure_reason.startswith("the tailored resume does not fit on one page")
    assert await harness.payloads(app, "resume_tailored") == []


async def test_an_llm_failure_needs_a_human(harness: Harness) -> None:
    app = await harness.application()
    llm = FakeLLM({"JobRequirements": [LLMError("claude-haiku-5-5 request failed: overloaded")]})

    assert await harness.run(app, llm) is None
    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == "tailoring failed: claude-haiku-5-5 request failed: overloaded"


async def test_an_unexpected_error_is_recorded_and_needs_a_human(
    monkeypatch: pytest.MonkeyPatch, harness: Harness
) -> None:
    async def disk_full(*_: object, **__: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(tailoring, "ensure_fits_one_page", disk_full)
    app = await harness.application()

    assert await harness.run(app) is None
    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == "tailoring crashed: OSError: disk full"
    assert len(await harness.payloads(app, "tailoring_failed")) == 1


async def test_tailoring_past_the_deadline_needs_a_human(
    monkeypatch: pytest.MonkeyPatch, harness: Harness
) -> None:
    async def slow(*_: object, **__: object) -> None:
        await asyncio.sleep(10)

    monkeypatch.setattr(tailoring, "ensure_fits_one_page", slow)
    app = await harness.application()

    assert await harness.run(app, tailor_deadline=0.1) is None
    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == "tailoring took longer than 0.1s"


@pytest.mark.usefixtures("readable")
async def test_a_decision_made_while_tailoring_wins(
    monkeypatch: pytest.MonkeyPatch, harness: Harness, one_page: str
) -> None:
    app = await harness.application()
    fit = tailoring.ensure_fits_one_page

    async def rejected_meanwhile(*args: Any, **kwargs: Any) -> Any:
        async with harness.sessions() as session, session.begin():
            other = await session.get_one(Application, app.id)
            other.status = ApplicationStatus.REJECTED
        return await fit(*args, **kwargs)

    monkeypatch.setattr(tailoring, "ensure_fits_one_page", rejected_meanwhile)

    assert await harness.run(app, tectonic_bin=one_page) is None
    assert app.status is ApplicationStatus.REJECTED
    assert app.resume_version_id is None
    [failed] = await harness.payloads(app, "tailoring_failed")
    assert failed["reason"] == "the application moved to rejected while tailoring"


async def test_a_job_without_a_description_goes_back_to_waiting_for_one(
    harness: Harness,
) -> None:
    job = await make_job(harness.db, fit_score=0.8)
    app = await make_application(harness.db, job, ApplicationStatus.MATCHED)
    llm = FakeLLM()

    assert await harness.run(app, llm) is None
    # Not the user's problem to solve now, so no needs_human, no review and no email.
    assert app.status is ApplicationStatus.WITHDRAWN
    assert llm.calls == []
    assert await reviews_for(harness.db, app.id) == []
    assert await harness.db.scalar(select(func.count()).select_from(Notification)) == 0
    await harness.db.refresh(job)
    assert job.fit_provisional
    [event] = [e for e in await events_for(harness.db, job.id) if e.kind == "needs_description"]
    assert event.payload["application_id"] == str(app.id)


async def test_a_snippet_job_waits_for_a_description(harness: Harness) -> None:
    app = await harness.application()
    job = await harness.db.get_one(Job, app.job_id)
    job.description_source, job.fit_score = DescriptionSource.SNIPPET, 0.8
    await harness.db.flush()
    llm = FakeLLM()

    assert await harness.run(app, llm) is None
    assert app.status is ApplicationStatus.WITHDRAWN
    assert llm.calls == []
    await harness.db.refresh(job)
    assert job.fit_provisional


@pytest.mark.parametrize(
    "status", [ApplicationStatus.DISCOVERED, ApplicationStatus.TAILORED, ApplicationStatus.APPROVED]
)
async def test_only_tailorable_applications_are_tailored(
    harness: Harness, status: ApplicationStatus
) -> None:
    app = await harness.application(status)
    llm = FakeLLM()

    with pytest.raises(InvalidTransition):
        await harness.run(app, llm)
    assert llm.calls == []


# Approved by the user while its resume was still compiling, or already being submitted.
@pytest.mark.parametrize("meanwhile", [ApplicationStatus.APPROVED, ApplicationStatus.SUBMITTING])
async def test_failing_to_tailor_leaves_an_approval_in_place(
    monkeypatch: pytest.MonkeyPatch, harness: Harness, meanwhile: ApplicationStatus
) -> None:
    app = await harness.application()

    async def moved_meanwhile(*_: object, **__: object) -> None:
        async with harness.sessions() as session, session.begin():
            (await session.get_one(Application, app.id)).status = meanwhile
        raise OSError("disk full")

    monkeypatch.setattr(tailoring, "ensure_fits_one_page", moved_meanwhile)

    assert await harness.run(app) is None
    assert app.status is meanwhile
    assert len(await harness.payloads(app, "tailoring_failed")) == 1


async def test_failing_to_retailor_leaves_the_review_in_place(harness: Harness) -> None:
    app = await harness.application(ApplicationStatus.PENDING_REVIEW)
    llm = FakeLLM({"JobRequirements": [LLMError("overloaded")]})

    assert await harness.run(app, llm) is None
    assert app.status is ApplicationStatus.PENDING_REVIEW
    assert len(await harness.payloads(app, "tailoring_failed")) == 1


UPLOADED = b"%PDF-1.7\nJordan Rivera's resume, as uploaded\n%%EOF\n"


async def test_as_is_attaches_the_uploaded_pdf_unchanged(harness: Harness) -> None:
    harness.upload(UPLOADED)
    app = await harness.application()

    version = await harness.attach(app)

    assert version is not None
    assert app.status is ApplicationStatus.TAILORED
    assert app.resume_version_id == version.id
    stored = await harness.db.get_one(ResumeVersion, version.id)
    assert (stored.original, stored.verified, stored.tailored) == (True, True, None)
    assert (stored.tex_source, stored.source_fact_ids, stored.job_id) == ("", [], app.job_id)
    assert stored.pdf_path is not None
    assert await asyncio.to_thread(Path(stored.pdf_path).read_bytes) == UPLOADED
    assert Path(stored.pdf_path).is_relative_to(harness.settings.artifacts_dir)
    assert await harness.payloads(app, "resume_attached") == [
        {"resume_version_id": str(version.id), "original": True}
    ]
    assert harness.queue.jobs == {f"prepare:{app.id}": ("prepare_application", (str(app.id),))}


async def test_as_is_sends_a_copilot_application_straight_to_review(harness: Harness) -> None:
    harness.upload(UPLOADED)
    app = await harness.application(channel=ApplicationChannel.COPILOT)

    assert await harness.attach(app) is not None
    assert app.status is ApplicationStatus.PENDING_REVIEW
    assert harness.queue.jobs == {}


async def test_as_is_replaces_a_tailored_resume_in_review(harness: Harness) -> None:
    harness.upload(UPLOADED)
    app = await harness.application(ApplicationStatus.PENDING_REVIEW)
    tailored = app.resume_version_id

    version = await harness.attach(app)

    assert version is not None
    assert app.resume_version_id not in (None, tailored)
    assert app.status is ApplicationStatus.TAILORED
    assert f"prepare:{app.id}" in harness.queue.jobs


async def test_a_new_upload_leaves_earlier_attachments_alone(harness: Harness) -> None:
    harness.upload(UPLOADED)
    first = await harness.attach(await harness.application())
    again = await harness.attach(await harness.application())
    harness.upload(b"%PDF-1.7\na newer resume\n%%EOF\n")
    later = await harness.attach(await harness.application())

    assert first is not None
    assert again is not None
    assert later is not None
    assert first.pdf_path == again.pdf_path != later.pdf_path
    assert first.pdf_path is not None
    assert await asyncio.to_thread(Path(first.pdf_path).read_bytes) == UPLOADED


async def test_without_an_upload_as_is_waits(harness: Harness) -> None:
    app = await harness.application()

    assert await harness.attach(app) is None
    # Nothing to fix on the application itself, so no needs_human; uploading lets it go on.
    assert app.status is ApplicationStatus.MATCHED
    assert app.resume_version_id is None
    assert await harness.payloads(app, "tailoring_skipped") == [
        {"reason": "no resume uploaded yet: upload one in Settings"}
    ]
    assert await reviews_for(harness.db, app.id) == []
    assert harness.queue.jobs == {}


@pytest.mark.parametrize("status", [ApplicationStatus.TAILORED, ApplicationStatus.APPROVED])
async def test_as_is_only_changes_tailorable_applications(
    harness: Harness, status: ApplicationStatus
) -> None:
    harness.upload(UPLOADED)
    app = await harness.application(status)

    with pytest.raises(InvalidTransition):
        await harness.attach(app)


async def test_waiting_for_an_upload_is_recorded_once(harness: Harness) -> None:
    app = await harness.application()

    for _ in range(3):
        assert await harness.attach(app) is None

    assert len(await harness.payloads(app, "tailoring_skipped")) == 1


async def test_the_demo_never_attaches_the_real_upload(harness: Harness) -> None:
    # The demo's resume folder is the real one, which may hold someone's upload.
    harness.upload(UPLOADED)
    app = await harness.application()

    assert await harness.attach(app, demo=True) is None
    assert app.resume_version_id is None
    assert len(await harness.payloads(app, "tailoring_skipped")) == 1
    assert not (harness.settings.artifacts_dir / "resumes").exists()


@pytest.mark.usefixtures("readable")
async def test_switching_to_as_is_while_tailoring_attaches_the_upload(
    monkeypatch: pytest.MonkeyPatch, harness: Harness, one_page: str
) -> None:
    harness.upload(UPLOADED)
    app = await harness.application()
    tailor = tailoring._tailor

    async def switched_meanwhile(*args: Any, **kwargs: Any) -> Any:
        async with harness.sessions() as session, session.begin():
            (await session.get_one(Application, app.id)).resume_mode = ResumeMode.AS_IS
        return await tailor(*args, **kwargs)

    monkeypatch.setattr(tailoring, "_tailor", switched_meanwhile)

    version = await harness.run(app, tectonic_bin=one_page)

    assert version is not None
    assert version.original
    assert app.resume_version_id == version.id
    assert app.status is ApplicationStatus.TAILORED
    assert await harness.payloads(app, "resume_tailored") == []
    assert f"prepare:{app.id}" in harness.queue.jobs


async def test_an_attached_upload_goes_to_the_form_under_the_users_name(harness: Harness) -> None:
    harness.upload(UPLOADED)
    app = await harness.application()
    assert await harness.attach(app) is not None

    target = await _target(harness.db, app, harness.settings)

    resume = target.documents.resume
    assert resume is not None
    assert resume.name == f"{load_profile(harness.settings.profile_path).full_name} Resume.pdf"
    assert await asyncio.to_thread(resume.read_bytes) == UPLOADED
