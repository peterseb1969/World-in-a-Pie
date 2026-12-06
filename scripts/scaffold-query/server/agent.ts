import { Client } from '@modelcontextprotocol/sdk/client/index.js'
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js'
import { SSEClientTransport } from '@modelcontextprotocol/sdk/client/sse.js'
import { StreamableHTTPClientTransport } from '@modelcontextprotocol/sdk/client/streamableHttp.js'
import Anthropic from '@anthropic-ai/sdk'
import OpenAI from 'openai'
import { readFileSync, writeFileSync, chmodSync } from 'fs'
import { join, dirname } from 'path'
import { fileURLToPath } from 'url'
import { backoffMs, errorStatus, retryDecision } from './lib/agent-retry.js'
import { runAgentLoop } from './lib/agent-loop.js'
import {
  anthropicProvider, openAICompatibleProvider, probeProvider, PROVIDERS,
  type Message, type Provider, type ProviderName, type ToolSpec,
} from './lib/llm.js'
import {
  candidateSettings, keyFileVar, resolveLlm, settingsProblem, type LlmSettings,
} from './lib/llm-config.js'

const __dirname = dirname(fileURLToPath(import.meta.url))

// Resolve the runtime key from WIP_API_KEY_FILE (the live wip-deploy
// secrets file the MCP config also uses) when no literal WIP_API_KEY is set —
// so a key rotation / target-redeploy is picked up on restart instead of
// stranding a baked, stale .env value.
function readKeyFile(path: string | undefined): string {
  if (!path) return ''
  try {
    return readFileSync(path, 'utf-8').trim()
  } catch {
    return ''
  }
}

// ---------- Configuration ----------

// The connected MCP client, set only once connect + listTools have succeeded, so
// "non-null" means "usable". agentState says why it is null otherwise.
let mcpClient: Client | null = null
let agentState: 'not-configured' | 'connecting' | 'ready' | 'failed' = 'not-configured'
let agentError = ''
let mcpTools: ToolSpec[] = []
let systemPrompt = ''

// Read env vars lazily — module-level reads race with dotenv in ESM
const env = () => ({
  MCP_URL: process.env.MCP_URL || '',
  MCP_TRANSPORT: process.env.MCP_TRANSPORT || '',
  MCP_PYTHON: process.env.MCP_PYTHON || '',
  MCP_CWD: process.env.MCP_CWD || '',
  MCP_MODULE: process.env.MCP_MODULE || 'wip_mcp',
  WIP_NAMESPACE: process.env.WIP_NAMESPACE || '',
  // HTTP/SSE transports need to carry the API key on every
  // request. The MCP SDK's transports don't auto-read process.env — they take
  // explicit requestInit.headers. Without this, the platform's auth middleware
  // 401s the initialize handshake and the agent crashes at startup.
  WIP_API_KEY: process.env.WIP_API_KEY || readKeyFile(process.env.WIP_API_KEY_FILE),
  MAX_TURNS: parseInt(process.env.MAX_TURNS || '15'),
  SESSION_TTL_MS: parseInt(process.env.SESSION_TTL_MINUTES || '30') * 60_000,
})

// ---------- Model configuration ----------
// Which model answers the askBar: provider, endpoint, model and key, resolved
// by lib/llm-config.ts (runtime setting → LLM_SETTINGS_FILE → environment →
// default). process.env is frozen at process start, so the runtime setting is
// what lets an admin change the model in a running app (/settings).
//
// The key is a secret: it is never written to a WIP document or to the
// settings file, and never returned to a caller (only configured/source/
// last-4). With a key file on a SHARED persistent volume, other replicas pick
// up a rotated key on their next resolve (the file is read fresh each call);
// runtime settings are per-process, so declare LLM_SETTINGS_FILE (and the key
// file) on a persistent mount for them to survive a restart.
let runtimeLlm: Partial<LlmSettings> | null = null
const runtimeKeys: Partial<Record<ProviderName, string>> = {}

function readText(path: string): string | null {
  try {
    return readFileSync(path, 'utf-8')
  } catch {
    return null
  }
}

function resolveNow() {
  return resolveLlm(runtimeLlm, runtimeKeys, process.env, readText)
}

// The SDK clients are built here and only here; the loop and the adapters
// (lib/llm.ts) never import them.
function buildProvider(settings: LlmSettings, key: string): Provider {
  if (settings.provider === 'anthropic') {
    return anthropicProvider(
      new Anthropic({ apiKey: key, ...(settings.baseUrl ? { baseURL: settings.baseUrl } : {}) }),
      settings.model,
    )
  }
  // A local endpoint usually takes no key, but the SDK requires one.
  return openAICompatibleProvider(
    new OpenAI({ baseURL: settings.baseUrl, apiKey: key || 'not-needed' }),
    settings.model,
  )
}

// Status for /settings. The key is masked: configured, source, last 4.
export function getLlmStatus() {
  const r = resolveNow()
  return {
    provider: r.settings.provider,
    baseUrl: r.settings.baseUrl || null,
    model: r.settings.model || null,
    sources: r.sources,
    key: { configured: !!r.key, last4: r.key ? r.key.slice(-4) : null },
    problem: r.problem,
    agentReady: mcpClient !== null && !r.problem,
    agentState,
    agentError: agentError || null,
  }
}

export interface LlmChange {
  provider?: string
  baseUrl?: string
  model?: string
  key?: string
  persist?: boolean
}

// Apply a change from /settings: build the candidate from the current
// settings and the change, probe it (one completion with one tool), and only
// then apply it. With persist, the endpoint and model go to LLM_SETTINGS_FILE
// and a new key to the provider's key file (0600), when those are configured.
export async function applyLlmChange(
  change: LlmChange,
): Promise<{ ok: true; status: ReturnType<typeof getLlmStatus>; persisted: string[] } | { ok: false; error: string }> {
  const candidate = candidateSettings(resolveNow().settings, change, process.env)
  const provider = candidate.provider
  if (!PROVIDERS.includes(provider)) {
    return { ok: false, error: `unknown provider '${provider}' — use ${PROVIDERS.join(' or ')}` }
  }
  const key = change.key || resolveLlm({ provider }, runtimeKeys, process.env, readText).key
  const problem = settingsProblem(candidate, key)
  if (problem) return { ok: false, error: problem }

  const probe = await probeProvider(buildProvider(candidate, key))
  if (!probe.ok) return { ok: false, error: `The model did not answer: ${probe.error}` }

  runtimeLlm = candidate
  if (change.key) runtimeKeys[provider] = change.key
  const persisted: string[] = []
  if (change.persist !== false) {
    const settingsFile = process.env.LLM_SETTINGS_FILE
    if (settingsFile) {
      writeFileSync(settingsFile, JSON.stringify(candidate, null, 2) + '\n')
      persisted.push('settings')
    }
    const keyFile = process.env[keyFileVar(provider)]
    if (change.key && keyFile) {
      writeFileSync(keyFile, change.key, { mode: 0o600 })
      // writeFileSync's mode only applies when CREATING the file; chmod so a
      // rotation always lands at 0600 however the file got there.
      chmodSync(keyFile, 0o600)
      persisted.push('key')
    }
  }
  if (!mcpClient) startAgent()
  return { ok: true, status: getLlmStatus(), persisted }
}

// Only expose read/query tools — no create, delete, or admin tools
const ALLOWED_TOOLS = new Set([
  'get_wip_status',
  'describe_data_model',
  'search',
  'search_registry',
  'list_namespaces',
  'get_namespace_stats',
  'list_terminologies',
  'get_terminology',
  'get_terminology_by_value',
  'list_terms',
  'get_term',
  'validate_term_value',
  'get_term_hierarchy',
  'list_templates',
  'get_template',
  'get_template_by_value',
  'get_template_fields',
  'list_documents',
  'get_document',
  'query_documents',
  'query_by_template',
  'get_document_versions',
  'get_file_metadata',
  'list_report_tables',
  'run_report_query',
])

// ---------- Session management ----------

interface Session {
  // Neutral messages (lib/llm.ts), so a session survives a change of provider.
  messages: Message[]
  lastAccess: number
}

const sessions = new Map<string, Session>()

setInterval(() => {
  const now = Date.now()
  for (const [id, session] of sessions) {
    if (now - session.lastAccess > env().SESSION_TTL_MS) {
      sessions.delete(id)
    }
  }
}, 60_000)

// ---------- MCP connection ----------

function createTransport() {
  const e = env()
  if (e.MCP_URL) {
    const url = new URL(e.MCP_URL)

    // Inject the API key into the transport's requestInit
    // headers. The MCP SDK doesn't read process.env on its own. Without this,
    // initialize POSTs to a deployed wip-deploy install hit the platform's
    // ApiKeyMiddleware and 401 — the agent crashes before the askBar can
    // load any tools.
    const headers: Record<string, string> = {}
    if (e.WIP_API_KEY) headers['X-API-Key'] = e.WIP_API_KEY

    if (e.MCP_TRANSPORT === 'sse' || e.MCP_URL.endsWith('/sse')) {
      // SSE has two surfaces — the EventSource for the read stream and the
      // POST endpoint for outbound JSON-RPC. Both need the header.
      return new SSEClientTransport(url, {
        requestInit: { headers },
        eventSourceInit: {
          fetch: (u, init) => fetch(u, {
            ...init,
            headers: { ...(init?.headers as Record<string, string> | undefined), ...headers },
          }),
        },
      })
    }
    // Default to Streamable HTTP for remote URLs
    return new StreamableHTTPClientTransport(url, { requestInit: { headers } })
  }

  // Stdio: spawn local MCP server process
  const pythonPath = e.MCP_PYTHON || 'python'
  const cwd = e.MCP_CWD || process.cwd()
  return new StdioClientTransport({
    command: pythonPath,
    args: ['-m', e.MCP_MODULE],
    cwd,
    env: {
      ...process.env as Record<string, string>,
      WIP_API_KEY: process.env.WIP_API_KEY || 'dev_master_key_for_testing',
      WIP_MCP_MODE: 'readonly',
      PYTHONPATH: join(cwd, 'components/mcp-server/src'),
    },
  })
}

// Connect the askBar agent in the background and keep trying until it works.
// The HTTP server does not wait for this: MCP serves only the askBar, and a
// platform that is still starting (e.g. the MCP server answering 503 while the
// Registry is down during a redeploy) must not keep the app from coming up — an
// exit here would leave a dev container with Vite running and no server, which
// nothing restarts. Transient failures retry with growing delays, indefinitely;
// a rejected key (401/403) stops and is reported. Safe to call more than once.
let agentLoop: Promise<void> | null = null
export function startAgent(): void {
  const problem = resolveNow().problem
  if (problem) {
    agentState = 'not-configured'
    console.warn(`⚠ No model configured (${problem}) — /api/ask unavailable until one is set via /settings`)
    return
  }
  if (agentLoop || mcpClient) return
  agentState = 'connecting'
  agentLoop = (async () => {
    for (let attempt = 0; ; attempt++) {
      try {
        await connectAgent()
        agentState = 'ready'
        agentError = ''
        return
      } catch (err) {
        agentError = (err as Error)?.message || String(err)
        if (retryDecision(err) === 'stop') {
          agentState = 'failed'
          console.error(`✗ MCP connect refused (HTTP ${errorStatus(err)}): ${agentError} — `
            + 'check the WIP API key; /api/ask stays unavailable')
          return
        }
        const delay = backoffMs(attempt)
        console.warn(`⚠ MCP connect attempt ${attempt + 1} failed: ${agentError} — retrying in ${delay / 1000}s`)
        await new Promise((r) => setTimeout(r, delay))
      }
    }
  })().finally(() => { agentLoop = null })
}

// One connection attempt. Builds a fresh transport and client, and publishes
// them (mcpClient, tools, prompt) only after connect and listTools succeed; a
// failed attempt closes its client and throws.
async function connectAgent() {
  const transport = createTransport()
  const client = new Client({ name: 'wip-query-agent', version: '0.1.0' })
  let toolsResult: Awaited<ReturnType<Client['listTools']>>
  try {
    await client.connect(transport)
    toolsResult = await client.listTools()
  } catch (err) {
    await client.close().catch(() => {})
    throw err
  }
  console.log('✓ MCP client connected')

  // Filter tools
  mcpTools = toolsResult.tools
    .filter(t => ALLOWED_TOOLS.has(t.name))
    .map(t => ({
      name: t.name,
      description: t.description || '',
      parameters: (t.inputSchema ?? { type: 'object', properties: {} }) as Record<string, unknown>,
    }))

  // Surface ALLOWED_TOOLS drift loudly. Each MCP-server tool
  // rename invalidates whatever names this scaffold's whitelist pinned;
  // before this warning, scaffolds silently dropped renamed entries and
  // ran with degraded capabilities. The warning makes the next drift
  // discoverable at startup instead of via reduced functionality.
  const requested = ALLOWED_TOOLS.size
  const matched = mcpTools.length
  if (matched < requested) {
    const live = new Set(toolsResult.tools.map(t => t.name))
    const missing = [...ALLOWED_TOOLS].filter(n => !live.has(n))
    console.warn(
      `⚠ ALLOWED_TOOLS drift: ${matched}/${requested} resolved. ` +
      `Dead-letter entries (renamed or removed in MCP server): ${missing.join(', ')}. ` +
      `Update the whitelist or remove these names.`
    )
  }
  console.log(`✓ ${matched} tools available (filtered from ${toolsResult.tools.length})`)

  // Read the query assistant prompt resource for system prompt
  try {
    const resource = await client.readResource({ uri: 'wip://query-assistant-prompt' })
    systemPrompt = (resource.contents[0] as any)?.text || ''
    console.log(`✓ System prompt loaded from wip://query-assistant-prompt (${systemPrompt.length} chars)`)
  } catch {
    console.warn('⚠ Could not read wip://query-assistant-prompt — using fallback')
    systemPrompt = 'You are a helpful query assistant for a WIP data store. Use the available tools to answer questions about the data.'
  }

  // Append app-specific instructions if available
  try {
    const extra = readFileSync(join(__dirname, 'prompts', 'assistant.md'), 'utf-8')
    if (extra.trim()) {
      systemPrompt += '\n\n' + extra
    }
  } catch {
    // No app-specific prompt — that's fine
  }

  // Published last: until here /api/ask still answers "connecting".
  mcpClient = client
}

// ---------- Ask ----------

export async function ask(
  question: string,
  sessionId?: string,
): Promise<{ answer: string; toolCalls: number; sessionId: string }> {
  const llm = resolveNow()
  if (!mcpClient || llm.problem) {
    const why =
      llm.problem ? `the assistant has no model to answer with: ${llm.problem} — set one in Settings`
      : agentState === 'connecting' ? 'the assistant is still connecting to WIP — try again shortly'
      : `the assistant could not connect to WIP: ${agentError}`
    throw Object.assign(new Error(why), { status: 503 })
  }

  const id = sessionId || crypto.randomUUID()
  let session = sessions.get(id)
  if (!session) {
    session = { messages: [], lastAccess: Date.now() }
    sessions.set(id, session)
  }
  session.lastAccess = Date.now()
  session.messages.push({ role: 'user', content: question })

  const e = env()
  const client = mcpClient
  const { answer, toolCalls } = await runAgentLoop({
    provider: buildProvider(llm.settings, llm.key),
    system: systemPrompt,
    tools: mcpTools,
    history: session.messages,
    maxTurns: e.MAX_TURNS,
    async callTool(name, args) {
      // Inject the namespace when one is configured and the tool takes it.
      if (e.WIP_NAMESPACE) {
        const props = (mcpTools.find(t => t.name === name)?.parameters as any)?.properties || {}
        if ('namespace' in args || 'namespace' in props) args.namespace = e.WIP_NAMESPACE
      }
      const result = await client.callTool({ name, arguments: args })
      return {
        content: typeof result.content === 'string' ? result.content : JSON.stringify(result.content),
        isError: result.isError === true,
      }
    },
  })
  return { answer, toolCalls, sessionId: id }
}
