"""No deployer unit test reaches the real home directory.

A unit test called `nuke_purge_all(remove_data=True)` without `install_root`;
the function defaults to `Path.home() / ".wip-deploy"` and deletes every
install's saved spec there, so each run of the suite deleted the saved spec
of every install on the machine running it. The unit conftest now points
`Path.home()` at a temporary directory for every test.
"""

from __future__ import annotations

import os
from pathlib import Path

from wip_deploy.nuke import nuke_purge_all


def test_path_home_is_not_the_real_home() -> None:
    assert Path.home() != Path(os.path.expanduser("~"))


def test_a_purge_without_install_root_leaves_the_real_home_alone(monkeypatch) -> None:
    # Checked first: were the guard broken, the purge below would reach the
    # real home, which this test must never do.
    assert Path.home() != Path(os.path.expanduser("~"))
    # What the forgotten install_root reached: an install under Path.home().
    install = Path.home() / ".wip-deploy" / "someone"
    install.mkdir(parents=True)
    state = install / "deployment.deployer-state"
    state.write_text("{}")
    monkeypatch.setattr("wip_deploy.runtime.shutil.which", lambda name: None)

    nuke_purge_all(remove_data=True)

    # The purge ran against the temporary home, not the real one.
    assert not state.exists()
    assert not (Path(os.path.expanduser("~")) / ".wip-deploy" / "someone").exists()
