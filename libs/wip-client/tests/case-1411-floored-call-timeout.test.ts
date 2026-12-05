import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { createWipClient } from '../src/client'
import type { WipClient } from '../src/client'
import { FetchTransport } from '../src/http'
import { WipNetworkError } from '../src/errors'

// A floor (minTimeout) is the per-attempt budget of a call the server may run
// long. The server does not stop a scan or an export because the client stopped
// waiting, so retrying an attempt that never answered ran the same work again:
// three full exports for one slow table, three store scans for one integrity
// check. Therefore an attempt that ends without an answer — a timeout, or a
// connection that broke mid-call — is final. A 502/503/504, where nothing ran,
// still starts another attempt on a GET, and that attempt gets a timer of its own.

// Every method that carries a floor, keyed by the file and method it is defined
// in, with the budget it asks for. The last describe pins this list against the
// sources: a new floor belongs here too.
const FLOORED: [string, string, (c: WipClient) => Promise<unknown>, number][] = [
  ['reporting-sync.ts:runQuery', 'the server default of 30 s plus grace', (c) => c.reporting.runQuery('SELECT 1'), 40_000],
  ['reporting-sync.ts:readViewRows', 'the server default of 30 s plus grace', (c) => c.reporting.readViewRows('ns', 'v'), 40_000],
  ['reporting-sync.ts:exportTableCsv', 'the server default of 120 s plus grace', (c) => c.reporting.exportTableCsv('doc_t', 'ns'), 130_000],
  ['reporting-sync.ts:exportQueryCsv', 'the server default of 120 s plus grace', (c) => c.reporting.exportQueryCsv('SELECT 1'), 130_000],
  ['reporting-sync.ts:getIntegrityCheck', 'a full scan: 1800 s plus grace', (c) => c.reporting.getIntegrityCheck(), 1_810_000],
  ['reporting-sync.ts:getIntegrityCheck', 'document_limit 1000: the 120 s minimum plus grace', (c) => c.reporting.getIntegrityCheck({ document_limit: 1000 }), 130_000],
]

const newClient = () => createWipClient({
  baseUrl: 'http://localhost', auth: { type: 'api-key', key: 'k' },
})

// fetch that never answers: only the client's own timeout ends the attempt.
function stubNeverAnswering(onCall?: () => void): void {
  vi.stubGlobal('fetch', vi.fn((_url: string, init: RequestInit) => {
    onCall?.()
    return new Promise<Response>((_resolve, reject) => {
      init.signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')))
    })
  }))
}

/** Runs a call under fake timers and reports how it ended: `waited` is the time
 * from the request to its settling, so a value of `floor` means one attempt. */
async function settle(call: Promise<unknown>, waitMs: number): Promise<{ value: unknown, error: unknown, waited: number }> {
  const start = Date.now()
  let value: unknown
  let error: unknown
  let waited = -1
  const done = call.then(
    (v) => { value = v; waited = Date.now() - start },
    (e) => { error = e; waited = Date.now() - start },
  )
  await vi.advanceTimersByTimeAsync(waitMs)
  await done
  return { value, error, waited }
}

describe('a timed-out attempt on a floor-carrying call is not retried', () => {
  let calls: number

  beforeEach(() => {
    vi.useFakeTimers()
    calls = 0
    stubNeverAnswering(() => { calls += 1 })
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it.each(FLOORED)('%s (%s) sends one request and gives up with its floor', async (_m, _label, call, floorMs) => {
    // enough for three attempts at the floor: under a retrying client the
    // assertions below name the extra rounds instead of the call hanging.
    const { error, waited } = await settle(call(newClient()), floorMs * 3 + 60_000)
    expect(error).toBeInstanceOf(WipNetworkError)
    expect(error).toHaveProperty('message', `Request timed out after ${floorMs}ms`)
    expect(calls).toBe(1)
    // The one attempt got the whole budget, and the call ended with it instead
    // of starting a second round of the same server-side work.
    expect(waited).toBe(floorMs)
  })

  it('a call with no floor keeps the retry policy: three attempts at the client timeout', async () => {
    const { error, waited } = await settle(newClient().reporting.getSyncStatus(), 100_000)
    expect(error).toBeInstanceOf(WipNetworkError)
    expect(calls).toBe(3)
    expect(waited).toBe(30_000 + 500 + 30_000 + 1_000 + 30_000)
  })
})

// A connection can break mid-call without the timer firing — a proxy reload, a
// replaced container. That surfaces as a plain error (undici's "fetch failed", a
// reset), not an AbortError, so the timeout branch above does not catch it. The
// server does not learn the client left, so a floored call must not re-issue it
// either: the same rule as a timeout, reached by the other kind of failure.
describe('a broken connection on a floor-carrying call is not retried either', () => {
  let calls: number

  beforeEach(() => {
    vi.useFakeTimers()
    calls = 0
    vi.stubGlobal('fetch', vi.fn(() => {
      calls += 1
      return Promise.reject(new TypeError('fetch failed'))
    }))
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it.each(FLOORED)('%s (%s) gives up after one attempt', async (_m, _label, call) => {
    const { error } = await settle(call(newClient()), 60_000)
    expect(error).toBeInstanceOf(WipNetworkError)
    expect(error).toHaveProperty('message', 'fetch failed')
    expect(calls).toBe(1)
  })

  it('the same failure on a call with no floor keeps the retry policy: three attempts', async () => {
    const { error } = await settle(newClient().reporting.getSyncStatus(), 60_000)
    expect(error).toBeInstanceOf(WipNetworkError)
    expect(error).toHaveProperty('message', 'fetch failed')
    expect(calls).toBe(3)
  })
})

// A floor rules out an attempt that never answered; a status that clears is not
// ruled out. Only the two GETs among the floored methods can reach a status
// retry — `exportTableCsv` and `getIntegrityCheck`, since a POST is never retried
// on a status — so the FLOORED rows above guard the no-answer rule alone.
describe('a floor rules out an attempt that never answered', () => {
  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('a floored GET still retries the statuses that clear', async () => {
    vi.useFakeTimers()
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(new Response('{"detail":"gateway"}', { status: 503 }))
      .mockResolvedValueOnce(new Response('{"detail":"gateway"}', { status: 504 }))
      .mockResolvedValueOnce(new Response('a,b\n1,2\n', { status: 200 }))
    vi.stubGlobal('fetch', fetchMock)
    const { value, error } = await settle(newClient().reporting.exportTableCsv('doc_t', 'ns'), 5_000)
    expect(error).toBeUndefined()
    expect(value).toBeInstanceOf(Blob)
    expect(fetchMock).toHaveBeenCalledTimes(3)
  })

  it('a retry config cannot add attempts to a floored call', async () => {
    vi.useFakeTimers()
    stubNeverAnswering()
    const client = createWipClient({
      baseUrl: 'http://localhost', auth: { type: 'api-key', key: 'k' },
      retry: { maxRetries: 5, baseDelayMs: 100, maxDelayMs: 200 },
    })
    const { error } = await settle(client.reporting.getIntegrityCheck(), 6 * 1_810_000 + 60_000)
    expect(error).toHaveProperty('message', 'Request timed out after 1810000ms')
    expect(vi.mocked(fetch)).toHaveBeenCalledTimes(1)
  })
})

describe('the transport rule in isolation', () => {
  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('a floored GET makes one attempt; the same call without a floor retries twice', async () => {
    vi.useFakeTimers()
    stubNeverAnswering()
    const transport = new FetchTransport({
      baseUrl: 'http://localhost', timeout: 1_000, retry: { maxRetries: 2, baseDelayMs: 10 },
    })
    const floored = await settle(transport.request('GET', '/api/x', { minTimeout: 60_000 }), 200_000)
    expect(floored.error).toBeInstanceOf(WipNetworkError)
    expect(vi.mocked(fetch)).toHaveBeenCalledTimes(1)

    vi.mocked(fetch).mockClear()
    const plain = await settle(transport.request('GET', '/api/x'), 10_000)
    expect(plain.error).toBeInstanceOf(WipNetworkError)
    expect(vi.mocked(fetch)).toHaveBeenCalledTimes(3)
  })
})

// The rule covers every floor-carrying method, so the list above has to be that
// set. This reads the sources instead of trusting a hand-kept list (the way
// path-segments.test.ts checks path encoding), and runs both ways: a floor the
// sources pass but the list does not name, and a listed method no source passes
// a floor for.
describe('the enumerated methods are exactly the floor-carrying ones', () => {
  it('every floor a service passes belongs to an enumerated method', async () => {
    const { readdirSync, readFileSync } = await import('node:fs')
    const { join } = await import('node:path')
    const dir = join(__dirname, '../src/services')
    // BaseService's helpers and the position of each one's minTimeout parameter.
    // The floor is recognized by that position, not by the name written there, so
    // a call that passes it through a helper or a variable is found too.
    const floorPosition: Record<string, number> = { get: 3, getBlob: 3, post: 4, postBlob: 4 }
    const baseCall = /this\.(getBlob|get|postBlob|post)\s*(?=[<(])/g
    const everyCall = /this\.(getBlob|get|postBlob|post)\b/g
    const enumerated = new Set(FLOORED.map(([key]) => key))
    const offenders: string[] = []
    const found = new Set<string>()
    for (const file of readdirSync(dir).filter((f) => f.endsWith('.ts'))) {
      const src = readFileSync(join(dir, file), 'utf8')
      const lines = src.split('\n')
      let parsed = 0
      for (const m of src.matchAll(baseCall)) {
        const open = callArgumentsAt(src, m.index + m[0].length)
        if (open < 0) continue
        parsed += 1
        const args = splitArguments(src, open)
        if (!args || args.length < floorPosition[m[1]]) continue
        const floor = args[floorPosition[m[1]] - 1].trim()
        if (floor === '' || floor === 'undefined') continue
        const line = src.slice(0, m.index).split('\n').length - 1
        const owner = enclosingMethod(lines, line)
        if (!owner || !enumerated.has(`${file}:${owner}`)) {
          offenders.push(`${file}:${line + 1} ${owner ? `${file}:${owner}` : '(no enclosing method)'}`)
        } else {
          found.add(`${file}:${owner}`)
        }
      }
      // A call the scan skips is a floor the gate never sees, so the parsed
      // count must equal every plain occurrence of a helper call in the file.
      const plain = src.match(everyCall)?.length ?? 0
      if (parsed !== plain) offenders.push(`${file}: the scan parsed ${parsed} of ${plain} helper calls`)
    }
    expect(offenders).toEqual([])
    expect([...found].sort()).toEqual([...enumerated].sort())
    expect(enumerated.size).toBe(5)
  })

  it('the floor option is plumbed only through the transport and BaseService', async () => {
    const { readdirSync, readFileSync } = await import('node:fs')
    const { join } = await import('node:path')
    const here = join(__dirname, '../src')
    const carriers: string[] = []
    const walk = (dir: string): void => {
      for (const entry of readdirSync(dir, { withFileTypes: true })) {
        const path = join(dir, entry.name)
        if (entry.isDirectory()) walk(path)
        else if (entry.name.endsWith('.ts') && /minTimeout/.test(readFileSync(path, 'utf8'))) {
          carriers.push(path.slice(here.length + 1))
        }
      }
    }
    walk(here)
    expect(carriers.sort()).toEqual(['http.ts', join('services', 'base.ts')])
  })
})

/** The index of the '(' that opens a call's arguments, or -1 when none follows.
 * `at` is the character right after `this.<helper>`. A type argument list may
 * sit before the '(', and it nests (`post<{ results: Array<…> }>`), so it is
 * skipped by counting `<` and `>`; an arrow's `=>` opens no level. */
function callArgumentsAt(src: string, at: number): number {
  let i = at
  while (i < src.length && /\s/.test(src[i])) i += 1
  if (src[i] === '(') return i
  if (src[i] !== '<') return -1
  let depth = 0
  for (; i < src.length; i++) {
    const c = src[i]
    if (c === '=' && src[i + 1] === '>') { i += 1; continue }
    if (c === '<') depth += 1
    else if (c === '>') {
      depth -= 1
      if (depth === 0) break
    }
  }
  i += 1
  while (i < src.length && /\s/.test(src[i])) i += 1
  return src[i] === '(' ? i : -1
}

/** The text between the '(' at `open` and its match, without the parens. */
function argumentText(src: string, open: number): string | undefined {
  let depth = 0
  for (let i = open; i < src.length; i++) {
    const c = src[i]
    if (c === '(' || c === '[' || c === '{') depth += 1
    else if (c === ')' || c === ']' || c === '}') {
      depth -= 1
      if (depth === 0) return src.slice(open + 1, i)
    }
  }
  return undefined
}

/** The call's arguments, split at top level: a comma inside brackets, braces or
 * a string does not separate, so item N is what the helper's Nth parameter
 * receives. */
function splitArguments(src: string, open: number): string[] | undefined {
  const text = argumentText(src, open)
  if (text === undefined) return undefined
  const args: string[] = []
  let depth = 0
  let quote = ''
  let start = 0
  for (let i = 0; i < text.length; i++) {
    const c = text[i]
    if (quote) {
      if (c === '\\') i += 1
      else if (c === quote) quote = ''
      continue
    }
    if (c === '"' || c === "'" || c === '`') quote = c
    else if (c === '(' || c === '[' || c === '{') depth += 1
    else if (c === ')' || c === ']' || c === '}') depth -= 1
    else if (c === ',' && depth === 0) {
      args.push(text.slice(start, i))
      start = i + 1
    }
  }
  args.push(text.slice(start))
  return args
}

function enclosingMethod(lines: string[], at: number): string | undefined {
  for (let i = at; i >= 0; i--) {
    const m = /^ {2}(?:async )?([A-Za-z0-9_]+)\s*(?:<[^>]*>)?\s*\(/.exec(lines[i])
    if (m) return m[1]
  }
  return undefined
}
