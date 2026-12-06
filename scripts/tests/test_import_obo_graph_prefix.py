"""scripts/import_obo_graph.py detects the term prefix by def-store's rule.

The script carries its own copy of ImportExportService._detect_prefix (it
talks to WIP over HTTP and does not import the service). These are the
service's cases (components/def-store/tests/test_case_775_obo_prefix_detection.py
and test_case_1632_ontology_import.py), run against the script's copy:

- a slim imports its nodes' prefix, not its file name (goslim_generic → GO);
- a mixed-case prefix keeps the nodes' spelling (ncbitaxon → NCBITaxon);
- a release named after its own prefix wins over a larger import closure;
- a graph with no OBO-prefixed node falls back to the upper-cased stem;
- the parse imports the slim's nodes, and the detected prefix is what the
  terminology value defaults to.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

OBO = "http://purl.obolibrary.org/obo"
_SCRIPT = Path(__file__).resolve().parent.parent / "import_obo_graph.py"


@pytest.fixture(scope="module")
def script():
    """The script as a module. Its HTTP client libraries may not be installed
    where these tests run and the parse never uses them, so they are stood
    in for when missing."""
    stand_ins = {}
    if importlib.util.find_spec("requests") is None:
        stand_ins["requests"] = SimpleNamespace()
    if importlib.util.find_spec("urllib3") is None:
        stand_ins["urllib3"] = SimpleNamespace(
            disable_warnings=lambda *a: None,
            exceptions=SimpleNamespace(InsecureRequestWarning=Warning),
        )
    sys.modules.update(stand_ins)
    spec = importlib.util.spec_from_file_location("import_obo_graph", _SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    finally:
        for name in stand_ins:
            sys.modules.pop(name, None)
    return module


def _graph(graph_file: str, counts: dict[str, int]) -> dict:
    nodes = [
        {"id": f"{OBO}/{prefix}_{i:07d}", "type": "CLASS", "lbl": f"{prefix} term {i}"}
        for prefix, n in counts.items() for i in range(n)
    ]
    return {"id": f"{OBO}/{graph_file}", "nodes": nodes, "edges": []}


@pytest.mark.parametrize(("graph_file", "counts", "expected"), [
    ("go/subsets/goslim_generic.json", {"GO": 3}, "GO"),
    ("envoPolar.json", {"ENVO": 3}, "ENVO"),
    ("ncbitaxon.json", {"NCBITaxon": 3}, "NCBITaxon"),
    ("pato.json", {"GO": 3, "PATO": 2}, "PATO"),
    ("go/go-basic.json", {"GO": 2, "CHEBI": 3}, "GO"),
    ("hp.json", {"HP": 3}, "HP"),
])
def test_the_prefix_comes_from_the_nodes(script, graph_file, counts, expected):
    assert script.detect_prefix(_graph(graph_file, counts)) == expected


def test_a_graph_without_obo_nodes_falls_back_to_the_file_stem(script):
    graph = {"id": "http://example.org/myvocab.json",
             "nodes": [{"id": "http://example.org/term/1", "type": "CLASS"}]}
    assert script.detect_prefix(graph) == "MYVOCAB"


def test_a_slim_parses_its_nodes(script):
    parsed = script.parse_obo_graph({"graphs": [_graph("go/subsets/goslim_generic.json", {"GO": 3})]})
    assert parsed["prefix"] == "GO"
    assert parsed["stats"]["nodes_imported"] == 3
    assert parsed["stats"]["filtered_prefix"] == 0


def test_a_filter_that_matches_no_node_imports_nothing(script, tmp_path, monkeypatch, capsys):
    path = tmp_path / "goslim_generic.json"
    path.write_text(json.dumps({"graphs": [_graph("go/subsets/goslim_generic.json", {"GO": 3})]}))
    created: list[str] = []
    monkeypatch.setattr(script, "create_or_get_terminology", lambda *a, **k: created.append("x"))
    monkeypatch.setattr(sys, "argv", ["import_obo_graph.py", str(path), "--prefix-filter", "HP"])

    with pytest.raises(SystemExit) as stopped:
        script.main()

    assert stopped.value.code == 1
    assert created == []
