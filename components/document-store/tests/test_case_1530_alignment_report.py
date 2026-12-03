"""The alignment report's `history` agrees with its `outcome`, and a search
that stops early says so.

Provenance: CASE-1530 (reviews of 6d6d0602, R4, R6 and R7).

- A version in scope only because another version references it has no rows
  of its own. `history` was read from the rows, so such a version was
  reported `outcome: mapped` with `history: true`, and the job's log, which
  skips history, never named it. `history` now reads the planner's scope
  flag, the one `outcome` reads.
- The search for the versions' places stops after its node budget, or at
  Python's recursion limit, which failed the job. Either stop is now marked
  on the plan (`alignment_search_truncated`) and on the report.
"""

from __future__ import annotations

import sys

from document_store.services import merge_definitions as md
from document_store.services.backup_engine import DirectRestoreEngine, _alignment_report
from document_store.services.merge_definitions import TemplateAlignment, VersionAlignment


def _alignment() -> dict[str, TemplateAlignment]:
    return {
        "tpl-a": TemplateAlignment(
            value="ORDER", archive_template_id="tpl-a", target_template_id="tpl-t",
            versions={
                # v1: named only by v2's extends_version, no rows of its own.
                1: VersionAlignment(archive_version=1, target_version=1, reason="same schema"),
                2: VersionAlignment(archive_version=2, target_version=2, reason="same schema"),
                3: VersionAlignment(
                    archive_version=3, target_version=None, history=True,
                    reason="no arriving document uses this version",
                ),
            },
        ),
    }


def test_a_mapped_version_without_rows_is_not_history():
    report = _alignment_report(_alignment(), {("tpl-a", 2): ["doc-1"]}, {}, set())

    versions = {v["archive_version"]: v for v in report["templates"][0]["versions"]}
    assert (versions[1]["outcome"], versions[1]["history"], versions[1]["rows"]) == ("mapped", False, 0)
    assert (versions[3]["outcome"], versions[3]["history"]) == ("history", True)


def test_the_log_names_a_mapped_version_without_rows():
    events: list = []
    engine = DirectRestoreEngine(None, None, events.append)
    report = _alignment_report(_alignment(), {("tpl-a", 2): ["doc-1"]}, {}, set())

    engine._emit_alignment("ns", report, dry_run=True)

    lines = [e.message for e in events]
    assert any("ORDER v1 (0 document row(s)) → target v1" in m for m in lines), lines
    assert not any("ORDER v3" in m for m in lines), lines


def test_a_truncated_search_warns():
    events: list = []
    engine = DirectRestoreEngine(None, None, events.append)
    report = {**_alignment_report(_alignment(), {}, {}, set()), "search_truncated": True}

    engine._emit_alignment("ns", report, dry_run=True)

    assert any(
        e.phase == "warning" and "template_alignment.search_truncated" in e.message for e in events
    )


def _context(keys=()) -> md._AlignmentContext:
    """Target template "a" with versions 1 and 2, neither naming another
    template's version, and archive versions that reference nothing."""
    rows = {v: {"template_id": "tpl-t", "version": v, "fields": []} for v in (1, 2)}
    return md._AlignmentContext(
        aligned_ids={}, targets_of={"a": rows}, pins={key: {} for key in keys},
    )


def test_a_search_cut_by_its_node_budget_says_so(monkeypatch):
    """Past the budget, a branch the bound would still search is cut: the
    best found so far leaves a version unplaced that a cheaper branch might
    place."""
    search = md._Search(_context([("a", 1), ("a", 2)]))
    search.best = {("a", 1): None, ("a", 2): None}
    search._best_unplaced = 2
    search._nodes = md._SEARCH_NODE_LIMIT

    search.run({("a", 1): [1, None], ("a", 2): [1, None]})

    assert search.truncated is True


def test_a_search_the_bound_ends_is_not_truncated():
    candidates = {("a", 1): [1], ("a", 2): [2]}
    chosen, truncated = md._choose(candidates, _context(candidates))

    assert chosen == {("a", 1): 1, ("a", 2): 2}
    assert truncated is False


def test_a_search_deeper_than_the_recursion_limit_is_truncated_not_a_failure():
    """Each level fixes one version, so enough versions with two options each
    reach the interpreter's limit before the first full assignment."""
    candidates = {("a", n): [1, 2] for n in range(400)}
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(200)
    try:
        chosen, truncated = md._choose(candidates, _context(candidates))
    finally:
        sys.setrecursionlimit(limit)

    assert truncated is True
    assert chosen == {}
