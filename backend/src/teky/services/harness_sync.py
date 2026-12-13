"""`teky harness sync`: a practice harness keeps its ATS accounts in step with the hosted Teky (the
/api/harness routes), so neither makes an account the other doesn't know about. Before a run it
pulls, along with Your answers, the answer settings (salary, relocation, start date, questions
asked each time, ticking terms boxes, filling essay drafts) and the question-grouping verdicts,
so practice answers the way his real forms do; after one it pushes what it made or verified."""

import json
import uuid
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import structlog
from pydantic import AwareDatetime, BaseModel, TypeAdapter, ValidationError
from sqlalchemy import Text, Uuid, all_, any_, bindparam, func, or_, select, update
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.profile import BankAnswer, Profile, ProfileError, SalaryRange, load_profile
from teky.config import Settings, secret_value
from teky.db.models import AtsAccount, QuestionMeaning
from teky.domain.enums import AtsProvider, MeaningDecider
from teky.ingest.tokens import TokenCipher
from teky.preferences import Preferences, PreferencesError, PreferencesMissing, load_preferences
from teky.services.ats_accounts import SyncResult, sync_account
from teky.storage.yaml_files import SaveFailed, UnsavableText, locked, write_yaml

log = structlog.get_logger()

STATE_FILE = "harness-sync.json"
# A run's transaction can be stamped before a push started and commit after it read, so each
# push looks this far back too; the hosted side answers "kept" for one it already has.
OVERLAP = timedelta(minutes=30)


class HarnessSyncError(Exception):
    pass


class _Account(BaseModel):
    tenant: str
    provider: AtsProvider
    email: str
    password: str
    verified_at: AwareDatetime | None
    last_used_at: AwareDatetime | None
    link_opened_at: AwareDatetime | None = None
    created_at: AwareDatetime | None = None
    password_reset_at: AwareDatetime | None = None
    verify_resent_at: AwareDatetime | None = None
    register_tried_at: AwareDatetime | None = None


class _Kept(BaseModel):
    email: str


class _Synced(BaseModel):
    result: SyncResult
    account: _Kept


class _Meaning(BaseModel):
    wording: str
    group_id: uuid.UUID
    decided_by: MeaningDecider
    model: str | None
    prompt_version: int | None
    created_at: AwareDatetime
    updated_at: AwareDatetime


class _Preferences(BaseModel):
    tick_terms_boxes: bool
    fill_essay_drafts: bool
    travel_ok: bool | None


class _ProfileAnswers(BaseModel):
    answer_bank: list[BankAnswer]
    salary_expectation: SalaryRange | None
    willing_to_relocate: bool
    earliest_start: date | None
    ask_each_time: list[str]
    preferences: _Preferences | None
    meanings: list[_Meaning]


_ACCOUNTS = TypeAdapter(list[_Account])
_ANSWERS = TypeAdapter(list[BankAnswer])


@dataclass(frozen=True, slots=True)
class Conflict:
    """Two installs hold different credentials for one tenant; `kept` is what the side that
    received the other's stayed with. Maddox sorts it out by hand."""

    tenant: str
    # "pull": the hosted account didn't replace the harness's; "push": the other way round.
    direction: str
    kept: str
    other: str


@dataclass(slots=True)
class SyncReport:
    pulled: dict[str, int] = field(default_factory=dict)
    pushed: dict[str, int] = field(default_factory=dict)
    # None when answers weren't pulled; otherwise how many the hosted Teky has.
    answers: int | None = None
    # None unless the hosted Teky sent its question-grouping verdicts too.
    meanings: int | None = None
    conflicts: list[Conflict] = field(default_factory=list)
    pulled_any: bool = False

    def lines(self) -> list[str]:
        out: list[str] = []
        if self.pulled_any:
            answers = "answers not pulled" if self.answers is None else f"answers: {self.answers}"
            if self.meanings is not None:
                answers += f", meanings: {self.meanings}"
            out.append(f"Pulled accounts: {_counts(self.pulled)}; {answers}")
        if self.pushed or not self.pulled_any:
            out.append(f"Pushed accounts: {_counts(self.pushed)}")
        out.extend(
            f"CONFLICT {c.tenant} ({c.direction}): kept {c.kept}, not {c.other}"
            for c in self.conflicts
        )
        return out


def _counts(counts: dict[str, int]) -> str:
    return ", ".join(f"{n} {k}" for k, n in sorted(counts.items())) or "none"


def open_client(
    settings: Settings, transport: httpx.AsyncBaseTransport | None = None
) -> httpx.AsyncClient:
    url, client_id = settings.harness_remote_url, settings.harness_client_id
    secret = secret_value(settings.harness_client_secret)
    if not (url and client_id and secret):
        raise HarnessSyncError(
            "set TEKY_HARNESS_REMOTE_URL, TEKY_HARNESS_CLIENT_ID and TEKY_HARNESS_CLIENT_SECRET"
        )
    # Passwords travel in the body, so never in the clear.
    try:
        scheme = httpx.URL(url).scheme
    except httpx.InvalidURL as exc:
        raise HarnessSyncError(f"TEKY_HARNESS_REMOTE_URL isn't a URL: {exc}") from exc
    if scheme != "https":
        raise HarnessSyncError("TEKY_HARNESS_REMOTE_URL must be an https:// address")
    return httpx.AsyncClient(
        base_url=f"{url.rstrip('/')}/api/harness",
        headers={"CF-Access-Client-Id": client_id, "CF-Access-Client-Secret": secret},
        timeout=30.0,
        transport=transport,
        # Access answers a refused token with a redirect to its login page.
        follow_redirects=False,
    )


async def _get(http: httpx.AsyncClient, path: str) -> Any:
    response = await http.get(path)
    _check(response)
    return _json(response)


def _json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        raise HarnessSyncError(f"{response.request.url.path}: the reply isn't JSON") from exc


def _check(response: httpx.Response) -> None:
    if not response.is_success:
        raise HarnessSyncError(
            f"{response.request.method} {response.request.url.path}: HTTP {response.status_code}"
        )


async def pull(
    sessionmaker: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    report: SyncReport,
) -> None:
    try:
        accounts = _ACCOUNTS.validate_python(await _get(http, "/accounts"))
        answers = await _get_answers(http) if settings.harness_pull_answers else None
    except ValidationError as exc:
        raise HarnessSyncError(f"the hosted Teky sent something unexpected: {exc}") from exc
    cipher = TokenCipher(settings)
    for account in accounts:
        async with sessionmaker() as session, session.begin():
            result, row = await sync_account(session, cipher, **account.model_dump())
        report.pulled[result] = report.pulled.get(result, 0) + 1
        if result == "conflict":
            report.conflicts.append(Conflict(account.tenant, "pull", row.email, account.email))
    report.pulled_any = True
    if isinstance(answers, list):
        with locked(settings.profile_path):
            profile = _load_profile(settings.profile_path)
            _write(settings.profile_path, profile, {"answer_bank": answers})
        report.answers = len(answers)
    elif answers is not None:
        await _save_answers(sessionmaker, settings, answers)
        report.answers = len(answers.answer_bank)
        report.meanings = len(answers.meanings)


_PROFILE_FIELDS = ("salary_expectation", "willing_to_relocate", "earliest_start", "ask_each_time")


async def _get_answers(http: httpx.AsyncClient) -> _ProfileAnswers | list[BankAnswer]:
    response = await http.get("/profile-answers")
    if response.status_code == 404:
        # A hosted Teky from before /profile-answers has only the answer bank to give.
        return _ANSWERS.validate_python(await _get(http, "/answers"))
    _check(response)
    return _ProfileAnswers.model_validate(_json(response))


async def _save_answers(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Settings, answers: _ProfileAnswers
) -> None:
    # Practice never writes these, so the hosted values replace the harness's whole. Both files
    # are read first, so a broken one stops the pull before anything is written.
    with locked(settings.profile_path), locked(settings.preferences_path):
        profile = _load_profile(settings.profile_path)
        try:
            prefs: Preferences | None = load_preferences(settings.preferences_path)
        except PreferencesMissing:
            # The rest of a preferences file can't be made up, so the harness keeps its defaults.
            log.warning("harness.no_preferences", path=str(settings.preferences_path))
            prefs = None
        except PreferencesError as exc:
            raise HarnessSyncError(str(exc)) from exc
        # Attributes, not a dump, so the salary range stays a SalaryRange in the copied profile.
        _write(
            settings.profile_path,
            profile,
            {f: getattr(answers, f) for f in ("answer_bank", *_PROFILE_FIELDS)},
        )
        if answers.preferences is None:
            log.warning("harness.hosted_preferences_unread")
        elif prefs is not None:
            _write(settings.preferences_path, prefs, answers.preferences.model_dump())
    try:
        await _save_meanings(sessionmaker, answers.meanings)
    except SQLAlchemyError as exc:
        raise HarnessSyncError(f"couldn't save the hosted verdicts: {exc}") from exc


def _load_profile(path: Path) -> Profile:
    try:
        return load_profile(path)
    except ProfileError as exc:
        raise HarnessSyncError(str(exc)) from exc


def _write(path: Path, model: Profile | Preferences, update: dict[str, Any]) -> None:
    changed = model.model_copy(update=update)
    if changed == model:
        return
    try:
        write_yaml(path, changed)
    except (UnsavableText, SaveFailed) as exc:
        raise HarnessSyncError(f"{path}: {exc}") from exc


async def _save_meanings(
    sessionmaker: async_sessionmaker[AsyncSession], meanings: list[_Meaning]
) -> None:
    # The hosted verdict wins a wording both have; one only the harness has seen stays.
    if not meanings:
        return
    rows = sorted((m.model_dump() for m in meanings), key=lambda r: str(r["wording"]))
    async with sessionmaker() as session, session.begin():
        # In batches, to stay under Postgres's limit on parameters in one statement.
        for start in range(0, len(rows), 1000):
            stmt = insert(QuestionMeaning).values(rows[start : start + 1000])
            await session.execute(
                stmt.on_conflict_do_update(
                    index_elements=[QuestionMeaning.wording],
                    set_={column: stmt.excluded[column] for column in _MEANING_COLUMNS},
                )
            )
        # The hosted side may since have split one of these groups, so the harness's own model
        # verdicts in them count as from an older prompt: the next prepare checks each against
        # its group's first wording again, which can only confirm it or leave it out.
        await session.execute(
            update(QuestionMeaning)
            .where(
                QuestionMeaning.decided_by == MeaningDecider.MODEL,
                QuestionMeaning.group_id
                == any_(bindparam("groups", list({m.group_id for m in meanings}), ARRAY(Uuid))),
                QuestionMeaning.wording
                != all_(bindparam("hosted", [m.wording for m in meanings], ARRAY(Text))),
            )
            .values(prompt_version=0, updated_at=func.now())
        )


_MEANING_COLUMNS = ("group_id", "decided_by", "model", "prompt_version", "created_at", "updated_at")


async def push(
    sessionmaker: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    report: SyncReport,
    *,
    since: datetime | None,
) -> datetime:
    """Send every account made or verified since the last push. Returns the time to give the
    next one, taken before reading, so an account made meanwhile goes next time."""
    cipher = TokenCipher(settings)
    async with sessionmaker() as session:
        started: datetime = (await session.execute(select(func.clock_timestamp()))).scalar_one()
        query = select(AtsAccount).order_by(AtsAccount.created_at, AtsAccount.id)
        if since is not None:
            query = query.where(
                or_(
                    AtsAccount.created_at >= since - OVERLAP,
                    AtsAccount.verified_at >= since - OVERLAP,
                    AtsAccount.link_opened_at >= since - OVERLAP,
                    AtsAccount.password_reset_at >= since - OVERLAP,
                    AtsAccount.verify_resent_at >= since - OVERLAP,
                    AtsAccount.register_tried_at >= since - OVERLAP,
                )
            )
        accounts = list(await session.scalars(query))
    for account in accounts:
        body = _Account(
            tenant=account.tenant,
            provider=account.provider,
            email=account.email,
            password=cipher.decrypt(account.encrypted_password),
            verified_at=account.verified_at,
            link_opened_at=account.link_opened_at,
            last_used_at=account.last_used_at,
            created_at=account.created_at,
            password_reset_at=account.password_reset_at,
            verify_resent_at=account.verify_resent_at,
            register_tried_at=account.register_tried_at,
        )
        response = await http.post("/accounts", json=body.model_dump(mode="json"))
        _check(response)
        try:
            synced = _Synced.model_validate(_json(response))
        except ValidationError as exc:
            raise HarnessSyncError(f"the hosted Teky sent something unexpected: {exc}") from exc
        report.pushed[synced.result] = report.pushed.get(synced.result, 0) + 1
        if synced.result == "conflict":
            report.conflicts.append(
                Conflict(account.tenant, "push", synced.account.email, account.email)
            )
    return started


async def sync(
    sessionmaker: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    pulling: bool = True,
    pushing: bool = True,
    transport: httpx.AsyncBaseTransport | None = None,
) -> SyncReport:
    # The pull replaces the profile's answers and the verdicts (unless harness_pull_answers is
    # off), and the push sends this database's passwords.
    if not settings.gmail_readonly or settings.demo:
        raise HarnessSyncError(
            "harness sync runs only on a practice harness (TEKY_GMAIL_READONLY=true)"
        )
    report = SyncReport()
    state_path = settings.practice_dir / STATE_FILE
    state = read_state(state_path)
    async with open_client(settings, transport) as http:
        if pulling:
            await pull(sessionmaker, http, settings, report)
        if pushing:
            last = state.get("last_push")
            since = datetime.fromisoformat(last) if isinstance(last, str) else None
            # Saved only once every account went, so a failed push is retried whole.
            state["last_push"] = (
                await push(sessionmaker, http, settings, report, since=since)
            ).isoformat()
    # Each direction's conflicts stand until that direction syncs again, so the pull's still
    # show in the report written before the push.
    synced = {d for d, on in (("pull", pulling), ("push", pushing)) if on}
    kept = [c for c in state.get("conflicts", []) if c.get("direction") not in synced]
    state["conflicts"] = kept + [asdict(c) for c in report.conflicts]
    _write_state(state_path, state)
    for c in report.conflicts:
        log.warning("harness.conflict", tenant=c.tenant, direction=c.direction)
    return report


def read_state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise HarnessSyncError(f"can't read {path}: {exc}") from exc
    return data if isinstance(data, dict) else {}


def _write_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    tmp.replace(path)
