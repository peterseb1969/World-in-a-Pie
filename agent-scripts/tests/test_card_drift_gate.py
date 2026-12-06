"""scripts/git-hooks/pre-commit runs the card drift test on staged pins.

scripts/check-card-drift-staged.py runs components/mcp-server/tests/
test_card_drift.py only when a commit stages a card, a file a card pins, or the
MCP server module, and runs it on the staged files. These tests run the real
hook and gate in a scratch repository whose card test is a stand-in: it fails
when the pinned file, as the gate exported it, says "drifted". So they check the
gate's own behaviour (when it runs, what it reads, what it answers), not the
real test's hashing, which test_card_drift.py covers.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
HOOK = REPO / "scripts" / "git-hooks" / "pre-commit"
GATE = REPO / "scripts" / "check-card-drift-staged.py"
RATCHET = REPO / "scripts" / "check-complexity-ratchet.py"

CARD = "docs/cards/model.md"
PINNED = "docs/design/pinned.md"
STAND_IN_TEST = '''\
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def test_pin():
    assert "drifted" not in (ROOT / "docs/design/pinned.md").read_text()
'''


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)


def _commit(repo: Path, files: dict[str, str], *, stage: bool = True) -> subprocess.CompletedProcess[str]:
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        if stage:
            _git(repo, "add", rel)
    return subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "change"], cwd=repo, capture_output=True, text=True,
    )


def make_repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.invalid")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "core.hooksPath", str(HOOK.parent))
    venv_python = tmp_path / ".venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    venv_python.chmod(0o755)
    for script in (RATCHET, GATE):
        (tmp_path / "scripts").mkdir(exist_ok=True)
        (tmp_path / "scripts" / script.name).write_text(script.read_text(encoding="utf-8"))
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "--no-verify", "-m", "scripts")
    result = _commit(tmp_path, {
        CARD: f"<!-- card-sources: test\n{PINNED} sha256:0 reviewed:0\n-->\nbody\n",
        PINNED: "ok\n",
        "components/mcp-server/tests/test_card_drift.py": STAND_IN_TEST,
        "components/mcp-server/src/wip_mcp/server.py": "",
        "other.md": "x\n",
    })
    assert result.returncode == 0, result.stderr
    return tmp_path


def test_a_staged_drift_in_a_pinned_file_is_refused(tmp_path: Path):
    repo = make_repo(tmp_path)

    result = _commit(repo, {PINNED: "drifted\n"})

    assert result.returncode != 0
    assert "card drift test" in result.stderr


def test_a_drift_only_in_the_working_tree_does_not_count(tmp_path: Path):
    """The gate reads the index: a staged clean version commits even though
    the working tree holds a drifted one."""
    repo = make_repo(tmp_path)
    (repo / PINNED).write_text("fine\n")
    _git(repo, "add", PINNED)

    result = _commit(repo, {PINNED: "drifted\n"}, stage=False)

    assert result.returncode == 0, result.stderr


def test_a_commit_touching_nothing_pinned_skips_the_test(tmp_path: Path):
    """With the stand-in test broken, a commit outside the pins still passes:
    the test is not run at all."""
    repo = make_repo(tmp_path)
    (repo / "components/mcp-server/tests/test_card_drift.py").write_text("def test_x():\n    assert False\n")
    _git(repo, "commit", "-q", "--no-verify", "-am", "break the stand-in")

    result = _commit(repo, {"other.md": "y\n"})

    assert result.returncode == 0, result.stderr
