"""CASE-1683 — one Dex user per username and per email.

A username names the user's password secret (dex-password-<username>) and
Dex user id, and Dex identifies static users by email, so two users sharing
either were one secret or one login for two declarations. AuthSpec refuses
both, comparing without case, as the user verbs do: the secret is a file, and
macOS file names ignore case.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from wip_deploy.spec.deployment import AuthSpec, DexUser


def _user(username: str, email: str) -> DexUser:
    return DexUser(username=username, email=email, groups=["wip-viewers"])


def test_duplicate_usernames_are_refused_by_name() -> None:
    with pytest.raises(ValidationError, match=r"duplicate usernames \(compared without case\): \['ann'\]"):
        AuthSpec(mode="oidc", gateway=True, users=[_user("ann", "a@x.org"), _user("ann", "b@x.org")])


def test_usernames_differing_only_in_case_are_one_username() -> None:
    with pytest.raises(ValidationError, match=r"duplicate usernames .*\['Ann', 'ann'\]"):
        AuthSpec(mode="oidc", gateway=True, users=[_user("ann", "a@x.org"), _user("Ann", "b@x.org")])


def test_emails_differing_only_in_case_are_one_email() -> None:
    with pytest.raises(ValidationError, match=r"duplicate emails \(compared without case\)"):
        AuthSpec(mode="oidc", gateway=True, users=[_user("ann", "Ann@X.org"), _user("bob", "ann@x.org")])


def test_distinct_users_are_accepted() -> None:
    spec = AuthSpec(mode="oidc", gateway=True, users=[_user("ann", "ann@x.org"), _user("bob", "bob@x.org")])
    assert [u.username for u in spec.users] == ["ann", "bob"]
