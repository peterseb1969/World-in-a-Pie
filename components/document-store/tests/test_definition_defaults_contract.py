"""The generated definition defaults match the models they are generated from.

services/_definition_defaults.py is generated from the def-store and
template-store models (scripts/generate_definition_defaults.py) because
document-store cannot import them at runtime. A model default changed
without regenerating would let the merge comparison judge definitions by
stale defaults. Provenance: CASE-1146 — the generated file named this test
before it existed.

The compare is on the defaults as data, not on the module's text: pprint's line
breaking belongs to the interpreter, so two runs holding every default in common
can render differently, and that is not a difference in what the merge compares.
The script's own reading rules ride along: a module must state the binding once,
and a `--check` that cannot read the committed module names it and exits 1
instead of raising.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

COMPONENTS = Path(__file__).resolve().parents[2]
GENERATOR = COMPONENTS / "document-store" / "scripts" / "generate_definition_defaults.py"


@pytest.fixture(scope="module")
def generator():
    for component in ("def-store", "template-store"):
        src = str(COMPONENTS / component / "src")
        if src not in sys.path:
            sys.path.insert(0, src)
    spec = importlib.util.spec_from_file_location("generate_definition_defaults", GENERATOR)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_definition_defaults_contract(generator):
    fresh = generator.parse_definition_defaults(generator.render(generator.build()))
    committed = generator.parse_definition_defaults(generator.OUT.read_text())
    assert committed == fresh, (
        f"{generator.OUT} is out of date — run "
        "components/document-store/scripts/generate_definition_defaults.py"
    )


def test_parse_refuses_a_module_that_states_the_binding_twice(generator):
    # An import keeps the last assignment, so reading the first would compare a
    # value merge_definitions never sees.
    text = (
        "DEFINITION_DEFAULTS: dict = {'roots': {'terms': {'defaults': {'a': 1}}}}\n"
        "DEFINITION_DEFAULTS = {'roots': {'terms': {'defaults': {'a': 2}}}}\n"
    )
    with pytest.raises(ValueError):
        generator.parse_definition_defaults(text)


def test_parse_reads_the_assignment_when_a_bare_annotation_precedes_it(generator):
    # A bare annotation binds nothing at import, so the assignment's value is
    # what the module states; the annotation is not a second binding.
    text = "DEFINITION_DEFAULTS: dict\nDEFINITION_DEFAULTS = {'roots': {}}\n"
    assert generator.parse_definition_defaults(text) == {"roots": {}}


@pytest.mark.parametrize(
    "text",
    [
        "DEFINITION_DEFAULTS = {not python\n",
        "NOT_THE_BINDING = 1\n",
        "DEFINITION_DEFAULTS = {'roots': {}}\nDEFINITION_DEFAULTS = {'roots': {}}\n",
    ],
    ids=["syntax-error", "no-binding", "two-bindings"],
)
def test_check_names_the_file_it_could_not_read(generator, monkeypatch, capsys, tmp_path, text):
    committed = tmp_path / "_definition_defaults.py"
    committed.write_text(text)
    monkeypatch.setattr(generator, "OUT", committed)
    monkeypatch.setattr(sys, "argv", [str(GENERATOR), "--check"])

    assert generator.main() == 1
    err = capsys.readouterr().err
    assert str(committed) in err
    assert "cannot be read" in err
