"""Shared unit-test fixtures."""

from __future__ import annotations

import functools
import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from ._kube import UNIT_CLUSTER_UID

_RUNTIME_INFO_TIMEOUT_SECONDS = 20


@functools.cache
def _runtime_answers(cli: str) -> bool:
    """Whether `cli` is on PATH and answers `info` within the timeout.

    A runtime on PATH is not a runtime that works: a stopped or wedged podman
    machine is on PATH and answers nothing, and every command a live test then
    runs hangs waiting for it. So the gate asks the runtime itself, with a
    deadline. It runs once per CLI for the whole session, and only when a test
    below asks for it — collecting the renderer tests pays nothing.
    """
    if shutil.which(cli) is None:
        return False
    try:
        return subprocess.run(
            [cli, "info"], capture_output=True, timeout=_RUNTIME_INFO_TIMEOUT_SECONDS
        ).returncode == 0
    except subprocess.TimeoutExpired:
        return False


@pytest.fixture
def podman() -> None:
    """For a test that drives podman's own flags: skip without a podman that answers."""
    if not _runtime_answers("podman"):
        pytest.skip("needs a podman that answers")


@pytest.fixture
def container_runtime() -> str:
    """The container CLI a live test drives. Skip unless a podman answers,
    rather than run the test against a runtime that cannot reply: the
    assertions here are about what the runtime accepts."""
    if not _runtime_answers("podman"):
        pytest.skip("needs a podman that answers")
    return "podman"


_REAL_HOME = os.environ.get("HOME")


@pytest.fixture(autouse=True)
def _no_real_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """No unit test reaches the real home directory through `Path.home()`.

    The deployer finds every install under `Path.home() / ".wip-deploy"`, and
    `nuke --purge-all --remove-data` deletes the saved spec of each one there:
    a unit test that called it without `install_root` deleted every install's
    saved spec on the machine running the suite. `Path.home()` answers a
    fresh temporary directory instead, or the `HOME` a test sets itself. The
    `HOME` variable is left alone, so a live test's podman subprocess still
    finds its machine connection."""
    fake = tmp_path_factory.mktemp("home")

    def home(cls: type[Path]) -> Path:
        env = os.environ.get("HOME")
        return Path(env) if env and env != _REAL_HOME else fake

    monkeypatch.setattr(Path, "home", classmethod(home))


@pytest.fixture(autouse=True)
def _runtime_selected() -> Iterator[None]:
    """The product code selects the install's runtime before the first
    container call (wip_deploy.runtime.select). Unit tests call the
    container-driving functions directly, so they get the historical default
    — podman — selected, and reset afterwards. A test of the docker path
    selects docker itself."""
    from wip_deploy import runtime

    runtime.select("podman")
    yield
    runtime.reset_for_tests()


@pytest.fixture(autouse=True)
def _no_live_cluster_secrets() -> Iterator[None]:
    """Every k8s apply reads the live `wip-secrets` to check the secret
    store against it. Unit tests must never reach a real cluster, so the
    read reports "nothing to read" unless a test patches it itself."""
    with patch("wip_deploy.cli.read_live_secrets", return_value=None):
        yield


@pytest.fixture(autouse=True)
def _no_live_registry_reservations() -> Iterator[None]:
    """Every apply asks the running Registry for its runtime namespace
    reservations. Unit tests must never reach a real install, so the apply's
    check finds nothing to compare. (Tests of the check itself import the
    function directly, which this patch does not replace.)"""
    from wip_deploy.runtime_reservations import RuntimeReservationCheck

    with patch(
        "wip_deploy.runtime_reservations.check_runtime_reservations",
        return_value=RuntimeReservationCheck(),
    ):
        yield


@pytest.fixture(autouse=True)
def _no_live_trust_anchor() -> Iterator[None]:
    """A request carrying the install's keys first reads the install's CA
    (from its Caddy container, or its k8s TLS Secret). Unit tests must never
    reach a container or a cluster for it, so the anchor is the system store.
    (Tests of tls_trust import trust_anchor directly, which this patch does
    not replace.)"""
    with patch("wip_deploy.tls_trust.trust_anchor", return_value=True):
        yield


@pytest.fixture(autouse=True)
def _no_live_registry_attachments() -> Iterator[None]:
    """Every apply asks the running Registry for its app attachments, so an
    app cannot take a route one owns. Unit tests must never reach a real
    install. (Tests of the check itself import the function directly.)"""
    from wip_deploy.attachment_check import AttachmentCheck

    with patch(
        "wip_deploy.attachment_check.check_attachment_collisions",
        return_value=AttachmentCheck(),
    ):
        yield


@pytest.fixture(autouse=True)
def _no_live_key_probe() -> Iterator[None]:
    """add-app and rotate-key wait for the Registry to accept a key before they
    report done, retrying for minutes. Unit tests must never reach a real
    install, so the probe is answered with what a healthy install says: the key
    is accepted. (Tests of these verbs' reporting patch this to their own
    answer; tests of the probe itself call check_key_rotation directly, which
    this patch does not replace.)"""
    with patch("wip_deploy.verify_security.check_key_rotation", return_value=[]):
        yield


@pytest.fixture(autouse=True)
def _no_live_podman_service() -> Iterator[None]:
    """A compose apply reads the podman service's log level on this host.
    Unit tests must never reach a real podman for it, so the check has
    nothing to say. (Tests of the check itself import its functions by name
    when their module loads, before this patch, so they get the real ones.)"""
    with patch("wip_deploy.podman_service.healthcheck_log_note", return_value=None):
        yield


@pytest.fixture(autouse=True)
def _no_live_cluster(request: pytest.FixtureRequest) -> Iterator[None]:
    """No unit test may reach a real cluster through wip_deploy.kube, not even
    to read where the shell's kubectl points. The cluster check answers with
    UNIT_CLUSTER_UID, any other kubectl call through kube refuses, and library
    calls (apply_k8s, nuke, status) run as after a CLI selection of the
    shell's context. A test that puts its own fake kubectl on PATH opts out
    with the `fake_kubectl_binary` marker."""
    from wip_deploy import kube

    kube.reset_for_tests()
    if request.node.get_closest_marker("fake_kubectl_binary"):
        yield
        kube.reset_for_tests()
        return

    def no_cluster(*_args: object, **_kwargs: object) -> None:
        raise kube.KubeError("unit tests reach no cluster")

    with (
        patch("wip_deploy.kube._run", side_effect=no_cluster),
        patch("wip_deploy.kube.cluster_uid", return_value=UNIT_CLUSTER_UID),
        patch("wip_deploy.kube.current_context", return_value="unit-test"),
    ):
        kube.select_shell("unit-test")
        yield
    kube.reset_for_tests()
