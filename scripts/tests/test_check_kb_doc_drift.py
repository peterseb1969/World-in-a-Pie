"""scripts/check-kb-doc-drift.py: what gates, what is only reported, and when it skips.

Drift is decided by the KB client's own `kbc case-fetch.py drift`; ABSENT
(a mandatory doc with no KB copy) only this script can see. A stand-in `kbc`
on PATH answers the two commands the script calls the way the store does:
the read finds the copies by `repo_id` only, and `drift` selects by
`repo_id` unless given `--origin`, which selects by the stored repo_origin
label. So the script runs for real against a throwaway git repository,
under any directory name, and never reaches a KB.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "check-kb-doc-drift.py"

# The copies the store holds were written from a checkout named World-in-a-Pie.
STORED_ORIGIN = "World-in-a-Pie"

FAKE_KBC = r'''#!/usr/bin/env python3
import json, os, sys
argv = sys.argv[1:]
copies = json.loads(os.environ["FAKE_COPIES"])
if argv[:2] == ["case-fetch.py", "read"]:
    filt = argv[argv.index("--filter") + 1]
    hit = filt == "repo_id=" + os.environ["FAKE_REPO_ID"]
    items = [{"data": {"path": f"{c['origin']}/{c['path']}", "repo_origin": c["origin"]}}
             for c in copies] if hit else []
    print(json.dumps({"items": items, "pages": 1}))
    sys.exit(0)
if argv[:2] == ["case-fetch.py", "drift"]:
    mode = os.environ["FAKE_DRIFT_MODE"]
    if mode == "no-command":
        print("case-fetch.py: error: invalid choice: 'drift'", file=sys.stderr)
        sys.exit(2)
    if "--origin" in argv:
        origin = argv[argv.index("--origin") + 1]
        picked = [c for c in copies if c["origin"] == origin]
    else:
        picked = copies
    if mode == "refuses-always" or (not picked and mode == "refuses-empty"):
        print("ERROR: no DOCUMENT copies found on this KB — nothing was compared", file=sys.stderr)
        sys.exit(1)
    rows = [{"paper": c["paper"], "path": c["path"], "status": c["status"],
             "stored_chars": 1, "repo_chars": None if c["status"] == "missing" else 2}
            for c in picked]
    print(json.dumps({"origin": "x", "rev": "HEAD", "rows": rows}))
    sys.exit(1 if any(r["status"] != "same" for r in rows) else 0)
sys.exit(3)
'''


def _repo(tmp_path: Path, name: str = STORED_ORIGIN, docs=("kept.md", "new.md")) -> Path:
    root = tmp_path / name
    (root / "docs" / "design").mkdir(parents=True)
    for doc in docs:
        (root / "docs" / "design" / doc).write_text(f"# {doc}\n")
    (root / "docs" / "guide.md").write_text("# guide\n")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    for cmd in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "docs"]):
        subprocess.run(["git", "-C", str(root), *cmd], check=True, env=env)
    return root


def _run(tmp_path: Path, root: Path, copies: list[dict], mode: str = "refuses-empty",
         fake: str = FAKE_KBC):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    kbc = bin_dir / "kbc"
    kbc.write_text(fake)
    kbc.chmod(0o755)
    repo_id = subprocess.run(
        ["git", "-C", str(root), "rev-list", "--max-parents=0", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    out = tmp_path / "findings.json"
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
           "FAKE_COPIES": json.dumps(copies), "FAKE_REPO_ID": repo_id,
           "FAKE_DRIFT_MODE": mode}
    res = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root), "--strict", "--output", str(out)],
        capture_output=True, text=True, env=env,
    )
    return res, json.loads(out.read_text())


def _copy(path: str, paper: int, status: str) -> dict:
    return {"origin": STORED_ORIGIN, "path": path, "paper": paper, "status": status}


DRIFTED_AND_GONE = [
    _copy("docs/design/kept.md", 7, "differs"),
    _copy("docs/design/old.md", 9, "missing"),
]


def test_a_differing_copy_and_an_absent_doc_gate_a_gone_copy_does_not(tmp_path):
    root = _repo(tmp_path)
    res, found = _run(tmp_path, root, DRIFTED_AND_GONE)
    assert res.returncode == 1, res.stdout + res.stderr
    assert [d["path"] for d in found["drifted"]] == ["docs/design/kept.md"]
    assert found["absent"] == ["docs/design/new.md"]
    assert found["gone"] == [{"path": "docs/design/old.md", "paper_number": 9}]
    assert found["unmirrored"] == ["docs/guide.md"]
    assert found["not_compared"] is None


def test_a_checkout_under_another_name_finds_the_same_copies(tmp_path):
    named, renamed = tmp_path / "a", tmp_path / "b"
    named.mkdir()
    renamed.mkdir()
    _, at_name = _run(named, _repo(named), DRIFTED_AND_GONE)
    res, elsewhere = _run(renamed, _repo(renamed, name="wip-renamed"), DRIFTED_AND_GONE)
    assert res.returncode == 1, res.stdout + res.stderr
    for key in ("drifted", "absent", "gone", "in_sync"):
        assert elsewhere[key] == at_name[key], key


def test_a_gone_copy_alone_passes(tmp_path):
    root = _repo(tmp_path, docs=("kept.md",))
    copies = [_copy("docs/design/kept.md", 7, "same"), _copy("docs/design/old.md", 9, "missing")]
    res, found = _run(tmp_path, root, copies)
    assert res.returncode == 0, res.stdout + res.stderr
    assert found["in_sync"] == 1 and found["drifted"] == [] and found["absent"] == []
    assert len(found["gone"]) == 1


def test_a_drift_command_that_compared_nothing_gates(tmp_path):
    # The client refuses an empty selection (exit 1, nothing on stdout) while
    # the read found this repository's copies: a finding, never a skip.
    root = _repo(tmp_path, docs=("kept.md",))
    res, found = _run(tmp_path, root, [_copy("docs/design/kept.md", 7, "same")],
                      mode="refuses-always")
    assert res.returncode == 1, res.stdout + res.stderr
    assert found["skipped"] is None
    assert found["not_compared"] and "nothing was compared" in found["not_compared"]


def test_drift_rows_that_do_not_cover_the_read_gate(tmp_path):
    # A client that selects by directory name compares nothing from a renamed
    # checkout and exits 0; the read by repo_id still found the copies.
    root = _repo(tmp_path, name="wip-renamed", docs=("kept.md",))
    # An older client: drift selects by the directory name it defaults to.
    older = FAKE_KBC.replace(
        'if "--origin" in argv:',
        'argv += ["--origin", os.path.basename(argv[argv.index("--repo") + 1])]\n'
        '    if "--origin" in argv:',
    )
    copies = [_copy("docs/design/kept.md", 7, "same")]
    res, found = _run(tmp_path, root, copies, mode="answers-empty", fake=older)
    assert res.returncode == 1, res.stdout + res.stderr
    assert found["not_compared"] and "compared 0 copies" in found["not_compared"]


def test_a_client_without_the_drift_command_skips(tmp_path):
    root = _repo(tmp_path)
    res, found = _run(tmp_path, root, DRIFTED_AND_GONE, mode="no-command")
    assert res.returncode == 0, res.stdout + res.stderr
    assert found["skipped"] and "drift" in found["skipped"]
