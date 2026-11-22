#!/usr/bin/env -S python3 -I
"""Says whether a change needs a separate reviewer before it lands, from its diff alone, so the
lane loop's agents can't talk a change down a tier. Stdlib only. Prints one JSON object:
{"tier": "none" | "review", "reasons": [...]}.

usage: scripts/review-tier.py [RANGE]        the diff of RANGE (default origin/main..HEAD)
       scripts/review-tier.py --diff FILE|-  a unified diff (git diff output)

"none" only when every file is tests, fixtures, docs, selector/wait lines in ONE adapter's own
module, or a new feed/email parser registered beside the existing ones. Anything else is
"review", and so is anything in the risky list (submit/dry run, blocked hosts, answer honesty,
migrations, auth/Access, ATS account sync, Quinn's data, scoring) wherever it turns up outside
tests and docs. Whatever it can't read is "review" too.
"""

import ast
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

ATS = (
    "workday", "greenhouse", "lever", "ashby", "icims", "eightfold", "ibm", "smartrecruiters",
    "successfactors", "taleo", "oracle", "jobvite", "workable", "bamboohr", "phenom", "avature",
)  # fmt: skip
# Adapter modules that serve one ATS; the rest of adapters/ serves every site.
ONE_ADAPTER = re.compile(r"^backend/src/teky/apply/adapters/(workday|eightfold|ibm|icims)\.py$")
SHARED = re.compile(
    r"apply/adapters/(generic|base|choices|waiting|embedded|boards)\.py$"
    r"|apply/(extract_fields|site_widget|page_chrome)\.js$|apply/(form|sheet|entries|browser)\.py$"
    r"|apply/answers/rules\.py$|extension/src/page/(fill|extract|inject)\.ts$"
)
PARSER = re.compile(r"^backend/src/teky/ingest/(feeds|parsers)/(\w+)\.py$")
TEST_ROOTS = ("backend/tests/", "web/e2e/", "extension/e2e/", "extension/test/")
# Test files that set up databases and services for every test run.
TEST_SETUP = re.compile(r"(^|/)(conftest|lanes|database)\.py$|(^|/)playwright\.config\.ts$")
TEST_DEF = re.compile(r"\bdef test_|\b(it|test)\(")
CODE_ROOTS = ("backend/src/", "web/src/", "extension/src/", "scripts/", "deploy/", ".github/")

# Lines a one-adapter selector/wait fix may change: comments, blank lines, timing and selector
# constants, selector strings, and waits. Anything else in an adapter is a behaviour change.
WAIT_LINE = re.compile(
    r"^\s*(#.*)?$"
    r"|^\s*_?[A-Z][A-Z0-9_]*_(MS|S|SECONDS|TIMEOUT)(\s*:\s*\w+)?\s*=\s*[\w. ()+*/-]+$"
    r"|^\s*_?[A-Z][A-Z0-9_]*_(SEL|SELS|SELECTOR|SELECTORS|CSS|XPATH)(\s*:\s*[\w\[\], |.]+)?"
    r"\s*=\s*([rf]?\"[^{}\"]*\"|[rf]?'[^{}']*'|\(|\[)\s*$"
    r"|^\s*(await\s+)?[\w.]+\.wait_for(_selector|_timeout|_load_state)?\([^()]*\)\s*$"
    r"|^\s*(?=r?[\"']//|.*(\[|data-automation-id|aria-|>>))r?(\"[^\"]*\"|'[^']*'),?\s*$"
    r"|^\s*[)\]}],?\s*$"
)
# Words that make even a selector or wait line, or the lines around it, more than a wait fix.
ADAPTER_DANGER = re.compile(
    r"(?i)submit|continue|review|next|apply|sign.?in|password|captcha|consent|agree|accept"
    r"|def matches|hosts?\b|pace\(|pick_option|answer|\.click\(|\.check\(|\.fill\(|\.press\("
    r"|close\s*=|;|https?:|dispatchEvent|location"
)
NETWORK = re.compile(r"(?i)httpx|AsyncClient|requests\b|urllib|aiohttp|socket|linkedin|handshake"
                     r"|hiring.?cafe|indeed|subprocess")  # fmt: skip

# (reason, path pattern, line pattern, where the line pattern counts). A match on either pattern
# makes the change "review"; line patterns read the changed lines and the hunk's context.
FILLING = r"teky/apply/|extension/src/"
RISKY: tuple[tuple[str, str | None, str | None, str | None], ...] = (
    (
        "submit/dry run",
        r"services/applying/submitting\.py$",
        r"(?i)dry.?run|submit_for_real",
        None,
    ),
    (
        "blocked hosts",
        r"teky/http\.py$|extension/src/page/listing\.ts$",
        r"is_blocked_host|isPlatform|BLOCKED_HOST",
        None,
    ),
    ("answer honesty", r"apply/answers/|teky/llm/", None, None),
    # Anything that ticks a box claims something for him.
    (
        "answer honesty (ticks boxes)",
        None,
        r"\.check\(|set_checked|\.checked\b|aria-checked|\btick(s|ed|ing)?\b",
        FILLING,
    ),
    ("migration", r"(^|/)migrations/", None, None),
    (
        "auth/Access",
        r"api/(access|security|deps)\.py$|api/routes/harness\.py$|web/src/(proxy|middleware)\.ts$",
        r"(?i)cf-access|cf_access|teky_harness_client",
        None,
    ),
    (
        "ATS account sync",
        r"ats_accounts|workday_account|workday_sign_in|apply/sign_in\.py$|harness_sync|sign_ins"
        r"|security_codes",
        None,
        None,
    ),
    ("Quinn's data", r"(^|/)deploy/|scripts/promote-live\.sh$", r"(?i)\bquinn\b", None),
    ("scoring", r"services/scoring\.py$|title_triage|teky/preferences\.py$", None, None),
)


@dataclass
class FileDiff:
    path: str
    old_path: str | None = None
    added: bool = False
    deleted: bool = False
    plus: list[str] = field(default_factory=list)
    minus: list[str] = field(default_factory=list)
    context: list[str] = field(default_factory=list)

    @property
    def paths(self) -> list[str]:
        return list(dict.fromkeys(p for p in (self.path, self.old_path) if p))

    @property
    def lines(self) -> list[str]:
        return self.plus + self.minus + self.context


def unquote(path: str) -> str | None:
    # git quotes odd paths C-style: "a/r\303\250gles.py"
    if not path.startswith('"'):
        return path
    try:
        value = ast.literal_eval("b" + path)
    except (ValueError, SyntaxError):
        return None
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else None


def strip_prefix(path: str | None, prefix: str) -> str | None:
    if path is None or path == "/dev/null":
        return None
    return path.removeprefix(prefix) if path.startswith(prefix) else None


def header(line: str, unread: list[str]) -> FileDiff:
    m = re.match(r'diff --git ("?a/.+"?) ("?b/.+"?)$', line)
    if not m or line.startswith(("diff --cc", "diff --combined")):
        unread.append(line[:120])
        return FileDiff("?")
    # The header is ambiguous with spaces in paths; ---/+++ and rename lines settle it.
    new = strip_prefix(unquote(m.group(2)), "b/")
    old = strip_prefix(unquote(m.group(1)), "a/")
    if new is None or old is None:
        unread.append(line[:120])
    return FileDiff(new or "?", old)


def meta(f: FileDiff, line: str) -> None:
    if line.startswith("new file mode"):
        f.added = True
    elif line.startswith("deleted file mode"):
        f.deleted = True
    elif line.startswith(("rename from ", "copy from ")):
        f.old_path = unquote(line.split(" ", 2)[2])
    elif line.startswith(("rename to ", "copy to ")):
        f.path = unquote(line.split(" ", 2)[2]) or "?"
    elif line.startswith("--- "):
        f.old_path = strip_prefix(unquote(line[4:]), "a/") or f.old_path
    elif line.startswith("+++ "):
        f.path = strip_prefix(unquote(line[4:]), "b/") or f.path


def parse(diff: str) -> tuple[list[FileDiff], list[str]]:
    """The files in a `git diff` with a/ and b/ prefixes, and anything it couldn't read."""
    files: list[FileDiff] = []
    unread: list[str] = []
    in_hunk = False
    for line in diff.splitlines():
        if line.startswith("diff "):
            in_hunk = False
            files.append(header(line, unread))
        elif not files:
            if line.strip():
                unread.append(line[:120])
        elif line.startswith("@@"):
            in_hunk = True
        elif not in_hunk:
            meta(files[-1], line)
        elif line[:1] in "+- " and line:
            {"+": files[-1].plus, "-": files[-1].minus, " ": files[-1].context}[line[0]].append(
                line[1:]
            )
    return files, unread


def is_test(path: str) -> bool:
    if path.startswith(TEST_ROOTS):
        return not TEST_SETUP.search(path)
    name = PurePosixPath(path).name
    in_code = path.startswith(("web/src/", "extension/src/"))
    return (in_code and bool(re.search(r"\.test\.[jt]sx?$", name))) or bool(
        re.match(r"scripts/test-[^/]+\.sh$", path)
    )


def is_doc(path: str) -> bool:
    if path.startswith(CODE_ROOTS):
        return False
    return path.endswith(".md") or path.startswith("docs/") or path == "LICENSE"


def risks(f: FileDiff) -> list[str]:
    found = []
    for reason, path_re, line_re, scope in RISKY:
        if path_re and any(re.search(path_re, p) for p in f.paths):
            found.append(f"{reason}: {f.path}")
        elif (
            line_re
            and (scope is None or any(re.search(scope, p) for p in f.paths))
            and (hit := next((x for x in f.lines if re.search(line_re, x)), None))
        ):
            found.append(f"{reason}: {f.path} at {hit.strip()[:80]!r}")
    return found


def ats_in(text: str) -> set[str]:
    return {a for a in ATS if re.search(rf"(?<![a-z]){a}(?![a-z])", text.lower())}


def ats_named(files: list[FileDiff]) -> set[str]:
    names: set[str] = set()
    for f in files:
        if is_test(f.path):
            tests = (x for x in f.plus if TEST_DEF.search(x))
            names |= ats_in(" ".join([f.path, *tests]))
    return names


def adapter_lines(f: FileDiff) -> str | None:
    """Why an adapter change is more than a selector/wait fix, if it is."""
    for x in f.plus + f.minus:
        if not WAIT_LINE.search(x) or ADAPTER_DANGER.search(x):
            return f"{f.path} changes more than selectors and waits: {x.strip()[:80]!r}"
    if hit := next((x for x in f.context if ADAPTER_DANGER.search(x)), None):
        return f"{f.path} changes a wait beside {hit.strip()[:80]!r}"
    return None


def registers(f: FileDiff, names: set[str]) -> bool:
    """Whether a parser package's __init__ change only adds the new parsers to its lists."""
    if not names:
        return False
    pattern = "|".join(map(re.escape, sorted(names)))

    def bare(line: str) -> str:
        return re.sub(r"[\s,]", "", re.sub(rf"\b({pattern})(\.\w+)?\b", "", line))

    olds = {bare(x) for x in f.minus}
    news = {bare(x) for x in f.plus}
    return all(b in news for b in olds) and all(not b or b in olds for b in news)


def file_reasons(f: FileDiff, parsers: dict[str, str], adapters: set[str]) -> list[str]:
    if all(is_test(p) or is_doc(p) for p in f.paths):
        gone = sum(bool(TEST_DEF.search(x)) for x in f.minus)
        kept = sum(bool(TEST_DEF.search(x)) for x in f.plus)
        return (
            [f"removes tests: {f.path}"] if (f.deleted and is_test(f.path)) or gone > kept else []
        )
    found = risks(f)
    if m := ONE_ADAPTER.search(f.path):
        adapters.add(m.group(1))
        why = None if found else adapter_lines(f)
        return found + ([why] if why else [])
    if f.path in parsers:
        hit = next((x for x in f.plus if NETWORK.search(x)), None)
        why = f"new parser {f.path} makes its own requests: {hit.strip()[:80]!r}" if hit else None
        return found + ([why] if why else [])
    if PARSER.search(f.path) and f.path.endswith("__init__.py") and not f.deleted:
        if registers(f, set(parsers.values())):
            return found
        return [*found, f"{f.path} changes more than adding the new parser"]
    return found or [f"not on the no-review list: {f.path}"]


def tier(files: list[FileDiff], unread: list[str]) -> dict[str, object]:
    reasons = [f"couldn't read the diff at {x!r}" for x in unread]
    adapters: set[str] = set()
    parsers = {
        f.path: m.group(2)
        for f in files
        if f.added and (m := PARSER.search(f.path)) and m.group(2) != "__init__"
    }
    for f in files:
        reasons += file_reasons(f, parsers, adapters)
    if len(adapters) > 1:
        reasons.append(f"more than one adapter: {', '.join(sorted(adapters))}")
    if len(parsers) > 1:
        reasons.append(f"more than one new parser: {', '.join(sorted(parsers))}")
    named = ats_named(files)
    if len(named) == 1:
        (ats,) = named
        for f in files:
            if SHARED.search(f.path):
                reasons.append(
                    f"{f.path} serves every site but the tests are all {ats}'s, "
                    f"so it may carry {ats} behaviour to every site"
                )
    return {"tier": "review" if reasons else "none", "reasons": reasons}


def git_diff(rng: str) -> str | None:
    top = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], check=False, capture_output=True, text=True
    )
    if top.returncode != 0:
        return None
    # Fixed prefixes and paths from the top, whatever diff.noprefix or diff.relative say.
    r = subprocess.run(
        [
            "git", "-C", top.stdout.strip(), "diff", "--no-color", "--no-ext-diff",
            "--no-textconv", "--no-relative", "--src-prefix=a/", "--dst-prefix=b/", "-M", rng, "--",
        ],
        check=False,
        capture_output=True,
        text=True,
    )  # fmt: skip
    if r.returncode != 0:
        print(f"review-tier: git diff failed: {r.stderr.strip()}", file=sys.stderr)
        return None
    return r.stdout


def main(argv: list[str]) -> int:
    if argv[:1] == ["--diff"] and len(argv) == 2:
        diff = sys.stdin.read() if argv[1] == "-" else Path(argv[1]).read_text()
    elif len(argv) <= 1 and not (argv and argv[0].startswith("-")):
        got = git_diff(argv[0] if argv else "origin/main..HEAD")
        if got is None:
            return 1
        diff = got
    else:
        print("usage: scripts/review-tier.py [RANGE] | --diff FILE|-", file=sys.stderr)
        return 2
    print(json.dumps(tier(*parse(diff)), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
