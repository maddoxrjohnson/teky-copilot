"""The scoreboard and backlog of practice runs: how many forms Teky filled to Review, and
what stopped the rest, grouped so the same failure on different jobs is one line."""

import json
import re
import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.apply.adapters import POSTING_CLOSED, WORKDAY_ACCOUNT, adapter_for
from teky.apply.adapters.base import CAPTCHA_AFTER_SUBMIT, CODE_REQUESTED
from teky.apply.adapters.ibm import CODE_MISSING, GOOGLE_SIGN_IN
from teky.apply.adapters.icims import ICIMS_SIGN_IN
from teky.apply.adapters.workday_account import ALREADY_APPLIED, SIGN_IN_FAILED, VERIFY_EMAIL
from teky.apply.browser import artifacts_for
from teky.db.models import Application, Event, Job, PreparedForm
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import EntityType
from teky.services.applying import NO_COMPANY_LINK
from teky.services.practice import FILLS, fillable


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
        GOOGLE_SIGN_IN,
        CODE_MISSING,
        "a login or a new account",
        "never talks to that platform",
        "refusing to contact",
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


def build_report(apps: Sequence[PracticeApp], *, open_jobs: int, copilot_only: int) -> Report:
    tallies: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    clusters: dict[tuple[str, str, str], Cluster] = {}
    for app in apps:
        if not app.tried:
            continue
        tally = tallies[app.adapter]
        tally[0] += app.filled
        tally[1] += 1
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
    )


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


async def collect(session: AsyncSession) -> tuple[list[PracticeApp], int, int]:
    """Practice applications as they stand, and (open jobs, those with no link to fill).
    Only reads."""
    rows = (
        await session.execute(
            select(Application.id, Application.status, Application.failure_reason, Job.apply_url)
            .join(Job, Job.id == Application.job_id)
            .where(Application.practice.is_(True))
            .order_by(Application.created_at, Application.id)
        )
    ).all()
    ids = [r[0] for r in rows]
    latest: dict[uuid.UUID, Event] = {}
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
    forms = {
        app_id: (adapter, fields)
        for app_id, adapter, fields in await session.execute(
            select(PreparedForm.application_id, PreparedForm.adapter, PreparedForm.fields).where(
                PreparedForm.application_id.in_(ids)
            )
        )
    }
    apps = []
    for app_id, status, failure, url in rows:
        # One namespace for every stop: the adapter the form was filled with, or the one that
        # handles its link (a pure lookup on the URL).
        adapter, fields = forms.get(app_id, (adapter_for(url).name, []))
        apps.append(_app(app_id, adapter, status, failure, event=latest.get(app_id), fields=fields))
    jobs = list(await session.scalars(select(Job).where(Job.closed_at.is_(None))))
    return apps, len(jobs), sum(1 for j in jobs if not fillable(j))


def _app(
    app_id: uuid.UUID,
    ats: str,
    status: ApplicationStatus,
    failure: str | None,
    *,
    event: Event | None,
    fields: list[dict[str, Any]],
) -> PracticeApp:
    if event is None:
        # No fill at all: tailoring gave up, or there was no company link to fill.
        if status is ApplicationStatus.NEEDS_HUMAN and failure:
            code = "no_link" if failure == NO_COMPANY_LINK else "page"
            return PracticeApp(app_id, ats, True, False, (RawStop(code, failure),))
        return PracticeApp(app_id, ats, False, False)
    payload = event.payload
    fill = f"{event.created_at.astimezone(UTC):%Y-%m-%dT%H:%M:%S.%f}|{event.id}"
    if event.kind == "prepare_failed":
        stop = RawStop("prepare_failed", str(payload.get("reason", "")))
        return PracticeApp(app_id, ats, True, False, (stop,), fill)
    labels = {f.get("key"): str(f.get("label", "")) for f in fields}
    stops = tuple(
        RawStop(
            str(b.get("reason", "page")),
            str(b.get("detail", "")),
            labels.get(b.get("field_key"), ""),
        )
        for b in payload.get("blockers", [])
    )
    return PracticeApp(app_id, ats, True, not stops, stops, fill)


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


def render(report: Report, before: dict[str, Any] | None, when: datetime) -> str:
    prev_ats = (before or {}).get("by_ats", {})
    prev_kinds = (before or {}).get("stops_by_kind", {})
    out = [
        "# Practice scoreboard",
        "",
        f"Report of {when:%Y-%m-%d %H:%M} UTC. " + _headline(report, before) + ".",
        "",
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
        "open_jobs": report.open_jobs,
        "copilot_only": report.copilot_only,
        "stops_by_kind": report.stops_by_kind,
        "last_fill": report.last_fill,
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
    (out_dir / "scoreboard.md").write_text(render(report, before, when))
    numbers.write_text(json.dumps(scoreboard_json(report, when, before), indent=2) + "\n")
    backlog = backlog_json(report, artifacts_dir)
    (out_dir / "backlog.json").write_text(json.dumps(backlog, indent=2) + "\n")
    lines = [_headline(report, before)]
    for c in report.clusters[:5]:
        lines.append(f"{c.count:>3}  {c.kind.value:<10}  {c.adapter}  {c.reason}  [{c.label}]")
    lines.append(f"Written to {out_dir}")
    return "\n".join(lines) + "\n"
