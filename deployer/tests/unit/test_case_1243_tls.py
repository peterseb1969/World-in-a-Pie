"""CASE-1243 (7-secrets R5): the install's master key is never sent unverified.

The pre-apply checks and the live and rotation checks sent the master key with
TLS verification off on every install but `letsencrypt`. They now verify
against the install's own trust anchor, and when there is none they skip the
request and say so.
"""

from __future__ import annotations

import base64
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest

import wip_deploy.cli as cli
from wip_deploy.attachment_check import check_attachment_collisions
from wip_deploy.build import BuildInputs, build_deployment
from wip_deploy.discovery import discover
from wip_deploy.export_ca import ExportCAError
from wip_deploy.tls_trust import Untrusted, anchor_path, trust_anchor

# Imported at module level, not inside the tests below: conftest answers
# check_key_rotation for CLI tests so they reach no install, and a test that
# imports it at call time would get that answer instead of the real probe.
from wip_deploy.verify_security import RotationNotChecked, check_key_rotation

INSTALL = Path("/tmp/wip-1243-install")
PEM = b"-----BEGIN CERTIFICATE-----\nQUFBQQ==\n-----END CERTIFICATE-----\n"


def _deployment(target: str = "compose", tls: str | None = None):
    d = build_deployment(BuildInputs(
        name="t", preset="standard", target=target, hostname="wip.example.org",
        compose_data_dir=Path("/tmp/x"), k8s_namespace="wip-t", apps=["wip-kb"],
    ))
    if tls is not None:
        network = d.spec.network.model_copy(update={"tls": tls})
        d = d.model_copy(update={"spec": d.spec.model_copy(update={"network": network})})
    return d


@pytest.mark.parametrize("tls", ["letsencrypt", "external"])
def test_public_certificates_use_the_system_store(tls: str) -> None:
    assert trust_anchor(_deployment(tls=tls), install_dir=INSTALL) is True


def test_internal_uses_the_installs_caddy_ca() -> None:
    with patch("wip_deploy.export_ca.export_caddy_internal_ca", return_value=PEM) as export:
        verify = trust_anchor(_deployment(), install_dir=INSTALL)
    assert export.call_args.args[0] == "t_wip-caddy"
    # Read only from the container that mounts this install's Caddyfile.
    assert export.call_args.kwargs["install_dir"] == INSTALL
    path = anchor_path(verify)
    assert path is not None and path.read_bytes() == PEM
    path.unlink()


def test_internal_without_a_ca_yet_is_untrusted() -> None:
    with patch("wip_deploy.export_ca.export_caddy_internal_ca",
               side_effect=ExportCAError("container 't_wip-caddy' is not running.")):
        verify = trust_anchor(_deployment(), install_dir=INSTALL)
    assert isinstance(verify, Untrusted) and "not running" in verify.why


def test_a_caddy_container_of_another_install_is_not_trusted(tmp_path: Path) -> None:
    """A container carrying the install's Caddy name but not mounting its
    Caddyfile (left over from an earlier install, or made by hand) is refused
    before its CA becomes the anchor, and the admin key is not sent."""
    from wip_deploy import export_ca

    running = MagicMock(returncode=0, stdout="t_wip-caddy\n")
    foreign = MagicMock(returncode=0, stdout="/elsewhere/config/caddy/Caddyfile\n")
    with patch.object(export_ca, "_container_call", side_effect=[running, foreign]) as call, \
         patch.object(export_ca, "_runtime", return_value="podman"), \
         patch("wip_deploy.runtime.for_install", return_value="podman"), \
         patch("wip_deploy.runtime.select"):
        verify = trust_anchor(_deployment(), install_dir=tmp_path)
    assert isinstance(verify, Untrusted)
    assert "does not serve this install" in verify.why
    # ps, then inspect: the CA file itself was never read.
    assert [c.args[0][0] for c in call.call_args_list] == ["ps", "inspect"]


def test_self_signed_uses_the_installs_tls_secret() -> None:
    proc = MagicMock(returncode=0, stdout=base64.b64encode(PEM).decode())
    with patch("wip_deploy.tls_trust.subprocess.run", return_value=proc) as run, \
         patch("wip_deploy.kube.kubectl", return_value=["kubectl"]):
        verify = trust_anchor(_deployment("k8s"), install_dir=INSTALL)
    assert run.call_args.args[0][:5] == ["kubectl", "get", "secret", "wip-tls", "-n"]
    path = anchor_path(verify)
    assert path is not None and path.read_bytes() == PEM
    path.unlink()


def test_an_unreadable_tls_secret_is_untrusted() -> None:
    with patch("wip_deploy.tls_trust.subprocess.run",
               side_effect=subprocess.TimeoutExpired(["kubectl"], 30)), \
         patch("wip_deploy.kube.kubectl", return_value=["kubectl"]):
        assert isinstance(trust_anchor(_deployment("k8s"), install_dir=INSTALL), Untrusted)


def test_without_an_anchor_the_key_is_not_sent(capsys: pytest.CaptureFixture[str]) -> None:
    secrets = MagicMock(values={"api-key": "the-master-key"})
    with patch("wip_deploy.tls_trust.trust_anchor", return_value=Untrusted("no CA yet")), \
         patch("wip_deploy.attachment_check.check_attachment_collisions") as check:
        cli._refuse_attachment_collisions(_deployment(), [], secrets, install_dir=INSTALL)
    check.assert_not_called()
    assert "not checked: no CA yet; the admin key is never sent unverified" in capsys.readouterr().err


def test_the_anchor_reaches_the_request_and_is_removed_after(tmp_path: Path) -> None:
    anchor = tmp_path / "ca.crt"
    anchor.write_bytes(PEM)
    seen: list[object] = []

    def check(*a, verify=None, **k):
        seen.append(verify)
        from wip_deploy.attachment_check import AttachmentCheck
        return AttachmentCheck()

    secrets = MagicMock(values={"api-key": "k"})
    with patch("wip_deploy.tls_trust.trust_anchor", return_value=str(anchor)), \
         patch("wip_deploy.attachment_check.check_attachment_collisions", side_effect=check):
        cli._refuse_attachment_collisions(_deployment(), [], secrets, install_dir=INSTALL)
    assert seen == [str(anchor)]
    assert not anchor.exists()


def test_the_attachment_check_verifies_with_what_it_is_given(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[object] = []
    real = httpx.Client

    def recording(*a, **k):
        seen.append(k.get("verify"))
        return real(*a, **k)

    monkeypatch.setattr(httpx, "Client", recording)
    disc = discover(Path(__file__).resolve().parents[3])
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"items": [], "pages": 1}))
    check_attachment_collisions(_deployment(), disc.apps, "k", verify="/ca.crt", transport=transport)
    assert seen == ["/ca.crt"]


def test_a_tls_failure_in_the_rotation_probe_is_not_an_answer() -> None:
    """An ssl error under the httpx error means the probe could not ask: it
    raises RotationNotChecked instead of reporting "no response"."""
    import ssl

    def handler(request: httpx.Request) -> httpx.Response:
        try:
            raise ssl.SSLCertVerificationError("certificate verify failed")
        except ssl.SSLError as e:
            raise httpx.ConnectError("tls", request=request) from e

    with pytest.raises(RotationNotChecked, match="did not verify"):
        check_key_rotation(
            _deployment(), "new", "old", transport=httpx.MockTransport(handler),
            attempts=1, delay_seconds=0,
        )


def test_an_unreachable_install_is_still_a_problem_not_a_skip() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    problems = check_key_rotation(
        _deployment(), "new", None, transport=httpx.MockTransport(handler),
        attempts=1, delay_seconds=0,
    )
    assert problems and "no response" in problems[0]
