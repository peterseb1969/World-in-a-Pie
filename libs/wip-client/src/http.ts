import {
  WipError,
  WipValidationError,
  WipNotFoundError,
  WipConflictError,
  WipAuthError,
  WipServerError,
  WipNetworkError,
} from './errors.js'
import type { AuthProvider } from './auth/index.js'

export interface FetchTransportConfig {
  baseUrl: string
  auth?: AuthProvider
  timeout?: number
  retry?: RetryConfig
  onAuthError?: () => void
}

export interface RetryConfig {
  maxRetries: number
  baseDelayMs?: number
  maxDelayMs?: number
}

const DEFAULT_TIMEOUT = 30_000
const DEFAULT_RETRY: RetryConfig = { maxRetries: 2, baseDelayMs: 500, maxDelayMs: 5_000 }
// The statuses a retried GET can clear: a gateway or service briefly unable to
// answer. 505 and above (an unsupported version, storage, a loop, a captive
// portal) do not clear, so they fail at once.
const RETRY_STATUSES = new Set([502, 503, 504])

/** The request's own timeout (or the caller's signal) aborted it. */
function isAbort(err: unknown): boolean {
  return err instanceof DOMException && err.name === 'AbortError'
}

export class FetchTransport {
  private baseUrl: string
  private auth?: AuthProvider
  private timeout: number
  private retry: RetryConfig
  private onAuthError?: () => void
  // Cache auth headers to avoid async overhead on synchronous providers
  private cachedAuthHeaders: Record<string, string> | null = null

  constructor(config: FetchTransportConfig) {
    // Resolve empty or relative baseUrl to absolute URL
    let baseUrl = config.baseUrl
    if (!baseUrl || baseUrl.startsWith('/')) {
      if (typeof window !== 'undefined' && window.location?.origin) {
        baseUrl = baseUrl
          ? window.location.origin + baseUrl  // '/wip' → 'http://localhost:5173/wip'
          : window.location.origin             // '' → 'http://localhost:5173'
      } else if (!baseUrl) {
        throw new Error(
          'WipClient: baseUrl is required in non-browser environments. ' +
          'Pass an explicit baseUrl (e.g. "http://localhost:8001").'
        )
      } else {
        throw new Error(
          `WipClient: relative baseUrl "${baseUrl}" requires a browser environment. ` +
          'Pass an absolute URL (e.g. "http://localhost:8001") in Node.js.'
        )
      }
    }
    // Strip trailing slash
    this.baseUrl = baseUrl.replace(/\/+$/, '')
    this.auth = config.auth
    this.timeout = config.timeout ?? DEFAULT_TIMEOUT
    this.retry = config.retry ?? DEFAULT_RETRY
    this.onAuthError = config.onAuthError
  }

  setAuth(auth: AuthProvider | undefined) {
    this.auth = auth
    this.cachedAuthHeaders = null
  }

  /**
   * Resolve auth headers for one request. Providers that opt into caching
   * (`cacheable`, e.g. a static API key) are fetched once and reused until a
   * 401/403 or setAuth() clears the cache; non-cacheable providers (OIDC,
   * whose bearer the consumer callback rotates) are re-fetched every request
   * so an expired token never pins a stale header (CASE-569).
   */
  private async resolveAuthHeaders(): Promise<Record<string, string>> {
    if (!this.auth) return {}
    if (!this.auth.cacheable) return this.auth.getHeaders()
    if (!this.cachedAuthHeaders) {
      this.cachedAuthHeaders = await this.auth.getHeaders()
    }
    return this.cachedAuthHeaders
  }

  async request<T>(
    method: string,
    path: string,
    options?: {
      body?: unknown
      params?: Record<string, unknown>
      headers?: Record<string, string>
      responseType?: 'json' | 'blob' | 'text'
      timeout?: number
      /** Raises the timeout for a call the server may run long. Such a call is
       * not re-sent when an attempt ends without an answer — see the retry rule
       * where the attempts are counted below. */
      minTimeout?: number
    },
  ): Promise<T> {
    const url = this.buildUrl(path, options?.params)
    const headers: Record<string, string> = {
      ...options?.headers,
    }

    Object.assign(headers, await this.resolveAuthHeaders())

    // Set content-type for JSON bodies
    if (options?.body !== undefined && !(options.body instanceof FormData)) {
      headers['Content-Type'] = 'application/json'
    }

    const fetchOptions: RequestInit = {
      method,
      headers,
    }

    if (options?.body !== undefined) {
      fetchOptions.body =
        options.body instanceof FormData
          ? options.body
          : JSON.stringify(options.body)
    }

    const isRetryable = method === 'GET'
    // A call carrying minTimeout is one the server may run long (an export, an
    // integrity scan). Its work does not stop when the client stops waiting, so
    // asking again would run the same server-side work a second time: an attempt
    // that ends without an answer — a timeout, or a connection that broke
    // mid-call — is final. A 502/503/504 means nothing ran, so it still starts
    // another attempt (on a GET: a write never retries), and the timer below is
    // computed afresh for that attempt.
    const floored = options?.minTimeout !== undefined
    const maxAttempts = isRetryable ? this.retry.maxRetries + 1 : 1
    let lastError: Error | undefined

    for (let attempt = 0; attempt < maxAttempts; attempt++) {
      if (attempt > 0) {
        const delay = Math.min(
          (this.retry.baseDelayMs ?? 500) * 2 ** (attempt - 1),
          this.retry.maxDelayMs ?? 5_000,
        )
        await new Promise((r) => setTimeout(r, delay))
      }

      // The timeout covers the whole request, body included: it is cleared
      // only once the body has been read (the finally below), so a response
      // whose body stalls is aborted like one whose headers never arrive.
      const controller = new AbortController()
      // minTimeout raises the client's timeout for a call the server may run
      // longer (an export, a query with its own timeout), never lowers it. It is
      // computed per attempt, so an attempt that the status retry allows gets a
      // full timer of its own.
      const timeoutMs = options?.timeout ?? Math.max(this.timeout, options?.minTimeout ?? 0)
      const timeoutId = setTimeout(() => controller.abort(), timeoutMs)
      fetchOptions.signal = controller.signal

      try {
        const response = await fetch(url, fetchOptions)

        if (!response.ok) {
          const error = await this.mapResponseError(response)
          if (error instanceof WipAuthError) this.handleAuthError(error)
          // Retry on 502/503/504 for GET
          if (isRetryable && attempt < maxAttempts - 1 && RETRY_STATUSES.has(response.status)) {
            lastError = error
            continue
          }
          throw error
        }

        const responseType = options?.responseType ?? 'json'
        if (responseType === 'blob') {
          return (await response.blob()) as T
        }
        if (responseType === 'text') {
          return (await response.text()) as T
        }

        // Handle empty responses (204, etc.)
        if (response.status === 204) {
          return undefined as T
        }
        // An empty body (some proxies answer 200 with none) reads as no
        // content. Any other body that is not JSON is not an answer: a body
        // cut short, or a proxy's HTML page, is an error, never undefined.
        const text = await response.text()
        if (text.trim() === '') return undefined as T
        try {
          return JSON.parse(text) as T
        } catch {
          throw new WipServerError(
            `${method} ${path} answered ${response.status} with a body that is not JSON`,
            response.status,
            { body_start: text.slice(0, 200) },
          )
        }
      } catch (err) {
        // An error mapped from a response was retried above when its status
        // allows (502/503/504); a 500 and every other status is final.
        if (err instanceof WipError) throw err
        if (isAbort(err)) {
          lastError = new WipNetworkError(`Request timed out after ${timeoutMs}ms`)
          if (!floored && attempt < maxAttempts - 1) continue
          throw lastError
        }
        lastError = new WipNetworkError(
          err instanceof Error ? err.message : 'Network error',
          err instanceof Error ? err : undefined,
        )
        // A connection that broke mid-call is the same case as a timeout: the
        // server may still be running the work, so a floored call does not
        // re-issue it.
        if (!floored && attempt < maxAttempts - 1) continue
        throw lastError
      } finally {
        clearTimeout(timeoutId)
      }
    }

    throw lastError ?? new WipNetworkError('Request failed after all retries')
  }

  /**
   * Open a streaming request (used for Server-Sent Events).
   *
   * Unlike `request()`, this returns the raw `Response` so the caller can
   * read `response.body` as a `ReadableStream`. No retries — streaming
   * connections are stateful and a retry would re-deliver duplicate events.
   *
   * Throws the same `Wip*Error` taxonomy as `request()` for non-2xx
   * responses, so callers can handle 401/404/410 etc. before they start
   * reading the body.
   */
  async stream(
    method: string,
    path: string,
    options?: {
      params?: Record<string, unknown>
      headers?: Record<string, string>
      signal?: AbortSignal
    },
  ): Promise<Response> {
    const url = this.buildUrl(path, options?.params)
    const headers: Record<string, string> = { ...options?.headers }

    Object.assign(headers, await this.resolveAuthHeaders())

    const response = await fetch(url, {
      method,
      headers,
      signal: options?.signal,
    })

    if (!response.ok) {
      const error = await this.mapResponseError(response)
      if (error instanceof WipAuthError) this.handleAuthError(error)
      throw error
    }

    return response
  }

  /**
   * A 401 or 403 drops the cached auth headers (a revoked grant should stop
   * being replayed). Only a 401 — the credentials themselves were refused —
   * calls onAuthError: a 403 is an authorization refusal that signing in
   * again cannot change.
   */
  private handleAuthError(error: WipAuthError): void {
    this.cachedAuthHeaders = null
    if (error.statusCode === 401 && this.onAuthError) this.onAuthError()
  }

  private buildUrl(path: string, params?: Record<string, unknown>): string {
    const fullUrl = `${this.baseUrl}${path.startsWith('/') ? path : '/' + path}`

    if (!params) return fullUrl

    const parsed = new URL(fullUrl)
    for (const [key, value] of Object.entries(params)) {
      if (value === undefined || value === null) continue
      if (Array.isArray(value)) {
        for (const v of value) {
          parsed.searchParams.append(key, String(v))
        }
      } else if (typeof value === 'boolean') {
        parsed.searchParams.set(key, value ? 'true' : 'false')
      } else {
        parsed.searchParams.set(key, String(value))
      }
    }

    return parsed.toString()
  }

  private async mapResponseError(response: Response): Promise<WipError> {
    let detail: unknown
    try {
      const text = await response.text()
      detail = text ? JSON.parse(text) : undefined
    } catch (err) {
      if (isAbort(err)) throw err
      detail = undefined
    }

    const message = this.extractMessage(detail, response.statusText)

    switch (response.status) {
      case 400:
        return new WipValidationError(message, detail, 400)
      case 401:
      case 403:
        return new WipAuthError(message, response.status, detail)
      case 404:
        return new WipNotFoundError(message, detail)
      case 409:
        return new WipConflictError(message, detail)
      case 422:
        return new WipValidationError(message, detail)
      default:
        if (response.status >= 500) {
          return new WipServerError(message, response.status, detail)
        }
        return new WipError(message, response.status, detail)
    }
  }

  private extractMessage(detail: unknown, fallback: string): string {
    if (typeof detail === 'string') return detail
    if (detail && typeof detail === 'object') {
      const d = detail as Record<string, unknown>
      if (typeof d.detail === 'string') return d.detail
      if (typeof d.detail === 'object' && d.detail !== null) {
        const inner = d.detail as Record<string, unknown>
        return String(inner.message || inner.error || JSON.stringify(d.detail))
      }
      if (typeof d.message === 'string') return d.message
      if (typeof d.error === 'string') return d.error
    }
    return fallback
  }
}
