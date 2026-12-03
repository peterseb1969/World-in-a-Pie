"""Which wip-test.sh runs reach the mypy type gate, and with what arguments.

`scripts/check-types.sh` is the gate CI runs per component. The wrapper runs it
when the suite passed and its call carried no path argument, and installs the
gate's pinned mypy first, as CI's job does: a venv holding another version
would otherwise exit 2 there and turn a green suite red. A path argument makes
the run a selection, and it returns before the gate — while a `-k` selection,
which carries no path, still reaches it.

Exercised against a throwaway clone holding the real wrapper, one fake
component and a stub `check-types.sh` that records how it was called.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
WRAPPER = REPO / "scripts" / "wip-test.sh"

GATE_STUB = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$GATE_LOG"
[[ "${1:-}" == "--is-gated" ]] && exit 0
exit "${FAKE_GATE_RC:-0}"
"""


def _clone(tmp_path: Path) -> Path:
    """A clone whose `registry` is one passing test, with the gate stubbed."""
    clone = tmp_path / "clone"
    (clone / "scripts").mkdir(parents=True)
    shutil.copy(WRAPPER, clone / "scripts" / "wip-test.sh")
    stub = clone / "scripts" / "check-types.sh"
    stub.write_text(GATE_STUB)
    stub.chmod(0o755)
    (clone / ".venv" / "bin").mkdir(parents=True)
    (clone / ".venv" / "bin" / "activate").write_text("# stub: pytest comes from PATH\n")
    (clone / "components" / "registry" / "src" / "registry").mkdir(parents=True)
    tests = clone / "components" / "registry" / "tests"
    tests.mkdir(parents=True)
    (tests / "test_ok.py").write_text("def test_ok():\n    assert 1 + 1 == 2\n")
    return clone


def _run(tmp_path: Path, *args: str, gate_rc: int = 0) -> subprocess.CompletedProcess:
    clone = _clone(tmp_path)
    log = tmp_path / "gate.log"
    # WIP_TEST_XDIST=0: `registry` is run with `-n auto` by default, and the CI
    # `test-scripts` job that collects this file installs pytest and radon, not
    # pytest-xdist — without the plugin `-n` is a pytest usage error (exit 4),
    # so the wrapper stops before the gate these tests watch.
    res = subprocess.run(
        ["bash", str(clone / "scripts" / "wip-test.sh"), "registry", *args],
        capture_output=True, text=True,
        env={**os.environ,
             "PATH": f"{Path(sys.executable).parent}:{os.environ['PATH']}",
             "WIP_TEST_SUPERSEDE": "0",
             "WIP_TEST_SKIP_CONTAINERS": "1",
             "WIP_TEST_XDIST": "0",
             "GATE_LOG": str(log),
             "FAKE_GATE_RC": str(gate_rc)},
    )
    res.gate_calls = log.read_text().splitlines() if log.exists() else []
    return res


class TestWholeSuiteRunRunsTheGate:
    def test_the_gate_is_called_with_install(self, tmp_path):
        res = _run(tmp_path)
        assert res.returncode == 0, res.stdout + res.stderr
        assert res.gate_calls == ["--is-gated registry", "--install registry"]

    def test_a_type_error_fails_the_run_after_green_tests(self, tmp_path):
        res = _run(tmp_path, gate_rc=1)
        assert "1 passed" in res.stdout
        assert res.returncode == 1


class TestASelectionSkipsTheGate:
    def test_a_file_argument_skips_it(self, tmp_path):
        res = _run(tmp_path, "tests/test_ok.py")
        assert res.returncode == 0, res.stdout + res.stderr
        assert res.gate_calls == []

    def test_a_bare_tests_argument_is_a_selection_and_skips_it(self, tmp_path):
        res = _run(tmp_path, "tests")
        assert res.returncode == 0, res.stdout + res.stderr
        assert res.gate_calls == []

    def test_a_k_selection_carries_no_path_and_reaches_it(self, tmp_path):
        res = _run(tmp_path, "-k", "ok")
        assert res.returncode == 0, res.stdout + res.stderr
        assert res.gate_calls == ["--is-gated registry", "--install registry"]
