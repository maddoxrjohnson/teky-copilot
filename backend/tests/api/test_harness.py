import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import structlog
import yaml
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from teky.apply.profile import load_profile
from teky.config import Settings
from teky.db.models import QuestionMeaning
from teky.domain.enums import MeaningDecider
from teky.ingest.tokens import TokenCipher
from teky.services import ats_accounts
from teky.services.ats_accounts import get_or_create, mark_used

pytestmark = pytest.mark.db

TENANT = "acme.wd5.myworkdayjobs.com"
JSON = {"Content-Type": "application/json"}
EARLY = datetime(2026, 11, 1, 9, tzinfo=UTC)
LATE = datetime(2026, 11, 10, 9, tzinfo=UTC)


@pytest.fixture
def api_settings(settings: Settings) -> Settings:
    return settings.model_copy(update={"secret_key": SecretStr("a long enough test key")})


@pytest.fixture
def cipher(api_settings: Settings) -> TokenCipher:
    return TokenCipher(api_settings)


async def accounts(client: httpx.AsyncClient) -> dict[str, dict[str, Any]]:
    resp = await client.get("/api/harness/accounts")
    assert resp.status_code == 200
    return {row["tenant"]: row for row in resp.json()}


async def push(client: httpx.AsyncClient, **account: Any) -> dict[str, Any]:
    body = {"tenant": TENANT, "provider": "workday"} | account
    resp = await client.post("/api/harness/accounts", json=body, headers=JSON)
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


async def stored(db: AsyncSession, cipher: TokenCipher, *, verified: datetime | None = None) -> str:
    account = await get_or_create(db, cipher, TENANT, email="j@example.com")
    if verified:
        await mark_used(db, TENANT, verified)
    return cipher.decrypt(account.encrypted_password)


async def test_accounts_come_with_their_passwords(
    client: httpx.AsyncClient, db: AsyncSession, cipher: TokenCipher
) -> None:
    password = await stored(db, cipher, verified=EARLY)
    other = await get_or_create(db, cipher, "globex.wd1.myworkdayjobs.com", email="j@example.com")

    resp = await client.get("/api/harness/accounts")

    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    rows = {row["tenant"]: row for row in resp.json()}
    assert rows[TENANT] == {
        "tenant": TENANT,
        "provider": "workday",
        "email": "j@example.com",
        "password": password,
        "verified_at": "2026-11-01T09:00:00Z",
        "link_opened_at": None,
        "last_used_at": "2026-11-01T09:00:00Z",
        "created_at": rows[TENANT]["created_at"],
        "password_reset_at": None,
        "verify_resent_at": None,
        "register_tried_at": None,
    }
    globex = rows["globex.wd1.myworkdayjobs.com"]
    assert globex["password"] == cipher.decrypt(other.encrypted_password)
    assert globex["verified_at"] is None


async def test_listing_without_a_key_is_a_conflict(
    client: httpx.AsyncClient, api_settings: Settings
) -> None:
    api_settings.secret_key = None
    resp = await client.get("/api/harness/accounts")
    assert resp.status_code == 409


async def test_a_password_under_an_old_key_is_a_conflict(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    old = api_settings.model_copy(update={"secret_key": SecretStr("the key from last year")})
    await get_or_create(db, TokenCipher(old), TENANT, email="j@example.com")
    resp = await client.get("/api/harness/accounts")
    assert resp.status_code == 409
    assert "teky secrets rotate" in resp.json()["detail"]


async def test_a_new_tenant_is_created(client: httpx.AsyncClient) -> None:
    result = await push(
        client, email="j@example.com", password="Pw-1aaaa", verified_at=EARLY.isoformat()
    )

    assert result["result"] == "created"
    row = (await accounts(client))[TENANT]
    assert row["password"] == "Pw-1aaaa"
    assert row["email"] == "j@example.com"
    assert row["verified_at"] == "2026-11-01T09:00:00Z"
    assert row["last_used_at"] is None


async def test_an_opened_link_is_carried_without_verifying(
    client: httpx.AsyncClient, db: AsyncSession, cipher: TokenCipher
) -> None:
    password = await stored(db, cipher)

    result = await push(
        client, email="j@example.com", password=password, link_opened_at=EARLY.isoformat()
    )
    assert result["result"] == "updated"
    later = await push(
        client, email="j@example.com", password=password, link_opened_at=LATE.isoformat()
    )
    assert later["result"] == "updated"

    row = (await accounts(client))[TENANT]
    assert row["link_opened_at"] == "2026-11-10T09:00:00Z"
    assert row["verified_at"] is None


async def test_the_same_account_takes_the_later_times(
    client: httpx.AsyncClient, db: AsyncSession, cipher: TokenCipher
) -> None:
    password = await stored(db, cipher, verified=EARLY)

    result = await push(
        client, email="j@example.com", password=password, last_used_at=LATE.isoformat()
    )

    assert result["result"] == "updated"
    row = (await accounts(client))[TENANT]
    # Not cleared by the missing verified_at.
    assert row["verified_at"] == "2026-11-01T09:00:00Z"
    assert row["last_used_at"] == "2026-11-10T09:00:00Z"


async def test_the_same_account_keeps_its_first_verification(
    client: httpx.AsyncClient, db: AsyncSession, cipher: TokenCipher
) -> None:
    password = await stored(db, cipher, verified=LATE)

    result = await push(
        client,
        email="j@example.com",
        password=password,
        verified_at=EARLY.isoformat(),
        last_used_at=None,
    )

    assert result["result"] == "updated"
    row = (await accounts(client))[TENANT]
    assert row["verified_at"] == "2026-11-01T09:00:00Z"
    assert row["last_used_at"] == "2026-11-10T09:00:00Z"


async def test_the_same_account_with_nothing_new_is_kept(
    client: httpx.AsyncClient, db: AsyncSession, cipher: TokenCipher
) -> None:
    password = await stored(db, cipher, verified=EARLY)
    before = (await accounts(client))[TENANT]

    result = await push(
        client,
        email="j@example.com",
        password=password,
        verified_at=LATE.isoformat(),
        last_used_at=EARLY.isoformat(),
        created_at=LATE.isoformat(),
    )

    assert result["result"] == "kept"
    assert (await accounts(client))[TENANT] == before


async def test_a_new_tenant_keeps_when_the_harness_made_it(client: httpx.AsyncClient) -> None:
    await push(client, email="j@example.com", password="Pw-1aaaa", created_at=EARLY.isoformat())
    await push(
        client,
        tenant="globex.wd1.myworkdayjobs.com",
        email="j@example.com",
        password="Pw-1aaaa",
        created_at="2999-01-01T00:00:00Z",
    )

    rows = await accounts(client)
    assert rows[TENANT]["created_at"] == "2026-11-01T09:00:00Z"
    # Never later than now, or a confirmation email sent meanwhile would be missed.
    assert rows["globex.wd1.myworkdayjobs.com"]["created_at"] < "2999"


async def test_a_verified_account_replaces_an_unverified_one(
    client: httpx.AsyncClient, db: AsyncSession, cipher: TokenCipher
) -> None:
    await stored(db, cipher)

    result = await push(
        client,
        email="k@example.com",
        password="Pw-2bbbb",
        verified_at=EARLY.isoformat(),
        last_used_at=LATE.isoformat(),
    )

    assert result["result"] == "updated"
    row = (await accounts(client))[TENANT]
    assert (row["email"], row["password"]) == ("k@example.com", "Pw-2bbbb")
    assert row["verified_at"] == "2026-11-01T09:00:00Z"
    assert row["last_used_at"] == "2026-11-10T09:00:00Z"


async def test_a_replacement_keeps_the_earlier_creation_and_is_logged(
    client: httpx.AsyncClient,
    db: AsyncSession,
    cipher: TokenCipher,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cap = structlog.testing.CapturingLogger()
    monkeypatch.setattr(ats_accounts, "log", cap)
    await stored(db, cipher)

    await push(
        client,
        email="k@example.com",
        password="Pw-2bbbb",
        verified_at=LATE.isoformat(),
        created_at=EARLY.isoformat(),
    )

    assert (await accounts(client))[TENANT]["created_at"] == "2026-11-01T09:00:00Z"
    [line] = [c for c in cap.calls if c.args == ("harness.account_replaced",)]
    assert line.kwargs == {"tenant": TENANT}


@pytest.mark.parametrize(
    ("stored_verified", "incoming_verified"),
    [(EARLY, LATE), (EARLY, None), (None, None)],
    ids=["both-verified", "only-stored-verified", "neither-verified"],
)
async def test_a_different_account_that_doesnt_win_is_a_conflict(
    client: httpx.AsyncClient,
    db: AsyncSession,
    cipher: TokenCipher,
    stored_verified: datetime | None,
    incoming_verified: datetime | None,
) -> None:
    password = await stored(db, cipher, verified=stored_verified)
    before = (await accounts(client))[TENANT]

    result = await push(
        client,
        email="j@example.com",
        password="Pw-3cccc",
        verified_at=incoming_verified and incoming_verified.isoformat(),
    )

    assert result["result"] == "conflict"
    assert result["account"]["email"] == "j@example.com"
    after = (await accounts(client))[TENANT]
    assert after == before
    assert after["password"] == password


@pytest.mark.parametrize(
    "bad",
    [
        {"verified_at": "2026-11-01T09:00:00"},
        {"created_at": "2026-11-01T09:00:00"},
        {"tenant": ""},
        {"tenant": "a" * 256},
        {"email": ""},
        {"email": "j" * 309 + "@example.com"},
        {"password": ""},
    ],
    ids=[
        "naive-time",
        "naive-created",
        "no-tenant",
        "long-tenant",
        "no-email",
        "long-email",
        "no-password",
    ],
)
async def test_bad_input_is_refused(client: httpx.AsyncClient, bad: dict[str, str]) -> None:
    body = {
        "tenant": TENANT,
        "provider": "workday",
        "email": "j@example.com",
        "password": "Pw-1aaaa",
    } | bad
    resp = await client.post("/api/harness/accounts", json=body, headers=JSON)
    assert resp.status_code == 422


async def test_answers_are_the_profiles_answer_bank(
    client: httpx.AsyncClient, api_settings: Settings
) -> None:
    bank = load_profile(api_settings.profile_path).answer_bank
    assert bank, "the example profile should carry some answers"

    resp = await client.get("/api/harness/answers")

    assert resp.status_code == 200
    assert resp.json() == [answer.model_dump(mode="json") for answer in bank]


@pytest.fixture
def own_files(api_settings: Settings, tmp_path: Path) -> Settings:
    profile = yaml.safe_load(api_settings.profile_path.read_text())
    profile |= {
        "answer_bank": [{"patterns": ["Why this team?"], "answer": "The tooling work"}],
        "salary_expectation": {"min": 61000, "max": 72000, "currency": "USD"},
        "willing_to_relocate": False,
        "earliest_start": "2027-02-01",
        "ask_each_time": ["What motivates you?"],
    }
    api_settings.profile_path = tmp_path / "profile.yaml"
    api_settings.profile_path.write_text(yaml.safe_dump(profile))
    prefs = yaml.safe_load(api_settings.preferences_path.read_text())
    prefs |= {"tick_terms_boxes": True, "fill_essay_drafts": False, "travel_ok": False}
    api_settings.preferences_path = tmp_path / "preferences.yaml"
    api_settings.preferences_path.write_text(yaml.safe_dump(prefs))
    return api_settings


async def test_profile_answers_carry_the_answer_settings_and_every_meaning(
    client: httpx.AsyncClient, db: AsyncSession, own_files: Settings
) -> None:
    group = uuid.uuid4()
    db.add_all(
        [
            QuestionMeaning(
                wording="why this team", group_id=group, decided_by=MeaningDecider.EXACT
            ),
            QuestionMeaning(
                wording="why do you want this team",
                group_id=group,
                decided_by=MeaningDecider.MODEL,
                model="a-model",
                prompt_version=3,
            ),
        ]
    )
    await db.flush()

    resp = await client.get("/api/harness/profile-answers")

    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "no-store"
    body = resp.json()
    meanings = {m.pop("wording"): m for m in body.pop("meanings")}
    assert body == {
        "answer_bank": [
            {
                "patterns": ["Why this team?"],
                "answer": "The tooling work",
                "kind": "text",
                "question": None,
                "strict": False,
                "field": None,
            }
        ],
        "salary_expectation": {"min": 61000, "max": 72000, "currency": "USD"},
        "willing_to_relocate": False,
        "earliest_start": "2027-02-01",
        "ask_each_time": ["What motivates you?"],
        "preferences": {"tick_terms_boxes": True, "fill_essay_drafts": False, "travel_ok": False},
    }
    assert set(meanings) == {"why this team", "why do you want this team"}
    model = meanings["why do you want this team"]
    assert model["group_id"] == str(group)
    assert (model["decided_by"], model["model"], model["prompt_version"]) == ("model", "a-model", 3)
    assert model["created_at"]
    assert model["updated_at"]
    assert meanings["why this team"]["model"] is None


async def test_profile_answers_from_a_broken_profile_is_a_conflict(
    client: httpx.AsyncClient, own_files: Settings
) -> None:
    own_files.profile_path.write_text("legal_name: [")

    resp = await client.get("/api/harness/profile-answers")

    assert resp.status_code == 409


@pytest.mark.parametrize("broken", ["invalid", "missing"])
async def test_profile_answers_without_readable_preferences_leave_them_out(
    client: httpx.AsyncClient, own_files: Settings, broken: str
) -> None:
    if broken == "invalid":
        own_files.preferences_path.write_text("titles: []")
    else:
        own_files.preferences_path.unlink()

    resp = await client.get("/api/harness/profile-answers")

    assert resp.status_code == 200
    body = resp.json()
    assert body["preferences"] is None
    assert body["ask_each_time"] == ["What motivates you?"]
