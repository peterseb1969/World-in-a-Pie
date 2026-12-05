---
section: operational
cases: [1607]
---

### The podman tune script names a user unit it could not check

Run from a root or sudo shell, or from a non-login session, `scripts/podman-machine-tune.sh` reaches no systemd user manager, so it leaves the per-user (rootless) `podman.service` alone and quiets the system unit only. It said so on stderr alone and finished with `== done.` and exit 0, so a run whose output was captured, or an operator reading its last line, carried no hint that a rootless podman may still log at `info`.

Both skips now say on stdout that the user unit is not checked, and why: no systemd user manager answers here, or the user manager has no `podman.service`. The closing line then starts `== done. The podman user unit was not checked (see above).` The exit code is unchanged: a skip is not a failure, because the system unit may have taken the setting, and the run still fails when no `podman.service` took it at all.

**Action:** none. Where the closing line names the skip and a rootless podman runs, it may keep its own level; quiet it by running the script again from that user's login session, or leave it where the system unit is the one that serves.