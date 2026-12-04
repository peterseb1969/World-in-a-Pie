"""scripts/lib_artifacts.py — computed library versions and the release freeze.

Every case runs against a throwaway repository with a bare "upstream", so the
git paths the scaffold depends on (the anchor commit, the commit count, the
dirty and unpushed checks) run for real. Building is exercised by the golden
suite, which runs the whole scaffold; the build cache is tested here with
stand-in builders.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "lib_artifacts.py"

_spec = importlib.util.spec_from_file_location("lib_artifacts", SCRIPT)
la = importlib.util.module_from_spec(_spec)
sys.modules["lib_artifacts"] = la
_spec.loader.exec_module(la)

CLIENT = la.PACKAGES["wip-client"]
ARCHIVE = la.PACKAGES["wip-archive"]


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


def commit(root: Path, message: str, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", message)


def npm_manifest(version: str) -> str:
    return json.dumps({"name": "@wip/client", "version": version, "files": ["dist"]}, indent=2) + "\n"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    upstream = tmp_path / "upstream.git"
    # The fixture pushes to main, so the upstream's HEAD must name main
    # whatever this git's init.defaultBranch is (CI's is master): a clone
    # of an upstream whose HEAD names no branch checks nothing out.
    git(tmp_path, "init", "-q", "--bare", "--initial-branch=main", str(upstream))
    root = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(upstream), str(root))
    git(root, "config", "user.email", "t@example.invalid")
    git(root, "config", "user.name", "t")
    commit(
        root,
        "libs at their base versions",
        {
            "libs/wip-client/package.json": npm_manifest("0.108.0"),
            "libs/wip-client/src/index.ts": "export const a = 1;\n",
            "libs/wip-archive/pyproject.toml": '[project]\nname = "wip-archive"\nversion = "0.39.0"\n',
            "README.md": "root\n",
        },
    )
    git(root, "push", "-q", "origin", "HEAD:main")
    return root


def push(root: Path) -> None:
    git(root, "push", "-q", "origin", "HEAD:main")


def test_base_version_when_nothing_changed(repo):
    assert la.compute_version(repo, CLIENT) == "0.108.0"
    assert la.compute_version(repo, ARCHIVE) == "0.39.0"


def test_each_commit_to_the_package_moves_its_patch(repo):
    commit(repo, "c1", {"libs/wip-client/src/index.ts": "export const a = 2;\n"})
    commit(repo, "c2", {"libs/wip-client/src/index.ts": "export const a = 3;\n"})
    push(repo)
    assert la.compute_version(repo, CLIENT) == "0.108.2"


def test_commits_elsewhere_do_not_move_it(repo):
    commit(repo, "root only", {"README.md": "changed\n"})
    commit(repo, "archive only", {"libs/wip-archive/src.py": "x = 1\n"})
    push(repo)
    assert la.compute_version(repo, CLIENT) == "0.108.0"
    assert la.compute_version(repo, ARCHIVE) == "0.39.1"


def test_a_manifest_edit_that_keeps_the_version_still_counts(repo):
    manifest = json.loads(npm_manifest("0.108.0"))
    manifest["description"] = "typed client"
    commit(repo, "describe", {"libs/wip-client/package.json": json.dumps(manifest, indent=2) + "\n"})
    push(repo)
    assert la.compute_version(repo, CLIENT) == "0.108.1"


def test_writing_a_new_base_resets_the_count(repo):
    commit(repo, "c1", {"libs/wip-client/src/index.ts": "export const a = 2;\n"})
    commit(repo, "breaking", {"libs/wip-client/package.json": npm_manifest("0.109.0")})
    commit(repo, "c2", {"libs/wip-client/src/index.ts": "export const a = 3;\n"})
    push(repo)
    assert la.compute_version(repo, CLIENT) == "0.109.1"


def test_uncommitted_content_gets_a_dirty_suffix(repo):
    (repo / "libs/wip-client/src/index.ts").write_text("export const a = 9;\n")
    first = la.compute_version(repo, CLIENT)
    assert first.startswith("0.108.0+dirty.")
    (repo / "libs/wip-client/src/index.ts").write_text("export const a = 10;\n")
    assert la.compute_version(repo, CLIENT) not in (first, "0.108.0")


def test_an_untracked_file_is_dirty_too(repo):
    (repo / "libs/wip-client/src/new.ts").write_text("export {};\n")
    assert "+dirty." in la.compute_version(repo, CLIENT)


def test_ignored_files_are_not_dirty(repo):
    commit(repo, "ignore dist", {"libs/wip-client/.gitignore": "dist/\n"})
    push(repo)
    (repo / "libs/wip-client/dist").mkdir()
    (repo / "libs/wip-client/dist/index.js").write_text("built\n")
    assert la.compute_version(repo, CLIENT) == "0.108.1"


def test_unpushed_commits_get_a_local_suffix(repo):
    """Pushed history may later give the same number to different content."""
    commit(repo, "c1", {"libs/wip-client/src/index.ts": "export const a = 2;\n"})
    version = la.compute_version(repo, CLIENT)
    tree = git(repo, "rev-parse", "HEAD:libs/wip-client")[:8]
    assert version == f"0.108.1+local.{tree}"
    push(repo)
    assert la.compute_version(repo, CLIENT) == "0.108.1"


def test_unpushed_commits_elsewhere_leave_it_plain(repo):
    commit(repo, "root only", {"README.md": "changed\n"})
    assert la.compute_version(repo, CLIENT) == "0.108.0"


def lane(repo: Path, name: str, text: str) -> str:
    """A lane: branch off main, change the package, push the branch, return its version."""
    git(repo, "checkout", "-q", "-b", name, "origin/main")
    commit(repo, name, {"libs/wip-client/src/index.ts": text})
    git(repo, "push", "-q", "origin", f"HEAD:{name}")
    return la.compute_version(repo, CLIENT)


def test_a_pushed_lane_branch_is_still_local(repo):
    """Only develop (and main) publish a number; a pushed lane branch does not."""
    version = lane(repo, "lane-a", "export const a = 2;\n")
    assert version == f"0.108.1+local.{git(repo, 'rev-parse', 'HEAD:libs/wip-client')[:8]}"


def test_two_pushed_sibling_lanes_never_share_a_number(repo):
    """Both lanes are one commit past the base: a plain count would give both 0.108.1."""
    a = lane(repo, "lane-a", "export const a = 2;\n")
    b = lane(repo, "lane-b", "export const a = 3;\n")
    assert a != b
    assert a.startswith("0.108.1+local.") and b.startswith("0.108.1+local.")


def test_content_on_develop_is_published(repo):
    commit(repo, "c1", {"libs/wip-client/src/index.ts": "export const a = 2;\n"})
    git(repo, "push", "-q", "origin", "HEAD:develop")
    assert la.compute_version(repo, CLIENT) == "0.108.1"


def test_a_squash_merge_numbers_develop_and_leaves_the_lane_local(repo):
    """The squash commit on develop takes 0.108.1; the lane's own commit, with other content, stays local."""
    lane_version = lane(repo, "lane-a", "export const a = 2;\n")
    commit(repo, "lane-a second", {"libs/wip-client/src/index.ts": "export const a = 3;\n"})
    git(repo, "push", "-q", "origin", "HEAD:lane-a")
    git(repo, "checkout", "-q", "-b", "develop", "origin/main")
    git(repo, "merge", "-q", "--squash", "lane-a")
    git(repo, "commit", "-q", "-m", "squash")
    git(repo, "push", "-q", "origin", "HEAD:develop")
    assert la.compute_version(repo, CLIENT) == "0.108.1"
    git(repo, "checkout", "-q", "lane-a~1")
    assert la.compute_version(repo, CLIENT) == lane_version != "0.108.1"


def test_a_shallow_clone_is_refused(repo, tmp_path):
    commit(repo, "c1", {"libs/wip-client/src/index.ts": "export const a = 2;\n"})
    push(repo)
    shallow = tmp_path / "shallow"
    git(tmp_path, "clone", "-q", "--depth", "1", f"file://{tmp_path / 'upstream.git'}", str(shallow))
    with pytest.raises(la.LibError, match="shallow"):
        la.compute_version(shallow, CLIENT)


def test_a_base_that_is_not_x_y_z_is_refused(repo):
    commit(repo, "pre", {"libs/wip-client/package.json": npm_manifest("0.108.0-beta")})
    with pytest.raises(la.LibError, match=r"not X\.Y\.Z"):
        la.compute_version(repo, CLIENT)


def test_freeze_writes_the_computed_version_as_the_base(repo):
    commit(repo, "c1", {"libs/wip-client/src/index.ts": "export const a = 2;\n"})
    commit(repo, "c2", {"libs/wip-client/src/index.ts": "export const a = 3;\n"})
    push(repo)
    assert la.freeze(repo, ["wip-client"]) == ["wip-client 0.108.2"]
    assert json.loads((repo / CLIENT.manifest).read_text())["version"] == "0.108.2"
    git(repo, "commit", "-q", "-am", "release")
    push(repo)
    assert la.compute_version(repo, CLIENT) == "0.108.2"  # the release keeps its number
    commit(repo, "c3", {"libs/wip-client/src/index.ts": "export const a = 4;\n"})
    push(repo)
    assert la.compute_version(repo, CLIENT) == "0.108.3"


def test_freeze_refuses_unpushed_content(repo):
    commit(repo, "c1", {"libs/wip-client/src/index.ts": "export const a = 2;\n"})
    with pytest.raises(la.LibError, match="not on develop"):
        la.freeze(repo, ["wip-client"])


def test_set_version_rewrites_only_the_version_line():
    text = '[project]\nname = "wip-archive"\nversion = "0.39.0"\n# version = "old"\n'
    assert la._set_version(text, ARCHIVE, "0.39.7") == text.replace('"0.39.0"', '"0.39.7"')


def test_cli_rejects_an_unknown_package(repo, capsys):
    with pytest.raises(SystemExit):
        la.main(["--root", str(repo), "version", "left-pad"])
    assert "unknown package" in capsys.readouterr().err


def test_cli_prints_versions(repo, capsys):
    assert la.main(["--root", str(repo), "version", "wip-client"]) == 0
    assert capsys.readouterr().out == "wip-client 0.108.0\n"


# --- platform components ----------------------------------------------------


def platform_tree(root: Path, version: str) -> None:
    for path, _ in la.PLATFORM_SITES:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if path.endswith(".py"):
            target.write_text(f'"""pkg"""\n\n__version__ = "{version}"\n')
        else:
            target.write_text(f'[project]\nname = "x"\nversion = "{version}"\n\n[tool.x]\nversion = "keep"\n')


def test_platform_components_carry_one_version(tmp_path):
    platform_tree(tmp_path, "2.1.0")
    assert la.platform_version(tmp_path) == "2.1.0"


def test_a_component_bumped_for_a_fix_is_refused(tmp_path):
    platform_tree(tmp_path, "2.1.0")
    site = tmp_path / "components/registry/src/registry/__init__.py"
    site.write_text(site.read_text().replace("2.1.0", "2.1.1"))
    with pytest.raises(la.LibError, match="disagree") as err:
        la.platform_version(tmp_path)
    assert "components/registry/src/registry/__init__.py: 2.1.1" in str(err.value)


def test_set_platform_version_writes_every_site_and_only_the_version_line(tmp_path):
    platform_tree(tmp_path, "2.1.0")
    la.set_platform_version(tmp_path, "2.2.0")
    assert set(la.platform_versions(tmp_path).values()) == {"2.2.0"}
    assert 'version = "keep"' in (tmp_path / "deployer/pyproject.toml").read_text()


def test_set_platform_version_refuses_a_non_release_number_and_writes_nothing(tmp_path):
    platform_tree(tmp_path, "2.1.0")
    with pytest.raises(la.LibError, match=r"not X\.Y\.Z"):
        la.set_platform_version(tmp_path, "2.2.0a1")
    assert set(la.platform_versions(tmp_path).values()) == {"2.1.0"}


def test_cli_platform(tmp_path, capsys):
    platform_tree(tmp_path, "2.1.0")
    assert la.main(["--root", str(tmp_path), "platform"]) == 0
    assert capsys.readouterr().out == "platform 2.1.0\n"


def test_a_missing_platform_site_is_a_cli_error_not_a_traceback(tmp_path, capsys):
    platform_tree(tmp_path, "2.1.0")
    (tmp_path / "components/mcp-server/src/wip_mcp/__init__.py").unlink()
    assert la.main(["--root", str(tmp_path), "platform"]) == 1
    err = capsys.readouterr().err
    assert err.startswith("lib_artifacts: components/mcp-server/src/wip_mcp/__init__.py: cannot read")


def test_set_platform_version_with_a_missing_site_raises_lib_error(tmp_path):
    platform_tree(tmp_path, "2.1.0")
    (tmp_path / "deployer/pyproject.toml").unlink()
    with pytest.raises(la.LibError, match=r"deployer/pyproject\.toml: cannot read"):
        la.set_platform_version(tmp_path, "2.2.0")


def test_a_missing_package_manifest_is_a_cli_error_not_a_traceback(repo, capsys):
    (repo / CLIENT.manifest).unlink()
    assert la.main(["--root", str(repo), "version", "wip-client"]) == 1
    assert capsys.readouterr().err.startswith(f"lib_artifacts: {CLIENT.manifest}: cannot read")


def test_the_repository_platform_components_agree():
    """The CI gate: the committed tree carries one platform version."""
    assert la.main(["platform"]) == 0


# --- the build cache a test session may name ------------------------------------


@pytest.fixture
def fake_builds(monkeypatch):
    """Stand-in builders: each call writes one artifact named by package and
    version and is counted, so a test sees which packages were really built."""
    calls: list[tuple[str, str]] = []

    def fake(root, pkg, version, out):
        calls.append((pkg.name, version))
        path = Path(out) / f"{pkg.name}-{version}.artifact"
        path.write_text(f"{pkg.name} {version} build {len(calls)}\n")
        return path

    monkeypatch.setattr(la, "build_npm", fake)
    monkeypatch.setattr(la, "build_wheel", fake)
    monkeypatch.setattr(la.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(la, "PACKAGES", {"wip-client": CLIENT, "wip-archive": ARCHIVE})
    return calls


def test_without_a_cache_every_run_builds_every_package(repo, tmp_path, fake_builds, monkeypatch):
    monkeypatch.delenv(la.BUILD_CACHE_ENV, raising=False)
    la.build_all(repo, tmp_path / "out1")
    la.build_all(repo, tmp_path / "out2")
    assert [name for name, _ in fake_builds] == ["wip-client", "wip-archive"] * 2


def test_a_cache_builds_each_version_once_and_hands_out_the_same_file(repo, tmp_path, fake_builds, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setenv(la.BUILD_CACHE_ENV, str(cache))
    first = la.build_all(repo, tmp_path / "out1")
    second = la.build_all(repo, tmp_path / "out2")
    assert [name for name, _ in fake_builds] == ["wip-client", "wip-archive"]
    for name in first:
        assert second[name].parent == tmp_path / "out2"
        assert second[name].read_bytes() == first[name].read_bytes()


def test_a_source_change_rebuilds_only_that_package(repo, tmp_path, fake_builds, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setenv(la.BUILD_CACHE_ENV, str(cache))
    la.build_all(repo, tmp_path / "out1")
    (repo / "libs/wip-client/src/index.ts").write_text("export const a = 2;\n")
    rebuilt = la.build_all(repo, tmp_path / "out2")
    assert [name for name, _ in fake_builds] == ["wip-client", "wip-archive", "wip-client"]
    assert "+dirty." in fake_builds[-1][1]
    assert "+dirty." in rebuilt["wip-client"].name


def test_a_failed_build_leaves_nothing_in_the_cache(repo, tmp_path, fake_builds, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setenv(la.BUILD_CACHE_ENV, str(cache))

    def broken(root, pkg, version, out):
        (Path(out) / "half-written").write_text("x")
        raise la.LibError("npm run build failed")

    monkeypatch.setattr(la, "build_npm", broken)
    with pytest.raises(la.LibError):
        la.build_all(repo, tmp_path / "out")
    assert list(cache.rglob("*")) == []


def test_a_cache_that_is_not_a_directory_is_refused(repo, tmp_path, fake_builds, monkeypatch):
    monkeypatch.setenv(la.BUILD_CACHE_ENV, str(tmp_path / "missing"))
    with pytest.raises(la.LibError, match="not an existing directory"):
        la.build_all(repo, tmp_path / "out")
    assert fake_builds == []
