// Which model the askBar uses: provider, endpoint, model and key.
//
// Each value resolves in this order: a value set at runtime on /settings, then
// the settings file (LLM_SETTINGS_FILE, JSON — provider, baseUrl, model; the
// key is never written there), then the environment, then a default.
//
// - provider: LLM_PROVIDER, `anthropic` (default) or `openai-compatible`.
// - baseUrl:  LLM_BASE_URL. Required for openai-compatible; for anthropic it
//             is optional (the SDK's own endpoint otherwise).
// - model:    LLM_MODEL; for anthropic also CLAUDE_MODEL, then claude-haiku-4-5.
//             Required for openai-compatible (no default: a local model name
//             is the operator's to give).
// - key:      per provider. anthropic: ANTHROPIC_API_KEY_FILE, then
//             ANTHROPIC_API_KEY. openai-compatible: LLM_API_KEY_FILE, then
//             LLM_API_KEY, optional (a local endpoint usually takes none).
//             A key file is read fresh on every resolve, so a key rotated in a
//             shared file reaches every replica.
//
// Pure: the environment and the file reader are passed in.

import { PROVIDERS } from './llm.ts'
import type { ProviderName } from './llm.ts'

export interface LlmSettings {
  provider: ProviderName
  baseUrl: string
  model: string
}

export type Source = 'override' | 'file' | 'env' | 'default'

export interface ResolvedLlm {
  settings: LlmSettings
  sources: { provider: Source; baseUrl: Source; model: Source; key: Exclude<Source, 'default'> | 'none' }
  key: string
  // Why the configuration cannot be used, or null when it can.
  problem: string | null
}

export const DEFAULT_ANTHROPIC_MODEL = 'claude-haiku-4-5'

type Env = Record<string, string | undefined>
type ReadFile = (path: string) => string | null

export function readSettingsFile(env: Env, read: ReadFile): Partial<LlmSettings> | null {
  const path = env.LLM_SETTINGS_FILE
  const text = path ? read(path) : null
  if (!text) return null
  try {
    const raw = JSON.parse(text)
    if (!raw || typeof raw !== 'object') return null
    const out: Partial<LlmSettings> = {}
    if (typeof raw.provider === 'string') out.provider = raw.provider as ProviderName
    if (typeof raw.baseUrl === 'string') out.baseUrl = raw.baseUrl
    if (typeof raw.model === 'string') out.model = raw.model
    return out
  } catch {
    return null
  }
}

export function keyFileVar(provider: ProviderName): string {
  return provider === 'anthropic' ? 'ANTHROPIC_API_KEY_FILE' : 'LLM_API_KEY_FILE'
}

function keyEnvVar(provider: ProviderName): string {
  return provider === 'anthropic' ? 'ANTHROPIC_API_KEY' : 'LLM_API_KEY'
}

function pick<T>(
  override: T | undefined, file: T | undefined, envValue: T | undefined,
): [T | undefined, Source] {
  if (override !== undefined) return [override, 'override']
  if (file !== undefined) return [file, 'file']
  if (envValue !== undefined && envValue !== '') return [envValue, 'env']
  return [undefined, 'default']
}

export function resolveLlm(
  runtime: Partial<LlmSettings> | null,
  runtimeKeys: Partial<Record<ProviderName, string>>,
  env: Env,
  read: ReadFile,
): ResolvedLlm {
  const file = readSettingsFile(env, read)
  const [providerValue, providerSource] = pick(runtime?.provider, file?.provider, env.LLM_PROVIDER as ProviderName | undefined)
  const provider = (providerValue ?? 'anthropic') as ProviderName
  const [baseUrlValue, baseUrlSource] = pick(runtime?.baseUrl, file?.baseUrl, env.LLM_BASE_URL)
  let [modelValue, modelSource] = pick(runtime?.model, file?.model, env.LLM_MODEL)
  if (modelValue === undefined && provider === 'anthropic') {
    modelValue = env.CLAUDE_MODEL || DEFAULT_ANTHROPIC_MODEL
    modelSource = env.CLAUDE_MODEL ? 'env' : 'default'
  }

  let key = runtimeKeys[provider] ?? ''
  let keySource: ResolvedLlm['sources']['key'] = key ? 'override' : 'none'
  if (!key) {
    const keyPath = env[keyFileVar(provider)]
    const fromFile = keyPath ? (read(keyPath) ?? '').trim() : ''
    if (fromFile) { key = fromFile; keySource = 'file' }
    else if (env[keyEnvVar(provider)]) { key = env[keyEnvVar(provider)]!; keySource = 'env' }
  }

  const settings: LlmSettings = { provider, baseUrl: baseUrlValue ?? '', model: modelValue ?? '' }
  return {
    settings,
    sources: { provider: providerSource, baseUrl: baseUrlSource, model: modelSource, key: keySource },
    key,
    problem: settingsProblem(settings, key),
  }
}

export function settingsProblem(s: LlmSettings, key: string): string | null {
  if (!PROVIDERS.includes(s.provider)) {
    return `unknown LLM provider '${s.provider}' — use ${PROVIDERS.join(' or ')}`
  }
  if (s.provider === 'anthropic') {
    return key ? null : 'no Anthropic key is set'
  }
  if (!s.baseUrl) return 'no endpoint (base URL) is set for the openai-compatible provider'
  if (!s.model) return 'no model is set for the openai-compatible provider'
  return null
}

// The settings a /settings change asks for, from the current ones. A field the
// change leaves out keeps its current value, except across a change of
// provider: then endpoint and model start empty, because the current ones
// belong to the other provider (an oMLX model name means nothing to
// Anthropic). Anthropic without a model takes CLAUDE_MODEL or its default.
export function candidateSettings(
  current: LlmSettings,
  change: { provider?: string; baseUrl?: string; model?: string },
  env: Env,
): LlmSettings {
  const provider = (change.provider || current.provider) as ProviderName
  const switching = provider !== current.provider
  const baseUrl = change.baseUrl ?? (switching ? '' : current.baseUrl)
  let model = change.model ?? (switching ? '' : current.model)
  if (!model && provider === 'anthropic') model = env.CLAUDE_MODEL || DEFAULT_ANTHROPIC_MODEL
  return { provider, baseUrl, model }
}
