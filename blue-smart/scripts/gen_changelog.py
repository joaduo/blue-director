#!/usr/bin/env python3
"""Emit the changelog baked into the Blue Smart build, as JSON.

Usage: gen_changelog.py [--repo DIR] [--out FILE]

Output (stdout or --out):
    {"hash": "<full HEAD sha>",
     "commits": [{"hash": "<short>", "subject": "...", "date": "YYYY-MM-DD"}]}

`commits` is up to 10 meaningful repo commits, newest first: merge commits,
commits that touch only plan files (any .plans/ or .plans-history/ dir, or
docs/plans/) and known mechanical subjects are skipped. Gradle stores this
as an app asset at build time, so the installed app never reads .git.

Exits 0 on success; exits non-zero with a stderr message when git or the
repo history is unavailable (the build then falls back gracefully).
"""
import argparse
import json
import os
import subprocess
import sys

MAX_COMMITS = 10
SCAN_LIMIT = 400
RECORD_SEP = "\x1f"

# Subjects produced by mechanical tooling (git branch-close). Plan-only
# commits are already caught by the path filter; this catches the same
# messages when they land on non-plan files or on empty diffs.
MECHANICAL_SUBJECTS = {
    "docs: archive plans",
    "chore: remove archived plans",
}


def plan_path(path):
    parts = path.split("/")
    if ".plans" in parts or ".plans-history" in parts:
        return True
    return any(a == "docs" and b == "plans" for a, b in zip(parts, parts[1:]))


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", repo, *args],
        check=True, capture_output=True, text=True,
    ).stdout


def collect(repo):
    head = git(repo, "rev-parse", "HEAD").strip()
    log = git(
        repo, "log", "--no-merges", "-n%d" % SCAN_LIMIT, "--date=short",
        "--format=%s%%H%%x00%%h%%x00%%s%%x00%%ad" % RECORD_SEP, "--name-only",
    )
    commits, cur = [], None
    for line in log.splitlines():
        if line.startswith(RECORD_SEP):
            sha, short, subject, date = line[1:].split("\x00")
            cur = {"hash": short, "subject": subject, "date": date, "files": []}
            commits.append(cur)
        elif line.strip() and cur is not None:
            cur["files"].append(line.strip())

    picked = []
    for c in commits:
        if c["subject"] in MECHANICAL_SUBJECTS:
            continue
        if c["files"] and all(plan_path(f) for f in c["files"]):
            continue
        picked.append({"hash": c["hash"], "subject": c["subject"], "date": c["date"]})
        if len(picked) == MAX_COMMITS:
            break
    return {"hash": head, "commits": picked}


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--repo", default=os.getcwd(),
                   help="any dir inside the checkout (default: cwd)")
    p.add_argument("--out", help="write JSON here instead of stdout")
    args = p.parse_args()
    try:
        repo = git(args.repo, "rev-parse", "--show-toplevel").strip()
        payload = json.dumps(collect(repo), ensure_ascii=False, indent=2) + "\n"
    except FileNotFoundError:
        sys.exit("gen_changelog: git not found in PATH")
    except subprocess.CalledProcessError as e:
        sys.exit("gen_changelog: %s" % (e.stderr or e).strip())
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(payload)
    else:
        sys.stdout.write(payload)


if __name__ == "__main__":
    main()
