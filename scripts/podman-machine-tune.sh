#!/usr/bin/env bash
# Keep a podman host's journal for what it is for: incidents.
#
# Host-wide settings that no wip-deploy install owns, so this script is an
# explicit step an operator runs (once per podman machine or Linux host; it is
# safe to run again):
#
#   1. The podman API service runs with LOGGING="--log-level=info", and every
#      container healthcheck runs as a transient unit that copies that flag:
#      four info lines per probe, about 9,000 journal lines per 10 minutes for
#      one dev stack. A drop-in sets the service to --log-level=warn. A
#      healthcheck unit is written when its container starts, so running
#      containers keep the old level until they are restarted; the script
#      lists them.
#   2. Podman writes every container event to the journal, one
#      health_status event per healthcheck run whatever the log level (about
#      a third of a quiet host's journal). A containers.conf drop-in sends
#      events to a file instead (events_logger = "file", rotated at 10 MB;
#      under /run, so in memory). `podman events` then reads that file, which
#      keeps less history than the journal did.
#   3. Containers log to the journal by default (the machine's vendor
#      containers.conf sets log_driver = "journald"): CI service containers
#      alone wrote about 32,000 lines in 90 s of a run. A drop-in makes the
#      default a size-capped file (log_driver = "k8s-file", 10 MB per
#      container); `podman logs` still reads it. A running container keeps
#      its driver until it is created again.
#   4. With --journal-max SIZE, a journald drop-in caps the journal at SIZE
#      (SystemMaxUse). Not needed once the sources above are quiet: the default
#      then holds enough history, and a cap only shortens it. Where disk is
#      short, size it from the journal's growth per day for the days you need.
#
# Usage:
#   scripts/podman-machine-tune.sh --measure [--machine NAME] [--dry-run]
#   scripts/podman-machine-tune.sh [--journal-max SIZE] [--machine NAME] [--dry-run]
#
#   --measure          only report: journal lines per 10 minutes by source,
#                      and the journal's size. Changes nothing, so it is
#                      refused with --journal-max.
#   --journal-max SIZE also write /etc/systemd/journald.conf.d/wip.conf with
#                      SystemMaxUse=SIZE (e.g. 2G) and restart journald.
#                      SIZE is a whole number and one of K, M, G or T.
#   --machine NAME     the podman machine (macOS; default: the default one).
#   --dry-run          print what would run, change nothing.
#
# On macOS the commands run inside the podman machine (podman machine ssh);
# on Linux, on this host.

set -euo pipefail

MEASURE=0
JOURNAL_MAX=""
MACHINE=""
DRY_RUN=0
while [ $# -gt 0 ]; do
    case "$1" in
        --measure) MEASURE=1 ;;
        --journal-max) JOURNAL_MAX="${2:?--journal-max needs a size, e.g. 2G}"; shift ;;
        --machine) MACHINE="${2:?--machine needs a name}"; shift ;;
        --dry-run) DRY_RUN=1 ;;
        -h|--help) sed -n '2,46p' "$0"; exit 0 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
    shift
done

# Digits and one unit letter, as in 512M or 2G: the value is written into a
# remote shell line, which anything more could break out of.
if [ -n "$JOURNAL_MAX" ] && ! [[ $JOURNAL_MAX =~ ^[0-9]+[KMGT]$ ]]; then
    echo "--journal-max takes a whole number and one of K, M, G or T, such as 512M or 2G, not '$JOURNAL_MAX'" >&2
    exit 2
fi
if [ "$MEASURE" = 1 ] && [ -n "$JOURNAL_MAX" ]; then
    echo "--measure only reports and changes nothing; run --journal-max without it" >&2
    exit 2
fi

# Run a shell snippet where podman's services live: in the machine on macOS,
# here on Linux.
on_host() {
    if [ "$(uname -s)" = "Darwin" ]; then
        podman machine ssh ${MACHINE:+"$MACHINE"} -- "$1"
    else
        bash -c "$1"
    fi
}

# The counts are only worth something if they cover the system journal. A
# user outside the systemd-journal and adm groups sees only their own
# entries, and journalctl says so on stderr alone, so a count would read as a
# quiet host. Systemd (PID 1) always has entries, so seeing none is the proxy
# for such a user: the journal is then read with sudo, or, without sudo,
# nothing is counted. The refusal names those two observations rather than a
# cause: sudo -n failing also covers no sudoers entry, or no sudo at all.
# shellcheck disable=SC2016  # expanded on the podman host by on_host, never here
MEASURE_SNIPPET='
jc=journalctl
if [ -z "$(journalctl -q -n 1 _PID=1 2>/dev/null)" ]; then
    if sudo -n true 2>/dev/null; then
        jc="sudo journalctl"
        echo "(this user cannot read the system journal; reading it with sudo)"
    else
        echo "cannot read the system journal: this user sees no systemd (PID 1) entries, and sudo does not run without a password here. A count here would leave out every other process. Run as a user who can." >&2
        exit 3
    fi
fi
echo "journal lines in the last 10 minutes: $($jc --since -10min -q | wc -l)"
echo "by source (top 8):"
$jc --since -10min -q -o json --output-fields=SYSLOG_IDENTIFIER \
    | grep -o "\"SYSLOG_IDENTIFIER\":\"[^\"]*\"" | cut -d\" -f4 \
    | sort | uniq -c | sort -rn | head -8
echo "podman info lines: $($jc --since -10min -q -t podman | grep -c "level=info" || true)"
$jc --disk-usage
'

# Each drop-in is checked by asking systemd what the unit now reads. The run
# fails when a unit reads another level (a drop-in of higher precedence sets
# it) or when no podman.service took the setting at all.
#
# A user unit this shell cannot check does not fail the run on its own: the
# system unit may have taken the setting. Both skips are said on stdout under
# one shared opening, which the script reads back so its closing line can name
# the skip.
# shellcheck disable=SC2016  # expanded on the podman host by on_host, never here
LOG_LEVEL_SNIPPET='
set -e
conf="[Service]
Environment=LOGGING=\"--log-level=warn\""
set_in=0
failed=0
check() {
    env="$(systemctl $1 show -p Environment --value podman.service)"
    case " $env " in
        *" LOGGING=--log-level=warn "*)
            echo "podman service log level: warn ($2)"
            set_in=$((set_in + 1)) ;;
        *)
            echo "the $2 reads its environment as \"$env\", not LOGGING=--log-level=warn: a drop-in of higher precedence sets it." >&2
            failed=1 ;;
    esac
}
# The system unit first: it covers a rootful podman.service, and it must not
# depend on the user manager below being reachable.
if systemctl cat podman.service >/dev/null 2>&1; then
    sudo mkdir -p /etc/systemd/system/podman.service.d
    printf "%s\n" "$conf" | sudo tee /etc/systemd/system/podman.service.d/wip-log-level.conf >/dev/null
    sudo systemctl daemon-reload
    sudo systemctl try-restart podman.service podman.socket || true
    check "" "system unit"
fi
# The user unit (rootless podman, the podman machine default) only when a user
# manager answers: a root or sudo shell, or a non-login session, has none.
if systemctl --user show-environment >/dev/null 2>&1; then
    dir="$HOME/.config/systemd/user/podman.service.d"
    mkdir -p "$dir"
    printf "%s\n" "$conf" > "$dir/wip-log-level.conf"
    systemctl --user daemon-reload
    systemctl --user try-restart podman.service podman.socket || true
    if systemctl --user cat podman.service >/dev/null 2>&1; then
        check --user "user unit"
    else
        echo "the user unit is not checked: the user manager has no podman.service, so its drop-in waits for one"
    fi
else
    echo "the user unit is not checked: no systemd user manager answers here, so the unit is left unchanged"
fi
left=0
for scope in --user ""; do
    for unit in $(systemctl $scope list-units --all --no-legend --plain 2>/dev/null \
            | awk "{print \$1}" | grep -E "^[0-9a-f]{64}-[0-9a-f]+\.service$" || true); do
        if systemctl $scope cat "$unit" 2>/dev/null | grep -q "\"--log-level\" \"info\""; then
            left=$((left + 1))
            echo "  still at info: container ${unit%%-*}"
        fi
    done
done
if [ "$left" -gt 0 ]; then
    echo "$left healthcheck(s) still run at info until their containers restart"
    echo "(podman restart <name>, or recreate the install)."
fi
if [ "$set_in" = 0 ] && [ "$failed" = 0 ]; then
    echo "no podman.service took the log level: there is no system unit, and no user unit this shell can reach." >&2
    failed=1
fi
exit "$failed"
'

# Both drop-ins are checked by asking podman what it now reads, from stdout
# alone: a warning beside a good answer reaches the operator as stderr rather
# than reading as another setting. A failed read removes the drop-ins again and
# fails the run, so an unparseable one is not left to break every later podman
# command on the host; the read cannot tell that cause from an unreachable
# service, so the message names only what failed. A read of other values (a file
# of higher precedence sets them) fails the run but keeps them: podman read them.
# Checked on podman 6.1.4.
# shellcheck disable=SC2016  # expanded on the podman host by on_host, never here
EVENTS_SNIPPET='
set -e
dir=/etc/containers/containers.conf.d
sudo mkdir -p "$dir"
printf "[engine]\nevents_logger = \"file\"\nevents_logfile_max_size = \"10m\"\n" \
    | sudo tee "$dir/wip-events.conf" >/dev/null
printf "[containers]\nlog_driver = \"k8s-file\"\nlog_size_max = 10485760\n" \
    | sudo tee "$dir/wip-log-driver.conf" >/dev/null
if ! now="$(podman info --format "{{.Host.EventLogger}} {{.Host.LogDriver}}")"; then
    sudo rm -f "$dir/wip-events.conf" "$dir/wip-log-driver.conf"
    echo "podman info failed after the drop-ins were written, so they were removed again; podman reported the error above." >&2
    exit 1
fi
if [ "$now" != "file k8s-file" ]; then
    echo "podman reads events_logger and log_driver as \"$now\", not \"file k8s-file\": another containers.conf of higher precedence sets them." >&2
    exit 1
fi
echo "podman info reads: events_logger and log_driver = \"$now\""
echo "podman events: to a file (events_logger = file, 10m)"
echo "container logs: to a capped file by default (log_driver = k8s-file, 10 MB)"
'

journal_snippet() {
    printf '%s\n' "
set -e
sudo mkdir -p /etc/systemd/journald.conf.d
printf '[Journal]\nSystemMaxUse=%s\n' '$1' | sudo tee /etc/systemd/journald.conf.d/wip.conf >/dev/null
sudo systemctl restart systemd-journald
now=\"\$(systemd-analyze cat-config systemd/journald.conf \\
    | sed -n 's/^[[:space:]]*SystemMaxUse[[:space:]]*=[[:space:]]*//p' | tail -n 1)\"
if [ \"\$now\" != '$1' ]; then
    echo \"journald reads SystemMaxUse as '\$now', not '$1': a drop-in of higher precedence sets it.\" >&2
    exit 1
fi
echo 'journal capped at $1 (SystemMaxUse)'
journalctl --disk-usage
"
}

run() {
    if [ "$DRY_RUN" = 1 ]; then
        echo "--- would run on the podman host:"
        printf '%s\n' "$1"
    else
        on_host "$1"
    fi
}

if [ "$MEASURE" = 1 ]; then
    run "$MEASURE_SNIPPET"
    exit 0
fi

echo "== before"
# A journal this user cannot read fails --measure; here it only costs the
# before-count, not the tuning.
run "$MEASURE_SNIPPET" || echo "(no before-count)"
echo "== podman service log level"
# A log level not set fails the run at the end: the steps below do not
# depend on it. The step's stdout is also kept in a file, so the closing line
# can name a user unit this step skipped.
LOG_LEVEL_FAILED=0
USER_UNIT_SKIPPED=0
log_level_capture="$(mktemp)"
run "$LOG_LEVEL_SNIPPET" | tee "$log_level_capture" || LOG_LEVEL_FAILED=1
if grep -q "^the user unit is not checked" "$log_level_capture"; then
    USER_UNIT_SKIPPED=1
fi
rm -f "$log_level_capture"
echo "== podman events and container logs"
run "$EVENTS_SNIPPET"
if [ -n "$JOURNAL_MAX" ]; then
    echo "== journal bound"
    run "$(journal_snippet "$JOURNAL_MAX")"
fi
if [ "$LOG_LEVEL_FAILED" = 1 ]; then
    echo "== done, except the podman service's log level (see above)" >&2
    exit 1
fi
skipped_note=""
if [ "$USER_UNIT_SKIPPED" = 1 ]; then
    skipped_note=" The podman user unit was not checked (see above)."
fi
echo "== done.$skipped_note Measure again in 10 minutes or more: $0 --measure"
