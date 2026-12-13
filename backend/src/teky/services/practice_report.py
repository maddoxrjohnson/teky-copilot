"""The scoreboard and backlog of practice runs: how many forms Teky filled to Review, and
what stopped the rest, grouped so the same failure on different jobs is one line."""

import json
import re
import uuid
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from statistics import median
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from teky.apply.adapters import POSTING_CLOSED, WORKDAY_ACCOUNT, adapter_for
from teky.apply.adapters.base import CAPTCHA_AFTER_SUBMIT, CODE_REQUESTED, SITE_DOWN
from teky.apply.adapters.generic import SUCCESSFACTORS_SIGN_IN
from teky.apply.adapters.ibm import CODE_MISSING, GOOGLE_SIGN_IN
from teky.apply.adapters.icims import ICIMS_SIGN_IN
from teky.apply.adapters.oracle import (
    ORACLE_CODE,
    ORACLE_EMAIL_GATE,
    ORACLE_GATE_ERROR,
    ORACLE_INTERNAL,
    ORACLE_REFUSED,
    ORACLE_TERMS,
)
from teky.apply.adapters.taleo import (
    TALEO_ACCOUNT_START,
    TALEO_BOXES_START,
    TALEO_KNOWN_START,
    TALEO_MADE_START,
    TALEO_NOT_MADE_START,
)
from teky.apply.adapters.workday import STEP_SEPARATOR, WORKDAY_BUSY
from teky.apply.adapters.workday_account import ALREADY_APPLIED, SIGN_IN_FAILED, VERIFY_EMAIL
from teky.apply.browser import artifacts_for
from teky.db.models import Application, Company, Event, Job, PreparedForm
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import EntityType
from teky.services.applying import DRY_RUN_REASON, NO_COMPANY_LINK
from teky.services.harness_sync import STATE_FILE, HarnessSyncError, read_state
from teky.services.practice import FILLS, QUINN_POOL, fillable, picked_quinn


class Kind(StrEnum):
    # Teky had the answer or should have handled it, and the fill broke.
    MECHANICAL = "mechanical"
    # A question Teky should work out itself.
    ANSWERABLE = "answerable"
    # Only Maddox knows.
    PERSONAL = "personal"
    # A CAPTCHA, a login wall, a closed posting.
    POLICY = "policy"
    LINK_MISS = "link_miss"


# Blocker reasons that are a question sent to a person (see escalation.Reason).
QUESTION = ("required_unanswered", "low_confidence")
CODES = (*QUESTION, "fill_mismatch", "upload_failed", "prepare_failed", "no_link", "page")

# Keyword rules against the lowercased reason, detail and label.
LINK_WORDS = (NO_COMPANY_LINK.lower(), "copilot")
# What a person has to get past, or where Teky isn't let in; the constants are the adapters' own.
POLICY_WORDS = tuple(
    w.lower()
    for w in (
        POSTING_CLOSED,
        CODE_REQUESTED,
        CAPTCHA_AFTER_SUBMIT,
        WORKDAY_ACCOUNT,
        VERIFY_EMAIL,
        SIGN_IN_FAILED,
        ALREADY_APPLIED,
        ICIMS_SIGN_IN,
        ORACLE_EMAIL_GATE,
        ORACLE_TERMS,
        ORACLE_REFUSED,
        ORACLE_INTERNAL,
        ORACLE_CODE,
        ORACLE_GATE_ERROR,
        SUCCESSFACTORS_SIGN_IN,
        GOOGLE_SIGN_IN,
        CODE_MISSING,
        SITE_DOWN,
        WORKDAY_BUSY,
        "a login or a new account",
        "never talks to that platform",
        "server error (http",
        "refusing to contact",
        # CURRENT_EMPLOYER names the company, so only its fixed start is matched.
        "this is your current employer",
        # Taleo's account stop names the host, so only its fixed start is matched.
        TALEO_ACCOUNT_START.lower(),
        TALEO_KNOWN_START.lower(),
        TALEO_MADE_START.lower(),
        TALEO_NOT_MADE_START.lower(),
        TALEO_BOXES_START.lower(),
    )
)
CAPTCHA = re.compile(r"captcha|turnstile|datadome")
PERSONAL_WORDS = (
    "disability",
    "disabled",
    "veteran",
    "protected",
    "race",
    "ethnic",
    "gender",
    "sexual orientation",
    "hispanic",
    "self-identif",
    "eeo",
    "nda",
    "non-disclosure",
    "relationship",
    "affirm",
    "attest",
    "certify",
    "criminal",
    "convicted",
)
# Quinn-type jobs are filled as Maddox, so a question about the experienced applicant those
# roles want (his experience, clearance, pay) stops where Maddox's answer can't go.
QUINN_OWN_WORDS = (
    "years of experience",
    "years experience",
    "experience with",
    "experience in",
    "clearance",
    "salary",
    "compensation",
    "pay expectation",
    "expected pay",
    "desired pay",
)


def classify(code: str, detail: str, label: str = "") -> Kind:
    """The kind of one stop. `code` is the blocker's reason, or "prepare_failed" for a fill that
    crashed, or "no_link" for an application that never had a form to fill."""
    text = f"{detail} {label}".lower()
    if code in QUESTION:
        # A question is judged by what it asks; "login" or "failed" in its text mean nothing.
        if any(_word(w, text) for w in PERSONAL_WORDS):
            return Kind.PERSONAL
        return Kind.ANSWERABLE
    if code == "no_link" or any(w in text for w in LINK_WORDS):
        return Kind.LINK_MISS
    if code == "prepare_failed":
        # Any crash is a breakage, unless it was Teky refusing the host.
        blocked = "refusing to contact" in text or "blockedhosterror" in text
        return Kind.POLICY if blocked else Kind.MECHANICAL
    if CAPTCHA.search(text) or any(w in text for w in POLICY_WORDS):
        return Kind.POLICY
    return Kind.MECHANICAL


def _word(word: str, text: str) -> bool:
    # "nda" and "race" would otherwise match inside "calendar" and "embrace".
    return re.search(rf"\b{re.escape(word)}", text) is not None


# A quote opening after a space or bracket, so the apostrophes in "couldn't" are left alone.
_QUOTED = re.compile(r"""(?<!\w)(['"]).*?\1(?!\w)""")
_HAS_DIGIT = re.compile(r"\S*\d\S*")
_SPACES = re.compile(r"\s+")


def normalize(text: str) -> str:
    """Lowercase, with quoted values and anything with a digit (ids, scores) blanked, so the
    same failure on different jobs reads the same."""
    text = _QUOTED.sub("_", text.lower())
    return _SPACES.sub(" ", _HAS_DIGIT.sub("#", text)).strip(" .:;")[:160]


def _label(text: str) -> str:
    return _SPACES.sub(" ", text.lower().replace("*", "")).strip()


@dataclass(frozen=True, slots=True)
class RawStop:
    code: str
    detail: str
    label: str = ""
    field_key: str = ""


@dataclass(frozen=True, slots=True)
class PracticeApp:
    id: uuid.UUID
    adapter: str
    # Has had a fill (or ended with a reason), rather than still waiting for one.
    tried: bool
    # The latest fill got to Review with nothing for a person.
    filled: bool
    stops: tuple[RawStop, ...] = ()
    # When its latest fill happened, as a string that sorts by time; empty if none.
    last_fill: str = ""
    # The steps of a multi-step form its latest fill read, in order; empty when the form
    # doesn't record them.
    steps: tuple[str, ...] = ()
    # The latest fill read a form, rather than crashing or stopping at a wall before one.
    reached: bool = False
    # When its first fill happened (same format as last_fill); empty if none. Whether that one
    # got to Review with nothing for a person, whatever later fills did.
    first_fill: str = ""
    first_filled: bool = False
    pool: str = "maddox"

    @property
    def stop_count(self) -> int:
        """Distinct fields (or page problems) left for a person."""
        return len({s.field_key or _split(s)[0] or s.detail for s in self.stops})


@dataclass(frozen=True, slots=True)
class Tally:
    filled: int = 0
    tried: int = 0

    @property
    def percent(self) -> int:
        return round(100 * self.filled / self.tried) if self.tried else 0


@dataclass(slots=True)
class Cluster:
    adapter: str
    reason: str
    label: str
    kind: Kind
    application_ids: list[uuid.UUID] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.application_ids)

    @property
    def key(self) -> str:
        return f"{self.adapter} | {self.reason} | {self.label}"


@dataclass(frozen=True, slots=True)
class Report:
    total: Tally
    by_ats: dict[str, Tally]
    open_jobs: int
    copilot_only: int
    stops_by_kind: dict[str, int]
    clusters: list[Cluster]
    # The newest fill of any practice application: what tells a new practice run from a re-report.
    last_fill: str = ""
    # Depth: how far fills get even when they don't reach Review.
    # Medians over the applications whose latest fill reached a form.
    median_stops: float = 0
    median_stops_by_ats: dict[str, float] = field(default_factory=dict)
    past_first_page: int = 0
    before_form: int = 0
    # How many applications got no further than each step.
    furthest_steps: dict[str, int] = field(default_factory=dict)
    # Applications first filled within FIRST_TRY_DAYS: how many got to Review on that first fill.
    first_try: Tally = Tally()
    # Per practice pool; a Quinn-type fill whose only stops ask Quinn's own details counts as
    # reaching Review.
    by_pool: dict[str, Tally] = field(default_factory=dict)


FIRST_TRY_DAYS = 7


def _clock(at: datetime) -> str:
    return f"{at.astimezone(UTC):%Y-%m-%dT%H:%M:%S.%f}"


def _stamp(event: Event) -> str:
    return f"{_clock(event.created_at)}|{event.id}"


def build_report(
    apps: Sequence[PracticeApp],
    *,
    open_jobs: int,
    copilot_only: int,
    when: datetime | None = None,
) -> Report:
    since = _clock((when or datetime.now(UTC)) - timedelta(days=FIRST_TRY_DAYS))
    new = [a for a in apps if a.first_fill and a.first_fill >= since]
    tallies: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    stop_counts: dict[str, list[int]] = defaultdict(list)
    clusters: dict[tuple[str, str, str], Cluster] = {}
    for app in apps:
        if not app.tried:
            continue
        tally = tallies[app.adapter]
        tally[0] += app.filled
        tally[1] += 1
        if app.reached:
            stop_counts[app.adapter].append(app.stop_count)
        for stop in app.stops:
            label, reason = _split(stop)
            key = (app.adapter, reason, label)
            cluster = clusters.get(key)
            if cluster is None:
                # From the key, not this stop's raw text, so it doesn't depend on which job
                # came first.
                cluster = clusters[key] = Cluster(*key, _kind(reason, label))
            if app.id not in cluster.application_ids:
                cluster.application_ids.append(app.id)
    ordered = sorted(clusters.values(), key=lambda c: (-c.count, c.adapter, c.reason, c.label))
    tried = [a for a in apps if a.tried]
    on_form = [a.stop_count for a in tried if a.reached]
    pools: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for app in tried:
        pools[app.pool][0] += app.filled or _only_quinn_own(app)
        pools[app.pool][1] += 1
    by_kind = {k.value: 0 for k in Kind}
    for cluster in ordered:
        by_kind[cluster.kind.value] += cluster.count
    return Report(
        total=Tally(sum(t[0] for t in tallies.values()), sum(t[1] for t in tallies.values())),
        by_ats={ats: Tally(*t) for ats, t in sorted(tallies.items())},
        open_jobs=open_jobs,
        copilot_only=copilot_only,
        stops_by_kind=by_kind,
        clusters=ordered,
        last_fill=max((a.last_fill for a in apps), default=""),
        median_stops=median(on_form) if on_form else 0,
        median_stops_by_ats={ats: median(n) for ats, n in sorted(stop_counts.items())},
        past_first_page=sum(len(a.steps) > 1 for a in tried),
        before_form=sum(not a.reached for a in tried),
        furthest_steps=dict(Counter(a.steps[-1] for a in tried if a.steps).most_common()),
        first_try=Tally(sum(a.first_filled for a in new), len(new)),
        by_pool={pool: Tally(*t) for pool, t in sorted(pools.items())},
    )


def _only_quinn_own(app: PracticeApp) -> bool:
    if app.pool != QUINN_POOL or not app.stops:
        return False
    for stop in app.stops:
        label, reason = _split(stop)
        if stop.code not in QUESTION or not any(
            _word(w, f"{reason} {label}") for w in QUINN_OWN_WORDS
        ):
            return False
    return True


def _split(stop: RawStop) -> tuple[str, str]:
    """The normalized (label, reason) a stop is clustered under."""
    detail, label = stop.detail, stop.label
    # Details of a question or a mismatch start with the field's label, which names the field
    # when the stored form couldn't.
    if stop.code in (*QUESTION, "fill_mismatch") and ": " in detail:
        prefix, detail = detail.split(": ", 1)
        label = label or prefix
    text = normalize(detail)
    return _label(label), text if stop.code == "page" else f"{stop.code}: {text}"


def _kind(reason: str, label: str) -> Kind:
    code = next((c for c in CODES if reason.startswith(f"{c}: ")), "page")
    return classify(code, reason.removeprefix(f"{code}: "), label)


async def collect(
    session: AsyncSession, *, real: bool = False
) -> tuple[list[PracticeApp], int, int]:
    """Practice applications as they stand, and (open jobs, those with no link to fill); with
    `real`, the real applications that stopped for a person or failed instead, and (0, 0).
    Only reads."""
    which = (
        Application.practice.is_(False)
        & Application.status.in_(STUCK)
        # On a dry-run stack every approved application parks here; it isn't stuck.
        & Application.failure_reason.is_distinct_from(DRY_RUN_REASON)
        if real
        else Application.practice.is_(True)
    )
    rows = (
        await session.execute(
            select(
                Application.id,
                Application.status,
                Application.failure_reason,
                Job.apply_url,
                picked_quinn(),
            )
            .join(Job, Job.id == Application.job_id)
            .where(which)
            .order_by(Application.created_at, Application.id)
        )
    ).all()
    ids = [r[0] for r in rows]
    latest: dict[uuid.UUID, Event] = {}
    first: dict[uuid.UUID, Event] = {}
    for event in await session.scalars(
        select(Event)
        .where(
            Event.entity_type == EntityType.APPLICATION,
            Event.entity_id.in_(ids),
            Event.kind.in_(FILLS),
        )
        .order_by(Event.created_at, Event.id)
    ):
        latest[event.entity_id] = event
        first.setdefault(event.entity_id, event)
    moved: dict[uuid.UUID, Event] = {}
    if real:
        for event in await session.scalars(
            select(Event)
            .where(
                Event.entity_type == EntityType.APPLICATION,
                Event.entity_id.in_(ids),
                Event.kind == "status_changed",
            )
            .order_by(Event.created_at, Event.id)
        ):
            if event.payload.get("to") in STUCK:
                moved[event.entity_id] = event
    forms = {
        form.application_id: form
        for form in await session.scalars(
            select(PreparedForm).where(PreparedForm.application_id.in_(ids))
        )
    }
    apps = []
    for app_id, status, failure, url, quinn in rows:
        form = forms.get(app_id)
        # One namespace for every stop: the adapter the form was filled with, or the one that
        # handles its link (a pure lookup on the URL).
        adapter = form.adapter if form else adapter_for(url).name
        fields = form.fields if form else []
        read = _read_this_run(form) if form else []
        app = _app(
            app_id,
            adapter,
            status,
            failure,
            event=latest.get(app_id),
            first=first.get(app_id),
            fields=fields,
            read=read,
        )
        if real:
            app = _stuck_after_fill(app, failure, latest.get(app_id), moved.get(app_id))
        apps.append(replace(app, pool=QUINN_POOL) if quinn else app)
    if real:
        return apps, 0, 0
    jobs = list(
        await session.scalars(
            select(Job).options(selectinload(Job.sources)).where(Job.closed_at.is_(None))
        )
    )
    return apps, len(jobs), sum(1 for j in jobs if not fillable(j))


STUCK = (ApplicationStatus.NEEDS_HUMAN, ApplicationStatus.CAPTCHA, ApplicationStatus.FAILED)


def _stuck_after_fill(
    app: PracticeApp, failure: str | None, fill: Event | None, moved: Event | None
) -> PracticeApp:
    """A real application can stop after its form was filled clean or its questions were
    answered (at submit, say); its own reason says why then, not the fill's stops."""
    # A fill and the move it caused share a transaction, so they share a timestamp; a move in a
    # later transaction (a submit, or answering the questions) is strictly later.
    after = moved is not None and (fill is None or moved.created_at > fill.created_at)
    # With no fill, _app already filed the stop under the application's own reason.
    if app.stops and (fill is None or not after):
        return app
    stop = RawStop("page", failure or "stopped with no reason recorded")
    return replace(app, tried=True, filled=False, stops=(stop,))


def _app(
    app_id: uuid.UUID,
    ats: str,
    status: ApplicationStatus,
    failure: str | None,
    *,
    event: Event | None,
    first: Event | None,
    fields: list[dict[str, Any]],
    read: list[dict[str, Any]],
) -> PracticeApp:
    if event is None:
        # No fill at all: tailoring gave up, or there was no company link to fill.
        if status is ApplicationStatus.NEEDS_HUMAN and failure:
            code = "no_link" if failure == NO_COMPANY_LINK else "page"
            return PracticeApp(app_id, ats, True, False, (RawStop(code, failure),))
        return PracticeApp(app_id, ats, False, False)
    payload = event.payload
    fill = _stamp(event)
    first_fill = _stamp(first) if first else ""
    first_filled = (
        first is not None and first.kind != "prepare_failed" and not first.payload.get("blockers")
    )
    if event.kind == "prepare_failed":
        # The stored form, if any, is from an earlier fill.
        stop = RawStop("prepare_failed", str(payload.get("reason", "")))
        return PracticeApp(
            app_id,
            ats,
            True,
            False,
            (stop,),
            fill,
            first_fill=first_fill,
            first_filled=first_filled,
        )
    labels = {f.get("key"): str(f.get("label", "")) for f in fields}
    stops = tuple(
        RawStop(
            str(b.get("reason", "page")),
            str(b.get("detail", "")),
            labels.get(b.get("field_key"), ""),
            str(b.get("field_key") or ""),
        )
        for b in payload.get("blockers", [])
    )
    return PracticeApp(
        app_id,
        ats,
        True,
        not stops,
        stops,
        fill,
        _steps(read),
        bool(read),
        first_fill,
        first_filled,
    )


def _read_this_run(form: PreparedForm) -> list[dict[str, Any]]:
    """The stored fields this fill read off the page: a person's earlier answers for pages it
    never reached are stored too, but weren't filled."""
    filled = {f.get("field_key") for f in form.fill_report}
    carried = {
        a.get("field_key")
        for a in form.answers
        if a.get("source") == "human" and a.get("field_key") not in filled
    }
    return [f for f in form.fields if f.get("key") not in carried]


def _steps(fields: list[dict[str, Any]]) -> tuple[str, ...]:
    # Workday keys each field by the step it was read on.
    keys = (str(f.get("key", "")) for f in fields)
    return tuple(dict.fromkeys(k.split(STEP_SEPARATOR, 1)[0] for k in keys if STEP_SEPARATOR in k))


def _signed(n: int) -> str:
    return f"{n:+d}"


def _headline(report: Report, before: dict[str, Any] | None) -> str:
    total = report.total
    line = f"Filled automatically to Review: {total.filled} of {total.tried} ({total.percent}%)"
    if before is not None:
        prev = Tally(**before["total"])
        line += (
            f", {_signed(total.percent - prev.percent)} pts, {_signed(total.filled - prev.filled)}"
            f" filled, {_signed(total.tried - prev.tried)} tried since the last practice run"
        )
    return line


def _depth(report: Report, before: dict[str, Any] | None) -> str:
    prev = (before or {}).get("depth") or {}
    # Numbers saved before the median left out apps that never reached a form don't compare.
    if "median_stops_on_form" not in prev:
        prev = {}

    def change(n: int, key: str) -> str:
        return f" ({_signed(n - prev[key])})" if prev else ""

    median_stops = report.median_stops
    was = f" (was {prev['median_stops_on_form']:g})" if prev else ""
    return (
        f"Depth: median {median_stops:g} stop{'' if median_stops == 1 else 's'} per app that "
        f"reached a form{was}, {report.past_first_page} past their first page"
        f"{change(report.past_first_page, 'past_first_page')}, {report.before_form} stopped "
        f"before any form{change(report.before_form, 'stopped_before_form')}"
    )


def _first_try(report: Report) -> str:
    t = report.first_try
    if not t.tried:
        return f"First try: no new apps in the last {FIRST_TRY_DAYS} days"
    return (
        f"First try (apps first filled in the last {FIRST_TRY_DAYS} days): {t.filled} of "
        f"{t.tried} reached Review ({t.percent}%)"
    )


def _pools(report: Report) -> str | None:
    if set(report.by_pool) <= {"maddox"}:
        return None
    each = ", ".join(
        f"{pool} {t.filled} of {t.tried} ({t.percent}%)" for pool, t in report.by_pool.items()
    )
    return (
        f"By pool: {each}; a Quinn-type fill stopped only by questions on his experience, "
        "clearance or pay counts as reached"
    )


def _conflicts(conflicts: Sequence[dict[str, Any]]) -> list[str]:
    return [
        f"Account sync conflict on {c.get('tenant')} ({c.get('direction')}): kept "
        f"{c.get('kept')}, not {c.get('other')}; sort it out by hand"
        for c in conflicts
    ]


def render(
    report: Report,
    before: dict[str, Any] | None,
    when: datetime,
    conflicts: Sequence[dict[str, Any]] = (),
) -> str:
    prev_ats = (before or {}).get("by_ats", {})
    prev_kinds = (before or {}).get("stops_by_kind", {})
    out = [
        "# Practice scoreboard",
        "",
        f"Report of {when:%Y-%m-%d %H:%M} UTC. " + _headline(report, before) + ".",
        "",
        _depth(report, before) + ".",
        "",
        _first_try(report) + ".",
        "",
    ]
    if pools := _pools(report):
        out += [pools + ".", ""]
    out += [f"**{line}.**" for line in _conflicts(conflicts)]
    if conflicts:
        out.append("")
    out += [
        "| System | Filled to Review | Rate | Since last |",
        "| --- | --- | --- | --- |",
    ]
    for ats, tally in report.by_ats.items():
        old = Tally(**prev_ats[ats]) if ats in prev_ats else None
        change = _signed(tally.percent - old.percent) + " pts" if old else "new"
        out.append(f"| {ats} | {tally.filled} of {tally.tried} | {tally.percent}% | {change} |")
    share = round(100 * report.copilot_only / report.open_jobs) if report.open_jobs else 0
    out += [
        "",
        f"Copilot-only (no fillable link): {report.copilot_only} of {report.open_jobs} open "
        f"jobs ({share}%).",
        "",
        "| Stops by kind | Count | Since last |",
        "| --- | --- | --- |",
    ]
    for kind, n in report.stops_by_kind.items():
        change = _signed(n - prev_kinds[kind]) if kind in prev_kinds else "new"
        out.append(f"| {kind} | {n} | {change} |")
    if report.furthest_steps:
        out += ["", "| Furthest step | Apps |", "| --- | --- |"]
        out += [f"| {step} | {n} |" for step, n in report.furthest_steps.items()]
    out += ["", "## Top clusters", "", "| Count | Kind | System | Reason | Field |"]
    out.append("| --- | --- | --- | --- | --- |")
    for c in report.clusters[:10]:
        out.append(f"| {c.count} | {c.kind.value} | {c.adapter} | {c.reason} | {c.label} |")
    return "\n".join(out) + "\n"


def scoreboard_json(
    report: Report, when: datetime, baseline: dict[str, Any] | None = None
) -> dict[str, Any]:
    snapshot = _snapshot(report, when)
    return {**snapshot, "baseline": baseline} if baseline else snapshot


def _snapshot(report: Report, when: datetime) -> dict[str, Any]:
    return {
        "generated_at": when.isoformat(),
        "total": {"filled": report.total.filled, "tried": report.total.tried},
        "by_ats": {a: {"filled": t.filled, "tried": t.tried} for a, t in report.by_ats.items()},
        "by_pool": {p: {"filled": t.filled, "tried": t.tried} for p, t in report.by_pool.items()},
        "open_jobs": report.open_jobs,
        "copilot_only": report.copilot_only,
        "stops_by_kind": report.stops_by_kind,
        "last_fill": report.last_fill,
        "first_try": {
            "days": FIRST_TRY_DAYS,
            "filled": report.first_try.filled,
            "tried": report.first_try.tried,
        },
        "depth": {
            "median_stops_on_form": report.median_stops,
            "median_stops_on_form_by_ats": report.median_stops_by_ats,
            "past_first_page": report.past_first_page,
            "stopped_before_form": report.before_form,
            "furthest_steps": report.furthest_steps,
        },
    }


def _newest_trace(artifacts_dir: Path, app_id: uuid.UUID) -> Path | None:
    # Older ones are from before the fixes that mattered.
    traces = artifacts_for(artifacts_dir, app_id).glob("trace-*.zip")
    return max(traces, key=lambda p: p.stat().st_mtime, default=None)


def backlog_json(report: Report, artifacts_dir: Path) -> list[dict[str, Any]]:
    return [
        {
            "key": c.key,
            "adapter": c.adapter,
            "reason": c.reason,
            "label": c.label,
            "kind": c.kind.value,
            "count": c.count,
            "application_ids": [str(i) for i in c.application_ids],
            "traces": [str(p) for i in c.application_ids if (p := _newest_trace(artifacts_dir, i))],
        }
        for c in report.clusters
    ]


async def jobs_for(session: AsyncSession, report: Report) -> dict[uuid.UUID, dict[str, Any]]:
    """The job (link, company, title, place, whether it's gone) of each application in the
    report's clusters."""
    ids = {i for c in report.clusters for i in c.application_ids}
    rows = await session.execute(
        select(Application.id, Job.apply_url, Company.name, Job.title, Job.location, Job.closed_at)
        .join(Job, Job.id == Application.job_id)
        .join(Company, Company.id == Job.company_id)
        .where(Application.id.in_(ids))
    )
    # Shaped as `practice seed` input, so the lists can be fed to a persona harness as they are.
    return {
        app_id: {
            "apply_url": url,
            "company": company,
            "title": title,
            "location": location,
            "closed": closed is not None,
            "hosted_app_id": str(app_id),
        }
        for app_id, url, company, title, location, closed in rows.all()
    }


def real_json(
    report: Report, jobs: Mapping[uuid.UUID, dict[str, Any]], *, profile: bool, apps: int
) -> dict[str, Any]:
    # Read by agents helping someone else: what got stuck and where, never what was typed,
    # failure text beyond the cluster key, or trace paths.
    return {
        "profile": profile,
        "apps": apps,
        "clusters": [
            {
                "key": c.key,
                "kind": c.kind.value,
                "count": c.count,
                "app_ids": [str(i) for i in c.application_ids],
                "jobs": [jobs[i] for i in c.application_ids if i in jobs],
            }
            for c in report.clusters
        ],
    }


def _baseline(saved: dict[str, Any] | None, report: Report) -> dict[str, Any] | None:
    """The numbers to compare with: the saved report if a fill happened since it was taken (it
    is then the state before the latest run), else the baseline it already had, so reporting
    again without a new run keeps the trend."""
    if saved is None:
        return None
    if saved.get("last_fill", "") != report.last_fill:
        return {k: v for k, v in saved.items() if k != "baseline"}
    return saved.get("baseline")


def write(report: Report, out_dir: Path, artifacts_dir: Path, when: datetime) -> str:
    """Writes the scoreboard and the backlog; returns the short summary to print. Changes are
    shown against the numbers as they stood before the latest practice run."""
    out_dir.mkdir(parents=True, exist_ok=True)
    numbers = out_dir / "scoreboard.json"
    try:
        saved = json.loads(numbers.read_text())
    except (OSError, ValueError):
        saved = None
    before = _baseline(saved, report)
    try:
        conflicts = read_state(out_dir / STATE_FILE).get("conflicts") or []
    except HarnessSyncError as exc:
        conflicts = [{"tenant": "?", "direction": "?", "kept": "?", "other": str(exc)}]
    (out_dir / "scoreboard.md").write_text(render(report, before, when, conflicts))
    numbers.write_text(json.dumps(scoreboard_json(report, when, before), indent=2) + "\n")
    backlog = backlog_json(report, artifacts_dir)
    (out_dir / "backlog.json").write_text(json.dumps(backlog, indent=2) + "\n")
    lines = [_headline(report, before), _depth(report, before), _first_try(report)]
    if pools := _pools(report):
        lines.append(pools)
    lines += _conflicts(conflicts)
    for c in report.clusters[:5]:
        lines.append(f"{c.count:>3}  {c.kind.value:<10}  {c.adapter}  {c.reason}  [{c.label}]")
    lines.append(f"Written to {out_dir}")
    return "\n".join(lines) + "\n"
