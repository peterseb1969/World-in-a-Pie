"""``wip://conventions`` sorts each door by the rule it applies, not by its name.

The hidden-entity paragraph used to list "a traversal start, validation" among the
doors that follow the inbound gate. Routes carrying those words split across both
rules: the def-store ``/ontology`` term traversals do apply the gate, while
template-store ``/templates/{id}/validate``, ``/dependencies``, ``/children`` and
``/descendants``, document-store ``/documents/{id}/relationships``, ``/traverse``
and the two ``/table`` doors, and def-store ``/terminologies/{id}/terms`` and
``POST /validate`` judge read on the entity's namespace instead. So the text
promised the looser rule at doors that apply the stricter one: a caller could
expect a key without read on ``wip`` to list children of ``wip:PERSON``.

The same paragraph's gloss of the inbound gate left out that a namespace locked
for deletion accepts references from no writer whatever its setting — which
``reference_policy.inbound_open`` checks before ``inbound_references``.

Both are served-text claims, so they are pinned here by which group each door is
named in. When a door changes its rule, this text and this list move together.
"""

from __future__ import annotations

import re

import wip_mcp.server as server_module

READ_GROUP_LABEL = "Read on the entity's namespace"
GATE_GROUP_LABEL = "The inbound gate"

# Doors that judge read on the namespace of the entity the identifier names.
READ_DOORS = [
    "/templates/{id}/validate",
    "/dependencies",
    "/children",
    "/descendants",
    "/documents/{id}/relationships",
    "/traverse",
    "/table",
    "/terminologies/{id}/terms",
    "POST /validate doors",
]

# Doors where the identifier only selects or references other data.
GATE_DOORS = [
    "/ontology",
    "/validation",
    "template_id",
    "extends",
    "term_id",
    "allowed_templates",
]


def _paragraph() -> str:
    """The served paragraph on hidden entities, whitespace-normalized."""
    fn = server_module.get_conventions
    fn = getattr(fn, "fn", None) or getattr(fn, "__wrapped__", None) or fn
    text = fn()
    start = text.index("A hidden entity reads as unknown")
    end = text.index("\n\n", start)
    return re.sub(r"\s+", " ", text[start:end])


def test_the_paragraph_names_both_groups_by_rule():
    paragraph = _paragraph()
    assert READ_GROUP_LABEL in paragraph, paragraph
    assert GATE_GROUP_LABEL in paragraph, paragraph
    assert paragraph.index(READ_GROUP_LABEL) < paragraph.index(GATE_GROUP_LABEL), paragraph


def test_every_read_gated_door_is_named_in_the_read_group():
    paragraph = _paragraph()
    gate = paragraph.index(GATE_GROUP_LABEL)
    misplaced = [door for door in READ_DOORS if paragraph.index(door) > gate]
    assert not misplaced, f"named in the inbound-gate group, but they judge read: {misplaced}"


def test_every_inbound_gate_door_is_named_in_the_gate_group():
    paragraph = _paragraph()
    gate = paragraph.index(GATE_GROUP_LABEL)
    misplaced = [door for door in GATE_DOORS if paragraph.index(door) < gate]
    assert not misplaced, f"named in the read group, but they follow the inbound gate: {misplaced}"


def test_the_gate_gloss_excludes_a_namespace_locked_for_deletion():
    paragraph = _paragraph()
    assert "not locked for deletion" in paragraph, paragraph


def test_the_route_word_no_longer_redicts_the_rule():
    """The grouping-by-words phrasing is what hid both findings."""
    paragraph = _paragraph()
    assert "a traversal start, validation" not in paragraph, paragraph
    assert "not by the word in its route name" in paragraph, paragraph
