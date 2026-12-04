"""The trust anchor and the key probes keep their contracts at the edges.

- `trust_anchor` answers Untrusted, not KubeError, when no cluster was selected
  for a k8s install's TLS Secret.
- The post-rotation probe reports "not run" (RotationNotChecked), not "the new
  key is not accepted", when the trust anchor file cannot be loaded or every
  attempt fails in the TLS handshake; a handshake failure followed by an answer
  is still retried.
"""

from __future__ import annotations

import ssl
from pathlib import Path

import httpx
import pytest

from wip_deploy import kube
from wip_deploy.tls_trust import Untrusted, trust_anchor

# Imported at module level: conftest answers check_key_rotation for CLI tests.
from wip_deploy.verify_security import RotationNotChecked, check_key_rotation

from .test_case_1243_rotation_and_verify import _ssl_failure
from .test_case_1243_tls import _deployment


def test_a_k8s_anchor_with_no_cluster_selected_is_untrusted() -> None:
    kube.reset_for_tests()
    assert isinstance(trust_anchor(_deployment("k8s")), Untrusted)


def test_an_anchor_file_that_holds_no_certificate_is_not_run(tmp_path: Path) -> None:
    bad = tmp_path / "anchor.crt"
    bad.write_text("not a certificate")
    with pytest.raises(RotationNotChecked):
        check_key_rotation(_deployment(), "new", "old", verify=str(bad),
                           attempts=1, delay_seconds=0)


def test_a_missing_anchor_file_is_not_run(tmp_path: Path) -> None:
    with pytest.raises(RotationNotChecked):
        check_key_rotation(_deployment(), "new", "old", verify=str(tmp_path / "gone.crt"),
                           attempts=1, delay_seconds=0)


def test_a_handshake_every_attempt_fails_is_not_run_not_a_refused_key() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return _ssl_failure(request, ssl.SSLError("UNSUPPORTED_PROTOCOL"))

    with pytest.raises(RotationNotChecked):
        check_key_rotation(_deployment(), "new", "old", transport=httpx.MockTransport(handler),
                           attempts=3, delay_seconds=0)
    assert calls["n"] == 3  # retried every attempt first


def test_a_handshake_failure_then_a_refused_connection_is_a_problem() -> None:
    """Only a last attempt that failed in TLS makes the check "not run"."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return _ssl_failure(request, ssl.SSLError("UNSUPPORTED_PROTOCOL"))
        raise httpx.ConnectError("refused", request=request)

    problems = check_key_rotation(_deployment(), "new", None,
                                  transport=httpx.MockTransport(handler),
                                  attempts=2, delay_seconds=0)
    assert len(problems) == 1  # a problem with the rotation, not "not checked"
