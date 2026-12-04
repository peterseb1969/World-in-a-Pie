"""scripts/quality-audit-report.py --update-baseline keeps each dimension's note.

A dimension's note is its provenance: when and how that pin was measured, and
what it was before. It is not a count, so re-pinning the count must not discard
the reason the pin has the value it has. The re-pin also names the dimensions
whose notes came through untouched, because such a note now describes the pin it
replaced and may need revising.

The script runs for real against a temporary raw dir and baseline; the repo's
reports/quality-audit/baseline.json is never opened here.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "quality-audit-report.py"

RADON_NOTE = "re-measured 2026-11-15 with radon 6.0.1; raised from 142"


def run(raw_dir: Path, baseline: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--raw-dir",
            str(raw_dir),
            "--output",
            str(raw_dir / "REPORT.md"),
            "--baseline",
            str(baseline),
            "--update-baseline",
        ],
        capture_output=True,
        text=True,
        check=True,
    )


def make_raw_dir(tmp_path: Path) -> Path:
    """Three ruff findings, everything else absent, which the counters read as 0."""
    raw = tmp_path / "raw"
    raw.mkdir()
    (raw / "ruff.json").write_text(json.dumps([{"code": "F401"}] * 3))
    return raw


def write_baseline(tmp_path: Path, dimensions: dict) -> Path:
    path = tmp_path / "baseline.json"
    path.write_text(json.dumps({"generated": "2026-05-22T11:26:24+00:00",
                               "commit": "59a7cf4", "dimensions": dimensions}))
    return path


def test_a_note_survives_the_re_pin_of_its_count(tmp_path: Path):
    raw = make_raw_dir(tmp_path)
    baseline = write_baseline(
        tmp_path,
        {"ruff": {"count": 64}, "radon-cc-c-plus": {"count": 212, "note": RADON_NOTE}},
    )

    run(raw, baseline)
    dims = json.loads(baseline.read_text())["dimensions"]

    assert dims["radon-cc-c-plus"]["count"] == 0
    assert dims["radon-cc-c-plus"]["note"] == RADON_NOTE


def test_the_re_pin_still_writes_the_new_counts(tmp_path: Path):
    raw = make_raw_dir(tmp_path)
    baseline = write_baseline(tmp_path, {"ruff": {"count": 64}})

    run(raw, baseline)
    dims = json.loads(baseline.read_text())["dimensions"]

    assert dims["ruff"]["count"] == 3
    assert dims["mypy"]["count"] == 0


def test_the_kept_note_is_named_on_stderr(tmp_path: Path):
    raw = make_raw_dir(tmp_path)
    baseline = write_baseline(
        tmp_path, {"radon-cc-c-plus": {"count": 212, "note": RADON_NOTE}}
    )

    result = run(raw, baseline)

    assert "radon-cc-c-plus" in result.stderr
    assert "note" in result.stderr.lower()


def test_a_dimension_without_a_note_gains_none(tmp_path: Path):
    raw = make_raw_dir(tmp_path)
    baseline = write_baseline(tmp_path, {"ruff": {"count": 64}})

    run(raw, baseline)
    dims = json.loads(baseline.read_text())["dimensions"]

    assert "note" not in dims["ruff"]


def test_nothing_is_announced_when_no_baseline_has_a_note(tmp_path: Path):
    raw = make_raw_dir(tmp_path)
    baseline = write_baseline(tmp_path, {"ruff": {"count": 64}, "mypy": {"count": 0}})

    result = run(raw, baseline)

    assert "Baseline updated" in result.stderr
    assert "note" not in result.stderr.lower()
    dims = json.loads(baseline.read_text())["dimensions"]
    assert "note" not in dims["ruff"]
    assert "note" not in dims["mypy"]
