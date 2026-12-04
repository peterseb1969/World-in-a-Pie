"""auth-gateway names its build on /health, like every platform service.

Between releases the platform version does not move, so the build block
(sha, built_at, image_tag, stamped into the image at build time) is what tells
two builds apart. The gateway has no root endpoint, so /health carries it.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from auth_gateway import __version__
from auth_gateway.main import app


def test_health_carries_the_build_block(monkeypatch):
    monkeypatch.setenv("WIP_BUILD_SHA", "abc1234")
    monkeypatch.setenv("WIP_IMAGE_TAG", "v-test")
    body = TestClient(app).get("/health").json()
    assert body["status"] == "ok"
    assert body["build"]["version"] == __version__
    assert body["build"]["sha"] == "abc1234"
    assert body["build"]["image_tag"] == "v-test"
