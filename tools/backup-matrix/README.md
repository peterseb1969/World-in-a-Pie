# Backup/Restore Test Matrix — tooling

Implements `docs/design/backup-restore-test-matrix.md` (CASE-773). The design
doc is authoritative; this directory is the code.

The matrix exists because every recent backup/restore bug shipped through green
unit suites — a *combination* was never exercised, not a unit wrong. The tooling
here builds a small, fully-shaped fixture and (Phase 3) drives every
producer × restore-mode × seam cell against a real deployment.

## Layout

| File | Purpose |
|---|---|
| `wip_http.py` | Deployment-pointable HTTP client + target resolution. A target is stated explicitly — `--install <name>` (reads `~/.wip-deploy/<name>/`) or `--base-url` + `--key-file`. Reused by the fixture builder and the Phase 3 runner. |
| `fixtures.py` | `FixtureBuilder`: provisions NS-A (rich) / NS-B (counterpart) covering the §3 entity checklist E1–E15, through public APIs only, idempotently; counts every class back into an EXPECTED_COUNTS table; tears the namespaces down. |
| `provision_fixtures.py` | CLI over `FixtureBuilder` — build, `--count-only`, `--teardown`. |
| `probe_backup_restore.py` | Targeted confirm/deny probe for R-13/R-15 (the prototype the runner generalizes). |
| `run_matrix.py` | The §7 **layer-L runner** — provisions the fixture, exercises a slice of the §5 cells across the 7 planes, prints one cell×planes×pass/fail table, tears down. Deployment-pointable; non-zero exit on failure. |
| `cell-coverage.md` | The §6 mapping: every §5 cell marked COVERED/PARTIAL/GAP/BUILT with named evidence; a BUILT cell names its slice. |
| `expected_counts.sample.json` | A reference EXPECTED_COUNTS from a `default`-install build. Illustrative — real counts are measured per run. |

## Phase 1 — fixtures (done)

Build the fixture into a deployment and capture its EXPECTED_COUNTS:

```bash
# against a named install (self-signed dev/prod-test certs → --no-verify-tls)
.venv/bin/python tools/backup-matrix/provision_fixtures.py \
    --install default --no-verify-tls \
    --ns-a 143022-00a --ns-b 143022-00b \
    --counts-out /tmp/expected.json

# tear it down (namespaces are deletion_mode:full, so delete cascades)
.venv/bin/python tools/backup-matrix/provision_fixtures.py \
    --install default --no-verify-tls --ns-a 143022-00a --ns-b 143022-00b --teardown
```

Namespace names are parameters: standalone runs default to `MTXA`/`MTXB`; the
Phase 3 runner passes its own `<HHMMSS>-00a` / `-00b` names.

### What the fixture contains (E1-E15 → §3)

- **NS-A (strict isolation, allow-list `[wip, NS-B]`, E15):** `MATRIX_COLOR`
  terminology with aliases + a deprecated term (E1, E12); `MATRIX_ONTOLOGY`
  imported from an OBO Graph JSON as real term-relations (E2, folds in
  CASE-658); `MATRIX_SPECIMEN` entity template with v1/v2 active + v3 inactive
  (E3), an FTS-indexed field (E13), a scalar + array-of-refs into NS-B and a
  term ref into `wip` (E8); `MATRIX_EVENT_LOG` identity-less append-only
  template + docs (E7); a multi-version document with `metadata.custom` (E6,
  E14); a file blob linked to a document (E9); a custom registry synonym (E10);
  a soft-deleted document (E12).
- **NS-B (open, prefixed sequential `id_config`, E11):** `MATRIX_SAMPLE` entity
  template (the cross-source pin target); `MATRIX_LINKED_TO` edge type,
  `versioned:false` (E4) with a relationship document (E5); a terminology whose
  value collides with NS-A's (the N:1-collapse refusal driver) plus a distinct
  one (the N:1 success driver).
- **Cross-namespace:** a document reference each way (NS-A → NS-B primary/linked
  samples; NS-B `SAMP-1` → NS-A `SPEC-1` back-ref).
- **Cell zero (CASE-766):** the SPEC documents pin to `MATRIX_SPECIMEN` v3,
  which is then deactivated with `force` — an archive whose documents sit on an
  inactive template version, the originally-failing restore-gate shape.

Notes learned building it, that later phases rely on:
- Cross-namespace references need the **qualified `NS:VALUE`** form or a
  canonical id — bare business keys never cross a namespace boundary, and
  prefixed document_ids aren't UUID7 so they don't hit the direct-id path.
- Prefixed `id_config` must use a **per-namespace prefix**: the registry
  `entry_id` index is global while the counter is per-namespace, so a shared
  prefix collides across the fresh namespaces each run mints.
- E9 files require `WIP_FILE_STORAGE_ENABLED` on the target; the builder skips
  E9 **loudly** (a warning, not silence) when storage is disabled.

## Phase 2 — mapping pass (done)

`cell-coverage.md` marks each matrix cell already covered by a named existing
suite (`test_backup_engine`, `test_merge_restore`, `test_remap_*`, … per §6), so
that Phase 3 built only the gaps. It is the authoritative status of every cell.

## Phase 3 — the layer-L runner (§7)

Manual, on-demand, deliberately outside `wip-test.sh all` and CI. Deployment-
pointable; mints `<HHMMSS>-00x` namespaces; every cell a dry-run/apply pair;
seven assertion planes with silence ≠ pass; counts conserved against
EXPECTED_COUNTS; one table (cell × planes × pass/fail × wall time) as the
artifact; cleanup on success, `--keep`, `--cleanup-only`.

`run_matrix.py` implements this: 24 cells. The v2.1.0 release run passed all
24, with every gate open (see `docs/releases/v2.1.0.md`). The first three
slices:

| Slice | Cells |
|---|---|
| 1 | B-01/B-02 (real-archive counts, single + multi namespace), X-02 (counts conservation), R-05/R-13/R-15 (the fresh-restore spine) |
| 2 | R-01 (id-preserving DR), R-08 (merge into drift), X-01 (dry-run parity), X-05 (double-restore idempotence) |
| 3 | X-03 (leak-sweep harness, generalized), X-04 (job-plane field ownership), X-06 (backup-of-a-restore), B-03 (instance-wide, gated) |

Later slices added R-02/03/04/06/07/11/14/16 and the failure-injection cells
F-05/F-06; `cell-coverage.md` records each cell's slice and status. Four cells
need a flag and report SKIP without it: B-03 (`--allow-instance-wide`), R-03
(`--dr-install <second install>`), F-05/F-06 (`--allow-perturb`, k8s installs
only).

```bash
# run the default set against a named install (self-signed cert -> --no-verify-tls)
.venv/bin/python tools/backup-matrix/run_matrix.py \
  --install prod-test --no-verify-tls            # add --verbose for every check

# add B-03, the one cell that reaches beyond the runner's own namespaces
.venv/bin/python tools/backup-matrix/run_matrix.py \
  --install prod-test --no-verify-tls --allow-instance-wide

# sweep leftover ??????-00* namespaces from a crashed/kept run
.venv/bin/python tools/backup-matrix/run_matrix.py \
  --install prod-test --no-verify-tls --cleanup-only
```

**`--allow-instance-wide` is heavy — point it at a deployment nobody is using.**
B-03 cannot be asserted from inside the runner's own namespaces: it backs up
EVERY namespace on the target and mints a partial-grant API key to prove
admin-on-every-namespace is enforced (revoked in the same run; the archive job
is deleted so nothing instance-sized is retained). Without the flag the cell
reports **SKIPPED** with its reason — a gated cell is never silently absent,
which would read as coverage the run did not deliver.

On `20260724b` this cell took the document-store out of its ingress for ~2.5
minutes (**CASE-801**: the archive was compressed on the event loop). That is
fixed as of `20260725a` and the cell now runs clean — but it still drives an
853 MB archive on a Pi-class node, and **CASE-803** tracks the readiness-probe
margin it may still cost. The cell reads only the archive's *manifest*, via a
bounded prefix of the download, rather than materialising the whole thing
(CASE-803); the cost of that is the per-entity count cross-check, which B-01/B-02
already cover for the runner's own namespaces.

**Known live-stack flake, CASE-800.** An archive download issued seconds after
its backup completes can return 200 + `Content-Length` + an empty body (the
archive itself is fine; the same job downloads whole moments later). The runner
validates every download against the job's `archive_size` and the zip magic and
retries, printing a loud warning — the run survives, and the defect stays
visible.

**Fresh API keys take up to 30 s to work outside the Registry.** A runtime key
is live on the Registry at once but 401s elsewhere until `KeySyncService`'s
30 s poll picks it up. A permission test that reads that 401 as a refusal
proves nothing; B-03 waits for the key and fails loudly on a 401.
