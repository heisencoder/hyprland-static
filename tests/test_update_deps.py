import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from scripts import update_deps
from scripts.common import ROOT
from tests.conftest import GitRun, git_in

GLAZE_CMAKE = "find_package(glaze 7...<8 QUIET)\n"


def test_glaze_majors(tmp_path: Path) -> None:
    (tmp_path / "src/Hyprland").mkdir(parents=True)
    (tmp_path / "src/Hyprland/CMakeLists.txt").write_text(GLAZE_CMAKE)
    assert update_deps.glaze_majors(tmp_path) == range(7, 8)


def test_glaze_majors_without_a_limit(tmp_path: Path) -> None:
    (tmp_path / "src/Hyprland").mkdir(parents=True)
    (tmp_path / "src/Hyprland/CMakeLists.txt").write_text("find_package(glaze QUIET)\n")
    assert update_deps.glaze_majors(tmp_path) is None


def test_newest_release_picks_highest_version(tmp_path: Path) -> None:
    tags = {"v0.9.3": "a", "v0.15.1": "b", "v0.10.0": "c"}
    assert update_deps.newest_release("aquamarine", tags, tmp_path) == "v0.15.1"


def test_newest_release_keeps_glaze_within_hyprlands_limit(tmp_path: Path) -> None:
    (tmp_path / "src/Hyprland").mkdir(parents=True)
    (tmp_path / "src/Hyprland/CMakeLists.txt").write_text(GLAZE_CMAKE)
    tags = {"v7.9.1": "a", "v9.0.0": "b", "v7.10.0": "c", "v6.0.0": "d"}
    assert update_deps.newest_release("glaze", tags, tmp_path) == "v7.10.0"


def test_newest_release_without_tags(tmp_path: Path) -> None:
    assert update_deps.newest_release("hyprutils", {}, tmp_path) is None


@pytest.mark.parametrize(
    ("url", "link"),
    [
        (
            "https://github.com/hyprwm/aquamarine.git",
            "https://github.com/hyprwm/aquamarine/releases/tag/v1",
        ),
        (
            "https://gitlab.freedesktop.org/wayland/wayland-protocols.git",
            "https://gitlab.freedesktop.org/wayland/wayland-protocols/-/tags/v1",
        ),
        # Only the host counts, not "github.com" elsewhere in the URL.
        (
            "https://example.org/github.com/x.git",
            "https://example.org/github.com/x/-/tags/v1",
        ),
        (
            "https://github.com.example.org/x.git",
            "https://github.com.example.org/x/-/tags/v1",
        ),
    ],
)
def test_release_link(url: str, link: str) -> None:
    assert update_deps.release_link(url, "v1") == link


def test_write_pr_files(tmp_path: Path) -> None:
    updates = [
        update_deps.Update(
            "Hyprland", "https://github.com/hyprwm/Hyprland.git", "v0.56.2", "v0.57.0"
        ),
        update_deps.Update(
            "glaze", "https://github.com/stephenberry/glaze.git", "v7.9.1", "v7.9.2"
        ),
    ]
    update_deps.write_pr_files(updates, "v0.57.0", tmp_path)
    assert (tmp_path / "title.txt").read_text() == "Update Hyprland to v0.57.0, glaze to v7.9.2\n"
    summary = (tmp_path / "summary.md").read_text()
    assert (
        "| Hyprland | v0.56.2 | "
        "[v0.57.0](https://github.com/hyprwm/Hyprland/releases/tag/v0.57.0) |" in summary
    )
    assert "git tag v0.57.0 origin/main && git push origin v0.57.0" in summary
    assert (tmp_path / "commit.txt").read_text().splitlines()[2:] == [
        "- Hyprland: v0.56.2 -> v0.57.0",
        "- glaze: v7.9.1 -> v7.9.2",
    ]
    # What closing the PR skips is read back from its description.
    assert "<!-- update-deps: Hyprland=v0.57.0 glaze=v7.9.2 -->" in summary
    assert update_deps.closed_offers([closed_pr(7, summary)]) == {
        "Hyprland": update_deps.Skip("Hyprland", "v0.57.0", 7),
        "glaze": update_deps.Skip("glaze", "v7.9.2", 7),
    }


def closed_pr(number: int, body: str, **fields: object) -> dict[str, Any]:
    """A closed, unmerged update PR, as `gh pr list --json ...` reports it."""
    return {
        "number": number,
        "body": body,
        "mergedAt": None,
        "isCrossRepository": False,
        "author": {"login": update_deps.BOT_LOGIN},
        **fields,
    }


def test_closed_offers_takes_the_newest_version_of_each_project() -> None:
    prs = [
        closed_pr(9, "<!-- update-deps: hyprutils=v0.14.5 -->"),
        closed_pr(12, "text\n<!-- update-deps: hyprutils=v0.14.10 glaze=v9.1.0 -->\nmore"),
        closed_pr(8, "<!-- update-deps: hyprutils=v0.14.4 -->"),
    ]
    assert update_deps.closed_offers(prs) == {
        "hyprutils": update_deps.Skip("hyprutils", "v0.14.10", 12),
        "glaze": update_deps.Skip("glaze", "v9.1.0", 12),
    }


@pytest.mark.parametrize(
    "pr",
    [
        closed_pr(1, "<!-- update-deps: hyprutils=v1.1 -->", mergedAt="2026-12-09T03:31:46Z"),
        closed_pr(2, "<!-- update-deps: hyprutils=v1.1 -->", isCrossRepository=True),
        closed_pr(3, "<!-- update-deps: hyprutils=v1.1 -->", author={"login": "someone"}),
        closed_pr(4, "Update hyprutils to v1.1"),  # opened before the marker existed
        closed_pr(5, "<!-- update-deps: hyprutils=nightly hyprutils -->"),
        closed_pr(6, ""),
    ],
)
def test_closed_offers_ignores_prs_that_skip_nothing(pr: dict[str, Any]) -> None:
    assert update_deps.closed_offers([pr]) == {}


# --- End to end, with a fake superproject and local "upstream" repos ---


def make_superproject(
    tmp_path: Path, git_repo: Callable[..., GitRun], pins: dict[str, tuple[list[str], str]]
) -> Path:
    """A repo like this one: submodules in src/ pinned to `pins[name][1]`.

    Each upstream gets the tags `pins[name][0]`.  Hyprland, which every
    superproject has (already at its newest release unless pinned), also
    gets the glaze limit in its CMakeLists.  The superproject's "origin" is
    a bare repo with no tags, for scripts/next-release.sh.
    """
    pins = {"Hyprland": (["v0.1.0"], "v0.1.0"), **pins}
    root = tmp_path / "super"
    root.mkdir()
    g = git_in(root)
    g("init", "-q")
    for name, (tags, pin) in pins.items():
        files = {"CMakeLists.txt": GLAZE_CMAKE} if name == "Hyprland" else None
        git_repo(name, tags, files)
        g("submodule", "add", "-q", str(tmp_path / "upstream" / name), f"src/{name}")
        git_in(root / "src" / name)("checkout", "-q", pin)
    (root / "scripts").mkdir()
    shutil.copy(ROOT / "scripts/next-release.sh", root / "scripts/next-release.sh")
    g("add", "-A")
    g("commit", "-q", "-m", "pins")
    git_in(tmp_path)("init", "-q", "--bare", "origin.git")
    g("remote", "add", "origin", str(tmp_path / "origin.git"))
    return root


def head_tag(root: Path, name: str) -> str:
    return git_in(root / "src" / name)("describe", "--tags", "--exact-match")


def test_main_moves_submodules_to_their_newest_releases(
    tmp_path: Path, git_repo: Callable[..., GitRun], capsys: pytest.CaptureFixture[str]
) -> None:
    root = make_superproject(
        tmp_path,
        git_repo,
        {
            "Hyprland": (["v0.1.0", "v0.2.0"], "v0.1.0"),
            "glaze": (["v7.0.0", "v7.1.0", "v8.0.0"], "v7.0.0"),
            "hyprutils": (["v1.0", "v1.1", "nightly"], "v1.1"),
        },
    )
    out = tmp_path / "out"
    update_deps.main(["--out", str(out)], root)

    captured = capsys.readouterr()
    assert captured.out == "changed=true\n"
    assert "Hyprland: v0.1.0 -> v0.2.0" in captured.err
    assert "glaze: v7.0.0 -> v7.1.0" in captured.err
    assert "hyprutils: v1.1 is the latest release" in captured.err
    assert head_tag(root, "Hyprland") == "v0.2.0"
    assert head_tag(root, "glaze") == "v7.1.0"  # not v8.0.0: Hyprland wants 7.x
    assert (out / "title.txt").read_text() == "Update Hyprland to v0.2.0, glaze to v7.1.0\n"
    # The new Hyprland version has no release yet, so it gets revision 1.
    assert "pushing the tag **`v0.2.0`**" in (out / "summary.md").read_text()


def test_main_reports_no_changes(
    tmp_path: Path, git_repo: Callable[..., GitRun], capsys: pytest.CaptureFixture[str]
) -> None:
    root = make_superproject(tmp_path, git_repo, {"hyprutils": (["v1.0", "v1.1"], "v1.1")})
    update_deps.main(["--out", str(tmp_path / "out")], root)
    assert capsys.readouterr().out == "changed=false\n"
    assert not (tmp_path / "out/title.txt").exists()


def test_main_names_an_untagged_pin_by_commit(
    tmp_path: Path, git_repo: Callable[..., GitRun], capsys: pytest.CaptureFixture[str]
) -> None:
    root = make_superproject(tmp_path, git_repo, {"hyprutils": (["v1.0", "v1.1"], "v1.0")})
    sub = git_in(root / "src/hyprutils")
    sub("checkout", "-q", "HEAD~1")  # the "initial" commit, not a release
    untagged = sub("rev-parse", "HEAD")[:12]
    update_deps.main(["--out", str(tmp_path / "out")], root)
    assert f"hyprutils: {untagged} -> v1.1" in capsys.readouterr().err


def test_main_skips_projects_without_release_tags(
    tmp_path: Path, git_repo: Callable[..., GitRun], capsys: pytest.CaptureFixture[str]
) -> None:
    root = make_superproject(tmp_path, git_repo, {"tool": (["nightly"], "nightly")})
    update_deps.main(["--out", str(tmp_path / "out")], root)
    assert "tool: no release tags found, skipping" in capsys.readouterr().err


def test_main_refuses_a_dirty_submodule(tmp_path: Path, git_repo: Callable[..., GitRun]) -> None:
    root = make_superproject(tmp_path, git_repo, {"hyprutils": (["v1.0", "v1.1"], "v1.0")})
    (root / "src/hyprutils/VERSION").write_text("local change\n")
    with pytest.raises(SystemExit, match="src/hyprutils has local changes"):
        update_deps.main(["--out", str(tmp_path / "out")], root)


def gitmodules_branch(root: Path) -> str:
    return git_in(root)(
        "config", "-f", ".gitmodules", "--default", "", "--get", "submodule.src/Hyprland.branch"
    )


def test_main_records_hyprlands_release_branch(
    tmp_path: Path, git_repo: Callable[..., GitRun], capsys: pytest.CaptureFixture[str]
) -> None:
    root = make_superproject(tmp_path, git_repo, {"Hyprland": (["v0.1.0", "v0.2.0"], "v0.1.0")})
    # Upstream's main also points at v0.2.0, but as the default branch it doesn't count.
    git_in(tmp_path / "upstream/Hyprland")("branch", "v0.2.0-b", "v0.2.0")
    update_deps.main(["--out", str(tmp_path / "out")], root)
    assert gitmodules_branch(root) == "v0.2.0-b"
    assert "Hyprland: release branch v0.2.0-b" in capsys.readouterr().err


def test_main_removes_a_stale_release_branch(
    tmp_path: Path, git_repo: Callable[..., GitRun], capsys: pytest.CaptureFixture[str]
) -> None:
    root = make_superproject(tmp_path, git_repo, {"Hyprland": (["v0.1.0", "v0.2.0"], "v0.1.0")})
    git_in(root)("config", "-f", ".gitmodules", "submodule.src/Hyprland.branch", "v0.1.0-b")
    update_deps.main(["--out", str(tmp_path / "out")], root)
    assert gitmodules_branch(root) == ""
    assert "Hyprland: no unique release branch at" in capsys.readouterr().err


# --- Skipping the versions of closed update PRs ---


def closed_prs_file(tmp_path: Path, offers: str, number: int = 17) -> str:
    path = tmp_path / "closed-prs.json"
    path.write_text(json.dumps([closed_pr(number, f"<!-- update-deps: {offers} -->")]))
    return str(path)


def test_main_skips_a_version_whose_pr_was_closed(
    tmp_path: Path, git_repo: Callable[..., GitRun], capsys: pytest.CaptureFixture[str]
) -> None:
    root = make_superproject(
        tmp_path,
        git_repo,
        {"hyprutils": (["v1.0", "v1.1"], "v1.0"), "hyprlang": (["v2.0", "v2.1"], "v2.0")},
    )
    out = tmp_path / "out"
    closed = closed_prs_file(tmp_path, "hyprutils=v1.1")
    update_deps.main(["--out", str(out), "--closed-prs", closed], root)

    captured = capsys.readouterr()
    assert captured.out == "changed=true\nskipped=hyprutils v1.1 (PR #17)\n"
    assert "hyprutils: v1.1 was skipped by closing PR #17, staying at v1.0" in captured.err
    assert head_tag(root, "hyprutils") == "v1.0"
    assert head_tag(root, "hyprlang") == "v2.1"
    assert (out / "title.txt").read_text() == "Update hyprlang to v2.1\n"


def test_main_reports_no_changes_when_everything_new_was_skipped(
    tmp_path: Path, git_repo: Callable[..., GitRun], capsys: pytest.CaptureFixture[str]
) -> None:
    root = make_superproject(tmp_path, git_repo, {"hyprutils": (["v1.0", "v1.1"], "v1.0")})
    closed = closed_prs_file(tmp_path, "hyprutils=v1.1")
    update_deps.main(["--out", str(tmp_path / "out"), "--closed-prs", closed], root)
    assert capsys.readouterr().out == "changed=false\nskipped=hyprutils v1.1 (PR #17)\n"
    assert not (tmp_path / "out/title.txt").exists()


def test_main_offers_a_release_newer_than_the_skipped_one(
    tmp_path: Path, git_repo: Callable[..., GitRun], capsys: pytest.CaptureFixture[str]
) -> None:
    root = make_superproject(tmp_path, git_repo, {"hyprutils": (["v1.0", "v1.1", "v1.2"], "v1.0")})
    closed = closed_prs_file(tmp_path, "hyprutils=v1.1")
    update_deps.main(["--out", str(tmp_path / "out"), "--closed-prs", closed], root)
    assert capsys.readouterr().out == "changed=true\n"
    assert head_tag(root, "hyprutils") == "v1.2"


def test_main_ignores_skips_of_other_projects_when_hyprland_moves(
    tmp_path: Path, git_repo: Callable[..., GitRun], capsys: pytest.CaptureFixture[str]
) -> None:
    root = make_superproject(
        tmp_path,
        git_repo,
        {
            "Hyprland": (["v0.1.0", "v0.2.0", "v0.2.1"], "v0.1.0"),
            "hyprutils": (["v1.0", "v1.1"], "v1.0"),
        },
    )
    # The closed PR offered Hyprland v0.2.0; v0.2.1 came out since.
    closed = closed_prs_file(tmp_path, "Hyprland=v0.2.0 hyprutils=v1.1")
    update_deps.main(["--out", str(tmp_path / "out"), "--closed-prs", closed], root)
    assert capsys.readouterr().out == "changed=true\n"
    assert head_tag(root, "Hyprland") == "v0.2.1"
    assert head_tag(root, "hyprutils") == "v1.1"


def test_main_skips_a_hyprland_version_too(
    tmp_path: Path, git_repo: Callable[..., GitRun], capsys: pytest.CaptureFixture[str]
) -> None:
    root = make_superproject(
        tmp_path,
        git_repo,
        {"Hyprland": (["v0.1.0", "v0.2.0"], "v0.1.0"), "hyprutils": (["v1.0", "v1.1"], "v1.0")},
    )
    closed = closed_prs_file(tmp_path, "Hyprland=v0.2.0 hyprutils=v1.1")
    update_deps.main(["--out", str(tmp_path / "out"), "--closed-prs", closed], root)
    assert capsys.readouterr().out == (
        "changed=false\nskipped=Hyprland v0.2.0 (PR #17), hyprutils v1.1 (PR #17)\n"
    )
    assert head_tag(root, "Hyprland") == "v0.1.0"
    assert head_tag(root, "hyprutils") == "v1.0"
