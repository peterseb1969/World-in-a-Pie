---
section: action-required
cases: [1612]
---

### Turning a template's reporting sync off deletes the rows it synced

A template whose sync was turned off (`sync_enabled: false`, or `sync_strategy: disabled`) kept the rows it had synced. Parity stopped counting its documents but still counted those rows, so a table it shared with a template that still syncs reported a `count_mismatch` that no sync could close, and the parity monitor kept queuing repairs for it.

- **reporting-sync** deletes a template's rows when its sync is turned off. Each template event other than a deactivation whose template does not sync deletes the template's rows in every namespace's schema, by `template_id`, so a template sharing the table keeps its rows. A batch sync of that template still running is stopped first. The tables and their views stay, empty of that template's rows.
- **Whether a document syncs** now follows the template's latest version, as parity and batch sync already did. Before, it followed the version the document is pinned to.
- **template-store** keeps `sync_enabled` as one value per template, like `sync_strategy`: a write that sets it on one version, in place or on a new version, sets it on every version.
- **Turning sync on again** re-syncs the template's documents. Parity finds them missing and its monitor starts a batch sync, within `PARITY_CHECK_INTERVAL_SECONDS` (300 by default); a document written in the meantime syncs at once.

**Action:** none needed to upgrade. A template that is already off keeps its old rows until its next template event, such as a write to its reporting config. If a dashboard or a registered view still reads the rows of a template whose sync is off, turn its sync on before you next change the template, or those rows go.
