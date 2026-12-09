"""Move each submodule in src/ to its newest upstream release tag.

Hyprland is updated first, because its CMakeLists can limit the others:
glaze stays within the major versions Hyprland accepts when it names a range
(find_package(glaze 7...<8) up to 0.56; 0.57 names none).

Closing an update PR without merging it skips the versions it offered:
given the closed PRs (--closed-prs), a submodule stays where it is until
upstream releases something newer than the version a closed PR offered.  A
run that moves Hyprland ignores that for the other submodules, since a new
Hyprland may need their newest releases.

Writes a PR title, a Markdown summary and a commit message into --out, and
prints "changed=true" or "changed=false" (for $GITHUB_OUTPUT), then
"skipped=..." if it held anything back.  Refuses to touch a submodule with
local changes, which build.sh makes while building (run it on a clean
checkout, as CI does).

Usage: python3 -m scripts.update_deps --out DIR [--closed-prs FILE]
"""

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from scripts.common import (
    RELEASE_TAG,
    ROOT,
    Submodule,
    branch_at,
    git,
    remote_tags,
    run,
    submodules,
    version,
)

# The update PRs' author, as `gh pr list --json author` names it.
BOT_LOGIN = "app/github-actions"

# The versions an update PR offers, in a comment in its description:
# <!-- update-deps: Hyprland=v0.57.0 glaze=v9.0.0 -->
OFFER_MARKER = re.compile(r"<!-- update-deps: (.*?) -->")


@dataclass(frozen=True)
class Update:
    name: str
    url: str
    old: str  # tag, or a short commit if the old pin wasn't a release
    new: str


@dataclass(frozen=True)
class Skip:
    """A release that isn't offered again, because its update PR was closed."""

    name: str
    tag: str
    pr: int


def offer_marker(updates: list[Update]) -> str:
    """The comment that records an update PR's versions in its description."""
    return f"<!-- update-deps: {' '.join(f'{u.name}={u.new}' for u in updates)} -->"


def closed_offers(prs: list[dict[str, Any]]) -> dict[str, Skip]:
    """The newest version of each project that a closed update PR offered.

    `prs` is the output of `gh pr list --state closed --json
    number,body,mergedAt,isCrossRepository,author` for the update branch.
    Only PRs the workflow opened from this repository and that weren't merged
    count; a fork can't make the workflow skip anything.
    """
    skips: dict[str, Skip] = {}
    for pr in prs:
        if pr["mergedAt"] or pr["isCrossRepository"] or pr["author"]["login"] != BOT_LOGIN:
            continue
        for marker in OFFER_MARKER.findall(pr["body"]):
            for offer in marker.split():
                name, _, tag = offer.partition("=")
                if not RELEASE_TAG.match(tag):
                    continue
                if name not in skips or version(tag) > version(skips[name].tag):
                    skips[name] = Skip(name, tag, pr["number"])
    return skips


def glaze_majors(root: Path = ROOT) -> range | None:
    """The glaze major versions Hyprland accepts, as range(lo, hi)."""
    cmake = (root / "src/Hyprland/CMakeLists.txt").read_text()
    m = re.search(r"find_package\(glaze\s+(\d+)\.\.\.<(\d+)", cmake)
    return range(int(m.group(1)), int(m.group(2))) if m else None


def newest_release(name: str, tags: dict[str, str], root: Path = ROOT) -> str | None:
    """The newest release tag a submodule may move to."""
    candidates = list(tags)
    if name == "glaze" and (majors := glaze_majors(root)):
        candidates = [t for t in candidates if version(t)[0] in majors]
    return max(candidates, key=version, default=None)


def release_link(url: str, tag: str) -> str:
    """A link to a tag's release page: GitHub's, or GitLab's for anything else."""
    base = url.removesuffix(".git")
    if urlsplit(url).hostname == "github.com":
        return f"{base}/releases/tag/{tag}"
    return f"{base}/-/tags/{tag}"


def update_submodule(
    mod: Submodule, root: Path = ROOT, closed: Skip | None = None
) -> Update | Skip | None:
    """Check out the newest release of one submodule, if it isn't already.

    With `closed` (the newest version a closed update PR offered), a release
    that isn't newer than that is left alone and returned as a Skip.
    """
    sub = root / mod.path
    if git("status", "--porcelain", cwd=sub):
        sys.exit(f"{mod.path} has local changes; run this on a clean checkout")
    tags = remote_tags(mod.url, releases_only=True)
    latest = newest_release(mod.name, tags, root)
    if latest is None:
        print(f"{mod.name}: no release tags found, skipping", file=sys.stderr)
        return None
    head = git("rev-parse", "HEAD", cwd=sub)
    current = next((t for t, sha in tags.items() if sha == head), head[:12])
    if tags[latest] == head:
        print(f"{mod.name}: {current} is the latest release", file=sys.stderr)
        return None
    if closed and version(latest) <= version(closed.tag):
        print(
            f"{mod.name}: {latest} was skipped by closing PR #{closed.pr}, staying at {current}",
            file=sys.stderr,
        )
        return Skip(mod.name, latest, closed.pr)
    print(f"{mod.name}: {current} -> {latest}", file=sys.stderr)
    git("fetch", "-q", "--depth", "1", "origin", f"refs/tags/{latest}:refs/tags/{latest}", cwd=sub)
    git("-c", "advice.detachedHead=false", "checkout", "-q", latest, cwd=sub)
    if mod.name == "Hyprland":
        git("submodule", "update", "-q", "--init", "--recursive", "--depth", "1", cwd=sub)
        record_release_branch(mod, tags[latest], root)
    return Update(mod.name, mod.url, current, latest)


def record_release_branch(mod: Submodule, commit: str, root: Path = ROOT) -> None:
    """Record upstream's release branch for the pinned commit in .gitmodules.

    build.sh checks the commit out on a local branch of that name, so
    `Hyprland --version` reports it.  Without exactly one upstream branch at
    the commit (see branch_at), the setting is removed and the branch stays
    empty.
    """
    branch = branch_at(mod.url, commit)
    if branch:
        git("config", "-f", ".gitmodules", f"{mod.section}.branch", branch, cwd=root)
        print(f"{mod.name}: release branch {branch}", file=sys.stderr)
    else:
        git(
            "config",
            "-f",
            ".gitmodules",
            "--unset-all",
            f"{mod.section}.branch",
            cwd=root,
            check=False,
        )
        print(f"{mod.name}: no unique release branch at {commit[:12]}", file=sys.stderr)


def write_pr_files(updates: list[Update], next_tag: str, out: Path) -> None:
    """Write title.txt, summary.md and commit.txt for the update PR."""
    title = "Update " + ", ".join(f"{u.name} to {u.new}" for u in updates)
    rows = "\n".join(
        f"| {u.name} | {u.old} | [{u.new}]({release_link(u.url, u.new)}) |" for u in updates
    )
    summary = f"""Upstream released new versions:

| Project | From | To |
|---|---|---|
{rows}

CI builds and tests this PR; its `.deb` (an artifact of the CI run) can be
installed for testing with `scripts/install-ci-build.sh <PR number>`.

After merging, release it by pushing the tag **`{next_tag}`**:

    git fetch origin && git tag {next_tag} origin/main && git push origin {next_tag}

That publishes a pre-release with the `.deb`; promote it to a full release
once it works for you.

To skip these versions, close this PR without merging it.  The next update
PR then waits for a newer release of one of these projects; a new Hyprland
release brings all of them up to date again.  To be offered skipped versions
after all, run the "Update dependencies" workflow with "Include skipped
versions".

{offer_marker(updates)}
"""
    commit = title + "\n\n" + "\n".join(f"- {u.name}: {u.old} -> {u.new}" for u in updates)
    (out / "title.txt").write_text(title + "\n")
    (out / "summary.md").write_text(summary)
    (out / "commit.txt").write_text(commit + "\n")


def main(argv: list[str] | None = None, root: Path = ROOT) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--out", type=Path, required=True, help="directory for title.txt, summary.md and commit.txt"
    )
    parser.add_argument(
        "--closed-prs",
        type=Path,
        help="closed update PRs (JSON from `gh pr list --state closed --json "
        "number,body,mergedAt,isCrossRepository,author`); the versions that "
        "unmerged ones offered are skipped",
    )
    args = parser.parse_args(argv)

    closed = closed_offers(json.loads(args.closed_prs.read_text())) if args.closed_prs else {}
    updates: list[Update] = []
    skipped: list[Skip] = []
    for mod in submodules(root):  # Hyprland first
        # A new Hyprland may need the newest release of anything else.
        hyprland_moved = any(u.name == "Hyprland" for u in updates)
        result = update_submodule(mod, root, None if hyprland_moved else closed.get(mod.name))
        if isinstance(result, Update):
            updates.append(result)
        elif result:
            skipped.append(result)

    args.out.mkdir(parents=True, exist_ok=True)
    if updates:
        next_tag = run(root / "scripts/next-release.sh", cwd=root).split()[0]
        write_pr_files(updates, next_tag, args.out)
    print(f"changed={'true' if updates else 'false'}")
    if skipped:
        print("skipped=" + ", ".join(f"{s.name} {s.tag} (PR #{s.pr})" for s in skipped))


if __name__ == "__main__":
    main()
