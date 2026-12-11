#!/usr/bin/env python3
"""Keep private information out of this public repository.

Finds local paths, links to the owner's other (private) repositories, private
hosts, personal e-mail addresses, and any term listed in a private terms file
kept outside the repository. Standard library only, so it runs in git hooks,
in CI and from Claude Code hooks without the project's environment.

    check-public.py                  this branch: added lines and commit messages since origin/main
    check-public.py --staged         added lines of the staged changes (pre-commit hook)
    check-public.py --message FILE   a commit message (commit-msg hook)
    check-public.py --range A..B     added lines and messages of the commits in A..B (pre-push hook)
    check-public.py --text FILE|-    any text: a PR or issue body, a comment, a title
    check-public.py --tree           every tracked file (an audit)
    check-public.py --claude-hook    Claude Code PreToolUse hook for `gh` commands that publish here

Private terms: one regular expression per line (case-insensitive, `#` starts a
comment) in $VCAM_PRIVATE_TERMS, or ~/.config/vcam/private-terms. The file is
personal and never committed: the terms in it are themselves private.

Exit status: 0 clean, 1 something private found (or 2 for a usage error).
A line that must stay can carry the marker `public-ok` to be skipped.
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

ALLOW_MARKER = "public-ok"


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def this_repo() -> tuple[str, str]:
    """(owner, name) of origin, e.g. ("someone", "virtual-rtsp-camera")."""
    try:
        url = git("remote", "get-url", "origin").strip()
    except subprocess.CalledProcessError:
        return ("", "")
    m = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?$", url)
    return (m.group(1), m.group(2)) if m else ("", "")


def builtin_rules(owner: str, name: str) -> list[tuple[str, re.Pattern[str]]]:
    rules = [
        ("local path", re.compile(r"/Users/[A-Za-z0-9._-]+/|[A-Za-z]:\\Users\\|~/workspace\b")),
        ("local path", re.compile(r"/home/(?!vcam/|runner/|user/|ubuntu/)[a-z0-9._-]+/")),
        # Hosts inside URLs only: `self.internal` is an attribute, not a host.
        (
            "private host",
            re.compile(r"\b[\w-]+(\.[\w-]+)*\.ts\.net\b|(//|@)[\w.-]+\.(internal|corp)\b", re.I),
        ),
        (
            "personal e-mail",
            re.compile(
                # Not `user:secret@host` in a URL, nor reserved example domains.
                r"(?<![\w.+:/-])[\w.+-]+@(?!users\.noreply\.github\.com\b|anthropic\.com\b|example\.(com|org|net)\b)"
                r"[\w-]+(\.[\w-]+)*\.(?!test\b|local\b|invalid\b|example\b|localhost\b|lan\b)[a-z]{2,}\b",
                re.I,
            ),
        ),
        ("private session link", re.compile(r"claude\.ai/code/(project|session)", re.I)),
    ]
    if owner:
        o, other = re.escape(owner), rf"(?!{re.escape(name)}\b)[\w.-]+"
        rules.append(
            (
                "another repository of the owner",
                re.compile(rf"github\.com/{o}/{other}|\b{o}/{other}#\d+", re.I),
            )
        )
    return rules


def private_rules() -> tuple[list[tuple[str, re.Pattern[str]]], Path | None]:
    path = Path(os.environ.get("VCAM_PRIVATE_TERMS", Path.home() / ".config/vcam/private-terms"))
    if not path.is_file():
        return [], None
    rules = []
    for raw in path.read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            rules.append(("private term", re.compile(line, re.I)))
    return rules, path


def scan(text: str, where: str, rules: list[tuple[str, re.Pattern[str]]]) -> list[str]:
    found = []
    for n, line in enumerate(text.splitlines(), 1):
        if ALLOW_MARKER in line:
            continue
        for label, rx in rules:
            m = rx.search(line)
            if m:
                found.append(f"{where}:{n}: {label}: {m.group(0)!r}")
    return found


def added_lines(diff: str) -> list[tuple[str, str]]:
    """(file:line, text) for each added line of a unified diff."""
    out, path, line_no = [], "?", 0
    for line in diff.splitlines():
        if line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else line[4:]
        elif line.startswith("@@"):
            m = re.search(r"\+(\d+)", line)
            line_no = int(m.group(1)) if m else 0
        elif line.startswith("+"):
            out.append((f"{path}:{line_no}", line[1:]))
            line_no += 1
        elif not line.startswith("-"):
            line_no += 1
    return out


# The check script names these patterns itself; scanning it would only find its own regexes.
SELF = "scripts/check-public.py"


def scan_diff(diff: str, rules: list[tuple[str, re.Pattern[str]]]) -> list[str]:
    found = []
    for where, text in added_lines(diff):
        if where.startswith(SELF + ":"):
            continue
        found += [f"{where}: {r.split(': ', 1)[1]}" for r in scan(text, where, rules)]
    return found


def scan_range(rng: str, rules: list[tuple[str, re.Pattern[str]]]) -> list[str]:
    found = scan_diff(git("diff", rng.replace("..", "...", 1) if "..." not in rng else rng), rules)
    for sha in git("rev-list", rng).split():
        found += scan(git("log", "-1", "--format=%B", sha), f"commit {sha[:8]} message", rules)
    return found


GH_PUBLISH = re.compile(
    r"\bgh\s+(pr|issue|release)\s+(create|edit|comment|review)\b|\bgh\s+api\b.*(-f|--field|-F)\s"
)


def claude_hook(rules: list[tuple[str, re.Pattern[str]]], repo: tuple[str, str]) -> int:
    """PreToolUse hook for Bash: block a `gh` command publishing private text to this repository."""
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    command = (event.get("tool_input") or {}).get("command", "")
    if not GH_PUBLISH.search(command):
        return 0
    owner, name = repo
    target = re.search(r"(?:-R|--repo)[ =]([\w.-]+/[\w.-]+)", command)
    if target and target.group(1).lower() != f"{owner}/{name}".lower():
        return 0  # aimed at another repository
    try:
        words = shlex.split(command)
    except ValueError:
        words = []
    texts, shown = [], command
    for flag, value in itertools.pairwise(words):
        if flag in ("--body-file", "-F", "--notes-file") and value != "-" and Path(value).is_file():
            texts.append((value, Path(value).read_text(errors="replace")))
            shown = shown.replace(value, "<file>")  # the file's own path is not published
    texts.insert(0, ("command", shown))
    found = [f for where, text in texts for f in scan(text, where, rules)]
    if not found:
        return 0
    print(
        "Blocked: this would publish private information to the public repository.\n"
        + "\n".join(found)
        + f"\nRemove it, or mark a line that must stay with '{ALLOW_MARKER}'.",
        file=sys.stderr,
    )
    return 2


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--staged", action="store_true")
    mode.add_argument("--message", metavar="FILE")
    mode.add_argument("--range", metavar="A..B")
    mode.add_argument("--text", metavar="FILE")
    mode.add_argument("--tree", action="store_true")
    mode.add_argument("--claude-hook", action="store_true")
    ap.add_argument("--base", default="origin/main", help="base for the default branch check")
    args = ap.parse_args()

    repo = this_repo()
    extra, terms_file = private_rules()
    rules = builtin_rules(*repo) + extra

    if args.claude_hook:
        return claude_hook(rules, repo)

    if args.staged:
        found = scan_diff(git("diff", "--cached", "--unified=0"), rules)
    elif args.message:
        lines = Path(args.message).read_text().splitlines()
        text = "\n".join(line for line in lines if not line.startswith("#"))
        found = scan(text, "commit message", rules)
    elif args.range:
        found = scan_range(args.range, rules)
    elif args.text:
        text = sys.stdin.read() if args.text == "-" else Path(args.text).read_text()
        found = scan(text, args.text, rules)
    elif args.tree:
        found = []
        for f in git("ls-files").splitlines():
            p = Path(f)
            if f == SELF or not p.is_file() or p.stat().st_size > 2_000_000:
                continue
            try:
                found += scan(p.read_text(), f, rules)
            except UnicodeDecodeError:
                continue
    else:
        found = scan_range(f"{args.base}..HEAD", rules)
        found += scan_diff(git("diff", "HEAD", "--unified=0"), rules)

    if terms_file is None:
        print("note: no private terms file (see --help): built-in checks only", file=sys.stderr)
    if found:
        print("Private information found (this repository is public):", file=sys.stderr)
        print("\n".join(found), file=sys.stderr)
        print(f"Remove it, or mark a line that must stay with '{ALLOW_MARKER}'.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
