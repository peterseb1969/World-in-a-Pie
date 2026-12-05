/**
 * The hooks for the long reporting calls do not retry an attempt that ended
 * without an answer, as the client method underneath them does not: a timeout
 * or a dropped connection is final, though a 502/503/504 on a GET still retries.
 * TanStack Query retries a failed query 3 times by default, and a report query
 * or an integrity scan keeps running server-side after the client stopped
 * waiting, so a retry at this layer pays for the same work again — one page view
 * could run the same scan four times.
 * `useReportQuery` and `useIntegrityCheck` therefore default to `retry: false`;
 * a caller who wants the query layer's retries back passes `retry` itself.
 */
import { describe, it, expect, vi } from 'vitest'
import { renderHook, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { ReactNode } from 'react'
import type { WipClient } from '@wip/client'

import { WipProvider } from '../src/provider'
import { useActivity, useIntegrityCheck, useReportQuery } from '../src/hooks/use-reporting'

const TIMED_OUT = 'Request timed out after 1810000ms'

/**
 * No `queries.retry` here on purpose: the point is what the hooks do against
 * TanStack's own default (3 retries). `retryDelay: 0` only removes the
 * exponential backoff, so a hook that does retry fails fast instead of taking
 * 7 s of the test budget.
 */
function createWrapper(client: WipClient) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retryDelay: 0 } } })
  return {
    queryClient,
    Wrapper({ children }: { children: ReactNode }) {
      return (
        <QueryClientProvider client={queryClient}>
          <WipProvider client={client}>{children}</WipProvider>
        </QueryClientProvider>
      )
    },
  }
}

function createMockClient() {
  return {
    reporting: {
      runQuery: vi.fn().mockRejectedValue(new Error(TIMED_OUT)),
      getIntegrityCheck: vi.fn().mockRejectedValue(new Error(TIMED_OUT)),
      getRecentActivity: vi.fn().mockRejectedValue(new Error('connection reset')),
    },
    setAuth: vi.fn(),
  } as unknown as WipClient
}

describe('floored reporting hooks do not retry on top of the client', () => {
  it('useIntegrityCheck runs the scan once', async () => {
    const client = createMockClient()
    const { Wrapper } = createWrapper(client)
    const { result } = renderHook(() => useIntegrityCheck({ document_limit: 100 }), { wrapper: Wrapper })
    await waitFor(() => expect(result.current.isError).toBe(true))
    expect(client.reporting.getIntegrityCheck).toHaveBeenCalledTimes(1)
  })

  it('useReportQuery runs the query once', async () => {
    const client = createMockClient()
    const { Wrapper } = createWrapper(client)
    const { result } = renderHook(
      () => useReportQuery('SELECT COUNT(*) FROM doc_event', undefined, { namespace: 'ns-a' }),
      { wrapper: Wrapper },
    )
    await waitFor(() => expect(result.current.isError).toBe(true))
    expect(client.reporting.runQuery).toHaveBeenCalledTimes(1)
  })

  it('a caller can still ask the query layer to retry', async () => {
    const client = createMockClient()
    const { Wrapper } = createWrapper(client)
    const { result } = renderHook(() => useIntegrityCheck(undefined, { retry: 2 }), { wrapper: Wrapper })
    await waitFor(() => expect(result.current.isError).toBe(true))
    expect(client.reporting.getIntegrityCheck).toHaveBeenCalledTimes(3)
  })

  it('an explicit retry: undefined keeps the no-retry default', async () => {
    // Passing the option as `undefined` still writes the key, so an options
    // spread that comes after the default hands `retry` back to TanStack, and its
    // fallback (`retryer.ts`: `config.retry ?? (isServer ? 0 : 3)`) is three
    // retries in the browser.
    const client = createMockClient()
    const { Wrapper } = createWrapper(client)
    const scan = renderHook(() => useIntegrityCheck(undefined, { retry: undefined }), { wrapper: Wrapper })
    await waitFor(() => expect(scan.result.current.isError).toBe(true))
    expect(client.reporting.getIntegrityCheck).toHaveBeenCalledTimes(1)

    const report = renderHook(
      () => useReportQuery('SELECT 1', undefined, { retry: undefined }),
      { wrapper: Wrapper },
    )
    await waitFor(() => expect(report.result.current.isError).toBe(true))
    expect(client.reporting.runQuery).toHaveBeenCalledTimes(1)
  })

  it('a reporting hook with no floor keeps the query layer default of three retries', async () => {
    // Guards the two assertions above: if a wrapper ever disabled retries
    // globally, "called once" would pass without the hooks doing anything.
    const client = createMockClient()
    const { Wrapper } = createWrapper(client)
    const { result } = renderHook(() => useActivity(), { wrapper: Wrapper })
    await waitFor(() => expect(result.current.isError).toBe(true))
    expect(client.reporting.getRecentActivity).toHaveBeenCalledTimes(4)
  })
})
