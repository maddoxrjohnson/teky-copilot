"""Refuses a commit or push whose added lines hold the user's own details from profile.yaml, or
another practice persona's from var/personas/<name>.yaml: their email, phone number, street
address, zip code or GPA. Those files never leave this machine, so the details they hold mustn't
reach the repo pasted into code or test data either.

Checks the staged changes, or with a range (`A..B`) the commits in it. Prints where a detail
turned up and which kind, never the detail itself.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import yaml


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


# (whose, path) for the user's profile.yaml and each persona file.
def profile_paths() -> list[tuple[str, Path]]:
    # A worktree has no profile.yaml or var/ of its own; the main checkout's are the ones.
    common = Path(git("rev-parse", "--git-common-dir").strip()).resolve()
    roots = (Path(git("rev-parse", "--show-toplevel").strip()), common.parent)
    found: dict[Path, tuple[str, Path]] = {}
    for root in roots:
        if (root / "profile.yaml").is_file():
            found.setdefault((root / "profile.yaml").resolve(), ("your", root / "profile.yaml"))
            break
    for root in roots:
        for p in sorted((root / "var" / "personas").glob("*.yaml")):
            found.setdefault(p.resolve(), (f"{p.stem}'s", p))
    return list(found.values())


def load(path: Path) -> dict | None:
    # Never print the parser's error: it quotes the file, real details included.
    try:
        data = yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else {} if data is None else None


def section(profile: dict, key: str) -> dict:
    value = profile.get(key)
    return value if isinstance(value, dict) else {}


def digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def checks(profile: dict) -> list[tuple[str, re.Pattern[str] | str]]:
    """(kind, a pattern for the text, or a digit string for the number with any formatting)."""
    found: list[tuple[str, re.Pattern[str] | str]] = []
    if email := str(profile.get("email") or "").strip():
        found.append(("email", re.compile(rf"(?<![\w.+-]){re.escape(email)}(?![\w-]|\.\w)", re.I)))
    phone = digits(str(profile.get("phone") or ""))
    if len(phone) >= 10:
        # The last ten, so "+1 804..." and "(804)..." both match.
        found.append(("phone number", phone[-10:]))
    address = section(profile, "address")
    if street := str(address.get("street") or "").strip():
        found.append(("street address", re.compile(re.escape(street), re.IGNORECASE)))
    if zip_code := str(address.get("zip") or "").strip():
        found.append(("zip code", re.compile(rf"(?<!\d){re.escape(zip_code)}(?!\d)")))
    if gpa := str(section(profile, "education").get("gpa") or "").strip():
        found.append(("GPA", re.compile(rf"(?<![\d.]){re.escape(gpa)}(?![\d.])")))
    return found


def added_lines(diff: str) -> list[tuple[str, str]]:
    """(file, line) for each line the diff adds."""
    lines, file = [], "?"
    for line in diff.splitlines():
        if line.startswith("+++ "):
            file = line[6:] if line.startswith("+++ b/") else line[4:]
        elif line.startswith("+") and not line.startswith("+++"):
            lines.append((file, line[1:]))
    return lines


def main() -> int:
    patterns = []
    for whose, path in profile_paths():
        profile = load(path)
        if profile is None:
            print(f"check-personal-data: can't read {path} as a YAML mapping; fix or move it")
            return 1
        patterns += [(whose, kind, pattern) for kind, pattern in checks(profile)]
    if not patterns:
        return 0
    diff = git("diff", "--cached", "-U0")
    if len(sys.argv) > 1:
        diff = git("log", "-p", "--format=", sys.argv[1])
    elif to_ref := os.environ.get("PRE_COMMIT_TO_REF"):
        # A push: the commits it sends that the remote doesn't have yet.
        diff = git("log", "-p", "--format=", to_ref, "--not", "--remotes")
    hits = []
    for file, line in added_lines(diff):
        for whose, kind, pattern in patterns:
            if isinstance(pattern, str):
                hit = pattern in digits(line)
            else:
                hit = bool(pattern.search(line))
            if hit:
                hits.append(f"  {file}: {whose} {kind}")
    if hits:
        print(
            "These changes hold real details from profile.yaml or var/personas; use made-up ones:"
        )
        print("\n".join(sorted(set(hits))))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
