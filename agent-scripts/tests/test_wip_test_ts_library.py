"""wip-test.sh refuses a TypeScript library instead of running pytest on it.

A TypeScript library has a tests/ directory but no Python test in it, so pytest
collected nothing and the wrapper exited 5 ("no tests ran"). It now exits 1
before pytest and names the npm command that runs the library's tests.

Exercised against a throwaway clone holding the real wrapper.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
WRAPPER = REPO / "scripts" / "wip-test.sh"


def _run(tmp_path: Path, name: str, *, python_test: bool = False) -> subprocess.CompletedProcess:
    clone = tmp_path / "clone"
    (clone / "scripts").mkdir(parents=True)
    shutil.copy(WRAPPER, clone / "scripts" / "wip-test.sh")
    (clone / ".venv" / "bin").mkdir(parents=True)
    (clone / ".venv" / "bin" / "activate").write_text("# stub: pytest comes from PATH\n")
    lib = clone / "libs" / name
    (lib / "tests").mkdir(parents=True)
    (lib / "package.json").write_text('{"name": "@wip/fake"}\n')
    (lib / "tests" / "client.test.ts").write_text("// a vitest file\n")
    if python_test:
        (lib / "tests" / "test_ok.py").write_text("def test_ok():\n    assert True\n")
    return subprocess.run(
        ["bash", str(clone / "scripts" / "wip-test.sh"), name],
        capture_output=True, text=True,
        env={**os.environ,
             "PATH": f"{Path(sys.executable).parent}:{os.environ['PATH']}",
             "WIP_TEST_SUPERSEDE": "0",
             "WIP_TEST_SKIP_CONTAINERS": "1",
             "WIP_TEST_XDIST": "0"},
    )


def test_a_typescript_library_is_refused_with_the_npm_command(tmp_path):
    res = _run(tmp_path, "wip-fakets")
    assert res.returncode == 1, res.stdout + res.stderr
    assert "npm --prefix libs/wip-fakets test" in res.stderr
    assert "test session starts" not in res.stdout


def test_a_library_with_python_tests_still_runs_pytest(tmp_path):
    res = _run(tmp_path, "wip-fakets", python_test=True)
    assert "1 passed" in res.stdout, res.stdout + res.stderr
