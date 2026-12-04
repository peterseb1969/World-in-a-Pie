---
section: operational
cases: [1493]
---

### The podman tune script reads its drop-in check from stdout, prints what it read, and names only what it saw

- **A warning on stderr no longer fails the run.** The value `podman info` was
  asked for came back with stderr folded into it, so a warning printed beside a
  correct answer read as another setting: the run failed and blamed a
  `containers.conf` of higher precedence. stderr now reaches the operator by
  itself, and only stdout is compared.
- **A failed read still removes the two containers.conf drop-ins, and says
  less.** The message stated that this podman does not take these settings; a
  failed `podman info` can also mean the service was unreachable. It now reports
  that `podman info` failed and that the drop-ins were removed, next to the
  error podman reported.
- **A run that applied the settings prints the readout**: `podman info reads:
  events_logger and log_driver = "file k8s-file"`.
- **The `--measure` refusal states what the probe saw.** It said the user is in
  neither the `systemd-journal` nor the `adm` group and that sudo needs a
  password. What the probe sees is that this user's `journalctl` shows no
  systemd (PID 1) entries and that `sudo -n` failed, and that second failure
  also covers a sudoers entry that grants nothing, or no sudo at all. The
  script's own usage text sized `--journal-max` from `--measure`; it now says no
  cap is needed once these sources are quiet, and to set one where disk is
  short.

**Action:** none. Running the script again on a host is safe.
