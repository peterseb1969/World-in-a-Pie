"""CASE-1198 — wip-test.sh stops a run that upstream has superseded.

Parallel clones push to one branch. A run that finishes against code another
clone already changed has to run again, so the wrapper fetches while pytest
runs and, when commits that arrived touch what the run depends on, stops
pytest and every process it started, and exits 75. `--overlap-check` asks
the same question before a push.

The setup marker that gates a component's one-time test-dep provisioning is
checked here too: like the watch, it decides whether a run repeats work, and
both are exercised against the same wrapper copy.

Exercised against throwaway git repos: a bare "upstream", the clone under
test, and a second clone that pushes. The wrapper runs from a copy inside
the clone under test, so its REPO_ROOT is that clone.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
WRAPPER = REPO / "scripts" / "wip-test.sh"
HELPER = REPO / "scripts" / "upstream_overlap.py"

sys.path.insert(0, str(REPO / "scripts"))
import upstream_overlap  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True,
        env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"},
    ).stdout


def _commit(clone: Path, path: str, text: str, msg: str) -> None:
    target = clone / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    _git(clone, "add", path)
    _git(clone, "commit", "-q", "-m", msg)


def _repos(tmp_path: Path) -> tuple[Path, Path]:
    """(clone under test, other clone), both tracking a bare upstream."""
    upstream = tmp_path / "upstream.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "develop", str(upstream))
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", "-q", str(upstream), str(seed))
    _git(seed, "checkout", "-q", "-b", "develop")
    _commit(seed, "components/fake/src/fake.py", "x = 1\n", "seed")
    _commit(seed, "components/fake/requirements.txt", "-e ../../libs/shared\n", "reqs")
    _commit(seed, "libs/shared/src/shared.py", "y = 1\n", "lib")
    _commit(seed, "components/other/src/other.py", "z = 1\n", "other")
    # A stdlib-only component (app-edge shape): no requirements.txt, so the
    # wrapper installs nothing beside pytest.
    _commit(seed, "components/plain/src/plain.py", "p = 1\n", "no reqs")
    # A lib with no requirements.txt of its own (wip-auth shape).
    _commit(seed, "libs/wip-auth/pyproject.toml", '[project]\nname = "wip-auth"\n', "auth")
    # The committed OpenAPI document a service's spec gate compares against.
    _commit(seed, "schemas/fake.json", '{"paths": {}}\n', "spec")
    _commit(seed, "components/mcp-server/src/wip_mcp/__init__.py", "", "mcp")
    _git(seed, "push", "-q", "origin", "develop")
    mine, theirs = tmp_path / "mine", tmp_path / "theirs"
    for clone in (mine, theirs):
        _git(tmp_path, "clone", "-q", "-b", "develop", str(upstream), str(clone))
    return mine, theirs


def _push(theirs: Path, path: str) -> None:
    _commit(theirs, path, f"# {time.time()}\n", f"touch {path}")
    _git(theirs, "push", "-q", "origin", "develop")


def _check(clone: Path, *components: str, since: Path | None = None) -> subprocess.CompletedProcess:
    args = [sys.executable, str(HELPER), "check", str(clone), *components]
    if since is not None:
        args += ["--since", str(since)]
    return subprocess.run(args, capture_output=True, text=True)


class TestWatchPaths:
    def test_a_component_watches_itself_its_editable_libs_and_the_wrapper(self, tmp_path):
        mine, _ = _repos(tmp_path)
        paths = upstream_overlap.watch_paths(mine, "fake")
        assert "components/fake" in paths
        assert "libs/shared" in paths
        assert "scripts/wip-test.sh" in paths and "pyproject.toml" in paths
        # the pins a run installs under and the type check it ends with
        assert "constraints-api.txt" in paths and "scripts/check-types.sh" in paths
        assert "components/other" not in paths

    def test_a_component_watches_the_registry_its_install_pulls_in(self, tmp_path):
        # wip-test.sh installs components/registry/requirements.txt into the
        # shared venv beside every component's own, and def-store,
        # template-store, document-store and wip-auth tests import its source.
        mine, _ = _repos(tmp_path)
        assert "components/registry" in upstream_overlap.watch_paths(mine, "fake")

    def test_a_component_without_requirements_does_not(self, tmp_path):
        # The wrapper returns before the install for a stdlib-only component,
        # so the registry never enters its venv.
        mine, _ = _repos(tmp_path)
        paths = upstream_overlap.watch_paths(mine, "plain")
        assert "components/plain" in paths
        assert "components/registry" not in paths

    def test_wip_auth_watches_the_registry_of_its_ci_recipe(self, tmp_path):
        # wip-auth has no requirements.txt; its recipe adds the registry deps
        # its transport-injection tests import.
        mine, _ = _repos(tmp_path)
        paths = upstream_overlap.watch_paths(mine, "wip-auth")
        assert "libs/wip-auth" in paths
        assert "components/registry" in paths

    def test_wip_auth_watches_the_whole_spec_directory(self, tmp_path):
        # Its tests read the committed specs directly — the error-code test
        # globs every spec, the typed-resolve test reads registry.json — and it
        # has no schemas/wip-auth.json of its own, so it watches the directory.
        mine, _ = _repos(tmp_path)
        paths = upstream_overlap.watch_paths(mine, "wip-auth")
        assert "schemas" in paths

    def test_a_service_watches_its_committed_spec(self, tmp_path):
        # A spec gate compares the document the app builds with schemas/, so a
        # change there invalidates the run even when no source moved.
        mine, _ = _repos(tmp_path)
        assert "schemas/fake.json" in upstream_overlap.watch_paths(mine, "fake")
        assert not any(p.startswith("schemas/")
                      for p in upstream_overlap.watch_paths(mine, "plain"))

    def test_the_mcp_server_watches_the_whole_spec_directory(self, tmp_path):
        # Its tool schemas are generated from every spec committed there, so a
        # document belonging to another service invalidates this run too.
        mine, _ = _repos(tmp_path)
        paths = upstream_overlap.watch_paths(mine, "mcp-server")
        assert "components/mcp-server" in paths
        assert "schemas" in paths

    def test_all_watches_everything(self, tmp_path):
        mine, _ = _repos(tmp_path)
        assert upstream_overlap.watch_paths(mine, "all") == [""]

    def test_the_toolkit_watches_the_same_paths_under_either_spelling(self, tmp_path):
        # Its directory is WIP-Toolkit; its rules are keyed wip-toolkit. Under
        # the directory's spelling it used to watch only its own directory,
        # missing wip-archive and the four services its integration suite runs.
        mine, _ = _repos(tmp_path)
        (mine / "WIP-Toolkit").mkdir()
        lower = upstream_overlap.watch_paths(mine, "wip-toolkit")
        assert upstream_overlap.watch_paths(mine, "WIP-Toolkit") == lower
        assert {"WIP-Toolkit", "libs/wip-archive", "components/document-store"} <= set(lower)


class TestOverlapCheck:
    def test_nothing_came_in_is_clean(self, tmp_path):
        mine, _ = _repos(tmp_path)
        assert _check(mine, "fake").returncode == 0

    def test_a_commit_touching_the_component_overlaps(self, tmp_path):
        mine, theirs = _repos(tmp_path)
        _push(theirs, "components/fake/src/fake.py")
        res = _check(mine, "fake")
        assert res.returncode == 75, res.stdout + res.stderr
        assert res.stdout.startswith("superseded: upstream 1 commit(s) touch components/fake")

    def test_a_commit_touching_an_editable_lib_overlaps(self, tmp_path):
        mine, theirs = _repos(tmp_path)
        _push(theirs, "libs/shared/src/shared.py")
        assert _check(mine, "fake").returncode == 75

    def test_a_commit_touching_the_registry_overlaps(self, tmp_path):
        mine, theirs = _repos(tmp_path)
        _push(theirs, "components/registry/src/registry/models.py")
        assert _check(mine, "fake").returncode == 75

    def test_a_commit_touching_the_committed_spec_overlaps(self, tmp_path):
        mine, theirs = _repos(tmp_path)
        _push(theirs, "schemas/fake.json")
        assert _check(mine, "fake").returncode == 75

    def test_a_commit_touching_an_unwatched_spec_does_not(self, tmp_path):
        # plain has no document of its own under schemas/.
        mine, theirs = _repos(tmp_path)
        _push(theirs, "schemas/plain.json")
        assert _check(mine, "plain").returncode == 0

    def test_a_commit_touching_another_service_spec_overlaps_the_mcp_server(self, tmp_path):
        # That suite regenerates its tool schemas from every spec in schemas/.
        mine, theirs = _repos(tmp_path)
        _push(theirs, "schemas/other.json")
        assert _check(mine, "mcp-server").returncode == 75

    def test_an_unrelated_commit_does_not(self, tmp_path):
        mine, theirs = _repos(tmp_path)
        _push(theirs, "components/other/src/other.py")
        assert _check(mine, "fake").returncode == 0

    def test_a_commit_touching_what_this_clone_changed_overlaps(self, tmp_path):
        mine, theirs = _repos(tmp_path)
        (mine / "components/other/src/other.py").write_text("z = 2\n")  # local edit
        _push(theirs, "components/other/src/other.py")
        assert _check(mine, "fake").returncode == 75

    def test_since_counts_only_what_arrived_after_the_snapshot(self, tmp_path):
        mine, theirs = _repos(tmp_path)
        _push(theirs, "components/fake/src/fake.py")  # before the run started
        state = tmp_path / "state.json"
        subprocess.run([sys.executable, str(HELPER), "snapshot", str(mine), str(state)], check=True)
        assert _check(mine, "fake", since=state).returncode == 0
        _push(theirs, "libs/shared/src/shared.py")  # during the run
        assert _check(mine, "fake", since=state).returncode == 75

    def test_a_failed_fetch_is_unknown_never_clean(self, tmp_path):
        mine, _ = _repos(tmp_path)
        _git(mine, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
        res = _check(mine, "fake")
        assert res.returncode == 76, res.stdout
        assert "unknown" in res.stdout


def _wrapper_clone(tmp_path: Path) -> tuple[Path, Path]:
    """A clone that can run the real wrapper on a fake component whose one
    test records its pid and sleeps."""
    mine, theirs = _repos(tmp_path)
    (mine / "scripts").mkdir()
    shutil.copy(WRAPPER, mine / "scripts" / "wip-test.sh")
    shutil.copy(HELPER, mine / "scripts" / "upstream_overlap.py")
    (mine / ".venv" / "bin").mkdir(parents=True)
    (mine / ".venv" / "bin" / "activate").write_text("# stub: pytest comes from PATH\n")
    tests = mine / "components" / "fake" / "tests"
    tests.mkdir(parents=True)
    (mine / "components" / "fake" / "requirements.txt").unlink()  # nothing to provision
    (tests / "test_slow.py").write_text(
        "import os, time\n"
        "def test_slow():\n"
        f"    open({str(tmp_path / 'pytest.pid')!r}, 'w').write(str(os.getpid()))\n"
        "    time.sleep(30)\n"
    )
    return mine, theirs


def _run_wrapper(mine: Path, **env) -> subprocess.Popen:
    return subprocess.Popen(
        ["bash", str(mine / "scripts" / "wip-test.sh"), "fake", "-q", "-p", "no:cacheprovider"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        env={**os.environ, "PATH": f"{Path(sys.executable).parent}:{os.environ['PATH']}",
             "WIP_TEST_SUPERSEDE_INTERVAL": "1", **env},
    )


def _alive(pid: int) -> bool:
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout
    return bool(out.strip()) and not out.strip().startswith("Z")


def _fast_clone(tmp_path: Path) -> Path:
    """A wrapper clone whose fake component passes at once. Its
    requirements.txt is gone, so provisioning writes the setup marker and runs
    no pip."""
    mine, _ = _wrapper_clone(tmp_path)
    (mine / "components/fake/tests/test_slow.py").write_text("def test_fast():\n    pass\n")
    return mine


def _run_once(mine: Path, **env) -> tuple[int, str]:
    proc = _run_wrapper(mine, WIP_TEST_SUPERSEDE="0", **env)
    out, _ = proc.communicate(timeout=60)
    return proc.returncode, out


def _installing_clone(tmp_path: Path) -> Path:
    """A wrapper clone whose fake component keeps a requirements.txt, with
    registry's beside it — the two files a component's gated install reads."""
    mine = _fast_clone(tmp_path)
    (mine / "components/fake/requirements.txt").write_text("httpx>=0.26.0\n")
    registry = mine / "components/registry"
    registry.mkdir(parents=True, exist_ok=True)
    (registry / "requirements.txt").write_text("-e ../../libs/wip-auth\n")
    return mine


def _pip_that_succeeds(tmp_path: Path) -> dict[str, str]:
    """A PATH whose pip logs each call and exits 0 at once: what the marker
    records is which files the install read, not what it managed to download."""
    stub = tmp_path / "pipstub"
    stub.mkdir()
    (stub / "pip").write_text(
        '#!/bin/sh\n'
        f'printf \'%s\\n\' "$*" >> "{tmp_path / "pip.log"}"\nexit 0\n'
    )
    (stub / "pip").chmod(0o755)
    return {"PATH": f"{stub}:{Path(sys.executable).parent}:{os.environ['PATH']}"}


def _pip_calls(tmp_path: Path) -> list[str]:
    log = tmp_path / "pip.log"
    return log.read_text().splitlines() if log.exists() else []


class TestDepsMarker:
    """The one-time setup marker decides whether a component's test deps are
    installed again, so it changes on what actually changes the venv: a pin, a
    requirements file, or the install recipe. These files are prose around their
    pins, and a caller's PIP_CONSTRAINT can name a file this tree does not have."""

    def test_the_marker_follows_the_pins_not_the_prose(self, tmp_path):
        mine = _fast_clone(tmp_path)
        marker = mine / ".venv" / ".wip-test-deps-fake"
        constraints = mine / "constraints-api.txt"
        constraints.write_text("# why the pin exists\nfastapi==0.162.2\npydantic==2.14.3\n")
        rc, out = _run_once(mine)
        assert rc == 0, out
        stamped = marker.read_text()
        assert "unconstrained" not in stamped

        constraints.write_text("# why the pin exists, reworded\nfastapi==0.162.2\npydantic==2.14.3\n")
        rc, out = _run_once(mine)
        assert rc == 0, out
        assert marker.read_text() == stamped  # a comment edit provisions nothing again

        constraints.write_text("# why the pin exists, reworded\nfastapi==0.163.0\npydantic==2.14.3\n")
        rc, out = _run_once(mine)
        assert rc == 0, out
        assert marker.read_text() != stamped  # a moved pin does

    def test_a_requirements_change_provisions_again(self, tmp_path):
        # The gated install reads the component's own requirements.txt and
        # registry's into the shared venv, so a requirement line added to either
        # moves the stamp. Short of that a clone which already provisioned skips
        # the install and its run dies at collection on the package develop added.
        mine = _installing_clone(tmp_path)
        env = _pip_that_succeeds(tmp_path)
        marker = mine / ".venv" / ".wip-test-deps-fake"
        rc, out = _run_once(mine, **env)
        assert rc == 0, out
        assert "requirements.txt" in " ".join(_pip_calls(tmp_path))
        stamped = marker.read_text()

        rc, out = _run_once(mine, **env)  # nothing moved: the gate still holds
        assert rc == 0, out
        assert marker.read_text() == stamped
        calls = len(_pip_calls(tmp_path))

        (mine / "components/fake/requirements.txt").write_text(
            "httpx>=0.26.0\nemail-validator>=2.1.0\n")
        rc, out = _run_once(mine, **env)
        assert rc == 0, out
        assert marker.read_text() != stamped
        assert len(_pip_calls(tmp_path)) > calls  # it installed, not just re-stamped
        moved = marker.read_text()

        (mine / "components/registry/requirements.txt").write_text(
            "-e ../../libs/wip-auth\nnats-py>=2.6.0\n")
        rc, out = _run_once(mine, **env)
        assert rc == 0, out
        assert marker.read_text() not in (stamped, moved)

    def test_a_comment_in_a_requirements_file_costs_nothing(self, tmp_path):
        # A requirements file is prose around its pins like the constraints file,
        # and the rule that covers those stands here: a reworded comment is not a
        # reason to install a component's deps again.
        mine = _installing_clone(tmp_path)
        env = _pip_that_succeeds(tmp_path)
        marker = mine / ".venv" / ".wip-test-deps-fake"
        rc, out = _run_once(mine, **env)
        assert rc == 0, out
        stamped = marker.read_text()
        calls = len(_pip_calls(tmp_path))

        (mine / "components/fake/requirements.txt").write_text(
            "# the HTTP client\nhttpx>=0.26.0\n")
        (mine / "components/registry/requirements.txt").write_text(
            "-e ../../libs/wip-auth  # the shared auth lib\n")
        rc, out = _run_once(mine, **env)
        assert rc == 0, out
        assert marker.read_text() == stamped
        assert len(_pip_calls(tmp_path)) == calls

    def test_a_missing_constraints_file_ends_nothing(self, tmp_path):
        # The wrapper exports PIP_CONSTRAINT only when its own file exists, so
        # this value comes from the caller and names a missing file.
        mine = _fast_clone(tmp_path)
        rc, out = _run_once(mine, PIP_CONSTRAINT=str(tmp_path / "absent-constraints.txt"))
        assert rc == 0, out
        assert (mine / ".venv" / ".wip-test-deps-fake").read_text().endswith("unconstrained\n")

    def test_a_recipe_bump_provisions_again(self, tmp_path):
        # Bumping the recipe constant in the copied wrapper stands for changing
        # one of its pip commands: the marker records the recipe, so a checkout
        # that already provisioned runs the new commands.
        mine = _fast_clone(tmp_path)
        marker = mine / ".venv" / ".wip-test-deps-fake"
        rc, out = _run_once(mine)
        assert rc == 0, out
        stamped = marker.read_text()
        wrapper = mine / "scripts" / "wip-test.sh"
        bumped = re.sub(r"(?m)^_DEPS_RECIPE=\d+$", "_DEPS_RECIPE=2", wrapper.read_text())
        assert bumped != wrapper.read_text()
        wrapper.write_text(bumped)
        rc, out = _run_once(mine)
        assert rc == 0, out
        assert marker.read_text() != stamped


class TestWrapperStopsASupersededRun:
    def test_an_overlapping_push_stops_pytest_and_exits_75(self, tmp_path):
        mine, theirs = _wrapper_clone(tmp_path)
        proc = _run_wrapper(mine)
        pid_file = tmp_path / "pytest.pid"
        deadline = time.time() + 20
        while not pid_file.exists() and time.time() < deadline:
            time.sleep(0.2)
        assert pid_file.exists(), proc.communicate(timeout=5)[0]
        _push(theirs, "components/fake/src/fake.py")
        out, _ = proc.communicate(timeout=25)
        assert proc.returncode == 75, out
        assert "superseded: upstream 1 commit(s) touch components/fake" in out
        assert not _alive(int(pid_file.read_text()))

    def test_supersede_0_runs_unwatched(self, tmp_path):
        mine, theirs = _wrapper_clone(tmp_path)
        (mine / "components/fake/tests/test_slow.py").write_text("def test_fast():\n    pass\n")
        _push(theirs, "components/fake/src/fake.py")
        proc = _run_wrapper(mine, WIP_TEST_SUPERSEDE="0")
        out, _ = proc.communicate(timeout=30)
        assert proc.returncode == 0, out
        assert "superseded" not in out

    def test_an_unrelated_push_lets_the_run_finish(self, tmp_path):
        mine, theirs = _wrapper_clone(tmp_path)
        (mine / "components/fake/tests/test_slow.py").write_text(
            "import time\ndef test_brief():\n    time.sleep(4)\n"
        )
        proc = _run_wrapper(mine)
        time.sleep(1.5)
        _push(theirs, "components/other/src/other.py")
        out, _ = proc.communicate(timeout=30)
        assert proc.returncode == 0, out


class TestWrapperStopsOnTerm:
    def test_a_terminated_wrapper_stops_pytest_with_the_watch_off(self, tmp_path):
        """A foreground pytest held off the wrapper's TERM trap until it
        finished; the run must stop now, watched or not."""
        mine, _ = _wrapper_clone(tmp_path)
        proc = _run_wrapper(mine, WIP_TEST_SUPERSEDE="0")
        pid_file = tmp_path / "pytest.pid"
        deadline = time.time() + 20
        while not pid_file.exists() and time.time() < deadline:
            time.sleep(0.2)
        assert pid_file.exists(), proc.communicate(timeout=5)[0]
        started = time.time()
        proc.terminate()
        proc.communicate(timeout=15)
        assert time.time() - started < 10  # not the test's 30 s
        assert proc.returncode == 143
        assert not _alive(int(pid_file.read_text()))
