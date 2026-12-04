"""scripts/update-schemas.sh's pin probe: an image behind constraints-api.txt
is refused rather than fetched from.

The script reads the versions from inside each container, so `podman` is
stubbed here: it answers the version probe with what it is told and the spec
fetch with a canned document, and records which containers it was asked to
fetch. The script runs for real against a copied repo root, so the specs it
writes land in the temporary tree, not in schemas/.

- an image at the pin is fetched, and its spec is written
- an image behind the pin keeps its existing spec, is named with the package,
  the version it has and the one the pin wants, and fails the run
- a package the image lacks counts as a mismatch, not a match
- an image whose versions cannot be read is reported as unreadable, not good
- a pin file with no version line stops the run before any fetch
- a pin file whose last line has no newline still checks that package
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "update-schemas.sh"
REPO_ROOT = SCRIPT.parent.parent
PREFIX = "stub_wip-"
SERVICES = ("registry", "def-store", "template-store", "document-store", "reporting-sync")

PODMAN_STUB = r"""
if [ "$1" != exec ]; then echo "stub podman: unsupported: $*" >&2; exit 1; fi
container="$2"
shift 2
case "$1" in
python)
    if [ "${STUB_PY_FAIL:-0}" = 1 ]; then exit 1; fi
    service="${container##*_wip-}"
    case " ${STUB_STALE_IN:-} " in
        *" ${service} "*) echo "${STUB_STALE_INSTALLED}" ;;
        *)                 echo "${STUB_INSTALLED}" ;;
    esac
    exit 0
    ;;
curl)
    echo "fetch ${container}" >> "$STUB_LOG"
    if [ "${STUB_CURL_FAIL:-0}" = 1 ]; then exit 22; fi
    printf '%s\n' '{"openapi":"3.1.0","paths":{}}'
    exit 0
    ;;
esac
echo "stub podman: unexpected command: $*" >&2
exit 1
"""


def pinned() -> dict[str, str]:
    """The name==version lines the repo's constraints-api.txt holds."""
    pins = {}
    for line in (REPO_ROOT / "constraints-api.txt").read_text().splitlines():
        if line and not line.startswith("#") and "==" in line:
            name, version = line.split("==", 1)
            pins[name] = version
    return pins


def probe_output(pairs: dict[str, str]) -> str:
    return "\n".join(f"{name}={version}" for name, version in pairs.items())


def at_pin() -> str:
    return probe_output(pinned())


def _run(tmp_path: Path, pin: str | None = None, **env: str) -> subprocess.CompletedProcess:
    """The script, in a copied repo root, with podman stubbed on PATH."""
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    shutil.copy(SCRIPT, root / "scripts" / "update-schemas.sh")
    if pin is None:
        shutil.copy(REPO_ROOT / "constraints-api.txt", root / "constraints-api.txt")
    else:
        (root / "constraints-api.txt").write_text(pin)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "podman"
    stub.write_text("#!/usr/bin/env bash\n" + PODMAN_STUB)
    stub.chmod(0o755)
    return subprocess.run(
        ["bash", str(root / "scripts" / "update-schemas.sh")],
        capture_output=True,
        text=True,
        timeout=60,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "STUB_LOG": str(tmp_path / "calls.log"),
            "CONTAINER_PREFIX": PREFIX,
            **env,
        },
    )


def specs(tmp_path: Path) -> Path:
    return tmp_path / "repo" / "schemas"


def test_an_image_at_the_pin_is_fetched_and_written(tmp_path):
    proc = _run(tmp_path, STUB_INSTALLED=at_pin())
    assert proc.returncode == 0, proc.stderr
    assert "STALE IMAGE" not in proc.stdout
    assert proc.stdout.count("... OK") == len(SERVICES)
    for service in SERVICES:
        assert specs(tmp_path).joinpath(f"{service}.json").read_text().startswith('{"openapi"')


def test_a_stale_image_keeps_its_spec_and_fails_the_run(tmp_path):
    stale = pinned()
    stale["fastapi"] = "0.146.0"
    target = specs(tmp_path)
    target.mkdir(parents=True)
    for service in SERVICES:
        target.joinpath(f"{service}.json").write_text("PREVIOUS\n")

    proc = _run(
        tmp_path,
        STUB_INSTALLED=at_pin(),
        STUB_STALE_IN="registry",
        STUB_STALE_INSTALLED=probe_output(stale),
    )
    assert proc.returncode == 1
    assert f"STALE IMAGE (fastapi 0.146.0 != pin {pinned()['fastapi']})" in proc.stdout
    assert "wip-deploy rebuild registry" in proc.stdout
    # The stale service keeps what it had; the four at the pin are refreshed.
    assert target.joinpath("registry.json").read_text() == "PREVIOUS\n"
    assert specs(tmp_path).joinpath("def-store.json").read_text().startswith('{"openapi"')
    calls = (tmp_path / "calls.log").read_text()
    assert f"fetch {PREFIX}registry" not in calls
    assert f"fetch {PREFIX}def-store" in calls


def test_only_the_package_behind_the_pin_is_named(tmp_path):
    stale = pinned()
    stale["pydantic"] = "2.9.9"
    proc = _run(
        tmp_path,
        STUB_INSTALLED=at_pin(),
        STUB_STALE_IN="def-store",
        STUB_STALE_INSTALLED=probe_output(stale),
    )
    assert proc.returncode == 1
    assert f"STALE IMAGE (pydantic 2.9.9 != pin {pinned()['pydantic']})" in proc.stdout
    assert "fastapi" not in proc.stdout.split("STALE IMAGE", 1)[1].splitlines()[0]


def test_a_package_the_image_lacks_is_a_mismatch(tmp_path):
    partial = {k: v for k, v in pinned().items() if k != "pydantic-core"}
    proc = _run(
        tmp_path,
        STUB_INSTALLED=at_pin(),
        STUB_STALE_IN="document-store",
        STUB_STALE_INSTALLED=probe_output(partial),
    )
    assert proc.returncode == 1
    assert "pydantic-core not-reported" in proc.stdout


def test_versions_that_cannot_be_read_are_not_taken_as_good(tmp_path):
    proc = _run(tmp_path, STUB_INSTALLED=at_pin(), STUB_PY_FAIL="1")
    assert proc.returncode == 1
    assert "cannot read package versions" in proc.stdout
    assert not any(specs(tmp_path).glob("*.json"))


def test_a_container_that_does_not_answer_still_fails(tmp_path):
    proc = _run(tmp_path, STUB_INSTALLED=at_pin(), STUB_CURL_FAIL="1")
    assert proc.returncode == 1
    assert "FAILED (keeping existing" in proc.stdout


def test_a_pin_without_a_version_line_stops_the_run(tmp_path):
    proc = _run(tmp_path, pin="# nothing pinned\n", STUB_INSTALLED=at_pin())
    assert proc.returncode == 1
    assert "holds no name==version line" in proc.stderr
    assert not (tmp_path / "calls.log").exists()


def test_a_pin_line_the_file_left_unterminated_is_still_checked(tmp_path):
    """A file whose last line has no newline still pins that package; dropping
    the line would leave its version unchecked."""
    pin = "fastapi==0.111.0\npydantic==2.7.0\npydantic-core==2.18.0"
    good = "fastapi=0.111.0\npydantic=2.7.0\npydantic-core=2.18.0"
    proc = _run(
        tmp_path,
        pin=pin,
        STUB_INSTALLED=good,
        STUB_STALE_IN="registry",
        STUB_STALE_INSTALLED=good.replace("2.18.0", "9.9.9"),
    )
    assert proc.returncode == 1
    assert "pydantic-core 9.9.9 != pin 2.18.0" in proc.stdout
    assert proc.stdout.count("STALE IMAGE") == 1
