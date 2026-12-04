/**
 * Types for the document-store backup/restore endpoints (CASE-23 Phase 3 STEP 7).
 *
 * These mirror the wire contract defined by
 * `components/document-store/src/document_store/models/backup_job.py`.
 *
 * Guardrail 2: `BackupProgressMessage` is the SSE wire envelope. It is
 * deliberately decoupled from the internal `wip_toolkit.models.ProgressEvent`
 * so a future implementation can replace the toolkit without breaking clients.
 */

/**
 * What long-running operation a job record is running. `import` is a
 * CSV/XLSX document import (`documents.importDocuments`); its row report is
 * on the job's `result`.
 */
export type BackupJobKind = 'backup' | 'restore' | 'validate' | 'import'

export type BackupJobStatus = 'pending' | 'running' | 'complete' | 'failed'

/**
 * Restore mode.
 *
 * `'restore'` requires every target namespace to be EMPTY and inserts the
 * archive wholesale, preserving every canonical id.
 *
 * `'merge'` takes the archive as a delta against a namespace that already
 * holds data, also preserving ids. It may target a differently-named
 * namespace, provided the archive's ids are not already registered here.
 *
 * `'fresh'` keeps nothing: every entity is registered anew with a
 * Registry-minted id and every reference between them is rewritten, which is
 * what lets a namespace be restored BESIDE the one it came from — two live
 * copies cannot share a canonical id. Requires `target_namespace`, and that
 * namespace must be empty.
 */
export type RestoreMode = 'restore' | 'merge' | 'fresh'

/**
 * What a merge does when the target already holds a document's identity.
 * `'skip'` (default) keeps the target's version. `'overwrite'` appends the
 * archive's LATEST version on top of the target's head, adopting the
 * target's document_id — both histories survive, and the archive's is not
 * spliced in. On a `versioned: false` template it replaces the single
 * version in place instead, matching that template's own lifecycle.
 *
 * `'newer'` does what `'overwrite'` does, but only where the archive's copy
 * has a more recent `updated_at`. A tie keeps the target — equal timestamps
 * say nothing about which side to prefer — as does a missing or unparseable
 * timestamp on either side, which is reported as a job warning. Across two
 * installs this is only as reliable as the two machines' clocks: UTC removes
 * timezone error, not skew.
 */
export type ClashPolicy = 'skip' | 'overwrite' | 'newer'

/**
 * Merge only — what happens to the target's older versions when `'overwrite'`
 * or `'newer'` appends the archive's version on top of them. `'retire'` (the
 * server default) soft-deletes them, as a normal write does, so the document
 * keeps one active version; `'keep'` leaves them active alongside it.
 */
export type OlderVersionsPolicy = 'retire' | 'keep'



/**
 * Persistent snapshot of a long-running job — backup, restore, validation or
 * CSV/XLSX import. Returned by every document-store endpoint that hands back a
 * job (start, get, list).
 */
export interface BackupJobSnapshot {
  job_id: string
  kind: BackupJobKind
  namespace: string
  /**
   * Every namespace the job exports (backup) or writes (restore); always
   * sent. `namespace` is the job's anchor (the URL namespace, or a restore's
   * target), not necessarily one of these and not necessarily the first: read
   * this list for the set.
   */
  namespaces: string[]
  /**
   * An uploaded restore or merge: the archive's own namespaces, whose data its
   * retained input carries. Seeing, downloading or deleting the job needs the
   * job's permission on these too.
   */
  source_namespaces?: string[]
  status: BackupJobStatus
  phase: string | null
  percent: number | null
  message: string | null
  error: string | null
  created_at: string
  started_at: string | null
  completed_at: string | null
  archive_size: number | null
  /**
   * Where the archive lives: `'local'` (scratch filesystem, no durability
   * promise) or `'minio'` (the object-store bucket; the backend's historical
   * name — Garage serves it).
   */
  archive_backend: 'local' | 'minio' | string
  options: Record<string, unknown>
  warnings?: string[]
  /**
   * Present on `validate` jobs once they complete. A restore job carries its
   * own result here: read it as `RestoreJobResult`. A completed `backup` job
   * carries what its archive left out: read it as `BackupJobResult`. An
   * `import` job carries its row report — `(job.result as ImportJobResult | null)`
   * when `job.kind` is `'import'` — and while the run is still going, the
   * counts written so far.
   */
  result?: NamespaceIntegrityResult | null
  /**
   * Validation jobs a completed restore started, one per namespace it wrote.
   * The restore does not wait for them — its data is committed either way.
   */
  validation_job_ids?: string[]
  created_by: string
}

/**
 * A single referential or identity problem found in a namespace.
 *
 * Distinct from the reporting layer's `IntegrityIssue`, which describes a
 * PostgreSQL-side finding keyed on `entity_id`. This one is a MongoDB-side
 * finding about a specific document version.
 */
export interface NamespaceIntegrityIssue {
  type: string
  severity: 'error' | 'warning' | 'info'
  document_id: string
  template_id: string
  version: number
  field_path: string | null
  reference: string
  message: string
}

export interface NamespaceIntegritySummary {
  /** Document versions matching the scan's filters: a document with three versions counts three. */
  total_documents: number
  /** Version rows the scan went through; below total_documents when a limit stopped it, or when rows were removed while it ran. */
  documents_checked: number
  /** Distinct document ids among the issues, whatever their version. */
  documents_with_issues: number
  /** References to a template that does not exist: one per version row. */
  orphaned_template_refs: number
  /** Term references whose term is not in its terminology: one per field path of a version row. */
  orphaned_term_refs: number
  /**
   * Documents whose current version is pinned to a template version that has
   * since been retired: one per document, such a document cannot be updated as
   * it stands. A superseded version keeps its pin as history and is not
   * counted.
   */
  inactive_template_refs: number
  /** Document references whose target document does not exist: one per reference. */
  orphaned_document_refs: number
  /** References whose held document id lives in another namespace than the reference names: one per reference. */
  misplaced_document_refs: number
  /** File references whose file record does not exist: one per reference. */
  orphaned_file_refs: number
  /** Version rows whose stored identity hash differs from the one recomputed: one per row. */
  identity_hash_mismatches: number
  /**
   * Version rows whose identity could not be compared (a value or resolution
   * missing, or the pinned template version not found). Always 0 when
   * `check_identity` is off; a missing pinned version is then still listed
   * among the issues.
   */
  identity_unverified: number
  /**
   * Mandatory fields of the pinned template version with no value in a
   * document's current version, one per field (nested objects and array
   * items included). Such a document is
   * refused by its next PATCH.
   */
  mandatory_fields_missing: number
  /** Nested objects or array items whose pinned template version was not found, so their mandatory fields went unchecked. */
  nested_templates_not_found: number
  /**
   * Checks skipped because a service could not answer, counted by
   * `'<check>:<service>'` (e.g. `'term_reference:def-store'`). Any count
   * makes the status `incomplete`.
   */
  checks_not_run: Record<string, number>
  /**
   * Checks the request switched off, by the same `'<check>'` names
   * `checks_not_run` uses (`'term_reference'`, `'identity_hash'`). What the
   * caller did not ask for is not an unchecked check and never makes the
   * status `incomplete` — but the run covered less than a full scan.
   */
  checks_disabled: string[]
  /** Document ids held in more than one namespace, one per id. A document id is
   * unique install-wide, so any is corruption. */
  duplicate_document_ids?: number
}

/**
 * The outcome of a namespace validation job.
 *
 * Findings do not fail the job — the check ran, and its answer is the
 * deliverable. `issues` is a capped sample; `issues_truncated` says how many
 * more there were, since a namespace with a systematic problem produces one
 * issue per document.
 */
export interface NamespaceIntegrityResult {
  /**
   * `error` / `warning` by the worst issue; `incomplete` when some checks
   * could not run (`summary.checks_not_run`) and nothing was found;
   * `healthy` when every check ran. A check `check_term_refs` or
   * `check_identity` switched off is not one that could not run: it leaves
   * the status alone and is named in `summary.checks_disabled`.
   */
  status: 'healthy' | 'warning' | 'error' | 'incomplete'
  summary: NamespaceIntegritySummary
  issues: NamespaceIntegrityIssue[]
  issues_truncated: number
}

/** Query parameters for `POST /backup/namespaces/{namespace}/validate`. */
export interface ValidateNamespaceParams {
  /** Check term references (one cached lookup per distinct term). */
  check_term_refs?: boolean
  /** Recompute each document's identity hash and compare it to the stored one. */
  check_identity?: boolean
  /** Stop after this many documents (0 = all). */
  limit?: number
}

/**
 * Request body for `POST /backup/namespaces/{namespace}/backup`.
 *
 * Only the options the direct backup engine consumes are typed — the
 * endpoint rejects the retired fields (`skip_closure`, `skip_synonyms`,
 * `latest_only`, `template_prefixes`, `dry_run`, `include_inactive`) with a
 * 400 when set. Backups contain every entity in every status: an inactive
 * entity is still referenced by live data, so an archive missing them
 * would be a restore trap. The one exception is inactive template versions
 * nothing in the archive needs, which are left out unless
 * `include_inactive_templates` is set: a version a document is pinned to, or
 * that a carried template extends or pins as a nested template, is always kept, and a template whose
 * versions are all inactive keeps its highest. Blob bytes stream to the
 * server's backup scratch dir, so `include_files: true` is safe at any
 * content volume.
 */
export interface BackupRequest {
  include_files?: boolean
  skip_documents?: boolean
  /** Keep every inactive template version (default: only those the archive needs). */
  include_inactive_templates?: boolean
  namespaces?: string[]
  all_namespaces?: boolean
}

/**
 * Form fields accompanying a multipart restore upload.
 *
 * `'restore'` and `'merge'` are ID-preserving and write each namespace in
 * the archive back to itself, except where a merge is redirected —
 * `target_namespace` for a single-namespace archive, `namespace_map` to give
 * each namespace of a multi-namespace archive its own target. `'fresh'`
 * re-mints every identity: it takes `target_namespace` (single-namespace
 * archive) or `namespace_map` (multi-namespace). `dry_run` is real, and for a
 * merge it is exact: the plan is computed before anything is written, so the
 * report is what a real run would do — and it still fails on what a real run
 * would refuse. The retired toolkit-era params are gone from this type:
 * `register_synonyms` was removed from the API entirely (fresh means fresh —
 * no old→new id back-ties), and `continue_on_error` is a tombstone the
 * endpoint 400s when set.
 *
 * The clash policies apply to `mode: 'merge'` only. Sending a non-default
 * one with a plain restore is a 400 rather than a silent no-op: a restore
 * requires an empty target, so nothing can clash, and quietly accepting the
 * option would misreport what ran.
 */
export interface RestoreOptions {
  mode?: RestoreMode
  /**
   * Where to write. Required for `mode: 'fresh'` on a single-namespace
   * archive, which is placing new identities somewhere. For the other modes
   * the archive manifest decides, except that a merge may use it to write a
   * single-namespace archive into a differently-named namespace — a
   * multi-namespace one redirects with `namespace_map` instead.
   */
  target_namespace?: string
  /**
   * Merge and fresh only — explicit `{source: target}` for EVERY namespace in
   * the archive, e.g. `{ kb: 'kb2', library: 'library2' }`. A merge keeps
   * every id and writes each namespace into its own target, rewriting the
   * arriving rows and the references between them to carry the new names; each
   * target must exist, and one destination per source. `'fresh'` needs this or
   * `target_namespace`, and there several sources may share one target
   * (Registry-key collisions between them refuse at plan time); a target may
   * equal its source name only when that namespace is empty or absent.
   */
  namespace_map?: Record<string, string>
  /** Merge only — resolution for a document identity the target already holds. */
  on_clash?: ClashPolicy
  /** Merge only — retire (default) or keep the target's older versions under an appended one. */
  older_versions?: OlderVersionsPolicy
  /**
   * Merge only — insert terminologies and templates the target does not
   * have. Without it a missing definition refuses the merge: changing a live
   * namespace's definitions is an active decision, not a side effect of
   * restoring data into it.
   */
  add_missing?: boolean
  /** Merge only — add terms the target's terminology is missing. */
  extend_terminologies?: boolean
  /**
   * Merge only — for an archive from another install, whose template version
   * numbers do not line up with the target's. Templates match by value. Only
   * the versions the arriving documents use are decided (with the versions
   * those name); the rest are history, never judged. Each decided version maps
   * onto the target version whose schema can take its documents, and documents
   * are re-pinned to it. Documents no target version can take are listed
   * on the job (`result.namespaces[ns].template_alignment
   * .unplaceable_documents`) and not merged; each version's `outcome`
   * (`mapped`, `unplaced`, `held`, `history`, `refused`) is on
   * `template_alignment.templates[].versions[]`. A template that is the same on
   * both sides (one install minted it) is matched by version number, as
   * without the option. Dry-run first.
   */
  align_templates?: boolean
  /**
   * Merge only — retire the target's active terms that the archive has
   * retired, with the archive's reason and replacement. Without it they stay
   * active and the job reports how many
   * (`result.namespaces[ns].retirements_not_carried`).
   */
  carry_retirements?: boolean
  skip_documents?: boolean
  skip_files?: boolean
  batch_size?: number
  dry_run?: boolean
  /**
   * Drop a stale reporting schema for the target namespace before
   * restoring instead of refusing. A dry run reports the would-drop only.
   * Rejected for a merge: its target is live, so a populated reporting
   * schema is expected and dropping it would discard the data being merged
   * into.
   */
  drop_stale_reporting?: boolean
  /**
   * Leave out edge documents (templates with usage `relationship`) whose
   * source_ref or target_ref points at a document that is neither in the
   * archive nor on this install, with all their versions. The job result
   * (`referents.dropped_edges`) and the restore provenance list each one.
   * Without it they are restored with the archived id. Plain reference
   * fields always keep their value; unresolved references are listed either
   * way (`referents.unresolved_references`). A merge refuses unresolved
   * references, so for a merge this is what lets such edges be left out.
   */
  drop_unresolved_edges?: boolean
  /**
   * Restore an archive whose own verification failed. An archive written by
   * an archive transform records the transform's verify verdict in its
   * `derived_from` chain; when the newest step says `fail`, the archive is
   * known to be broken and every mode refuses it (dry runs included) unless
   * this is set. Then it restores with a warning, and the restore provenance
   * records `accepted_failed_verify`.
   */
  allow_failed_verify?: boolean
  /**
   * `mode: 'restore'` only. Restore an archive that carries entity rows but
   * no registry identity rows (an export made without synonyms). Such a
   * restore otherwise refuses, because nothing in the restored namespace
   * would resolve by id; with this set it restores with a warning. Rejected
   * for `merge` and `fresh`.
   */
  allow_missing_identity?: boolean
}

/** Documents of one namespace that reference an entity the archive does not
 * carry and this install does not hold; they keep its archived id. */
export interface UnresolvedReference {
  /** The archived id of the missing entity. */
  referent: string
  entity_type: string
  description: string
  /** The namespace of the referencing documents. */
  namespace: string
  /** How many documents reference it. */
  documents: number
  /** Up to a few referencing documents and the field holding the reference. */
  samples: Array<{ document_id: string; field_path: string }>
}

/** An edge document a restore left out (`drop_unresolved_edges`) because an
 * endpoint is not on this install. Every one is listed, never sampled. */
export interface DroppedEdge {
  namespace: string
  document_id: string
  template_id: string | null
  source_ref: string | null
  target_ref: string | null
  /** The archived ids of the endpoints that could not be found. */
  unresolved_endpoints: string[]
}

/**
 * References to entities the archive does not carry. `recorded: false` means
 * the archive predates the referent table; then only that flag is present.
 */
export interface RestoreReferents {
  recorded: boolean
  total?: number
  resolved?: number
  unresolved?: number
  unresolved_references?: UnresolvedReference[]
  /** Present when the restore ran with `drop_unresolved_edges`. */
  dropped_edges?: DroppedEdge[]
}

/**
 * The `result` of a completed backup job: how many inactive template versions
 * its archive left out because nothing in the archive needs them.
 *
 * The manifest inside the archive names the versions themselves, per namespace;
 * this is the same fact at counting size, so "what did this backup skip?" is
 * answered by the job record alone.
 */
export interface BackupJobResult {
  mode: 'backup'
  /** The per-namespace counts added together: 0 when no namespace left any out. */
  template_versions_left_out: number
  /** Only namespaces that left versions out appear; one that left out none is absent. */
  namespaces: Record<string, { template_versions_left_out: number }>
}

/**
 * The `result` of a restore job, as far as typed here: read
 * `(job.result as RestoreJobResult | null)?.referents`. Other keys vary by
 * mode and dry run.
 */
export interface RestoreJobResult {
  mode?: RestoreMode
  dry_run?: boolean
  referents?: RestoreReferents | null
  [key: string]: unknown
}

/**
 * Filter parameters for `GET /backup/jobs`.
 */
export interface ListBackupJobsParams {
  namespace?: string
  status?: BackupJobStatus
  limit?: number
}

/**
 * SSE wire envelope yielded by `streamBackupJobEvents`.
 *
 * Mirrors `BackupProgressMessage` on the server. `phase` is intentionally a
 * free-form string — it is a runtime convention shared between producer and
 * consumer, not a schema contract. Phase names may change between toolkit
 * versions; treat them as opaque strings for display/log purposes.
 */
export interface BackupProgressMessage {
  job_id: string
  status: BackupJobStatus
  phase: string | null
  percent: number | null
  message: string | null
  current: number | null
  total: number | null
  details: Record<string, unknown> | null
}
