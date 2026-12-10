"""Turns a practice run's trace into a fixture a fix can be tested against first: each page the
fill went through, with the person's details swapped for the test persona's, and the prepared
form beside them. Only reads; no browser, network or LLM."""

import html
import json
import re
import shutil
import uuid
import zipfile
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.apply.browser import artifacts_for
from teky.db.models import Application, Job, PreparedForm
from teky.services.practice import NotPractice

# Still the same page while at least this much of its controls are there, at the same address.
SAME_PAGE = 0.5
FILL_METHODS = frozenset(
    {
        "fill",
        "type",
        "press",
        "check",
        "uncheck",
        "setChecked",
        "selectOption",
        "setInputFiles",
        "keyboardPress",
        "keyboardType",
        "keyboardInsertText",
        "keyboardDown",
    }
)
INPUT_METHODS = FILL_METHODS | {"click", "dblclick", "tap"}
# How much of a page's form must be showing for a click on it to be answering it.
REVEALED = 0.25
# How a snapshot's iframe names the frame it shows.
SNAPSHOT_SRC = "/snapshot/"

# Not about the person, or what forms list for everyone (skills, dates, yes/no codes); swapping
# these would rewrite the page's own options and job text.
SKIP_KEYS = frozenset(
    {
        "id",
        "tags",
        "kind",
        "patterns",
        "tech",
        "section",
        "start",
        "form_start",
        "end",
        "graduation",
        "earliest_start",
        "coursework",
        "skills",
        "eeo",
        "work_authorization",
        "languages",
        "currency",
    }
)
# Answers that name one of the form's own options rather than something written.
OPTION_KINDS = frozenset({"choice", "yes_no", "number"})
NAME_KEYS = frozenset({"first", "middle", "last", "preferred_name", "name"})
# Shorter values (states, "No", "BS") and these words are left alone and not checked: they show
# up on every form, and swapping them would break its option lists.
MIN_LEN = 4
STOPWORDS = frozenset(
    {
        "none",
        "n/a",
        "true",
        "false",
        "other",
        "decline",
        "male",
        "female",
        "remote",
        "present",
        "current",
        "english",
        "united states",
        "united states of america",
        "usa",
    }
)

# The leak check also looks for each word of these values on its own. Not project names:
# they're made of everyday words ("Pulse", "Atlas") that forms show for themselves.
WORDY_KEYS = frozenset({"org", "school", "location", "city"})
# Words that name no one: an employer or school is known by its other words.
GENERIC_WORDS = frozenset(
    [
        "university",
        "college",
        "institute",
        "institution",
        "school",
        "state",
        "community",
        "technology",
        "technologies",
        "technical",
        "polytechnic",
        "academy",
        "labs",
        "laboratory",
        "laboratories",
        "systems",
        "health",
        "healthcare",
        "group",
        "company",
        "corporation",
        "corp",
        "incorporated",
        "international",
        "national",
        "global",
        "american",
        "services",
        "solutions",
        "software",
        "engineering",
        "research",
        "center",
        "centre",
        "department",
        "science",
        "sciences",
        "studies",
        "foundation",
        "association",
        "society",
        "club",
        "team",
        "project",
        "projects",
        "robotics",
        "data",
        "cloud",
        "digital",
        "network",
        "networks",
        "media",
        "financial",
        "bank",
        "capital",
        "partners",
        "consulting",
        "holdings",
        "industries",
        "enterprises",
        "north",
        "south",
        "east",
        "west",
        "central",
        "city",
        "county",
        "remote",
        "online",
        "campus",
        "hospital",
        "medical",
        "energy",
        "motors",
        "analytics",
        "intern",
        "summer",
        "fall",
        "spring",
        "winter",
        "high",
        "middle",
    ]
)
# Self-identification answers that are also every form's options.
EEO_WORDS = (
    frozenset(
        [
            "decline",
            "male",
            "female",
            "white",
            "black",
            "asian",
            "hispanic",
            "latino",
            "latina",
            "none",
            "true",
            "false",
        ]
    )
    | STOPWORDS
)

PERSONAL_LABEL = re.compile(
    r"gender|\bsex\b|\brace\b|ethnic|hispanic|latin[oax]|veteran|disab|sponsor|authori[sz]|visa"
    r"|citizen|clearance|pronoun|orientation|transgender|eligib|right to work|u\.?s\.? person"
    r"|itar\b|export control|lgbt|sexual|\bage\b|birth",
    re.IGNORECASE,
)
TYPED_KINDS = frozenset({"text", "textarea", "email", "tel", "url", "date"})

DROP_TAGS = frozenset({"SCRIPT", "NOSCRIPT", "LINK", "BASE", "META", "OBJECT", "EMBED"})
VOID = frozenset(
    {"AREA", "BR", "COL", "HR", "IMG", "INPUT", "PARAM", "SOURCE", "TRACK", "WBR", "COMMAND"}
)
URL_ATTRS = frozenset({"href", "action", "formaction", "xlink:href"})
OFFLINE_ATTRS = frozenset({"src", "srcset", "poster", "data", "nonce", "integrity"})
TOKEN_NAME = re.compile(
    r"csrf|xsrf|token|session|nonce|authenticity|captcha|cookie|signature|secret|\bsid\b|auth",
    re.IGNORECASE,
)
TYPED_INPUTS = frozenset(
    {"", "text", "email", "tel", "url", "search", "number", "password", "date", "datetime-local"}
    | {"month", "week", "time"}
)
TOKEN_VALUE = re.compile(r"(?=.*\d)(?=.*[A-Za-z])[A-Za-z0-9_\-+/=.:]{20,}")
CSS_URL = re.compile(r"url\([^)]*\)", re.IGNORECASE)


class NoTrace(Exception):
    def __init__(self, app_id: uuid.UUID) -> None:
        super().__init__(f"application {app_id} has no prepare trace to capture")


class Leaked(Exception):
    def __init__(self, field: str) -> None:
        super().__init__(f"{field} is still in the capture, so it was deleted")
        self.field = field


@dataclass(frozen=True, slots=True)
class Captured:
    out_dir: Path
    pages: int
    frames: int


@dataclass(frozen=True, slots=True)
class Frame:
    tree: Any
    host: str


@dataclass(frozen=True, slots=True)
class Page:
    tree: Any
    # Child frames with a form in them, by the id Playwright's snapshots point their iframe at.
    frames: dict[str, Frame]
    # Taken just before Teky's first click or keystroke on its form, so nothing is picked yet.
    pre_input: bool = False


# --- Trace snapshots -------------------------------------------------------------------------
# Playwright stores each frame's DOM as [tag, attrs, *children] lists, where an unchanged
# subtree is [[back, index]]: node `index` (post-order) of the snapshot `back` steps earlier.


class _Part:
    """One trace file. Each is a trace of its own, so back-references stay inside it."""

    def __init__(self, path: Path) -> None:
        self.frames: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
        # Where in the file each frame's snapshots were taken.
        self.taken: defaultdict[str, list[int]] = defaultdict(list)
        self.order: list[tuple[str, int]] = []
        self.inputs: set[str] = set()
        self.fills: set[str] = set()
        self._nodes: dict[tuple[str, int], list[Any]] = {}
        with zipfile.ZipFile(path) as z:
            for line in z.read("trace.trace").splitlines():
                event = json.loads(line)
                kind = event.get("type")
                if kind == "before" and event.get("method") in INPUT_METHODS:
                    self.inputs.add(str(event.get("callId")))
                    if event.get("method") in FILL_METHODS:
                        self.fills.add(str(event.get("callId")))
                elif kind == "frame-snapshot":
                    snap = event["snapshot"]
                    frame = snap["frameId"]
                    self.taken[frame].append(len(self.order))
                    self.frames[frame].append(snap)
                    self.order.append((frame, len(self.frames[frame]) - 1))

    def _post_order(self, frame: str, i: int) -> list[Any]:
        if (frame, i) not in self._nodes:
            out: list[Any] = []

            def visit(n: Any) -> None:
                if isinstance(n, str):
                    out.append(n)
                elif _element(n):
                    for child in n[2:]:
                        visit(child)
                    out.append(n)

            visit(self.frames[frame][i]["html"])
            self._nodes[(frame, i)] = out
        return self._nodes[(frame, i)]

    def resolve(self, n: Any, frame: str, i: int) -> Any:
        if isinstance(n, str):
            return n
        if isinstance(n, list) and n and isinstance(n[0], list):
            back, index = n[0]
            return self.resolve(self._post_order(frame, i - back)[index], frame, i - back)
        if _element(n):
            attrs = n[1] if len(n) > 1 and isinstance(n[1], dict) else {}
            return [n[0], attrs, *(self.resolve(c, frame, i) for c in n[2:])]
        return ""

    def child_frames(self, tree: Any, at: int) -> dict[str, Frame]:
        """The frames under `tree`'s iframes that hold a form, as they were at position `at`."""
        # A call snapshots the main frame first and its children right after.
        later = [p for p in self.taken.get(self.order[at][0], []) if p > at]
        until = later[0] if later else len(self.order)
        found: dict[str, Frame] = {}
        for frame_id in _iframe_ids(tree):
            positions = self.taken.get(frame_id, [])
            if not positions:
                continue
            # Its latest snapshot by then, else its first: frames are snapshotted less often.
            k = max((k for k, p in enumerate(positions) if p < until), default=0)
            snap = self.frames[frame_id][k]
            sub = self.resolve(snap["html"], frame_id, k)
            inner = self.child_frames(sub, at)
            if inner or any(True for _ in _controls(sub)):
                found[frame_id] = Frame(sub, urlsplit(snap.get("frameUrl", "")).hostname or "")
                found.update(inner)
        return found


@dataclass(frozen=True, slots=True)
class _Shot:
    part: _Part
    at: int
    place: tuple[str, str]
    controls: frozenset[str]
    # Taken just before an action that clicks, or one that types or picks.
    before_input: bool
    before_fill: bool


def _shots(parts: list[_Part]) -> Iterator[_Shot]:
    for part in parts:
        for at, (frame, i) in enumerate(part.order):
            snap = part.frames[frame][i]
            url = urlsplit(snap.get("frameUrl", ""))
            if not snap.get("isMainFrame") or url.scheme not in ("http", "https"):
                continue
            tree = part.resolve(snap["html"], frame, i)
            call = str(snap.get("callId")) if snap.get("phase") == "before" else ""
            controls = frozenset(_controls(tree))
            place = (url.netloc, url.path)
            yield _Shot(part, at, place, controls, call in part.inputs, call in part.fills)


def trace_pages(parts: list[Path]) -> list[Page]:
    """Each page the main frame went through, in order, as it was just before Teky started
    filling it (or as it last was, where nothing was filled)."""
    groups: list[list[_Shot]] = []
    for shot in _shots([_Part(p) for p in parts]):
        same_place = bool(groups) and groups[-1][-1].place == shot.place
        if same_place and not shot.controls and not groups[-1][-1].controls:
            groups[-1].append(shot)
            continue
        if groups and _passing(groups[-1]):
            groups.pop()
            same_place = bool(groups) and groups[-1][-1].place == shot.place
        if same_place and shot.controls:
            last = groups[-1][-1].controls
            # Questions revealed by earlier answers don't make a new page.
            if last and len(last & shot.controls) / len(last) >= SAME_PAGE:
                groups[-1].append(shot)
                continue
        groups.append([shot])
    pages = []
    for group in groups:
        final = _form(group[-1])
        # Teky picks options and radios by clicking, so any click once the form is there
        # counts; one before most of it is (Apply) only revealed it.
        answered = next(
            (
                s
                for s in group
                if s.before_input and s.controls and len(_form(s) & final) >= REVEALED * len(final)
            ),
            None,
        )
        chosen = answered or group[-1]
        tree = _tree(chosen)
        pages.append(Page(tree, chosen.part.child_frames(tree, chosen.at), answered is not None))
    return pages


def _tree(shot: _Shot) -> Any:
    frame, i = shot.part.order[shot.at]
    return shot.part.resolve(shot.part.frames[frame][i]["html"], frame, i)


def _form(shot: _Shot) -> frozenset[str]:
    """The page's controls, with those in its child frames."""
    tree = _tree(shot)
    inner = shot.part.child_frames(tree, shot.at)
    framed = {f"{fid} {c}" for fid, f in inner.items() for c in _controls(f.tree)}
    return shot.controls | framed


def _passing(group: list[_Shot]) -> bool:
    """A page with no form that Teky did nothing on, now left: a page loading, or a spinner
    between steps. One it clicked on (a job's Apply button) or ended on (Review) stays."""
    return not group[-1].controls and not any(s.before_input for s in group)


def _element(n: Any) -> bool:
    return isinstance(n, list) and bool(n) and isinstance(n[0], str)


def _controls(tree: Any) -> Iterator[str]:
    if not _element(tree):
        return
    tag, attrs = tree[0].upper(), tree[1]
    if tag in ("INPUT", "SELECT", "TEXTAREA") and str(attrs.get("type", "")).lower() != "hidden":
        yield str(attrs.get("id") or attrs.get("name") or attrs.get("aria-label") or tag)
    for child in tree[2:]:
        yield from _controls(child)


def _iframe_ids(tree: Any) -> Iterator[str]:
    if not _element(tree):
        return
    src = str(tree[1].get("src", ""))
    if tree[0].upper() in ("IFRAME", "FRAME") and src.startswith(SNAPSHOT_SRC):
        yield src.removeprefix(SNAPSHOT_SRC)
    for child in tree[2:]:
        yield from _iframe_ids(child)


# --- Scrubbing -------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Swap:
    field: str
    pattern: re.Pattern[str]
    replacement: str
    length: int


class Scrubber:
    def __init__(self, swaps: list[_Swap], checks: list[tuple[str, re.Pattern[str]]]) -> None:
        # Longest first, so a full name goes before the first name inside it.
        self.swaps = sorted(swaps, key=lambda s: -s.length)
        # What must not be left, beyond the values swapped whole: words of them on their own.
        self.words = checks

    @classmethod
    def from_docs(
        cls,
        real_profile: dict[str, Any],
        real_resume: dict[str, Any],
        persona_profile: dict[str, Any],
        persona_resume: dict[str, Any],
    ) -> "Scrubber":
        swaps: list[_Swap] = []
        checks: list[tuple[str, re.Pattern[str]]] = []
        seen: set[str] = set()

        def check(field: str, value: str) -> None:
            if len(value) >= MIN_LEN and value.casefold() not in STOPWORDS | GENERIC_WORDS:
                checks.append((field, _word_pattern(value)))

        def add(field: str, value: str, replacement: str, *, short_ok: bool = False) -> None:
            value = " ".join(value.split())
            folded = value.casefold()
            if folded in seen or folded == replacement.casefold():
                return
            if folded in STOPWORDS or len(value) < (2 if short_ok else MIN_LEN):
                return
            seen.add(folded)
            # A short name like "Max" only as written, or it would rewrite max-width in the CSS.
            pattern = _word_pattern(value, ignore_case=len(value) >= MIN_LEN)
            swaps.append(_Swap(field, pattern, replacement, len(value)))

        for doc, real, persona in (
            ("profile", real_profile, persona_profile),
            ("resume", real_resume, persona_resume),
        ):
            for path, key, value, theirs in _leaves(real, persona, doc):
                replacement = theirs if theirs is not None else f"Example {key.replace('_', ' ')}"
                add(path, value, replacement, short_ok=key in NAME_KEYS)
                if key in WORDY_KEYS:
                    # Its distinctive words alone, like an employer's name without "Inc".
                    for word in re.findall(r"[^\W_]+", value):
                        check(path, word)
                    check(path, value.split(",")[0].strip())
                if "@" in value and theirs and "@" in theirs:
                    add(f"{path} (user)", value.split("@")[0], theirs.split("@")[0])
                if value.startswith(("http://", "https://")):
                    for variant, mine in _url_variants(value, theirs or "https://example.com"):
                        add(f"{path} (link)", variant, mine)
        for field, value in _distinctive_answers(real_profile):
            check(field, value)
        for full, mine in _name_variants(real_profile, persona_profile):
            add("profile.legal_name (full)", full, mine)
        for field, phone in (
            ("profile.phone", real_profile.get("phone")),
            ("resume.contact.phone", (real_resume.get("contact") or {}).get("phone")),
        ):
            digits = re.sub(r"\D", "", str(phone or ""))[-10:]
            if len(digits) == 10:
                pattern = re.compile(
                    rf"(?<!\d)(?:\+?1[\s.-]?)?\(?{digits[:3]}\)?[\s.-]*{digits[3:6]}[\s.-]*"
                    rf"{digits[6:]}(?!\d)"
                )
                mine = str(persona_profile.get("phone", "")) or "555-0100"
                swaps.append(_Swap(field, pattern, mine, len(str(phone))))
        return cls(swaps, checks)

    def text(self, value: str) -> str:
        for swap in self.swaps:
            value = swap.pattern.sub(swap.replacement.replace("\\", "\\\\"), value)
        return value

    def leak(self, text: str, *, site: str = "") -> str | None:
        """The field of the first real value still in `text`, however it's escaped. A word
        the site shows itself (in `site`: the job's text, the form's labels and options) is
        the site's, not a leak."""
        forms = (text, html.unescape(text), unquote(text))
        for swap in self.swaps:
            if any(swap.pattern.search(f) for f in forms):
                return swap.field
        for field, pattern in self.words:
            if not pattern.search(site) and any(pattern.search(f) for f in forms):
                return field
        return None


def _distinctive_answers(profile: dict[str, Any]) -> Iterator[tuple[str, str]]:
    # Swapping these would rewrite every form's own options, so they're only looked for where
    # they're distinctive, like a code Teky uses ("two_or_more").
    for section in ("eeo", "work_authorization"):
        for key, value in (profile.get(section) or {}).items():
            if isinstance(value, str) and ("_" in value or value.casefold() not in EEO_WORDS):
                yield f"profile.{section}.{key}", value


def _word_pattern(value: str, *, ignore_case: bool = True) -> re.Pattern[str]:
    body = r"\s+".join(re.escape(part) for part in value.split())
    # An underscore ends a word here, so First_Last_Resume.pdf is caught too.
    return re.compile(rf"(?<![^\W_]){body}(?![^\W_])", re.IGNORECASE if ignore_case else 0)


def _leaves(real: Any, persona: Any, path: str) -> Iterator[tuple[str, str, str, str | None]]:
    """(path, key, real value, persona value at the same place) for each value worth hiding."""
    if isinstance(real, dict):
        option_answer = str(real.get("kind", "")) in OPTION_KINDS
        for key, value in real.items():
            if key in SKIP_KEYS or (key == "answer" and option_answer):
                continue
            theirs = persona.get(key) if isinstance(persona, dict) else None
            for leaf in _leaves(value, theirs, f"{path}.{key}"):
                yield leaf if leaf[1] else (leaf[0], str(key), leaf[2], leaf[3])
    elif isinstance(real, list):
        for i, value in enumerate(real):
            theirs = persona[i] if isinstance(persona, list) and i < len(persona) else None
            yield from _leaves(value, theirs, f"{path}[{i}]")
    elif isinstance(real, str | int | float) and not isinstance(real, bool | date):
        theirs = persona if isinstance(persona, str | int | float) else None
        yield path, "", str(real), None if theirs is None else str(theirs)


def _url_variants(url: str, persona_url: str) -> Iterator[tuple[str, str]]:
    mine = urlsplit(persona_url)
    bare = re.sub(r"^https?://(www\.)?", "", url).rstrip("/")
    yield bare, f"{mine.netloc}{mine.path}".removeprefix("www.").rstrip("/")
    handle = bare.rsplit("/", 1)[-1] if "/" in bare else ""
    if handle:
        yield handle, mine.path.rstrip("/").rsplit("/", 1)[-1] or "example"


def _name_variants(real: dict[str, Any], persona: dict[str, Any]) -> Iterator[tuple[str, str]]:
    def parts(doc: dict[str, Any]) -> tuple[str, str, str]:
        name = doc.get("legal_name") or {}
        return str(name.get("first", "")), str(name.get("middle", "")), str(name.get("last", ""))

    first, middle, last = parts(real)
    p_first, p_middle, p_last = parts(persona)
    if not (first and last):
        return
    if middle:
        yield f"{first} {middle} {last}", " ".join(p for p in (p_first, p_middle, p_last) if p)
    yield f"{first} {last}", f"{p_first} {p_last}"
    yield f"{last}, {first}", f"{p_last}, {p_first}"
    yield f"{last} {first}", f"{p_last} {p_first}"
    if preferred := real.get("preferred_name"):
        yield f"{preferred} {last}", f"{persona.get('preferred_name') or p_first} {p_last}"


# --- Rendering -------------------------------------------------------------------------------


def render(tree: Any, scrub: Scrubber, frame_files: dict[str, str] | None = None) -> str:
    out: list[str] = ["<!DOCTYPE html>"]
    frame_files = frame_files or {}

    def visit(n: Any, parent: str) -> None:
        if isinstance(n, str):
            text = scrub.text(n)
            if parent == "STYLE":
                out.append(CSS_URL.sub("url()", text).replace("</", "<\\/"))
            else:
                out.append(html.escape(text, quote=False))
            return
        if not _element(n):
            return
        tag = n[0].upper()
        if tag in DROP_TAGS or re.search(r"[\s=<>/]", n[0]):
            return
        out.append(f"<{n[0].lower()}")
        src = str(n[1].get("src", "")).removeprefix(SNAPSHOT_SRC)
        if tag in ("IFRAME", "FRAME") and src in frame_files:
            out.append(f' src="{html.escape(frame_files[src])}"')
        for name, value in _attrs(tag, n[1]):
            out.append(f' {name}="{html.escape(scrub.text(value))}"')
        out.append(">")
        # A textarea's text is what was typed into it.
        if tag in VOID or tag == "TEXTAREA":
            if tag == "TEXTAREA":
                out.append("</textarea>")
            return
        for child in n[2:]:
            visit(child, tag)
        out.append(f"</{n[0].lower()}>")

    visit(tree, "")
    return "".join(out) + "\n"


def _attrs(tag: str, attrs: dict[str, Any]) -> Iterator[tuple[str, str]]:
    names = " ".join(str(attrs.get(k, "")) for k in ("name", "id"))
    kind = str(attrs.get("type", "")).lower()
    secret_element = bool(TOKEN_NAME.search(names)) or (tag == "INPUT" and kind == "hidden")
    # React mirrors what's typed into the value attribute.
    typed = tag == "INPUT" and kind in TYPED_INPUTS
    for name, raw in attrs.items():
        low, value = name.lower(), str(raw)
        if low == "__playwright_shadow_root_":
            yield "shadowrootmode", "open"
            continue
        # What Teky typed and the page's scroll state; the fixture is the page, not the answers.
        if low.startswith(("on", "__playwright")) or low in OFFLINE_ATTRS:
            continue
        if typed and low == "value":
            continue
        secret = TOKEN_NAME.search(low) or (secret_element and low in ("value", "content"))
        if secret or (low.startswith("data-") and TOKEN_VALUE.fullmatch(value)):
            value = ""
        elif low in URL_ATTRS:
            value = _bare_url(value)
        elif low == "style":
            value = CSS_URL.sub("url()", value)
        yield name, value


def _bare_url(value: str) -> str:
    # Only the path: a host would send a test's click to the live site, and queries and
    # fragments are where links carry session ids and tokens.
    parts = urlsplit(value)
    if parts.scheme not in ("", "http", "https"):
        return "#" if parts.scheme != "mailto" else ""
    return parts.path.split(";", 1)[0]


# --- The capture -----------------------------------------------------------------------------


def trace_parts(artifacts_dir: Path, app_id: uuid.UUID) -> list[Path]:
    """The files of the newest prepare run's trace, in order: a run is traced in parts around
    what must stay out of it (trace-prepare-<stamp>.zip, then -2, -3...)."""
    runs: defaultdict[str, list[tuple[int, Path]]] = defaultdict(list)
    for path in artifacts_for(artifacts_dir, app_id).glob("trace-prepare-*.zip"):
        if m := re.fullmatch(r"(trace-prepare-[^-]+)(?:-(\d+))?\.zip", path.name):
            runs[m[1]].append((int(m[2] or 1), path))
    if not runs:
        return []
    newest = max(runs.values(), key=lambda run: max(p.stat().st_mtime for _, p in run))
    return [p for _, p in sorted(newest)]


async def form_summary(session: AsyncSession, app_id: uuid.UUID) -> dict[str, Any]:
    row = (
        await session.execute(
            select(
                Application.status,
                Application.failure_reason,
                Job.apply_url,
                Job.title,
                Job.description,
            )
            .join(Job, Job.id == Application.job_id)
            .where(Application.id == app_id, Application.practice.is_(True))
        )
    ).one_or_none()
    if row is None:
        raise NotPractice([app_id])
    status, failure, apply_url, title, description = row
    form = await session.scalar(select(PreparedForm).where(PreparedForm.application_id == app_id))
    summary: dict[str, Any] = {
        "application_id": str(app_id),
        "status": status.value,
        "apply_host": urlsplit(apply_url).hostname or "",
        "adapter": form.adapter if form else None,
        "stops": [failure] if failure else [],
        # Not written out: what the site itself says, for the leak check.
        "site": [title or "", description or ""],
        "blockers": [],
        "fields": [],
    }
    if form is None:
        return summary
    summary["blockers"] = form.blockers
    answers = {a.get("field_key"): a for a in form.answers}
    unanswered = {u.get("field_key"): u.get("reason") for u in form.unanswered}
    fills = {f.get("field_key"): f for f in form.fill_report}
    for f in form.fields:
        key = f.get("key")
        answer = answers.get(key) or {}
        value = answer.get("value")
        fill = fills.get(key) or {}
        summary["fields"].append(
            {
                "key": key,
                "label": f.get("label"),
                "kind": f.get("kind"),
                "required": f.get("required", False),
                "options": f.get("options", []),
                "section": f.get("section"),
                "help_text": f.get("help_text"),
                "answer": _withheld(value, f, answer.get("source")),
                "source": answer.get("source"),
                "unanswered": unanswered.get(key),
                "fill": _fill(fill, value, f, answer.get("source")) if fill else None,
            }
        )
    return summary


def _withheld(value: Any, field: dict[str, Any], source: Any) -> Any:
    """An answer as far as a fixture may show it: the option picked from a form's own list,
    but nothing written or personal."""
    if value is None:
        return None
    # A file answer's path is a local file named after the person.
    if isinstance(value, dict):
        return {"file": value.get("kind")}
    text = ", ".join(map(str, value)) if isinstance(value, list) else str(value)
    if PERSONAL_LABEL.search(str(field.get("label", ""))):
        return "<withheld>"
    if field.get("kind") in TYPED_KINDS:
        return f"<typed, {len(text)} chars>"
    if source in ("llm", "human"):
        return f"<{source}, {len(text)} chars>"
    return value


def _fill(fill: dict[str, Any], value: Any, field: dict[str, Any], source: Any) -> dict[str, Any]:
    error = fill.get("error")
    # Errors quote the answer ("'X' isn't one of [...]"), so they go wherever it does.
    if error is not None and (value is None or _withheld(value, field, source) != value):
        error = "<withheld>"
    return {
        "expected": _withheld(fill.get("expected"), field, source),
        "actual": _withheld(fill.get("actual"), field, source),
        "ok": fill.get("ok"),
        "error": error,
    }


def _scrub_json(value: Any, scrub: Scrubber) -> Any:
    if isinstance(value, str):
        return scrub.text(value)
    if isinstance(value, list):
        return [_scrub_json(v, scrub) for v in value]
    if isinstance(value, dict):
        return {k: _scrub_json(v, scrub) for k, v in value.items()}
    return value


async def capture(
    session: AsyncSession,
    app_id: uuid.UUID,
    *,
    artifacts_dir: Path,
    out_root: Path,
    scrub: Scrubber,
) -> Captured:
    summary = await form_summary(session, app_id)
    site = summary.pop("site") + [
        str(f.get(k) or "")
        for f in summary["fields"]
        for k in ("label", "options", "section", "help_text")
    ]
    parts = trace_parts(artifacts_dir, app_id)
    if not parts:
        raise NoTrace(app_id)
    pages = trace_pages(parts)
    out_dir = out_root / str(app_id)
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    files: dict[str, str] = {}
    summary["pages"], summary["frames"] = [], []
    for n, page in enumerate(pages, 1):
        # Relative, so an iframe finds its file wherever the capture is served from.
        names = {fid: f"page-{n}.frame-{m}.html" for m, fid in enumerate(page.frames, 1)}
        files[f"page-{n}.html"] = render(page.tree, scrub, names)
        summary["pages"].append(f"page-{n}.html")
        for fid, frame in page.frames.items():
            files[names[fid]] = render(frame.tree, scrub, names)
            summary["frames"].append({"file": names[fid], "host": frame.host})
    files["fields.json"] = (
        json.dumps(_scrub_json(summary, scrub), indent=2, ensure_ascii=False) + "\n"
    )
    for name, text in files.items():
        (out_dir / name).write_text(text, encoding="utf-8")
    for path in sorted(out_dir.iterdir()):
        if field := scrub.leak(path.read_text(encoding="utf-8"), site="\n".join(site)):
            shutil.rmtree(out_dir)
            raise Leaked(field)
    return Captured(out_dir, len(pages), len(summary["frames"]))
