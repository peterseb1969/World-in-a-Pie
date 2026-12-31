"""CASE-842 — `wip-deploy user add|remove|list`.

Dex static users were spec configuration without an operator write path:
`auth.users` existed, persisted, and rendered with stable per-user
password secrets, but the only way to add a user was editing the RENDERED
dex config.yaml — which the next render correctly overwrote. These verbs
are that write path, mirroring --api-key / rotate-key.

The happy paths reuse the already-tested `_apply_and_persist_mutation`
machinery (mocked here, same as the redeploy tests); the unit surface is
the guards plus the exact spec mutation each verb hands to the apply.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

import wip_deploy.apply as apply_mod
from wip_deploy.build import BuildInputs, build_deployment
from wip_deploy.cli import _persist_deployment, app
from wip_deploy.secrets import bcrypt_secret_name

REPO_ROOT = Path(__file__).resolve().parents[3]
runner = CliRunner()


def _install(tmp_path: Path) -> Path:
    d = build_deployment(
        BuildInputs(
            target="compose",
            variant="dev",
            hostname="wip.localhost",
            tls="internal",
            compose_data_dir=tmp_path / "data",
        )
    )
    secrets = d.spec.secrets.model_copy(
        update={"location": str(tmp_path / "secrets")}
    )
    spec = d.spec.model_copy(update={"secrets": secrets})
    d = d.model_copy(update={"spec": spec})
    _persist_deployment(d, tmp_path, repo_root=REPO_ROOT)
    return tmp_path


def _invoke(install: Path, *args: str):
    return runner.invoke(
        app,
        [*args, "--install-dir", str(install), "--repo-root", str(REPO_ROOT)],
    )


class TestUserAddGuards:
    def test_unsafe_username_refused(self, tmp_path: Path) -> None:
        result = _invoke(
            _install(tmp_path),
            "user", "add", "../escape",
            "--email", "x@example.com", "--group", "wip-viewers",
        )
        assert result.exit_code == 2
        assert "username" in result.output

    def test_duplicate_username_refused(self, tmp_path: Path) -> None:
        # "admin" is one of the three default spec users.
        result = _invoke(
            _install(tmp_path),
            "user", "add", "admin",
            "--email", "someone@example.com", "--group", "wip-admins",
        )
        assert result.exit_code == 2
        assert "already declared" in result.output

    def test_username_in_other_case_refused(self, tmp_path: Path) -> None:
        # Both would name one password file where file names ignore case.
        result = _invoke(
            _install(tmp_path),
            "user", "add", "Admin",
            "--email", "someone@example.com", "--group", "wip-admins",
        )
        assert result.exit_code == 2
        assert "'admin' is already declared" in result.output

    def test_duplicate_email_refused(self, tmp_path: Path) -> None:
        result = _invoke(
            _install(tmp_path),
            "user", "add", "admin2",
            "--email", "admin@wip.local", "--group", "wip-admins",
        )
        assert result.exit_code == 2
        assert "admin" in result.output  # names the clashing user

    def test_duplicate_email_in_other_case_refused(self, tmp_path: Path) -> None:
        # Dex compares static users' emails without case; so does the spec.
        result = _invoke(
            _install(tmp_path),
            "user", "add", "admin2",
            "--email", "Admin@WIP.local", "--group", "wip-admins",
        )
        assert result.exit_code == 2
        assert "already used by user 'admin'" in result.output

    def test_invalid_email_refused(self, tmp_path: Path) -> None:
        result = _invoke(
            _install(tmp_path),
            "user", "add", "peter",
            "--email", "not-an-email", "--group", "wip-viewers",
        )
        assert result.exit_code == 2
        assert "email" in result.output


class TestUserAddHappyPath:
    def test_appends_user_and_prints_password_once(self, tmp_path: Path) -> None:
        install = _install(tmp_path)
        # The real apply generates the password secret; the mock does not,
        # so pre-create what ensure_secrets would have written.
        secrets_dir = tmp_path / "secrets"
        secrets_dir.mkdir()
        (secrets_dir / "dex-password-peter").write_text("s3cret-pw\n")

        with patch("wip_deploy.cli._apply_and_persist_mutation") as mutate:
            result = _invoke(
                install,
                "user", "add", "peter",
                "--email", "peter@example.com", "--group", "wip-admins",
            )
        assert result.exit_code == 0, result.output
        assert mutate.call_count == 1

        deployment = mutate.call_args.args[0]
        added = [u for u in deployment.spec.auth.users if u.username == "peter"]
        assert len(added) == 1
        assert added[0].email == "peter@example.com"
        assert added[0].groups == ["wip-admins"]
        # The three defaults are still there — add is additive.
        assert len(deployment.spec.auth.users) == 4
        assert "Added Dex user 'peter'" in mutate.call_args.args[4]

        assert "s3cret-pw" in result.output
        assert "shown once" in result.output


class TestUserRemove:
    def test_unknown_user_refused(self, tmp_path: Path) -> None:
        result = _invoke(_install(tmp_path), "user", "remove", "ghost")
        assert result.exit_code == 2
        # Names the declared users so the operator can pick the right one.
        assert "admin" in result.output
        assert "viewer" in result.output

    def test_last_admin_refused(self, tmp_path: Path) -> None:
        # The default spec has exactly one wip-admins user.
        result = _invoke(_install(tmp_path), "user", "remove", "admin")
        assert result.exit_code == 2
        assert "last wip-admins user" in result.output

    def test_removes_user_and_its_secrets(self, tmp_path: Path) -> None:
        install = _install(tmp_path)
        secrets_dir = tmp_path / "secrets"
        secrets_dir.mkdir()
        secret = secrets_dir / "dex-password-viewer"
        secret.write_text("pw\n")
        hash_cache = secrets_dir / bcrypt_secret_name("dex-password-viewer")
        hash_cache.write_text("hash\n")

        # The mutation saves the spec, which runs the verb's after_persist.
        with patch(
            "wip_deploy.cli._apply_and_persist_mutation",
            side_effect=lambda *a, **k: k["after_persist"](),
        ) as mutate:
            result = _invoke(install, "user", "remove", "viewer")
        assert result.exit_code == 0, result.output

        deployment = mutate.call_args.args[0]
        names = [u.username for u in deployment.spec.auth.users]
        assert "viewer" not in names
        assert names == ["admin", "editor"]
        assert "Removed Dex user 'viewer'" in mutate.call_args.args[4]

        # Secret + derived bcrypt hash deleted, so a re-add mints fresh.
        assert not secret.exists()
        assert not hash_cache.exists()

    def test_failed_apply_keeps_secrets(self, tmp_path: Path) -> None:
        install = _install(tmp_path)
        secrets_dir = tmp_path / "secrets"
        secrets_dir.mkdir()
        secret = secrets_dir / "dex-password-viewer"
        secret.write_text("pw\n")

        import typer

        with patch(
            "wip_deploy.cli._apply_and_persist_mutation",
            side_effect=typer.Exit(1),
        ):
            result = _invoke(install, "user", "remove", "viewer")
        assert result.exit_code == 1
        assert secret.exists()


class TestUserList:
    def test_lists_defaults_with_secret_state(self, tmp_path: Path) -> None:
        install = _install(tmp_path)
        secrets_dir = tmp_path / "secrets"
        secrets_dir.mkdir()
        (secrets_dir / "dex-password-admin").write_text("pw\n")

        result = runner.invoke(
            app, ["user", "list", "--install-dir", str(install)]
        )
        assert result.exit_code == 0, result.output
        for username in ("admin", "editor", "viewer"):
            assert username in result.output
        assert "admin@wip.local" in result.output
        assert "wip-admins" in result.output
        # admin's secret exists; the others are pending an apply.
        assert "not yet generated" in result.output


def _dex_harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str = "compose"):
    """CASE-512's harness (real secret resolution, drift check and state;
    the cluster's wip-secrets simulated as `live`) on an install where Dex is
    active, so users get password secrets."""
    from . import test_case_1228_drift_guard_and_state as t1228
    from .test_case_512_app_key_follows_the_app import _Harness

    h = _Harness(tmp_path, monkeypatch, target=target)
    state = t1228._deployment(
        target=target, auth_mode="oidc", secrets_location=str(h.store),
    )
    t1228._persist(h.install_dir, state)
    return h


class TestUserRemoveSecretsFollowTheSavedSpec:
    """The password secret and its bcrypt hash go whenever the spec without
    the user is saved, and on k8s out of the live wip-secrets too: either one
    left behind lets `secrets pull` restore the removed user's password when
    the user is added again."""

    def test_a_failure_after_the_change_still_removes_the_secrets(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        h = _dex_harness(tmp_path, monkeypatch)
        added = h.run("user", "add", "carol", "--email", "carol@example.com",
                      "--group", "wip-viewers")
        assert added.exit_code == 0, added.output
        assert h.value("dex-password-carol") is not None

        h.apply_effect = apply_mod.ApplyError("health wait timed out", mutated=True)
        result = h.run("user", "remove", "carol")
        assert result.exit_code == 1, result.output
        assert h.value("dex-password-carol") is None
        assert h.value(bcrypt_secret_name("dex-password-carol")) is None

    def test_k8s_remove_takes_the_password_out_of_the_live_secret(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        h = _dex_harness(tmp_path, monkeypatch, target="k8s")
        add = ("user", "add", "carol", "--email", "carol@example.com",
               "--group", "wip-viewers")
        assert h.run(*add).exit_code == 0
        first = h.value("dex-password-carol")
        h.live = {p.name: p.read_text() for p in h.store.iterdir()}

        result = h.run("user", "remove", "carol")
        assert result.exit_code == 0, result.output
        assert "dex-password-carol" not in h.live
        assert bcrypt_secret_name("dex-password-carol") not in h.live

        result = h.run(*add)
        assert result.exit_code == 0, result.output
        second = h.value("dex-password-carol")
        assert second is not None and second != first
