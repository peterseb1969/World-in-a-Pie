"""scripts/podman-machine-tune.sh's two guards, run against stub commands.

The script is run for real, with stubs on PATH for what it asks of the host:
`uname` (Linux, so the snippets run here rather than over podman machine ssh),
`sudo` (runs the command with /etc moved under a temporary root, and refuses
`-n` unless told it may), `journalctl` (whose system entries are visible only
when told), `podman info` and `systemctl`.

- --measure counts only when it can read the system journal: with sudo when
  the user cannot, and not at all when neither works.
- The containers.conf drop-ins are checked by asking podman what it now reads:
  a podman that cannot read them gets them removed again, and other values
  fail the run.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "podman-machine-tune.sh"

STUBS = {
    "uname": "echo Linux\n",
    "sudo": r"""
if [ "$1" = "-n" ]; then
    [ "${STUB_SUDO_OK:-0}" = 1 ] || exit 1
    shift
fi
args=()
for a in "$@"; do
    case "$a" in /etc/*) a="$STUB_ROOT$a" ;; esac
    args+=("$a")
done
STUB_VIA_SUDO=1 exec "${args[@]}"
""",
    "journalctl": r"""
echo "journalctl via_sudo=${STUB_VIA_SUDO:-0} $*" >> "$STUB_LOG"
case " $* " in
    *" _PID=1 "*)
        if [ "${STUB_SYSTEM_VISIBLE:-1}" = 1 ] || [ "${STUB_VIA_SUDO:-0}" = 1 ]; then
            echo "systemd[1]: Started something."
        fi ;;
    *" --disk-usage "*) echo "Archived and active journals take up 1.0G in the file system." ;;
    *) echo '{"SYSLOG_IDENTIFIER":"audit"}' ;;
esac
""",
    "podman": r"""
if [ "$1" = info ]; then
    if [ "${STUB_INFO_FAIL:-0}" = 1 ]; then
        echo "Error: decoding containers.conf: unknown key" >&2
        exit 125
    fi
    echo "${STUB_INFO_OUT:-file k8s-file}"
    exit 0
fi
exit 0
""",
    "systemctl": "exit 1\n",
}


def _run(tmp_path: Path, *args: str, **env: str) -> tuple[subprocess.CompletedProcess, Path, Path]:
    bin_dir, root, log = tmp_path / "bin", tmp_path / "root", tmp_path / "calls.log"
    bin_dir.mkdir(exist_ok=True)
    root.mkdir(exist_ok=True)
    for name, body in STUBS.items():
        stub = bin_dir / name
        stub.write_text("#!/usr/bin/env bash\n" + body)
        stub.chmod(0o755)
    proc = subprocess.run(
        ["bash", str(SCRIPT), *args],
        capture_output=True, text=True, timeout=30,
        env={
            **os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "STUB_ROOT": str(root), "STUB_LOG": str(log), **env,
        },
    )
    return proc, root / "etc" / "containers" / "containers.conf.d", log


class TestMeasureReadsTheSystemJournal:
    def test_a_user_who_can_read_it_counts_without_sudo(self, tmp_path):
        proc, _, log = _run(tmp_path, "--measure")
        assert proc.returncode == 0, proc.stderr
        # BSD wc pads the count; GNU wc does not
        assert "journal lines in the last 10 minutes: 1" in " ".join(proc.stdout.split())
        assert "via_sudo=1" not in log.read_text()

    def test_a_user_who_cannot_counts_with_sudo(self, tmp_path):
        proc, _, log = _run(tmp_path, "--measure", STUB_SYSTEM_VISIBLE="0", STUB_SUDO_OK="1")
        assert proc.returncode == 0, proc.stderr
        assert "reading it with sudo" in proc.stdout
        counted = [line for line in log.read_text().splitlines() if "--since -10min" in line]
        assert counted and all("via_sudo=1" in line for line in counted)

    def test_without_sudo_it_refuses_rather_than_report_a_quiet_host(self, tmp_path):
        proc, _, _ = _run(tmp_path, "--measure", STUB_SYSTEM_VISIBLE="0")
        assert proc.returncode == 3
        assert "cannot read the system journal" in proc.stderr
        assert "journal lines in the last 10 minutes" not in proc.stdout

    def test_a_tune_run_goes_on_without_its_before_count(self, tmp_path):
        proc, conf_d, _ = _run(tmp_path, STUB_SYSTEM_VISIBLE="0")
        assert proc.returncode == 0, proc.stderr
        assert "(no before-count)" in proc.stdout
        assert (conf_d / "wip-log-driver.conf").is_file()


class TestTheDropInsAreChecked:
    def test_podman_reading_both_settings_passes(self, tmp_path):
        proc, conf_d, _ = _run(tmp_path)
        assert proc.returncode == 0, proc.stderr
        assert 'events_logger = "file"' in (conf_d / "wip-events.conf").read_text()
        assert 'log_driver = "k8s-file"' in (conf_d / "wip-log-driver.conf").read_text()
        assert "container logs: to a capped file by default" in proc.stdout

    def test_a_podman_that_cannot_read_them_gets_them_removed_and_fails(self, tmp_path):
        proc, conf_d, _ = _run(tmp_path, STUB_INFO_FAIL="1")
        assert proc.returncode == 1
        assert "removed again" in proc.stderr and "unknown key" in proc.stderr
        assert not (conf_d / "wip-events.conf").exists()
        assert not (conf_d / "wip-log-driver.conf").exists()

    def test_other_values_read_fail_the_run(self, tmp_path):
        proc, conf_d, _ = _run(tmp_path, STUB_INFO_OUT="journald journald")
        assert proc.returncode == 1
        assert '"journald journald"' in proc.stderr
        # podman read them, so they stay: something else outranks them
        assert (conf_d / "wip-log-driver.conf").is_file()
