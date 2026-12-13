import json
import os
import shutil
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.profile import load_profile
from teky.config import Settings
from teky.db.models import AtsAccount, QuestionMeaning
from teky.domain.enums import AtsProvider, MeaningDecider
from teky.ingest.tokens import TokenCipher
from teky.preferences import load_preferences
from teky.services import harness_sync
from teky.services.harness_sync import STATE_FILE, HarnessSyncError
from teky.storage.yaml_files import UnsavableText

pytestmark = pytest.mark.db

NOW = datetime.now(UTC)
ANSWERS = [{"patterns": ["Are you willing to relocate?"], "answer": "Yes", "kind": "choice"}]
GROUP = uuid.UUID("00000000-0000-4000-8000-000000000001")
SETTINGS = {
    "salary_expectation": {"min": 52000, "max": 58000, "currency": "USD"},
    "willing_to_relocate": False,
    "earliest_start": "2027-03-01",
    "ask_each_time": ["Why do you want to work here?"],
}
PREFS = {"tick_terms_boxes": True, "fill_essay_drafts": True, "travel_ok": False}


def meaning(wording: str, decided_by: str = "exact", **kw: Any) -> dict[str, Any]:
    return {
        "wording": wording,
        "group_id": str(GROUP),
        "decided_by": decided_by,
        "model": None,
        "prompt_version": None,
        "created_at": (NOW - timedelta(days=3)).isoformat(),
        "updated_at": (NOW - timedelta(days=3)).isoformat(),
    } | kw


class Hosted:
    """The hosted Teky's /api/harness routes, with the same rule for an incoming account."""

    def __init__(self) -> None:
        self.accounts: dict[str, dict[str, Any]] = {}
        self.answers: list[dict[str, Any]] = list(ANSWERS)
        self.profile_answers: dict[str, Any] = (
            {"answer_bank": list(ANSWERS)}
            | SETTINGS
            | {"preferences": dict(PREFS), "meanings": [meaning("are you willing to relocate")]}
        )
        # An older hosted Teky, from before /profile-answers.
        self.old = False
        self.posted: list[dict[str, Any]] = []
        self.asked: list[str] = []
        self.refuse = False

    def add(self, tenant: str, password: str, *, verified: datetime | None = None) -> None:
        self.accounts[tenant] = {
            "tenant": tenant,
            "provider": "workday",
            "email": "maddox@example.com",
            "password": password,
            "verified_at": verified.isoformat() if verified else None,
            "last_used_at": None,
            "created_at": (NOW - timedelta(days=2)).isoformat(),
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.refuse or request.headers.get("CF-Access-Client-Secret") != "harness-secret":
            return httpx.Response(302, headers={"Location": "https://example.com/login"})
        assert request.headers["CF-Access-Client-Id"] == "harness-id"
        path = request.url.path
        self.asked.append(path)
        if request.method == "GET" and path == "/api/harness/accounts":
            return httpx.Response(200, json=list(self.accounts.values()))
        if request.method == "GET" and path == "/api/harness/answers":
            return httpx.Response(200, json=self.answers)
        if request.method == "GET" and path == "/api/harness/profile-answers" and not self.old:
            return httpx.Response(200, json=self.profile_answers)
        if request.method == "POST" and path == "/api/harness/accounts":
            body = json.loads(request.content)
            self.posted.append(body)
            held = self.accounts.get(body["tenant"])
            if held is None:
                self.accounts[body["tenant"]] = body
                result, kept = "created", body
            elif (held["email"], held["password"]) == (body["email"], body["password"]):
                result, kept = "kept", held
            else:
                result, kept = "conflict", held
            state = {k: v for k, v in kept.items() if k != "password"}
            return httpx.Response(200, json={"result": result, "account": state})
        return httpx.Response(404)


@pytest.fixture
def hosted() -> Hosted:
    return Hosted()


@pytest.fixture
def harness(settings: Settings, tmp_path: Path) -> Settings:
    profile = shutil.copy(settings.profile_path, tmp_path / "profile.yaml")
    prefs = shutil.copy(settings.preferences_path, tmp_path / "preferences.yaml")
    return settings.model_copy(
        update={
            "secret_key": SecretStr("a long enough harness key"),
            "gmail_readonly": True,
            "profile_path": profile,
            "preferences_path": prefs,
            "practice_dir": tmp_path / "practice",
            "harness_remote_url": "https://maddox.example.com/",
            "harness_client_id": "harness-id",
            "harness_client_secret": SecretStr("harness-secret"),
        }
    )


async def sync(
    committed: async_sessionmaker[AsyncSession], harness: Settings, hosted: Hosted, **kw: bool
) -> harness_sync.SyncReport:
    return await harness_sync.sync(
        committed, harness, transport=httpx.MockTransport(hosted.handle), **kw
    )


async def local(
    committed: async_sessionmaker[AsyncSession],
    harness: Settings,
    tenant: str,
    password: str,
    *,
    created: datetime,
    verified: datetime | None = None,
    link_opened: datetime | None = None,
) -> None:
    async with committed() as session, session.begin():
        session.add(
            AtsAccount(
                tenant=tenant,
                provider=AtsProvider.WORKDAY,
                email="maddox@example.com",
                encrypted_password=TokenCipher(harness).encrypt(password),
                verified_at=verified,
                link_opened_at=link_opened,
                created_at=created,
            )
        )


async def passwords(
    committed: async_sessionmaker[AsyncSession], harness: Settings
) -> dict[str, str]:
    cipher = TokenCipher(harness)
    async with committed() as session:
        rows = await session.scalars(select(AtsAccount))
        return {a.tenant: cipher.decrypt(a.encrypted_password) for a in rows}


def state(harness: Settings) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((harness.practice_dir / STATE_FILE).read_text())
    return data


async def test_a_pull_brings_the_hosted_accounts_and_answers(
    committed: async_sessionmaker[AsyncSession], harness: Settings, hosted: Hosted
) -> None:
    hosted.add("acme.wd1.myworkdayjobs.com", "hosted-pw", verified=NOW - timedelta(days=1))

    report = await sync(committed, harness, hosted, pushing=False)

    assert report.pulled == {"created": 1}
    assert await passwords(committed, harness) == {"acme.wd1.myworkdayjobs.com": "hosted-pw"}
    bank = load_profile(harness.profile_path).answer_bank
    assert [b.model_dump(exclude_defaults=True) for b in bank] == ANSWERS
    assert report.answers == 1
    assert hosted.posted == []


async def test_a_verified_harness_account_stays_and_the_pull_reports_a_conflict(
    committed: async_sessionmaker[AsyncSession], harness: Settings, hosted: Hosted
) -> None:
    await local(committed, harness, "acme", "local-pw", created=NOW, verified=NOW)
    hosted.add("acme", "hosted-pw", verified=NOW - timedelta(days=1))

    report = await sync(committed, harness, hosted, pushing=False)

    assert report.pulled == {"conflict": 1}
    assert await passwords(committed, harness) == {"acme": "local-pw"}
    assert state(harness)["conflicts"] == [
        {
            "tenant": "acme",
            "direction": "pull",
            "kept": "maddox@example.com",
            "other": "maddox@example.com",
        }
    ]


async def test_a_push_sends_only_accounts_made_or_verified_since_the_last(
    committed: async_sessionmaker[AsyncSession], harness: Settings, hosted: Hosted
) -> None:
    old = NOW - timedelta(days=5)
    await local(committed, harness, "untouched", "pw1", created=old)
    await local(committed, harness, "verified-later", "pw2", created=old)
    first = await sync(committed, harness, hosted, pulling=False)
    assert first.pushed == {"created": 2}
    hosted.posted.clear()

    await local(committed, harness, "new", "pw3", created=datetime.now(UTC))
    async with committed() as session, session.begin():
        row = await session.scalar(select(AtsAccount).where(AtsAccount.tenant == "verified-later"))
        assert row is not None
        row.verified_at = datetime.now(UTC)
    second = await sync(committed, harness, hosted, pulling=False)

    assert sorted(p["tenant"] for p in hosted.posted) == ["new", "verified-later"]
    assert second.pushed == {"created": 1, "kept": 1}
    assert {p["password"] for p in hosted.posted} == {"pw2", "pw3"}


async def test_push_sends_an_account_whose_link_was_opened_since(
    committed: async_sessionmaker[AsyncSession], harness: Settings, hosted: Hosted
) -> None:
    old = NOW - timedelta(days=5)
    await local(committed, harness, "opened-later", "pw1", created=old)
    await local(committed, harness, "untouched", "pw2", created=old)
    await sync(committed, harness, hosted, pulling=False)
    hosted.posted.clear()

    opened = datetime.now(UTC)
    async with committed() as session, session.begin():
        row = await session.scalar(select(AtsAccount).where(AtsAccount.tenant == "opened-later"))
        assert row is not None
        row.link_opened_at = opened
    await sync(committed, harness, hosted, pulling=False)

    [sent] = hosted.posted
    assert sent["tenant"] == "opened-later"
    assert sent["link_opened_at"] is not None
    assert sent["verified_at"] is None


async def test_push_carries_verify_resent_at(
    committed: async_sessionmaker[AsyncSession], harness: Settings, hosted: Hosted
) -> None:
    old = NOW - timedelta(days=5)
    await local(committed, harness, "resent-later", "pw1", created=old)
    await local(committed, harness, "untouched", "pw2", created=old)
    await sync(committed, harness, hosted, pulling=False)
    hosted.posted.clear()

    resent = datetime.now(UTC)
    async with committed() as session, session.begin():
        row = await session.scalar(select(AtsAccount).where(AtsAccount.tenant == "resent-later"))
        assert row is not None
        row.verify_resent_at = resent
    await sync(committed, harness, hosted, pulling=False)

    [sent] = hosted.posted
    assert sent["tenant"] == "resent-later"
    assert datetime.fromisoformat(sent["verify_resent_at"]) == resent


async def test_push_carries_register_tried_at(
    committed: async_sessionmaker[AsyncSession], harness: Settings, hosted: Hosted
) -> None:
    old = NOW - timedelta(days=5)
    await local(committed, harness, "tried-later", "pw1", created=old)
    await local(committed, harness, "untouched", "pw2", created=old)
    await sync(committed, harness, hosted, pulling=False)
    hosted.posted.clear()

    tried = datetime.now(UTC)
    async with committed() as session, session.begin():
        row = await session.scalar(select(AtsAccount).where(AtsAccount.tenant == "tried-later"))
        assert row is not None
        row.register_tried_at = tried
    await sync(committed, harness, hosted, pulling=False)

    [sent] = hosted.posted
    assert sent["tenant"] == "tried-later"
    assert datetime.fromisoformat(sent["register_tried_at"]) == tried


async def test_a_push_conflict_is_kept_until_the_next_push(
    committed: async_sessionmaker[AsyncSession], harness: Settings, hosted: Hosted
) -> None:
    hosted.add("acme", "hosted-pw", verified=NOW)
    await local(committed, harness, "acme", "local-pw", created=NOW, verified=NOW)

    pushed = await sync(committed, harness, hosted, pulling=False)
    assert [c.direction for c in pushed.conflicts] == ["push"]
    assert "CONFLICT acme (push)" in "\n".join(pushed.lines())

    # A later pull alone, as before the next run, leaves the push's conflict standing.
    await sync(committed, harness, hosted, pushing=False)
    assert sorted(c["direction"] for c in state(harness)["conflicts"]) == ["pull", "push"]


async def test_a_refused_token_fails_and_the_next_push_starts_over(
    committed: async_sessionmaker[AsyncSession], harness: Settings, hosted: Hosted
) -> None:
    await local(committed, harness, "acme", "pw", created=NOW - timedelta(days=1))
    hosted.refuse = True

    with pytest.raises(HarnessSyncError, match="HTTP 302"):
        await sync(committed, harness, hosted)
    assert not (harness.practice_dir / STATE_FILE).exists()

    hosted.refuse = False
    report = await sync(committed, harness, hosted, pulling=False)
    assert report.pushed == {"created": 1}


async def test_sync_needs_the_hosted_teky_and_its_token(
    committed: async_sessionmaker[AsyncSession], harness: Settings, hosted: Hosted
) -> None:
    bare = harness.model_copy(update={"harness_client_secret": None})

    with pytest.raises(HarnessSyncError, match="TEKY_HARNESS_CLIENT_SECRET"):
        await sync(committed, bare, hosted)


@pytest.mark.parametrize(
    ("update", "error"),
    [
        ({"gmail_readonly": False}, "only on a practice harness"),
        ({"demo": True}, "only on a practice harness"),
        ({"harness_remote_url": "http://maddox.example.com"}, "https://"),
    ],
)
async def test_sync_refuses_outside_a_harness_or_without_tls(
    committed: async_sessionmaker[AsyncSession],
    harness: Settings,
    hosted: Hosted,
    update: dict[str, Any],
    error: str,
) -> None:
    await local(committed, harness, "acme", "pw", created=NOW)

    with pytest.raises(HarnessSyncError, match=error):
        await sync(committed, harness.model_copy(update=update), hosted)
    assert hosted.posted == []


async def test_a_reply_that_isnt_json_is_a_sync_error(
    committed: async_sessionmaker[AsyncSession], harness: Settings
) -> None:
    def html(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>Sign in</html>")

    with pytest.raises(HarnessSyncError, match="isn't JSON"):
        await harness_sync.sync(committed, harness, transport=httpx.MockTransport(html))


async def test_a_pull_leaves_the_profiles_answers_alone_when_told_not_to_pull_them(
    committed: async_sessionmaker[AsyncSession], harness: Settings, hosted: Hosted
) -> None:
    hosted.add("acme.wd1.myworkdayjobs.com", "hosted-pw")
    # Fetching these would fail the sync.
    hosted.answers = [{"not": "an answer"}]
    hosted.profile_answers = {"not": "answers"}
    before = (harness.profile_path.read_bytes(), harness.preferences_path.read_bytes())
    own = harness.model_copy(update={"harness_pull_answers": False})

    report = await sync(committed, own, hosted, pushing=False)

    assert report.pulled == {"created": 1}
    assert hosted.asked == ["/api/harness/accounts"]
    assert (harness.profile_path.read_bytes(), harness.preferences_path.read_bytes()) == before
    assert await meanings(committed) == {}
    assert report.answers is None
    assert report.lines() == ["Pulled accounts: 1 created; answers not pulled"]


async def meanings(committed: async_sessionmaker[AsyncSession]) -> dict[str, QuestionMeaning]:
    async with committed() as session:
        return {m.wording: m for m in await session.scalars(select(QuestionMeaning))}


async def test_a_pull_brings_the_answer_settings_and_leaves_the_rest_of_the_files(
    committed: async_sessionmaker[AsyncSession], harness: Settings, hosted: Hosted
) -> None:
    pulled = {"answer_bank", *SETTINGS}
    profile_before = load_profile(harness.profile_path).model_dump(exclude=pulled)
    prefs_before = load_preferences(harness.preferences_path).model_dump(exclude=set(PREFS))

    report = await sync(committed, harness, hosted, pushing=False)

    profile = load_profile(harness.profile_path)
    assert profile.model_dump(mode="json", include=set(SETTINGS)) == SETTINGS
    assert [b.model_dump(exclude_defaults=True) for b in profile.answer_bank] == ANSWERS
    assert profile.model_dump(exclude=pulled) == profile_before
    prefs = load_preferences(harness.preferences_path)
    assert prefs.model_dump(include=set(PREFS)) == PREFS
    assert prefs.model_dump(exclude=set(PREFS)) == prefs_before
    assert report.meanings == 1
    assert hosted.asked == ["/api/harness/accounts", "/api/harness/profile-answers"]


async def test_a_pull_takes_the_hosted_verdicts_and_keeps_the_harnesss_own(
    committed: async_sessionmaker[AsyncSession], harness: Settings, hosted: Hosted
) -> None:
    async with committed() as session, session.begin():
        session.add_all(
            [
                QuestionMeaning(
                    wording="are you willing to relocate",
                    group_id=uuid.uuid4(),
                    decided_by=MeaningDecider.MODEL,
                    model="harness-model",
                    prompt_version=1,
                ),
                QuestionMeaning(
                    wording="only the harness saw this",
                    group_id=uuid.uuid4(),
                    decided_by=MeaningDecider.EXACT,
                ),
            ]
        )
    hosted.profile_answers["meanings"] = [
        meaning("are you willing to relocate", "human"),
        meaning("would you relocate", "model", model="hosted-model", prompt_version=4),
    ]

    report = await sync(committed, harness, hosted, pushing=False)

    rows = await meanings(committed)
    assert set(rows) == {
        "are you willing to relocate",
        "would you relocate",
        "only the harness saw this",
    }
    relocate = rows["are you willing to relocate"]
    assert (relocate.group_id, relocate.decided_by, relocate.model, relocate.prompt_version) == (
        GROUP,
        MeaningDecider.HUMAN,
        None,
        None,
    )
    would = rows["would you relocate"]
    assert (would.group_id, would.model, would.prompt_version) == (GROUP, "hosted-model", 4)
    assert would.created_at == NOW - timedelta(days=3)
    assert rows["only the harness saw this"].group_id != GROUP
    assert report.meanings == 2


async def test_an_older_hosted_teky_still_gives_its_answers(
    committed: async_sessionmaker[AsyncSession], harness: Settings, hosted: Hosted
) -> None:
    hosted.old = True
    hosted.answers = [{"patterns": ["Pronouns?"], "answer": "they/them"}]
    profile_before = load_profile(harness.profile_path).model_dump(exclude={"answer_bank"})
    prefs_before = harness.preferences_path.read_bytes()

    report = await sync(committed, harness, hosted, pushing=False)

    profile = load_profile(harness.profile_path)
    assert [b.answer for b in profile.answer_bank] == ["they/them"]
    assert profile.model_dump(exclude={"answer_bank"}) == profile_before
    assert harness.preferences_path.read_bytes() == prefs_before
    assert await meanings(committed) == {}
    assert (report.answers, report.meanings) == (1, None)
    assert report.lines() == ["Pulled accounts: none; answers: 1"]


async def test_a_harness_without_preferences_still_takes_the_rest(
    committed: async_sessionmaker[AsyncSession], harness: Settings, hosted: Hosted
) -> None:
    harness.preferences_path.unlink()

    report = await sync(committed, harness, hosted, pushing=False)

    assert not harness.preferences_path.exists()
    assert load_profile(harness.profile_path).ask_each_time == SETTINGS["ask_each_time"]
    assert report.meanings == 1


async def test_a_pull_with_nothing_new_writes_no_file(
    committed: async_sessionmaker[AsyncSession],
    harness: Settings,
    hosted: Hosted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await sync(committed, harness, hosted, pushing=False)
    written: list[Path] = []
    monkeypatch.setattr(harness_sync, "write_yaml", lambda path, model: written.append(path))

    await sync(committed, harness, hosted, pushing=False)

    assert written == []


async def test_a_pull_marks_the_harnesss_own_model_verdicts_in_a_hosted_group_for_a_recheck(
    committed: async_sessionmaker[AsyncSession], harness: Settings, hosted: Hosted
) -> None:
    other = uuid.uuid4()
    async with committed() as session, session.begin():
        session.add_all(
            [
                QuestionMeaning(
                    wording="would you move for this job",
                    group_id=GROUP,
                    decided_by=MeaningDecider.MODEL,
                    model="harness-model",
                    prompt_version=1,
                ),
                QuestionMeaning(
                    wording="are you open to moving",
                    group_id=GROUP,
                    decided_by=MeaningDecider.EXACT,
                ),
                QuestionMeaning(
                    wording="can you start soon",
                    group_id=other,
                    decided_by=MeaningDecider.MODEL,
                    model="harness-model",
                    prompt_version=1,
                ),
            ]
        )
    hosted.profile_answers["meanings"] = [
        meaning("would you relocate", "model", model="hosted-model", prompt_version=1)
    ]

    await sync(committed, harness, hosted, pushing=False)

    rows = await meanings(committed)
    # Their group may have changed on the hosted side, so the next prepare checks them again.
    assert rows["would you move for this job"].prompt_version == 0
    assert rows["would you move for this job"].group_id == GROUP
    assert rows["are you open to moving"].decided_by == MeaningDecider.EXACT
    assert rows["can you start soon"].prompt_version == 1
    assert rows["would you relocate"].prompt_version == 1


async def test_hosted_preferences_that_couldnt_be_read_leave_the_harnesss_alone(
    committed: async_sessionmaker[AsyncSession], harness: Settings, hosted: Hosted
) -> None:
    hosted.profile_answers["preferences"] = None
    before = harness.preferences_path.read_bytes()

    await sync(committed, harness, hosted, pushing=False)

    assert harness.preferences_path.read_bytes() == before
    assert load_profile(harness.profile_path).ask_each_time == SETTINGS["ask_each_time"]


async def test_broken_harness_preferences_leave_the_profile_and_verdicts_alone(
    committed: async_sessionmaker[AsyncSession], harness: Settings, hosted: Hosted
) -> None:
    harness.preferences_path.write_text("titles: []")
    before = harness.profile_path.read_bytes()

    with pytest.raises(HarnessSyncError, match="is invalid"):
        await sync(committed, harness, hosted, pushing=False)

    assert harness.profile_path.read_bytes() == before
    assert await meanings(committed) == {}


async def test_a_profile_that_cant_be_saved_is_a_sync_error(
    committed: async_sessionmaker[AsyncSession],
    harness: Settings,
    hosted: Hosted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(path: Path, model: object) -> None:
        raise UnsavableText("the text in the file can't be saved as written")

    monkeypatch.setattr(harness_sync, "write_yaml", refuse)

    with pytest.raises(HarnessSyncError, match="can't be saved"):
        await sync(committed, harness, hosted, pushing=False)


async def test_verdicts_the_database_refuses_are_a_sync_error(
    committed: async_sessionmaker[AsyncSession], harness: Settings, hosted: Hosted
) -> None:
    # Too long for the wording's index, which Postgres refuses.
    hosted.profile_answers["meanings"] = [meaning(os.urandom(6000).hex())]

    with pytest.raises(HarnessSyncError, match="verdicts"):
        await sync(committed, harness, hosted, pushing=False)


@pytest.mark.parametrize(
    ("report", "expected"),
    [
        (
            harness_sync.SyncReport(pulled={"created": 1}, answers=2, pulled_any=True),
            ["Pulled accounts: 1 created; answers: 2"],
        ),
        (
            harness_sync.SyncReport(pulled={}, answers=2, meanings=5, pulled_any=True),
            ["Pulled accounts: none; answers: 2, meanings: 5"],
        ),
        (
            harness_sync.SyncReport(pushed={"created": 1}),
            ["Pushed accounts: 1 created"],
        ),
        (
            harness_sync.SyncReport(
                pulled={"kept": 1}, pushed={"created": 1}, answers=0, pulled_any=True
            ),
            ["Pulled accounts: 1 kept; answers: 0", "Pushed accounts: 1 created"],
        ),
        (
            harness_sync.SyncReport(pulled={}, answers=0, pulled_any=True),
            ["Pulled accounts: none; answers: 0"],
        ),
        (harness_sync.SyncReport(), ["Pushed accounts: none"]),
    ],
)
def test_the_report_lines_say_what_each_direction_did(
    report: harness_sync.SyncReport, expected: list[str]
) -> None:
    assert report.lines() == expected
