"""CASE-1452 — the served ``warnings`` description covers what a template item carries.

``TemplateBulkResultItem.warnings`` is published on every template-store write
door. Its text named only the revive case the Registry reports, while the service
has since added two more warnings of its own: the sync_strategy spread that did
not reach every version, and the note naming the versions it did align on an item
whose own request changed nothing. A caller that branches on the published
description then treats two ordinary answers as unexpected.

The emitted side is read from the service source, so the check is against what the
service does and not against the wording alone.
"""

from __future__ import annotations

from pathlib import Path

from wip_auth.bulk_models import TemplateBulkResultItem

REPO_ROOT = Path(__file__).resolve().parents[3]
SERVICE_SRC = REPO_ROOT / "components/template-store/src/template_store/services/template_service.py"

# What each warning family looks like where the service builds it, and what the
# description must say about it to cover it.
FAMILIES = {
    "revived_without_a_synonym": {
        "emitted": "synonym_not_reclaimed",
        "described_by": ("synonym",),
    },
    "strategy_left_behind": {
        "emitted": "is set on version",
        "described_by": ("sync_strategy", "did not reach"),
    },
    "strategy_applied_to_siblings": {
        "emitted": "was applied to",
        "described_by": ("sync_strategy", "other version"),
    },
}


def _description() -> str:
    description = TemplateBulkResultItem.model_fields["warnings"].description
    assert description, "warnings is published without a description"
    return description


def test_the_service_still_builds_every_family_the_list_tracks():
    """Guards the check below against comparing against nothing."""
    source = SERVICE_SRC.read_text(encoding="utf-8")
    live = {name for name, spec in FAMILIES.items() if spec["emitted"] in source}
    assert live == set(FAMILIES), f"warning families moved: {sorted(live)}"


def test_every_warning_the_service_builds_is_described():
    description = _description()
    missing = {
        name: spec["described_by"]
        for name, spec in FAMILIES.items()
        if not all(mark in description for mark in spec["described_by"])
    }
    assert not missing, (
        "a template item can carry a warning the published description does not "
        f"account for; widen TemplateBulkResultItem.warnings: {missing}"
    )
