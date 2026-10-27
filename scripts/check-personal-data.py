"""Refuses a commit or push whose added lines hold the user's own details from profile.yaml:
their phone number, street address, zip code or GPA. profile.yaml never leaves this machine,
so the details it holds mustn't reach the repo pasted into code or test data either.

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


def profile_path() -> Path | None:
    # A worktree has no profile.yaml of its own; the main checkout's is the one.
    common = Path(git("rev-parse", "--git-common-dir").strip()).resolve()
    for root in (Path(git("rev-parse", "--show-toplevel").strip()), common.parent):
        if (root / "profile.yaml").is_file():
            return root / "profile.yaml"
    return None


def digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def checks(profile: dict) -> list[tuple[str, re.Pattern[str] | str]]:
    """(kind, a pattern for the text, or a digit string for the number with any formatting)."""
    found: list[tuple[str, re.Pattern[str] | str]] = []
    phone = digits(str(profile.get("phone") or ""))
    if len(phone) >= 10:
        # The last ten, so "+1 804..." and "(804)..." both match.
        found.append(("phone number", phone[-10:]))
    address = profile.get("address") or {}
    if street := str(address.get("street") or "").strip():
        found.append(("street address", re.compile(re.escape(street), re.IGNORECASE)))
    if zip_code := str(address.get("zip") or "").strip():
        found.append(("zip code", re.compile(rf"(?<!\d){re.escape(zip_code)}(?!\d)")))
    if gpa := str((profile.get("education") or {}).get("gpa") or "").strip():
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
    path = profile_path()
    if path is None:
        return 0
    profile = yaml.safe_load(path.read_text()) or {}
    patterns = checks(profile)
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
        for kind, pattern in patterns:
            if isinstance(pattern, str):
                hit = pattern in digits(line)
            else:
                hit = bool(pattern.search(line))
            if hit:
                hits.append(f"  {file}: your {kind}")
    if hits:
        print("These changes hold your own details from profile.yaml; use made-up ones:")
        print("\n".join(sorted(set(hits))))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
