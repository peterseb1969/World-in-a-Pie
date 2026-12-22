"""A verb selects the install's recorded runtime before its trust check.

A compose install with `--tls internal` reads its trust anchor from the
install's Caddy container, which is a container call. A CLI process selects
no runtime until a verb does, and the trust check ran before the first
selection (in the apply), so `install`, the mutation verbs and `verify
--security --live` crashed with "a container call before the install's
runtime was selected". The unit conftest selects podman for every test,
which hid it; this test clears that selection, as a fresh process has none.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from wip_deploy import runtime
from wip_deploy.build import BuildInputs, build_deployment
from wip_deploy.cli import _persist_deployment, app
from wip_deploy.tls_trust import Untrusted

runner = CliRunner()


def _compose_install(tmp_path: Path, container_runtime: str) -> None:
    d = build_deployment(BuildInputs(
        target="compose", variant="dev", hostname="wip.example", tls="internal",
        runtime=container_runtime, compose_data_dir=tmp_path / "data",
    ))
    secrets = d.spec.secrets.model_copy(update={"location": str(tmp_path / "secrets")})
    d = d.model_copy(update={"spec": d.spec.model_copy(update={"secrets": secrets})})
    (tmp_path / "secrets").mkdir(mode=0o700)
    (tmp_path / "secrets" / "api-key").write_text("kR7mX2pQ9vL4nB8wZ3cF6a")
    _persist_deployment(d, tmp_path, repo_root=None)


def test_live_verify_selects_the_recorded_runtime_before_reading_the_caddy_ca(
    tmp_path: Path,
) -> None:
    _compose_install(tmp_path, "docker")
    selected: list[str] = []

    def stub_anchor(_deployment: object, **_kw: object) -> Untrusted:
        # Where the real anchor reads the Caddy CA: a container call.
        selected.append(runtime.current())
        return Untrusted("stub: no Caddy CA read in a unit test")

    runtime.reset_for_tests()  # a fresh CLI process has selected no runtime
    with patch("wip_deploy.tls_trust.trust_anchor", side_effect=stub_anchor):
        result = runner.invoke(
            app, ["verify", "--security", "--live", "--install-dir", str(tmp_path)]
        )

    assert result.exception is None or isinstance(result.exception, SystemExit), result.output
    assert selected == ["docker"], result.output
