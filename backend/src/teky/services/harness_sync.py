"""`teky harness sync`: a practice harness keeps its ATS accounts and Your answers in step with the
hosted Teky (the /api/harness routes), so neither makes an account the other doesn't know about.
Before a run it pulls; after one it pushes what it made or verified."""

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import structlog
from pydantic import AwareDatetime, BaseModel, TypeAdapter, ValidationError
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.profile import BankAnswer, load_profile
from teky.config import Settings, secret_value
from teky.db.models import AtsAccount
from teky.domain.enums import AtsProvider
from teky.ingest.tokens import TokenCipher
from teky.services.ats_accounts import SyncResult, sync_account
from teky.storage.yaml_files import locked, write_yaml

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


class _Kept(BaseModel):
    email: str


class _Synced(BaseModel):
    result: SyncResult
    account: _Kept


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
    conflicts: list[Conflict] = field(default_factory=list)
    pulled_any: bool = False

    def lines(self) -> list[str]:
        out: list[str] = []
        if self.pulled_any:
            answers = "answers not pulled" if self.answers is None else f"answers: {self.answers}"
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
        answers = (
            _ANSWERS.validate_python(await _get(http, "/answers"))
            if settings.harness_pull_answers
            else None
        )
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
    if answers is not None:
        _save_answers(settings.profile_path, answers)
        report.answers = len(answers)


def _save_answers(path: Path, answers: list[BankAnswer]) -> None:
    # Practice never writes answers, so the hosted list replaces the harness's whole.
    with locked(path):
        profile = load_profile(path)
        if profile.answer_bank != answers:
            write_yaml(path, profile.model_copy(update={"answer_bank": answers}))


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
    # The pull replaces the profile's answers (unless harness_pull_answers is off), and the push
    # sends this database's passwords.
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
