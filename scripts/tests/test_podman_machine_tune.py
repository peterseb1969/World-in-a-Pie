"""scripts/podman-machine-tune.sh's guards, run against stub commands.

The script is run for real, with stubs on PATH for what it asks of the host:
`uname` (Linux, so the snippets run here rather than over podman machine ssh),
`sudo` (runs the command with /etc moved under a temporary root, and refuses
`-n` unless told it may), `journalctl` (whose system entries are visible only
when told), `podman info`, `systemctl` (a system podman.service by default, a
user manager only when told; `show` reads back the drop-in written) and
`systemd-analyze` (prints the journald drop-ins written under that root).

- --measure counts only when it can read the system journal: with sudo when
  the user cannot, and not at all when neither works. It changes nothing, so
  it is refused together with --journal-max.
- The podman.service drop-ins are checked by asking systemd what the unit now
  reads: another level, or no unit that took it, fails the run. A user unit the
  shell cannot check — no systemd manager answers, or the manager has no
  podman.service — is said on stdout and named in the closing line; the skip
  itself does not fail the run.
- The containers.conf drop-ins are checked by asking podman what it now reads:
  a read that fails gets them removed again, a read of other values fails the
  run and keeps them, and a warning on stderr changes neither.
- --journal-max takes digits and one unit letter only, and the cap is checked
  by asking journald's configuration what it now reads. The header that --help
  prints recommends a cap only for a host short of disk.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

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
    if [ "${STUB_INFO_WARN:-0}" = 1 ]; then
        echo 'WARN[0000] running without a connection to the upstream socket' >&2
    fi
    if [ "${STUB_INFO_FAIL:-0}" = 1 ]; then
        echo "Error: decoding containers.conf: unknown key" >&2
        exit 125
    fi
    echo "${STUB_INFO_OUT:-file k8s-file}"
    exit 0
fi
exit 0
""",
    "systemctl": r"""
user=0
if [ "$1" = --user ]; then user=1; shift; fi
if [ "$user" = 1 ]; then
    dropin="$HOME/.config/systemd/user/podman.service.d/wip-log-level.conf"
    [ "${STUB_USER_MANAGER:-0}" = 1 ] || exit 1
    has_unit="${STUB_USER_UNIT:-1}"
else
    dropin="$STUB_ROOT/etc/systemd/system/podman.service.d/wip-log-level.conf"
    has_unit="${STUB_SYSTEM_UNIT:-1}"
fi
case "$1" in
    cat) [ "$2" = podman.service ] && [ "$has_unit" = 1 ] ;;
    show)
        if [ "$has_unit" != 1 ]; then echo; exit 0; fi
        if [ -n "${STUB_SHOW_ENV:-}" ]; then echo "$STUB_SHOW_ENV"
        elif [ -f "$dropin" ]; then echo "LOGGING=--log-level=warn"
        else echo "LOGGING=--log-level=info"; fi ;;
    *) exit 0 ;;
esac
""",
    "systemd-analyze": r"""
cat "$STUB_ROOT"/etc/systemd/journald.conf.d/*.conf 2>/dev/null
if [ -n "${STUB_JOURNAL_OVERRIDE:-}" ]; then
    printf '[Journal]\nSystemMaxUse=%s\n' "$STUB_JOURNAL_OVERRIDE"
fi
""",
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
        capture_output=True, text=True, timeout=30, cwd=tmp_path,
        env={
            **os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "STUB_ROOT": str(root), "STUB_LOG": str(log), "HOME": str(tmp_path), **env,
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
        # what the probe saw; it cannot tell a missing group from a sudo that
        # grants nothing
        assert "sees no systemd (PID 1) entries" in proc.stderr
        assert "sudo does not run without a password" in proc.stderr
        assert "sudo needs a password" not in proc.stderr
        assert "journal lines in the last 10 minutes" not in proc.stdout

    def test_with_journal_max_it_is_refused_before_anything_runs(self, tmp_path):
        proc, _, log = _run(tmp_path, "--measure", "--journal-max", "2G")
        assert proc.returncode == 2
        assert "--measure only reports" in proc.stderr
        assert proc.stdout == ""
        assert not log.exists()
        assert not (tmp_path / "root/etc/systemd/journald.conf.d").exists()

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
        assert 'podman info reads: events_logger and log_driver = "file k8s-file"' in proc.stdout
        assert "container logs: to a capped file by default" in proc.stdout

    def test_a_warning_on_stderr_does_not_become_the_value(self, tmp_path):
        proc, conf_d, _ = _run(tmp_path, STUB_INFO_WARN="1")
        assert proc.returncode == 0, proc.stderr
        assert "upstream socket" in proc.stderr
        assert 'podman info reads: events_logger and log_driver = "file k8s-file"' in proc.stdout
        assert (conf_d / "wip-events.conf").is_file()
        assert (conf_d / "wip-log-driver.conf").is_file()

    def test_a_podman_that_cannot_read_them_gets_them_removed_and_fails(self, tmp_path):
        proc, conf_d, _ = _run(tmp_path, STUB_INFO_FAIL="1")
        assert proc.returncode == 1
        assert "removed again" in proc.stderr and "unknown key" in proc.stderr
        # the read failed, which is all the run knows: it does not name a cause
        assert "does not take these settings" not in proc.stderr
        assert not (conf_d / "wip-events.conf").exists()
        assert not (conf_d / "wip-log-driver.conf").exists()

    def test_other_values_read_fail_the_run(self, tmp_path):
        proc, conf_d, _ = _run(tmp_path, STUB_INFO_OUT="journald journald")
        assert proc.returncode == 1
        assert '"journald journald"' in proc.stderr
        assert "podman info reads" not in proc.stdout
        # podman read them, so they stay: something else outranks them
        assert (conf_d / "wip-log-driver.conf").is_file()


class TestTheLogLevelIsChecked:
    def test_a_unit_reading_warn_passes(self, tmp_path):
        proc, _, _ = _run(tmp_path)
        assert proc.returncode == 0, proc.stderr
        assert "podman service log level: warn (system unit)" in proc.stdout

    def test_the_user_unit_is_read_back_too(self, tmp_path):
        proc, _, _ = _run(tmp_path, STUB_SYSTEM_UNIT="0", STUB_USER_MANAGER="1")
        assert proc.returncode == 0, proc.stderr
        assert "podman service log level: warn (user unit)" in proc.stdout
        assert "was not checked" not in proc.stdout
        assert (tmp_path / ".config/systemd/user/podman.service.d/wip-log-level.conf").is_file()

    def test_a_host_with_no_user_manager_passes_and_names_the_skip(self, tmp_path):
        # a root or sudo shell, or a non-login session: the system unit is the
        # right one there, so the run passes and says what it could not check
        proc, _, _ = _run(tmp_path, STUB_USER_MANAGER="0")
        assert proc.returncode == 0, proc.stderr
        assert "podman service log level: warn (system unit)" in proc.stdout
        assert "the user unit is not checked: no systemd user manager answers here" in proc.stdout
        # stdout's, not stderr's: a run whose output was captured still ends on
        # a line that names the skip
        assert "the user unit is not checked" not in proc.stderr
        assert "== done. The podman user unit was not checked (see above)." in proc.stdout

    def test_a_unit_reading_another_level_fails_the_run(self, tmp_path):
        proc, conf_d, _ = _run(tmp_path, STUB_SHOW_ENV="LOGGING=--log-level=info")
        assert proc.returncode == 1
        assert '"LOGGING=--log-level=info"' in proc.stderr
        assert "podman service log level: warn" not in proc.stdout
        # the steps that do not depend on it still ran
        assert (conf_d / "wip-log-driver.conf").is_file()

    def test_no_unit_that_took_it_fails_the_run(self, tmp_path):
        proc, _, _ = _run(tmp_path, STUB_SYSTEM_UNIT="0")
        assert proc.returncode == 1
        assert "no podman.service took the log level" in proc.stderr
        assert "podman service log level: warn" not in proc.stdout

    def test_a_user_manager_without_the_unit_is_not_counted(self, tmp_path):
        proc, _, _ = _run(tmp_path, STUB_SYSTEM_UNIT="0", STUB_USER_MANAGER="1", STUB_USER_UNIT="0")
        assert proc.returncode == 1
        assert "the user unit is not checked: the user manager has no podman.service" in proc.stdout
        assert "no podman.service took the log level" in proc.stderr


class TestTheJournalCap:
    def test_a_cap_journald_reads_passes(self, tmp_path):
        proc, _, _ = _run(tmp_path, "--journal-max", "2G")
        assert proc.returncode == 0, proc.stderr
        assert "journal capped at 2G" in proc.stdout
        conf = tmp_path / "root/etc/systemd/journald.conf.d/wip.conf"
        assert "SystemMaxUse=2G" in conf.read_text()

    def test_a_cap_another_drop_in_outranks_fails_the_run(self, tmp_path):
        proc, _, _ = _run(tmp_path, "--journal-max", "2G", STUB_JOURNAL_OVERRIDE="500M")
        assert proc.returncode == 1
        assert "reads SystemMaxUse as '500M', not '2G'" in proc.stderr
        assert "journal capped" not in proc.stdout

    @pytest.mark.parametrize("size", ["2,048M", "2';touch x;'G", "1.5G", "2g", "G", "2GB"])
    def test_a_size_that_is_not_digits_and_a_unit_is_refused(self, tmp_path, size):
        proc, _, log = _run(tmp_path, "--journal-max", size)
        assert proc.returncode == 2
        assert "--journal-max takes a whole number" in proc.stderr
        assert not log.exists()  # refused before anything ran on the host
        assert not (tmp_path / "x").exists()  # the quoted value's command never ran


class TestTheUsageText:
    def _help(self) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(SCRIPT), "--help"], capture_output=True, text=True, timeout=30
        )

    def test_help_prints_the_whole_header_and_stops_before_the_code(self):
        proc = self._help()
        assert proc.returncode == 0, proc.stderr
        assert "Keep a podman host" in proc.stdout
        assert "on Linux, on this host." in proc.stdout  # the header's last line
        assert "set -euo pipefail" not in proc.stdout

    def test_the_header_recommends_no_cap(self):
        # the journal keeps its default size once these sources are quiet, so
        # the usage text sends an operator to a cap only for short disk
        proc = self._help()
        assert "Size it from --measure" not in proc.stdout
        assert "Where disk is" in proc.stdout
