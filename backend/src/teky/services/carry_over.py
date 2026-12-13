"""`teky carry-over`: moves what is worth keeping out of one or more Teky databases into a fresh
one. Export writes a bundle per database; import merges the bundles (pure, so a dry run can show
what would happen) and writes the merged plan in one transaction; answers merges Your answers and
the feed list into the new profile.yaml and preferences.yaml once onboarding has written them."""

import base64
import enum
import hashlib
import json
import os
import uuid
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from alembic.config import Config
from alembic.script import ScriptDirectory
from cryptography.fernet import Fernet, InvalidToken
from pydantic import ValidationError
from sqlalchemy import ColumnElement, DateTime, Enum, Uuid, and_, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from teky.apply.profile import BankAnswer, load_profile
from teky.config import Settings
from teky.db.base import Base
from teky.db.models import (
    Application,
    AtsAccount,
    Company,
    Event,
    Job,
    JobSourceRecord,
)
from teky.domain.applications import ApplicationOutcome, ApplicationStatus
from teky.domain.enums import AtsProvider, EntityType
from teky.domain.jobs import names_listing, normalize_company_name, normalize_text, same_url
from teky.ingest.message import GMAIL_HOST
from teky.ingest.tokens import TokenCipher, TokenStoreError
from teky.preferences import load_preferences
from teky.storage.yaml_files import locked, write_yaml

MIGRATIONS = Path(__file__).resolve().parents[3] / "migrations"
BUNDLE_VERSION = 1

# Plain columns only. Resumes, prepared forms and outreach stay behind; submit_live starts over.
# outreach_suggested_at comes along so the sweep doesn't draft outreach for old applications.
APPLICATION_COLUMNS = (
    "id",
    "status",
    "channel",
    "resume_mode",
    "failure_reason",
    "submitted_at",
    "applied_at",
    "handed_off_at",
    "outreach_suggested_at",
    "outcome",
    "outcome_at",
    "practice",
    "created_at",
    "updated_at",
)
JOB_COLUMNS = (
    "id",
    "title",
    "location",
    "workplace",
    "description",
    "description_source",
    "apply_url",
    "ats_provider",
    "ats_job_id",
    "posted_at",
    "closed_at",
    "board_seen_at",
    "board_missed_polls",
    "fit_score",
    "fit_provisional",
    "dedupe_key",
    "role_key",
    "created_at",
    "updated_at",
)
COMPANY_COLUMNS = ("name", "normalized_name", "domain", "ats_provider", "ats_slug", "careers_url")
WATCH_COLUMNS = (
    "name",
    "normalized_name",
    "watched",
    "watch_source",
    "ats_provider",
    "ats_slug",
    "careers_url",
)
SOURCE_COLUMNS = ("source", "external_id", "url", "seen_at", "raw")
EVENT_COLUMNS = ("kind", "payload", "created_at")
ACCOUNT_COLUMNS = (
    "tenant",
    "provider",
    "email",
    "verified_at",
    "link_opened_at",
    "last_used_at",
    "created_at",
    "password_reset_at",
    "verify_resent_at",
    "register_tried_at",
    "reset_failed_at",
)


class CarryOverError(Exception):
    pass


def key_fingerprint(passphrase: str) -> str:
    # The same derivation as tokens._fernet, so a bundle names the key without carrying it.
    key = base64.urlsafe_b64encode(hashlib.sha256(passphrase.encode()).digest())
    return hashlib.sha256(key).hexdigest()[:12]


def _current_passphrase(settings: Settings) -> str:
    if settings.secret_key is None or not settings.secret_key.get_secret_value().strip():
        raise CarryOverError("TEKY_SECRET_KEY is not set")
    return settings.secret_key.get_secret_value()


def alembic_head() -> str:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    head = ScriptDirectory.from_config(config).get_current_head()
    if head is None:
        raise CarryOverError("no alembic head found")
    return head


async def db_revision(session: AsyncSession) -> str | None:
    revision: str | None = await session.scalar(text("select version_num from alembic_version"))
    return revision


def _plain(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, enum.Enum):
        return value.value
    return value


def _dump(row: Base, names: Iterable[str]) -> dict[str, Any]:
    return {name: _plain(getattr(row, name)) for name in names}


def _load(model: type[Base], data: dict[str, Any], names: Iterable[str]) -> dict[str, Any]:
    columns = model.__table__.columns
    out: dict[str, Any] = {}
    for name in names:
        value = data.get(name)
        kind = columns[name].type
        if value is None:
            out[name] = None
        elif isinstance(kind, DateTime):
            out[name] = datetime.fromisoformat(value)
        elif isinstance(kind, Uuid):
            out[name] = uuid.UUID(value)
        elif isinstance(kind, Enum) and kind.enum_class is not None:
            out[name] = kind.enum_class(value)
        else:
            out[name] = value
    return out


def sent() -> ColumnElement[bool]:
    return and_(
        Application.practice.is_(False),
        or_(
            Application.status == ApplicationStatus.SUBMITTED,
            Application.submitted_at.is_not(None),
            Application.applied_at.is_not(None),
            Application.outcome != ApplicationOutcome.NONE,
        ),
    )


async def export_bundle(
    session: AsyncSession, settings: Settings, label: str
) -> tuple[dict[str, Any], list[str]]:
    """The bundle, and notes for stderr about what it couldn't include."""
    notes: list[str] = []
    apps = list(
        await session.scalars(
            select(Application).where(sent()).order_by(Application.created_at, Application.id)
        )
    )
    job_ids = {a.job_id for a in apps}
    jobs = {
        job.id: (job, company)
        for job, company in (
            await session.execute(select(Job, Company).join(Company).where(Job.id.in_(job_ids)))
        )
    }
    sources: dict[uuid.UUID, list[dict[str, Any]]] = {}
    for record in await session.scalars(
        select(JobSourceRecord)
        .where(JobSourceRecord.job_id.in_(job_ids))
        .order_by(JobSourceRecord.seen_at, JobSourceRecord.id)
    ):
        sources.setdefault(record.job_id, []).append(_dump(record, SOURCE_COLUMNS))
    events: dict[uuid.UUID, list[dict[str, Any]]] = {}
    for event in await session.scalars(
        select(Event)
        .where(
            Event.entity_type == EntityType.APPLICATION.value,
            Event.entity_id.in_([a.id for a in apps]),
        )
        .order_by(Event.id)
    ):
        events.setdefault(event.entity_id, []).append(_dump(event, EVENT_COLUMNS))
    applications = []
    for app in apps:
        job, company = jobs[app.job_id]
        applications.append(
            {
                "application": _dump(app, APPLICATION_COLUMNS),
                "job": _dump(job, JOB_COLUMNS),
                "company": _dump(company, COMPANY_COLUMNS),
                "sources": sources.get(job.id, []),
                "events": events.get(app.id, []),
            }
        )
    stored = list(await session.scalars(select(AtsAccount).order_by(AtsAccount.tenant)))
    _check_passwords(stored, settings)
    accounts = [
        _dump(a, ACCOUNT_COLUMNS)
        | {"encrypted_password": base64.b64encode(a.encrypted_password).decode()}
        for a in stored
    ]
    watchlist = [
        _dump(c, WATCH_COLUMNS)
        for c in await session.scalars(
            select(Company).where(Company.watch_source.is_not(None)).order_by(Company.name)
        )
    ]
    answers: list[dict[str, Any]] = []
    if settings.profile_path.is_file():
        profile = load_profile(settings.profile_path)
        answers = [a.model_dump(mode="json") for a in profile.answer_bank]
    else:
        notes.append(f"no profile at {settings.profile_path}; exported no answers")
    feeds: list[str] = []
    if settings.preferences_path.is_file():
        feeds = list(load_preferences(settings.preferences_path).discovery.feeds)
    else:
        notes.append(f"no preferences at {settings.preferences_path}; exported no feeds")
    bundle = {
        "version": BUNDLE_VERSION,
        "label": label,
        "made_at": datetime.now(UTC).isoformat(),
        "revision": await db_revision(session),
        "key_fingerprint": key_fingerprint(_current_passphrase(settings)),
        "applications": applications,
        "ats_accounts": accounts,
        "watchlist": watchlist,
        "answers": answers,
        "feeds": feeds,
    }
    return bundle, notes


def _check_passwords(accounts: Iterable[AtsAccount], settings: Settings) -> None:
    # Found now, while this database is still there to fix it from, not after the wipe.
    cipher = TokenCipher(settings)
    lost = []
    for account in accounts:
        try:
            cipher.decrypt(account.encrypted_password)
        except TokenStoreError:
            lost.append(account.tenant)
    if lost:
        raise CarryOverError(
            f"these ATS passwords don't decrypt with TEKY_SECRET_KEY: {', '.join(lost)}; "
            "no bundle written"
        )


def write_bundle(path: Path, bundle: dict[str, Any]) -> None:
    # It holds encrypted passwords and personal answers, so only the owner may read it.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        os.fchmod(f.fileno(), 0o600)
        json.dump(bundle, f, indent=1)
        f.write("\n")


@dataclass(frozen=True, slots=True)
class Bundle:
    label: str
    revision: str | None
    fingerprint: str
    applications: list[dict[str, Any]]
    # Rows with the password still encrypted under the bundle's key; see `unlock`.
    sealed: list[dict[str, Any]]
    watchlist: list[dict[str, Any]]
    answers: list[BankAnswer]
    feeds: list[str]


def read_bundle(path: Path) -> Bundle:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CarryOverError(f"can't read {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("version") != BUNDLE_VERSION:
        raise CarryOverError(f"{path} isn't a version {BUNDLE_VERSION} carry-over bundle")
    try:
        answers = [BankAnswer.model_validate(a) for a in data["answers"]]
        return Bundle(
            label=str(data["label"]),
            revision=data["revision"],
            fingerprint=str(data["key_fingerprint"]),
            applications=list(data["applications"]),
            sealed=list(data["ats_accounts"]),
            watchlist=list(data["watchlist"]),
            answers=answers,
            feeds=[str(f) for f in data["feeds"]],
        )
    except (KeyError, TypeError, ValidationError) as exc:
        raise CarryOverError(f"{path} is missing part of a bundle: {exc}") from exc


@dataclass(frozen=True, slots=True)
class Account:
    tenant: str
    provider: str
    email: str
    password: str = field(repr=False)
    verified_at: datetime | None
    last_used_at: datetime | None
    created_at: datetime | None
    label: str
    link_opened_at: datetime | None = None
    password_reset_at: datetime | None = None
    verify_resent_at: datetime | None = None
    register_tried_at: datetime | None = None
    reset_failed_at: datetime | None = None


def read_key_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").rstrip("\r\n")
    except OSError as exc:
        raise CarryOverError(f"can't read the key file {path}: {exc}") from exc


def unlock(bundle: Bundle, settings: Settings, source_key: str | None) -> list[Account]:
    """The bundle's accounts with their passwords decrypted, never printed."""
    if not bundle.sealed:
        return []
    decrypt = _decrypter(bundle, settings, source_key)
    accounts = []
    for row in bundle.sealed:
        try:
            password = decrypt(base64.b64decode(row["encrypted_password"]))
        except (InvalidToken, TokenStoreError, ValueError) as exc:
            raise CarryOverError(
                f"{bundle.label}: the password for {row['tenant']} doesn't decrypt with the key "
                f"{bundle.fingerprint}; was it encrypted under an older key?"
            ) from exc
        cols = _load(AtsAccount, row, ACCOUNT_COLUMNS)
        accounts.append(Account(password=password, label=bundle.label, **cols))
    return accounts


def _decrypter(
    bundle: Bundle, settings: Settings, source_key: str | None
) -> Callable[[bytes], str]:
    if bundle.fingerprint == key_fingerprint(_current_passphrase(settings)):
        return TokenCipher(settings).decrypt
    if source_key is None:
        raise CarryOverError(
            f"{bundle.label} was made under another key ({bundle.fingerprint}); pass it with "
            "--source-key-file"
        )
    if key_fingerprint(source_key) != bundle.fingerprint:
        raise CarryOverError(
            f"{bundle.label} was made under the key {bundle.fingerprint}, but the key file's is "
            f"{key_fingerprint(source_key)}"
        )
    digest = hashlib.sha256(source_key.encode()).digest()
    fernet = Fernet(base64.urlsafe_b64encode(digest))
    return lambda blob: fernet.decrypt(blob).decode()


@dataclass(frozen=True, slots=True)
class Dropped:
    company: str
    title: str
    kept_id: str
    kept_label: str
    dropped_id: str
    dropped_label: str
    # The dropped copy's events (kind, when), which aren't carried.
    events: list[tuple[str, str]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class SharedSource:
    source: str
    external_id: str
    job_id: str
    label: str
    other_job_id: str
    other_label: str


@dataclass(frozen=True, slots=True)
class Ambiguous:
    company: str
    title: str
    label: str
    ids: list[str]
    others: list[str]


@dataclass(frozen=True, slots=True)
class AccountConflict:
    tenant: str
    kept_email: str
    kept_label: str
    other_email: str
    other_label: str


@dataclass(frozen=True, slots=True)
class WatchDisagreement:
    name: str
    kept: bool
    kept_label: str
    values: list[tuple[str, bool]]


@dataclass(frozen=True, slots=True)
class AnswerDifference:
    key: str
    kept_label: str
    kept_answer: str
    other_label: str
    other_answer: str


@dataclass(slots=True)
class Counts:
    label: str
    applications: int
    jobs: int
    accounts: int
    watchlist: int
    answers: int
    feeds: int

    def line(self) -> str:
        return (
            f"{self.label}: {self.applications} applications, {self.jobs} jobs, "
            f"{self.accounts} accounts, {self.watchlist} watched companies, "
            f"{self.answers} answers, {self.feeds} feeds"
        )


@dataclass(slots=True)
class Report:
    bundles: list[Counts] = field(default_factory=list)
    merged: Counts | None = None
    dropped: list[Dropped] = field(default_factory=list)
    ambiguous: list[Ambiguous] = field(default_factory=list)
    shared_sources: list[SharedSource] = field(default_factory=list)
    conflicts: list[AccountConflict] = field(default_factory=list)
    watch: list[WatchDisagreement] = field(default_factory=list)
    answers: list[AnswerDifference] = field(default_factory=list)

    def lines(self) -> list[str]:
        out = [c.line() for c in self.bundles]
        if self.merged is not None:
            out.append(self.merged.line())
        out.extend(
            f"DUPLICATE {d.company} / {d.title}: kept {d.kept_id} ({d.kept_label}), dropped "
            f"{d.dropped_id} ({d.dropped_label})"
            + "".join(f"; its event {kind} {when} not carried" for kind, when in d.events)
            for d in self.dropped
        )
        out.extend(
            f"AMBIGUOUS {a.company} / {a.title}: {', '.join(a.ids)} ({a.label}) matches "
            f"{', '.join(a.others)}; kept them all"
            for a in self.ambiguous
        )
        out.extend(
            f"SOURCE {x.source} {x.external_id}: given to job {x.job_id} ({x.label}), not "
            f"{x.other_job_id} ({x.other_label})"
            for x in self.shared_sources
        )
        out.extend(
            f"ACCOUNT CONFLICT {c.tenant}: kept {c.kept_email} ({c.kept_label}), not "
            f"{c.other_email} ({c.other_label})"
            for c in self.conflicts
        )
        for w in self.watch:
            seen = ", ".join(f"{label}={watched}" for label, watched in w.values)
            out.append(f"WATCH {w.name}: kept watched={w.kept} ({w.kept_label}); {seen}")
        out.extend(_answer_lines(self.answers))
        return out


def _answer_lines(differences: Iterable[AnswerDifference]) -> list[str]:
    return [
        f"ANSWER {d.key!r}: kept {d.kept_answer!r} ({d.kept_label}), not {d.other_answer!r} "
        f"({d.other_label})"
        for d in differences
    ]


@dataclass(slots=True)
class Plan:
    revisions: list[tuple[str, str | None]]
    # By normalized name; "watch" holds the watchlist fields when the company is on it.
    companies: dict[str, dict[str, Any]]
    # Each {"job", "company" (normalized name), "sources"}.
    jobs: list[dict[str, Any]]
    # Each {"application", "job_id", "events"}.
    applications: list[dict[str, Any]]
    accounts: list[Account]
    answers: list[BankAnswer]
    feeds: list[str]


def _counts(bundle: Bundle, accounts: int) -> Counts:
    jobs = {e["job"]["id"] for e in bundle.applications}
    return Counts(
        bundle.label,
        len(bundle.applications),
        len(jobs),
        accounts,
        len(bundle.watchlist),
        len(bundle.answers),
        len(bundle.feeds),
    )


def merge(bundles: Sequence[Bundle], accounts: Sequence[list[Account]]) -> tuple[Plan, Report]:
    """Bundles come in precedence order: the first wins a tie. Touches no database."""
    report = Report(bundles=[_counts(b, len(a)) for b, a in zip(bundles, accounts, strict=True)])
    applications, jobs = _merge_applications(bundles, report)
    watched = _merge_watchlist(bundles, report)
    companies: dict[str, dict[str, Any]] = {}
    for job in jobs:
        known = companies.setdefault(job["company"], dict(job["company_row"]) | {"watch": None})
        for col in COMPANY_COLUMNS:
            if known.get(col) is None:
                known[col] = job["company_row"].get(col)
    for normalized, row in watched.items():
        companies.setdefault(normalized, {col: row.get(col) for col in COMPANY_COLUMNS})
        companies[normalized]["watch"] = row
    answers, differences = merge_answers([(b.label, b.answers) for b in bundles])
    report.answers = differences
    feeds = list(dict.fromkeys(f for b in bundles for f in b.feeds))
    merged_accounts = _merge_accounts(accounts, report)
    plan = Plan(
        revisions=[(b.label, b.revision) for b in bundles],
        companies=companies,
        jobs=[{k: v for k, v in j.items() if k not in ("company_row", "label")} for j in jobs],
        applications=applications,
        accounts=merged_accounts,
        answers=answers,
        feeds=feeds,
    )
    report.merged = Counts(
        "merged",
        len(applications),
        len(jobs),
        len(merged_accounts),
        len(watched),
        len(answers),
        len(feeds),
    )
    return plan, report


@dataclass(slots=True)
class _Node:
    bundle: int
    job: dict[str, Any]
    company: dict[str, Any]
    sources: list[dict[str, Any]]
    entries: list[dict[str, Any]] = field(default_factory=list)

    @property
    def company_key(self) -> str:
        return normalize_company_name(self.company["name"])


def _merge_applications(
    bundles: Sequence[Bundle], report: Report
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    applications: list[dict[str, Any]] = []
    jobs: list[dict[str, Any]] = []
    for members in _same_job_groups(bundles, report):
        candidates = [(n, e) for n in members for e in n.entries]
        kept, _ = min(candidates, key=lambda c: _preference(c[0], c[1]))
        sources = {(s["source"], s["external_id"]): s for s in kept.sources}
        for node in members:
            for source in node.sources:
                sources.setdefault((source["source"], source["external_id"]), source)
        for same in _same_applications(members):
            node, best = min(same, key=lambda c: _preference(c[0], c[1]))
            report.dropped.extend(
                Dropped(
                    company=other.company["name"],
                    title=other.job["title"],
                    kept_id=best["application"]["id"],
                    kept_label=bundles[node.bundle].label,
                    dropped_id=entry["application"]["id"],
                    dropped_label=bundles[other.bundle].label,
                    events=[(e["kind"], e["created_at"]) for e in entry["events"]],
                )
                for other, entry in same
                if entry is not best
            )
            applications.append(
                {
                    "application": best["application"],
                    "job_id": kept.job["id"],
                    "events": best["events"],
                }
            )
        jobs.append(
            {
                "job": dict(kept.job),
                "company": kept.company_key,
                "company_row": kept.company,
                "sources": list(sources.values()),
                "label": bundles[kept.bundle].label,
            }
        )
    _share_sources(jobs, report)
    _retire_reposts([j["job"] for j in jobs])
    return applications, jobs


def _same_applications(members: list[_Node]) -> list[list[tuple[_Node, dict[str, Any]]]]:
    """The group's applications, gathered into those that are one application: the same id, or
    the only application on each copy of the job. Any other stands alone and is kept."""
    pairs = [(n, e) for n in members for e in n.entries]
    if len(members) > 1 and all(len(n.entries) == 1 for n in members):
        return [pairs]
    by_id: dict[str, list[tuple[_Node, dict[str, Any]]]] = {}
    for node, entry in pairs:
        by_id.setdefault(entry["application"]["id"], []).append((node, entry))
    return list(by_id.values())


def _share_sources(jobs: list[dict[str, Any]], report: Report) -> None:
    # A listing's (source, external_id) is unique, so jobs kept apart can't both hold it; the
    # first keeps it, or the import would fold the others back into that job.
    holder: dict[tuple[str, str], dict[str, Any]] = {}
    for job in jobs:
        mine = []
        for source in job["sources"]:
            key = (source["source"], source["external_id"])
            if key not in holder:
                holder[key] = job
                mine.append(source)
            elif holder[key] is not job:
                first = holder[key]
                report.shared_sources.append(
                    SharedSource(
                        source=key[0],
                        external_id=key[1],
                        job_id=first["job"]["id"],
                        label=first["label"],
                        other_job_id=job["job"]["id"],
                        other_label=job["label"],
                    )
                )
        job["sources"] = mine


def _same_job_groups(bundles: Sequence[Bundle], report: Report) -> list[list[_Node]]:
    nodes: list[_Node] = []
    by_job: dict[tuple[int, str], int] = {}
    for b, bundle in enumerate(bundles):
        for entry in bundle.applications:
            key = (b, entry["job"]["id"])
            if key not in by_job:
                by_job[key] = len(nodes)
                nodes.append(_Node(b, entry["job"], entry["company"], entry["sources"]))
            nodes[by_job[key]].entries.append(entry)

    # Each job's matches in each other bundle. Within one database two jobs are distinct.
    matches: dict[tuple[int, int], list[int]] = {}
    for i, first in enumerate(nodes):
        for j in range(i + 1, len(nodes)):
            other = nodes[j]
            if first.bundle != other.bundle and (
                _same_job(first, other) or _same_application(first, other)
            ):
                matches.setdefault((i, other.bundle), []).append(j)
                matches.setdefault((j, first.bundle), []).append(i)

    parent = list(range(len(nodes)))
    held = [{n.bundle} for n in nodes]

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    # Only a match each side makes with nothing else is the same job; anything looser could
    # fold several real applications into one, so those all stay and are listed instead.
    for (i, _), found in matches.items():
        if len(found) != 1:
            report.ambiguous.append(_ambiguous(bundles, nodes[i], [nodes[j] for j in found]))
            continue
        [j] = found
        if matches[(j, nodes[i].bundle)] != [i] or j < i:
            continue
        ri, rj = find(i), find(j)
        if ri == rj:
            continue
        if held[ri] & held[rj]:
            report.ambiguous.append(_ambiguous(bundles, nodes[i], [nodes[j]]))
            continue
        parent[rj] = ri
        held[ri] |= held[rj]

    groups: dict[int, list[_Node]] = {}
    for i, node in enumerate(nodes):
        groups.setdefault(find(i), []).append(node)
    return list(groups.values())


def _ambiguous(bundles: Sequence[Bundle], node: _Node, found: list[_Node]) -> Ambiguous:
    return Ambiguous(
        company=node.company["name"],
        title=node.job["title"],
        label=bundles[node.bundle].label,
        ids=[e["application"]["id"] for e in node.entries],
        others=[e["application"]["id"] for n in found for e in n.entries],
    )


def retired_key(dedupe_key: str, job_id: uuid.UUID) -> str:
    # As services.jobs._retire: the older posting hands its dedupe key on to the newer one.
    return f"{dedupe_key[:55]}~{job_id.hex[:8]}"


def _retire_reposts(jobs: list[dict[str, Any]]) -> None:
    by_key: dict[str, list[dict[str, Any]]] = {}
    for job in jobs:
        by_key.setdefault(job["dedupe_key"], []).append(job)
    for same in by_key.values():
        same.sort(key=lambda j: datetime.fromisoformat(j["created_at"]))
        for job in same[:-1]:
            job["dedupe_key"] = retired_key(job["dedupe_key"], uuid.UUID(job["id"]))


def _preference(node: _Node, entry: dict[str, Any]) -> tuple[bool, bool, str, int]:
    app = entry["application"]
    applied = app.get("applied_at")
    # Normalised to UTC so the strings sort as times.
    when = datetime.fromisoformat(applied).astimezone(UTC).isoformat() if applied else ""
    return (app["outcome"] == ApplicationOutcome.NONE, applied is None, when, node.bundle)


def _same_application(a: _Node, b: _Node) -> bool:
    ids = {e["application"]["id"] for e in a.entries}
    return any(e["application"]["id"] in ids for e in b.entries)


def _same_job(a: _Node, b: _Node) -> bool:
    ja, jb = a.job, b.job
    ats_a, ats_b = (ja["ats_provider"], ja["ats_job_id"]), (jb["ats_provider"], jb["ats_job_id"])
    if ja["ats_job_id"] and ats_a == ats_b:
        return True
    keys_a = {(s["source"], s["external_id"]) for s in a.sources}
    if any((s["source"], s["external_id"]) in keys_a for s in b.sources):
        return True
    if ja["dedupe_key"] == jb["dedupe_key"] and not _reposted(ats_a, ats_b):
        return True
    return _same_by_apply_url(a, b)


def _reposted(a: tuple[Any, Any], b: tuple[Any, Any]) -> bool:
    # Two listings under one company, title and location: the role posted anew.
    return bool(a[1] and b[1] and a != b)


def _same_by_apply_url(a: _Node, b: _Node) -> bool:
    # The rule services.jobs._find_by_apply_url uses: a job carried over with a stale location
    # misses on its dedupe key while its apply URL still names the listing.
    ja, jb = a.job, b.job
    if not (_listing_url(ja["apply_url"]) and _listing_url(jb["apply_url"])):
        return False
    if not (
        same_url(ja["apply_url"], jb["apply_url"]) and same_url(jb["apply_url"], ja["apply_url"])
    ):
        return False
    if a.company_key != b.company_key or normalize_text(ja["title"]) != normalize_text(jb["title"]):
        return False
    listed = (ja["ats_provider"], ja["ats_job_id"]) != (jb["ats_provider"], jb["ats_job_id"])
    return not (ja["ats_job_id"] and jb["ats_job_id"] and listed)


def _listing_url(url: str | None) -> bool:
    parts = urlsplit(url or "")
    if not parts.path.rstrip("/") or parts.fragment or parts.hostname == GMAIL_HOST:
        return False
    return names_listing(url or "")


def _merge_watchlist(bundles: Sequence[Bundle], report: Report) -> dict[str, dict[str, Any]]:
    seen: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for bundle in bundles:
        for row in bundle.watchlist:
            seen.setdefault(normalize_company_name(row["name"]), []).append((bundle.label, row))
    merged: dict[str, dict[str, Any]] = {}
    for normalized, rows in seen.items():
        label, kept = next(((lb, r) for lb, r in rows if r["watch_source"] == "user"), rows[0])
        merged[normalized] = kept
        if len({r["watched"] for _, r in rows}) > 1:
            report.watch.append(
                WatchDisagreement(
                    name=kept["name"],
                    kept=kept["watched"],
                    kept_label=label,
                    values=[(lb, r["watched"]) for lb, r in rows],
                )
            )
    return merged


def _newness(account: Account) -> tuple[datetime, datetime, datetime, datetime]:
    oldest = datetime.min.replace(tzinfo=UTC)
    return (
        account.last_used_at or oldest,
        account.verified_at or oldest,
        account.link_opened_at or oldest,
        account.created_at or oldest,
    )


def _merge_accounts(accounts: Sequence[list[Account]], report: Report) -> list[Account]:
    by_tenant: dict[str, list[Account]] = {}
    for bundle_accounts in accounts:
        for account in bundle_accounts:
            by_tenant.setdefault(account.tenant, []).append(account)
    merged = []
    for tenant, held in by_tenant.items():
        # max keeps the first of equals, so the earlier bundle wins a tie.
        kept = max(held, key=_newness)
        same = [a for a in held if (a.email, a.password) == (kept.email, kept.password)]
        for other in held:
            if (other.email, other.password) != (kept.email, kept.password):
                report.conflicts.append(
                    AccountConflict(tenant, kept.email, kept.label, other.email, other.label)
                )
        merged.append(
            Account(
                tenant=tenant,
                provider=kept.provider,
                email=kept.email,
                password=kept.password,
                verified_at=_earliest(a.verified_at for a in same),
                last_used_at=max((a.last_used_at for a in same if a.last_used_at), default=None),
                link_opened_at=max(
                    (a.link_opened_at for a in same if a.link_opened_at), default=None
                ),
                created_at=_earliest(a.created_at for a in same),
                label=kept.label,
                # Any install's ask counts toward the day's one reset (or Resend); a failed
                # one only stops the password it was about.
                password_reset_at=max(
                    (a.password_reset_at for a in held if a.password_reset_at), default=None
                ),
                verify_resent_at=max(
                    (a.verify_resent_at for a in held if a.verify_resent_at), default=None
                ),
                register_tried_at=max(
                    (a.register_tried_at for a in held if a.register_tried_at), default=None
                ),
                reset_failed_at=max(
                    (a.reset_failed_at for a in same if a.reset_failed_at), default=None
                ),
            )
        )
    return merged


def _earliest(values: Iterable[datetime | None]) -> datetime | None:
    return min((v for v in values if v is not None), default=None)


def answer_key(answer: BankAnswer) -> str:
    if answer.question:
        return answer.question
    if answer.field:
        return answer.field
    return " ".join(answer.patterns[0].lower().split())


def merge_answers(
    sources: Sequence[tuple[str, list[BankAnswer]]],
    *,
    ask_each_time: Collection[str] = (),
    skipped: list[tuple[BankAnswer, str]] | None = None,
) -> tuple[list[BankAnswer], list[AnswerDifference]]:
    """The first source is kept whole; each later one adds only answers to questions not yet
    answered. A different answer to one already answered is listed, not taken. Later answers to
    a question in `ask_each_time` go to `skipped`: a saved answer would stop it being asked."""
    if not sources:
        return [], []
    (base_label, base), *rest = sources
    merged = list(base)
    held: dict[str, tuple[str, BankAnswer]] = {}
    for answer in base:
        held.setdefault(answer_key(answer), (base_label, answer))
    differences: list[AnswerDifference] = []
    for label, answers in rest:
        for answer in answers:
            key = answer_key(answer)
            if answer.question in ask_each_time:
                if skipped is not None:
                    skipped.append((answer, label))
            elif key not in held:
                held[key] = (label, answer)
                merged.append(answer)
            elif held[key][1].answer != answer.answer:
                kept_label, kept = held[key]
                differences.append(
                    AnswerDifference(key, kept_label, kept.answer, label, answer.answer)
                )
    return merged, differences


@dataclass(slots=True)
class Applied:
    companies: int = 0
    reused_companies: int = 0
    jobs: int = 0
    reused_jobs: int = 0
    applications: int = 0
    present_applications: int = 0
    events: int = 0
    accounts: int = 0
    present_tenants: list[str] = field(default_factory=list)

    def lines(self) -> list[str]:
        out = [
            f"Wrote {self.companies} companies ({self.reused_companies} already there), "
            f"{self.jobs} jobs ({self.reused_jobs} already there), {self.applications} "
            f"applications ({self.present_applications} already there), {self.events} events, "
            f"{self.accounts} accounts"
        ]
        out.extend(f"ACCOUNT {t}: already there, left as it is" for t in self.present_tenants)
        return out


def check_revisions(plan: Plan, db: str | None, head: str) -> None:
    if db != head:
        raise CarryOverError(
            f"the database is at revision {db}, not the head {head}; run the migrations first"
        )
    check_bundle_revisions(plan, head)


def check_bundle_revisions(plan: Plan, head: str) -> None:
    stale = [f"{label} ({rev})" for label, rev in plan.revisions if rev != head]
    if stale:
        raise CarryOverError(
            f"these bundles weren't made at the head revision {head}: {', '.join(stale)}; "
            "migrate their database and export again"
        )


async def apply_plan(
    session: AsyncSession, plan: Plan, cipher: TokenCipher, *, head: str
) -> Applied:
    """Write the plan in the caller's transaction. Safe to run again: whatever is already there
    is reused or skipped."""
    check_revisions(plan, await db_revision(session), head)
    done = Applied()
    company_ids: dict[str, uuid.UUID] = {}
    for normalized, row in plan.companies.items():
        company_ids[normalized] = await _put_company(session, normalized, row, done)
    job_ids: dict[str, uuid.UUID] = {}
    for item in plan.jobs:
        job_ids[item["job"]["id"]] = await _put_job(session, item, company_ids, done)
    for item in plan.applications:
        app_id = uuid.UUID(item["application"]["id"])
        if await session.get(Application, app_id) is not None:
            done.present_applications += 1
            continue
        cols = _load(Application, item["application"], APPLICATION_COLUMNS)
        session.add(Application(job_id=job_ids[item["job_id"]], **cols))
        await session.flush()
        done.applications += 1
        for event in item["events"]:
            session.add(
                Event(
                    entity_type=EntityType.APPLICATION.value,
                    entity_id=app_id,
                    **_load(Event, event, EVENT_COLUMNS),
                )
            )
            done.events += 1
    for account in plan.accounts:
        exists = await session.scalar(
            select(AtsAccount.id).where(AtsAccount.tenant == account.tenant)
        )
        if exists is not None:
            done.present_tenants.append(account.tenant)
            continue
        session.add(
            AtsAccount(
                tenant=account.tenant,
                provider=AtsProvider(account.provider),
                email=account.email,
                encrypted_password=cipher.encrypt(account.password),
                verified_at=account.verified_at,
                link_opened_at=account.link_opened_at,
                last_used_at=account.last_used_at,
                created_at=account.created_at,
                password_reset_at=account.password_reset_at,
                verify_resent_at=account.verify_resent_at,
                register_tried_at=account.register_tried_at,
                reset_failed_at=account.reset_failed_at,
            )
        )
        done.accounts += 1
    await session.flush()
    return done


async def _put_company(
    session: AsyncSession, normalized: str, row: dict[str, Any], done: Applied
) -> uuid.UUID:
    cols = _load(Company, row, ("name", "domain", "ats_provider", "ats_slug", "careers_url"))
    watch = row.get("watch")
    company = await session.scalar(select(Company).where(Company.normalized_name == normalized))
    if company is None:
        company = Company(normalized_name=normalized, **cols)
        session.add(company)
        done.companies += 1
    else:
        done.reused_companies += 1
    if watch is not None:
        fields = _load(Company, watch, WATCH_COLUMNS)
        company.watched = fields["watched"]
        company.watch_source = fields["watch_source"]
        for col in ("ats_provider", "ats_slug", "careers_url"):
            if fields[col] is not None:
                setattr(company, col, fields[col])
    await session.flush()
    return company.id


async def _put_job(
    session: AsyncSession,
    item: dict[str, Any],
    company_ids: dict[str, uuid.UUID],
    done: Applied,
) -> uuid.UUID:
    cols = _load(Job, item["job"], JOB_COLUMNS)
    sources = [_load(JobSourceRecord, s, SOURCE_COLUMNS) for s in item["sources"]]
    job = await _existing_job(session, cols, sources)
    if job is None:
        await _hand_on_key(session, cols)
        job = Job(company_id=company_ids[item["company"]], **cols)
        session.add(job)
        await session.flush()
        done.jobs += 1
    else:
        done.reused_jobs += 1
    for source in sources:
        await session.execute(
            insert(JobSourceRecord)
            .values(job_id=job.id, **source)
            .on_conflict_do_nothing(
                index_elements=[JobSourceRecord.source, JobSourceRecord.external_id]
            )
        )
    return job.id


async def _existing_job(
    session: AsyncSession, cols: dict[str, Any], sources: list[dict[str, Any]]
) -> Job | None:
    job = await session.get(Job, cols["id"])
    if job is None and cols["ats_job_id"] is not None:
        job = await session.scalar(
            select(Job).where(
                Job.ats_provider == cols["ats_provider"], Job.ats_job_id == cols["ats_job_id"]
            )
        )
    if job is None:
        same_key = await session.scalar(select(Job).where(Job.dedupe_key == cols["dedupe_key"]))
        if same_key is not None and not _reposted(_listing(same_key), _listing(cols)):
            job = same_key
    for source in sources:
        if job is not None:
            break
        job = await session.scalar(
            select(Job)
            .join(JobSourceRecord)
            .where(
                JobSourceRecord.source == source["source"],
                JobSourceRecord.external_id == source["external_id"],
            )
        )
    return job


@dataclass(slots=True)
class AnswersResult:
    in_file: int
    added: int
    differences: list[AnswerDifference]
    feeds: list[str] | None
    feeds_kept: int
    skipped: list[tuple[BankAnswer, str]] = field(default_factory=list)

    def lines(self) -> list[str]:
        out = [f"Answers: {self.in_file} in profile.yaml, {self.added} added from the bundles"]
        out.extend(_answer_lines(self.differences))
        out.extend(
            f"SKIPPED {a.question!r} from {label}: it's set to be asked on each form"
            for a, label in self.skipped
        )
        if self.feeds is None:
            out.append(f"Feeds: left as they were ({self.feeds_kept} already set)")
        else:
            out.append(f"Feeds: set to {', '.join(self.feeds) or 'none'}")
        return out


def merge_answers_into_files(settings: Settings, bundles: Sequence[Bundle]) -> AnswersResult:
    profile_path, prefs_path = settings.profile_path, settings.preferences_path
    for path in (profile_path, prefs_path):
        if not path.is_file():
            raise CarryOverError(f"no {path.name} at {path}; finish onboarding first")
    with locked(profile_path):
        profile = load_profile(profile_path)
        sources = [("profile.yaml", list(profile.answer_bank))]
        skipped: list[tuple[BankAnswer, str]] = []
        merged, differences = merge_answers(
            sources + [(b.label, b.answers) for b in bundles],
            ask_each_time=set(profile.ask_each_time),
            skipped=skipped,
        )
        if merged != profile.answer_bank:
            write_yaml(profile_path, profile.model_copy(update={"answer_bank": merged}))
    feeds: list[str] | None = None
    with locked(prefs_path):
        prefs = load_preferences(prefs_path)
        kept = len(prefs.discovery.feeds)
        if not prefs.discovery.feeds:
            feeds = list(dict.fromkeys(f for b in bundles for f in b.feeds))
            if feeds:
                discovery = prefs.discovery.model_copy(update={"feeds": feeds})
                write_yaml(prefs_path, prefs.model_copy(update={"discovery": discovery}))
    return AnswersResult(
        in_file=len(profile.answer_bank),
        added=len(merged) - len(profile.answer_bank),
        differences=differences,
        feeds=feeds,
        feeds_kept=kept,
        skipped=skipped,
    )


async def verify_passwords(session: AsyncSession, settings: Settings) -> tuple[int, int]:
    cipher = TokenCipher(settings)
    good = bad = 0
    for blob in await session.scalars(select(AtsAccount.encrypted_password)):
        try:
            cipher.decrypt(blob)
        except TokenStoreError:
            bad += 1
        else:
            good += 1
    return good, bad


def _listing(job: Job | dict[str, Any]) -> tuple[Any, Any]:
    if isinstance(job, Job):
        return job.ats_provider, job.ats_job_id
    return job["ats_provider"], job["ats_job_id"]


async def _hand_on_key(session: AsyncSession, cols: dict[str, Any]) -> None:
    """A job already holding this one's dedupe key is another posting of the role; the older
    of the two gives the key up."""
    held = await session.scalar(select(Job).where(Job.dedupe_key == cols["dedupe_key"]))
    if held is None:
        return
    if held.created_at <= cols["created_at"]:
        held.dedupe_key = retired_key(held.dedupe_key, held.id)
        await session.flush()
    else:
        cols["dedupe_key"] = retired_key(cols["dedupe_key"], cols["id"])
