from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import structlog.testing
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import REPO_ROOT, Settings
from teky.ingest.gmail import GmailAuthError
from teky.ingest.tokens import TokenStoreError
from teky.services.notifications import DispatchReport, batch_window
from teky.services.outreach import TrackReport, tracking
from teky.worker import applications as application_jobs
from teky.worker import base as worker_base
from teky.worker import discovery as discovery_jobs
from teky.worker import notifications as notification_jobs
from teky.worker import outreach as outreach_jobs
from tests.resume.samples import small_master, write_master

pytestmark = pytest.mark.db

GMAIL = object()
NOTIFIER = object()


@pytest.fixture(autouse=True)
def fresh_log(monkeypatch: pytest.MonkeyPatch) -> None:
    # configure_logging caches the worker's logger on first use, which hides it from
    # capture_logs() once another test has set logging up again.
    for jobs in (worker_base, application_jobs, outreach_jobs, discovery_jobs):
        monkeypatch.setattr(jobs, "log", structlog.get_logger())


@pytest.fixture
def ctx(
    settings: Settings, tmp_path: Path, committed: async_sessionmaker[AsyncSession]
) -> dict[str, Any]:
    prefs = tmp_path / "preferences.yaml"
    prefs.write_text("titles: [Analyst]\ntimezone: America/New_York\n")
    master = write_master(tmp_path / "master.yaml", small_master())
    return {
        "settings": settings.model_copy(update={"preferences_path": prefs, "resume_path": master}),
        "sessionmaker": committed,
        "redis": None,
        "llm": "the llm",
    }


class Steps:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.calls: list[str] = []
        self.args: dict[str, tuple[Any, ...]] = {}
        self.kwargs: dict[str, dict[str, Any]] = {}

    def stub(self, target: Any, name: str, result: Any) -> None:
        async def run(*args: Any, **kwargs: Any) -> Any:
            self.calls.append(name)
            self.args[name] = args
            self.kwargs[name] = kwargs
            if isinstance(result, Exception):
                raise result
            return result

        self.monkeypatch.setattr(target, name, run)

    def opens(self, target: Any, name: str, opened: Any) -> None:
        @asynccontextmanager
        async def cm(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            self.calls.append(name)
            if isinstance(opened, Exception):
                raise opened
            yield opened

        self.monkeypatch.setattr(target, name, cm)


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch) -> Steps:
    return Steps(monkeypatch)


def _tracking(steps: Steps) -> None:
    steps.stub(tracking, "recover_stuck_sends", ["a"])
    steps.stub(tracking, "schedule_approved", ["a", "b"])
    steps.stub(tracking, "draft_due_check_ins", ["a", "b", "c"])
    steps.opens(worker_base, "open_gmail", GMAIL)
    steps.stub(
        tracking,
        "track_replies",
        TrackReport(checked=5, replied=["t1"], bounced=["t2", "t3"], failed=["t4"]),
    )
    steps.stub(tracking, "draft_due_follow_ups", ["a", "b", "c", "d"])


BEFORE_GMAIL = ["recover_stuck_sends", "schedule_approved", "draft_due_check_ins", "open_gmail"]


async def test_tracking_reports_what_each_step_did(ctx: dict[str, Any], steps: Steps) -> None:
    _tracking(steps)

    counts = await outreach_jobs.track_outreach(ctx)

    assert counts == {
        "recovered": 1,
        "scheduled": 2,
        "check_ins": 3,
        "checked": 5,
        "replied": 1,
        "bounced": 2,
        "follow_ups": 4,
    }
    assert steps.calls == [*BEFORE_GMAIL, "track_replies", "draft_due_follow_ups"]
    assert steps.args["track_replies"] == (ctx["sessionmaker"], GMAIL)
    assert steps.kwargs["schedule_approved"]["prefs"].titles == ["Analyst"]
    for drafting in ["draft_due_check_ins", "draft_due_follow_ups"]:
        assert steps.args[drafting] == (ctx["sessionmaker"],)
        given = steps.kwargs[drafting]
        assert (given["llm"], given["master"]) == ("the llm", small_master())
        assert given["settings"] is ctx["settings"]
        assert given["prefs"].titles == ["Analyst"]


@pytest.mark.parametrize("error", [GmailAuthError("no token"), TokenStoreError("no key")])
@pytest.mark.parametrize("fails", ["opening", "reading"])
async def test_tracking_without_gmail_stops_before_follow_ups(
    ctx: dict[str, Any], steps: Steps, error: Exception, fails: str
) -> None:
    _tracking(steps)
    if fails == "opening":
        steps.opens(worker_base, "open_gmail", error)
    else:
        steps.stub(tracking, "track_replies", error)

    with structlog.testing.capture_logs() as logs:
        counts = await outreach_jobs.track_outreach(ctx)

    # Follow-ups wait: without the replies read, one could go to someone who already answered.
    assert counts == {"recovered": 1, "scheduled": 2, "check_ins": 3}
    assert steps.calls == BEFORE_GMAIL + (["track_replies"] if fails == "reading" else [])
    assert logs == [
        {"event": "worker.outreach_gmail_unavailable", "log_level": "error", "error": str(error)}
    ]


async def test_tracking_lets_other_errors_through(ctx: dict[str, Any], steps: Steps) -> None:
    _tracking(steps)
    steps.stub(tracking, "track_replies", RuntimeError("boom"))

    with pytest.raises(RuntimeError, match="boom"):
        await outreach_jobs.track_outreach(ctx)

    assert "draft_due_follow_ups" not in steps.calls


def _notifying(steps: Steps, *, due: bool = True, notifier: Any = NOTIFIER) -> None:
    steps.stub(notification_jobs, "has_due", due)
    steps.opens(notification_jobs, "open_notifier", notifier)
    steps.stub(
        notification_jobs.notifications,
        "dispatch_notifications",
        DispatchReport(sent=3, retrying=2, failed=1, emails=4),
    )


async def test_notifications_report_what_was_sent(ctx: dict[str, Any], steps: Steps) -> None:
    settings = ctx["settings"].model_copy(update={"notify_batch_minutes": 7})
    _notifying(steps)

    result = await notification_jobs.dispatch_notifications({**ctx, "settings": settings})

    assert result == {"sent": 3, "retrying": 2, "failed": 1}
    assert steps.calls == ["has_due", "open_notifier", "dispatch_notifications"]
    assert steps.kwargs["has_due"] == {"window": batch_window(settings), "digest_only": False}
    assert batch_window(settings).total_seconds() == 7 * 60
    assert steps.args["dispatch_notifications"] == (ctx["sessionmaker"], NOTIFIER)
    assert steps.kwargs["dispatch_notifications"] == {"settings": settings}


async def test_nothing_due_never_opens_a_notifier(ctx: dict[str, Any], steps: Steps) -> None:
    _notifying(steps, due=False)

    assert await notification_jobs.dispatch_notifications(ctx) == {}
    assert steps.calls == ["has_due"]


async def test_no_way_to_send_leaves_notifications_waiting(
    ctx: dict[str, Any], steps: Steps
) -> None:
    _notifying(steps, notifier=None)

    assert await notification_jobs.dispatch_notifications(ctx) == {}
    assert steps.calls == ["has_due", "open_notifier"]


@pytest.mark.parametrize("queued", [True, False])
async def test_digest_is_scheduled_in_the_users_timezone(
    ctx: dict[str, Any], steps: Steps, queued: bool
) -> None:
    steps.stub(notification_jobs, "schedule_digest", queued)

    assert await notification_jobs.daily_digest(ctx) is queued

    assert steps.args["schedule_digest"] == (ctx["sessionmaker"],)
    assert steps.kwargs["schedule_digest"] == {
        "settings": ctx["settings"],
        "zone": ZoneInfo("America/New_York"),
        "gmail_lapsed": False,
    }


async def test_digest_without_preferences_goes_by_utc(ctx: dict[str, Any], steps: Steps) -> None:
    settings = ctx["settings"].model_copy(update={"preferences_path": REPO_ROOT / "nope.yaml"})
    steps.stub(notification_jobs, "schedule_digest", True)

    assert await notification_jobs.daily_digest({**ctx, "settings": settings}) is True

    assert steps.kwargs["schedule_digest"]["zone"] == ZoneInfo("UTC")


def _confirming(steps: Steps, *, awaiting: bool = True) -> None:
    steps.stub(application_jobs.confirmations, "awaiting_confirmation", awaiting)
    steps.opens(worker_base, "open_gmail", GMAIL)
    steps.stub(application_jobs.confirmations, "confirm_by_email", ["app-1", "app-2"])


async def test_confirming_counts_the_applications_an_email_confirmed(
    ctx: dict[str, Any], steps: Steps
) -> None:
    _confirming(steps)

    assert await application_jobs.confirm_applications(ctx) == 2

    assert steps.calls == ["awaiting_confirmation", "open_gmail", "confirm_by_email"]
    assert steps.args["confirm_by_email"] == (ctx["sessionmaker"], GMAIL)


async def test_nothing_awaiting_confirmation_never_opens_gmail(
    ctx: dict[str, Any], steps: Steps
) -> None:
    _confirming(steps, awaiting=False)

    assert await application_jobs.confirm_applications(ctx) == 0
    assert steps.calls == ["awaiting_confirmation"]


async def test_demo_confirms_nothing(ctx: dict[str, Any], steps: Steps) -> None:
    _confirming(steps)
    demo = ctx["settings"].model_copy(update={"demo": True})

    assert await application_jobs.confirm_applications({**ctx, "settings": demo}) == 0
    assert steps.calls == []


def _open_fails(steps: Steps, error: Exception) -> None:
    steps.opens(worker_base, "open_gmail", error)


def _read_fails(steps: Steps, error: Exception) -> None:
    steps.stub(application_jobs.confirmations, "confirm_by_email", error)


@pytest.mark.parametrize("error", [GmailAuthError("no token"), TokenStoreError("no key")])
@pytest.mark.parametrize("fail", [_open_fails, _read_fails])
async def test_confirming_without_gmail_confirms_nothing(
    ctx: dict[str, Any], steps: Steps, error: Exception, fail: Callable[[Steps, Exception], None]
) -> None:
    _confirming(steps)
    fail(steps, error)

    with structlog.testing.capture_logs() as logs:
        assert await application_jobs.confirm_applications(ctx) == 0

    assert logs == [
        {"event": "worker.confirm_gmail_unavailable", "log_level": "error", "error": str(error)}
    ]
