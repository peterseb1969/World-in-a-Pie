"""`_snapshot_k8s_render` snapshots files, not everything named `*.yaml`.

The k8s apply holds the bytes of every top-level `*.yaml` in the install dir
before it starts, so the previous render can come back when the apply fails.
`*.yaml` is a name pattern, not a file test: a directory carrying it was read
with `read_bytes()`, and `IsADirectoryError` aborted the verb before the
snapshot finished — outside the restore, so nothing was put back. The
`services/` and `infrastructure/` loops beside it already filter with
`is_file()`, and so does `_snapshot_render`.

The apply still trips over such a directory in `_clean_rendered_tree`, which
deletes every top-level `*.yaml` and so cannot unlink one. That step decides
what the apply removes, so it is untouched here, and this test stays at the
function it fixes.
"""

from __future__ import annotations

from pathlib import Path

from wip_deploy.apply import _snapshot_k8s_render
from wip_deploy.renderers.base import FileTree


def test_a_directory_named_yaml_is_not_snapshotted(tmp_path: Path) -> None:
    (tmp_path / "configmaps.yaml").write_text("kind: ConfigMap\nmetadata: {name: old}\n")
    (tmp_path / "services").mkdir()
    (tmp_path / "services" / "registry.yaml").write_text("kind: Deployment\nmetadata: {name: wip-registry}\n")
    (tmp_path / "monitoring.yaml").mkdir()  # an operator's own directory, say
    (tmp_path / "monitoring.yaml" / "kustomization.yaml").write_text("kind: Kustomization\n")

    tree = FileTree()
    tree.add("configmaps.yaml", "kind: ConfigMap\nmetadata: {name: new}\n")

    snapshot = _snapshot_k8s_render(tmp_path, tree)

    held_configmaps = snapshot[Path("configmaps.yaml")]
    held_registry = snapshot[Path("services/registry.yaml")]
    assert held_configmaps is not None
    assert held_configmaps[0] == b"kind: ConfigMap\nmetadata: {name: old}\n"
    assert held_registry is not None
    assert held_registry[0].startswith(b"kind: Deployment\n")
    assert Path("monitoring.yaml") not in snapshot
