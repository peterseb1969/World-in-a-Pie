"""scripts/check-kb-doc-drift.py: what gates, what is only reported, and when it skips.

Drift is decided by the KB client's own `kbc case-fetch.py drift`; ABSENT
(a mandatory doc with no KB copy) only this script can see. A stand-in `kbc`
on PATH answers the two commands the script calls, so the script runs for
real against a throwaway git repository and never reaches a KB.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "check-kb-doc-drift.py"

FAKE_KBC = r'''#!/usr/bin/env python3
import json, os, sys
argv = sys.argv[1:]
if argv[:2] == ["case-fetch.py", "read"]:
    print(os.environ["FAKE_READ"])
    sys.exit(0)
if argv[:2] == ["case-fetch.py", "drift"]:
    code = int(os.environ["FAKE_DRIFT_EXIT"])
    if code == 2:
        print("case-fetch.py: error: invalid choice: 'drift'", file=sys.stderr)
    else:
        print(os.environ["FAKE_DRIFT"])
    sys.exit(code)
sys.exit(3)
'''


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "World-in-a-Pie"
    (root / "docs" / "design").mkdir(parents=True)
    for rel in ("docs/design/kept.md", "docs/design/new.md", "docs/guide.md"):
        (root / rel).write_text(f"# {rel}\n")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    for cmd in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "docs"]):
        subprocess.run(["git", "-C", str(root), *cmd], check=True, env=env)
    return root


def _run(tmp_path: Path, root: Path, rows: list[dict], drift_exit: int):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    kbc = bin_dir / "kbc"
    kbc.write_text(FAKE_KBC)
    kbc.chmod(0o755)
    # The store holds a copy of kept.md and of a doc the repo no longer has;
    # new.md (mandatory) and guide.md have none.
    read = {"items": [
        {"data": {"path": "World-in-a-Pie/docs/design/kept.md", "repo_origin": "World-in-a-Pie"}},
        {"data": {"path": "World-in-a-Pie/docs/design/old.md", "repo_origin": "World-in-a-Pie"}},
    ], "pages": 1}
    out = tmp_path / "findings.json"
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
           "FAKE_READ": json.dumps(read), "FAKE_DRIFT_EXIT": str(drift_exit),
           "FAKE_DRIFT": json.dumps({"origin": "World-in-a-Pie", "rev": "HEAD", "rows": rows})}
    res = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root), "--strict", "--output", str(out)],
        capture_output=True, text=True, env=env,
    )
    return res, json.loads(out.read_text())


def test_a_differing_copy_and_an_absent_doc_gate_a_gone_copy_does_not(tmp_path):
    root = _repo(tmp_path)
    rows = [
        {"paper": 7, "path": "docs/design/kept.md", "status": "differs",
         "stored_chars": 3, "repo_chars": 20},
        {"paper": 9, "path": "docs/design/old.md", "status": "missing",
         "stored_chars": 5, "repo_chars": None},
    ]
    res, found = _run(tmp_path, root, rows, drift_exit=1)
    assert res.returncode == 1, res.stdout + res.stderr
    assert [d["path"] for d in found["drifted"]] == ["docs/design/kept.md"]
    assert found["absent"] == ["docs/design/new.md"]
    assert found["gone"] == [{"path": "docs/design/old.md", "paper_number": 9}]
    assert found["unmirrored"] == ["docs/guide.md"]


def test_a_gone_copy_alone_passes(tmp_path):
    root = _repo(tmp_path)
    (root / "docs" / "design" / "new.md").unlink()
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-qam", "drop"], check=True)
    rows = [
        {"paper": 7, "path": "docs/design/kept.md", "status": "same",
         "stored_chars": 20, "repo_chars": 20},
        {"paper": 9, "path": "docs/design/old.md", "status": "missing",
         "stored_chars": 5, "repo_chars": None},
    ]
    res, found = _run(tmp_path, root, rows, drift_exit=1)
    assert res.returncode == 0, res.stdout + res.stderr
    assert found["in_sync"] == 1 and found["drifted"] == [] and found["absent"] == []
    assert len(found["gone"]) == 1


def test_a_client_without_the_drift_command_skips(tmp_path):
    root = _repo(tmp_path)
    res, found = _run(tmp_path, root, [], drift_exit=2)
    assert res.returncode == 0, res.stdout + res.stderr
    assert found["skipped"] and "drift" in found["skipped"]
