import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import type { UseMutationOptions, UseQueryOptions } from '@tanstack/react-query'
import type {
  ActivityResponse,
  BatchEntitySyncResult,
  BatchJobCancelResult,
  BatchJobsCleared,
  BatchSyncJob,
  BatchSyncResponse,
  IntegrityCheckResult,
  ReportQueryResult,
  SyncStatus,
} from '@wip/client'
import { useWipClient } from '../provider.js'
import { wipKeys } from '../utils/keys.js'
import { STALE_TIMES } from '../utils/defaults.js'

const REPORT_QUERY_STALE_TIME = 10_000 // 10s — report data is eventually consistent

// TanStack Query retries a failed query 3 times by default. The client's long
// reporting calls do not repeat work the server is still running — it keeps an
// export, a query or a scan going after the client stopped waiting — so
// useReportQuery and useIntegrityCheck set `retry: false`, or one page view pays
// for the same server-side work four times. A caller who wants retries passes
// `retry` itself. That key is resolved after the options spread, because a spread
// writes `retry` even when its value is undefined, and undefined sends the query
// back to TanStack's own default — 3 retries in the browser, 0 during SSR.

/**
 * Execute a read-only SQL query against the PostgreSQL reporting layer.
 *
 * Use this for cross-entity aggregations, counts, and analytics.
 * Report queries are eventually consistent — don't use for state management.
 * Use the document/template hooks for authoritative current state.
 *
 * A reporting table is "<namespace>"."doc_<template value>". An unqualified
 * table name resolves only with `namespace` set (it selects that namespace's
 * schema); without it, schema-qualify every table in the SQL.
 *
 * @example
 * // Simple aggregation in one namespace
 * const { data } = useReportQuery(
 *   'SELECT location, COUNT(*) AS scenes FROM doc_event GROUP BY location',
 *   undefined,
 *   { namespace: 'my-app' }
 * )
 *
 * @example
 * // Parameterized query, schema-qualified (no namespace needed)
 * const { data } = useReportQuery(
 *   'SELECT * FROM "my-app".doc_event WHERE location = $1',
 *   ['BLACKWOOD_MANOR']
 * )
 *
 * A query returns at most `maxRows` rows (the server's default is 1000, its
 * ceiling 50000). `data.truncated` is true when rows were cut: read it before
 * treating `data.rows` as the whole result.
 *
 * The cache key is the hook's own (SQL, params and namespace). A caller that
 * needs another key uses `useQuery` with `client.reporting.runQuery` directly.
 */
export function useReportQuery(
  sql: string,
  params?: unknown[],
  // queryKey is omitted with queryFn: the hook owns the key
  // (wipKeys.reporting.query, namespace-scoped), and the options spread comes
  // after it, so a caller-supplied key would silently replace it.
  options?: Omit<UseQueryOptions<ReportQueryResult>, 'queryKey' | 'queryFn'> & {
    maxRows?: number
    timeoutSeconds?: number
    namespace?: string
  },
) {
  const client = useWipClient()
  const { maxRows, timeoutSeconds, namespace, ...queryOptions } = options ?? {}
  return useQuery<ReportQueryResult>({
    queryKey: wipKeys.reporting.query(sql, params, namespace),
    queryFn: () => client.reporting.runQuery(sql, params, {
      max_rows: maxRows,
      timeout_seconds: timeoutSeconds,
      namespace,
    }),
    staleTime: REPORT_QUERY_STALE_TIME,
    ...queryOptions,
    retry: queryOptions.retry ?? false,
  })
}

/**
 * Run a namespace integrity check. Not retried by default — a scan that did not
 * answer within its floor is not re-issued; pass `retry` to ask anyway.
 */
export function useIntegrityCheck(
  params?: {
    template_status?: string
    document_status?: string
    template_limit?: number
    document_limit?: number
    check_term_refs?: boolean
    recent_first?: boolean
  },
  options?: Omit<UseQueryOptions<IntegrityCheckResult>, 'queryKey' | 'queryFn'>,
) {
  const client = useWipClient()
  return useQuery({
    queryKey: wipKeys.reporting.integrity(params),
    queryFn: () => client.reporting.getIntegrityCheck(params),
    staleTime: STALE_TIMES.reporting,
    ...options,
    retry: options?.retry ?? false,
  })
}

export function useActivity(
  params?: { types?: string; limit?: number; namespace?: string },
  options?: Omit<UseQueryOptions<ActivityResponse>, 'queryKey' | 'queryFn'>,
) {
  const client = useWipClient()
  return useQuery({
    queryKey: wipKeys.reporting.activity(params),
    queryFn: () => client.reporting.getRecentActivity(params),
    staleTime: STALE_TIMES.reporting,
    ...options,
  })
}


// ────────────────────────────────────────────────────────────────────
// Batch sync (CASE-283)
//
// The reporting layer's catch-up surface — used by the Console's
// reporting/sync admin page. After events that empty or rebuild the
// reporting layer (fresh install, recreated reporting-sync, restore
// from backup) the batch endpoints repopulate doc_* tables from
// MongoDB.
// ────────────────────────────────────────────────────────────────────

/**
 * Sync service status — running, NATS/Postgres connections,
 * events_processed/failed, tables_managed. Useful as a standalone
 * dashboard widget AND as a signal for the "first-time setup" CTA
 * (when tables_managed=0 but documents exist).
 *
 * @example
 *   const { data } = useSyncStatus({ refetchInterval: 5000 })
 */
export function useSyncStatus(
  options?: Omit<UseQueryOptions<SyncStatus>, 'queryKey' | 'queryFn'>,
) {
  const client = useWipClient()
  return useQuery({
    queryKey: wipKeys.reporting.syncStatus(),
    queryFn: () => client.reporting.getSyncStatus(),
    staleTime: STALE_TIMES.reporting,
    ...options,
  })
}

/**
 * List all batch sync jobs. In-memory on the server — restarts of
 * reporting-sync clear the list. Pass `refetchInterval` for live
 * polling while jobs are in flight (CT_TRIAL_AE was 11min for 153k
 * docs; pick 2-5s as a reasonable default).
 *
 * @example
 *   // Poll every 3 s while a job is running or pending, then stop.
 *   const { data: jobs } = useBatchJobs({
 *     refetchInterval: (query) =>
 *       query.state.data?.some(j => j.status === 'running' || j.status === 'pending') ? 3000 : false,
 *   })
 */
export function useBatchJobs(
  options?: Omit<UseQueryOptions<BatchSyncJob[]>, 'queryKey' | 'queryFn'>,
) {
  const client = useWipClient()
  return useQuery({
    queryKey: wipKeys.reporting.batchJobs(),
    queryFn: () => client.reporting.listBatchJobs(),
    staleTime: 0, // jobs are live state — always refetch
    ...options,
  })
}

/**
 * Single batch sync job by id. Pass `refetchInterval` for live
 * progress (`documents_synced` / `total_documents` / `current_page`).
 */
export function useBatchJob(
  jobId: string,
  options?: Omit<UseQueryOptions<BatchSyncJob>, 'queryKey' | 'queryFn'>,
) {
  const client = useWipClient()
  return useQuery({
    queryKey: wipKeys.reporting.batchJob(jobId),
    queryFn: () => client.reporting.getBatchJob(jobId),
    staleTime: 0,
    enabled: Boolean(jobId),
    ...options,
  })
}

/** `force` requires `namespace` (the server refuses it without one, 400). */
type BatchSyncAllVars = { force?: boolean; page_size?: number; namespace?: string } | void

/** Trigger a batch sync for all templates with sync_enabled=true. */
export function useTriggerBatchSyncAll(
  options?: Omit<UseMutationOptions<BatchSyncResponse[], Error, BatchSyncAllVars>, 'mutationFn'>,
) {
  const client = useWipClient()
  const queryClient = useQueryClient()
  const { onSuccess, ...rest } = options ?? {}
  return useMutation({
    ...rest,
    mutationFn: (vars) => client.reporting.triggerBatchSyncAll(vars ?? undefined),
    onSuccess: (...args) => {
      queryClient.invalidateQueries({ queryKey: wipKeys.reporting.batchJobs() })
      onSuccess?.(...args)
    },
  })
}

type BatchSyncVars = {
  template_value: string
  force?: boolean
  page_size?: number
  /** Picks the template when its value exists in several namespaces and
   * scopes the sync to that namespace's documents. Required with `force`. */
  namespace?: string
}

/** Trigger a batch sync for a specific template. */
export function useTriggerBatchSync(
  options?: Omit<UseMutationOptions<BatchSyncResponse, Error, BatchSyncVars>, 'mutationFn'>,
) {
  const client = useWipClient()
  const queryClient = useQueryClient()
  const { onSuccess, ...rest } = options ?? {}
  return useMutation({
    ...rest,
    mutationFn: ({ template_value, force, page_size, namespace }) =>
      client.reporting.triggerBatchSync(template_value, { force, page_size, namespace }),
    onSuccess: (...args) => {
      queryClient.invalidateQueries({ queryKey: wipKeys.reporting.batchJobs() })
      onSuccess?.(...args)
    },
  })
}

type EntitySyncVars = { namespace: string; pageSize?: number }

/** Trigger a synchronous batch sync for the terminologies table. */
export function useTriggerTerminologySync(
  options?: Omit<UseMutationOptions<BatchEntitySyncResult, Error, EntitySyncVars>, 'mutationFn'>,
) {
  const client = useWipClient()
  return useMutation({
    ...options,
    mutationFn: ({ namespace, pageSize }) =>
      client.reporting.triggerTerminologySync(namespace, pageSize),
  })
}

/** Trigger a synchronous batch sync for the terms table. */
export function useTriggerTermSync(
  options?: Omit<UseMutationOptions<BatchEntitySyncResult, Error, EntitySyncVars>, 'mutationFn'>,
) {
  const client = useWipClient()
  return useMutation({
    ...options,
    mutationFn: ({ namespace, pageSize }) =>
      client.reporting.triggerTermSync(namespace, pageSize),
  })
}

/** Trigger a synchronous batch sync for the term_relations table. */
export function useTriggerTermRelationSync(
  options?: Omit<UseMutationOptions<BatchEntitySyncResult, Error, EntitySyncVars>, 'mutationFn'>,
) {
  const client = useWipClient()
  return useMutation({
    ...options,
    mutationFn: ({ namespace, pageSize }) =>
      client.reporting.triggerTermRelationSync(namespace, pageSize),
  })
}

/** Cancel a running batch sync job. */
export function useCancelBatchJob(
  options?: Omit<UseMutationOptions<BatchJobCancelResult, Error, string>, 'mutationFn'>,
) {
  const client = useWipClient()
  const queryClient = useQueryClient()
  const { onSuccess, ...rest } = options ?? {}
  return useMutation({
    ...rest,
    mutationFn: (jobId) => client.reporting.cancelBatchJob(jobId),
    onSuccess: (...args) => {
      const jobId = args[1]
      queryClient.invalidateQueries({ queryKey: wipKeys.reporting.batchJobs() })
      queryClient.invalidateQueries({ queryKey: wipKeys.reporting.batchJob(jobId) })
      onSuccess?.(...args)
    },
  })
}

/** Clear all completed/failed/cancelled jobs from in-memory state. */
export function useClearCompletedJobs(
  options?: Omit<UseMutationOptions<BatchJobsCleared, Error, void>, 'mutationFn'>,
) {
  const client = useWipClient()
  const queryClient = useQueryClient()
  const { onSuccess, ...rest } = options ?? {}
  return useMutation({
    ...rest,
    mutationFn: () => client.reporting.clearCompletedJobs(),
    onSuccess: (...args) => {
      queryClient.invalidateQueries({ queryKey: wipKeys.reporting.batchJobs() })
      onSuccess?.(...args)
    },
  })
}
