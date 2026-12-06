import { test } from 'node:test'
import assert from 'node:assert/strict'
import { candidateSettings, DEFAULT_ANTHROPIC_MODEL, resolveLlm } from './llm-config.ts'

const files = (contents: Record<string, string>) => (path: string) => contents[path] ?? null
const none = files({})

test('nothing set: anthropic with its default model, no key, and says so', () => {
  const r = resolveLlm(null, {}, {}, none)
  assert.deepEqual(r.settings, { provider: 'anthropic', baseUrl: '', model: DEFAULT_ANTHROPIC_MODEL })
  assert.deepEqual(r.sources, { provider: 'default', baseUrl: 'default', model: 'default', key: 'none' })
  assert.equal(r.problem, 'no Anthropic key is set')
})

test('an existing deploy keeps working: ANTHROPIC_API_KEY and CLAUDE_MODEL', () => {
  const r = resolveLlm(null, {}, { ANTHROPIC_API_KEY: 'sk-ant-1', CLAUDE_MODEL: 'claude-x' }, none)
  assert.deepEqual([r.settings.model, r.sources.model, r.key, r.sources.key, r.problem],
    ['claude-x', 'env', 'sk-ant-1', 'env', null])
})

test('the key file wins over the literal, and is read fresh', () => {
  const env = { ANTHROPIC_API_KEY: 'sk-env', ANTHROPIC_API_KEY_FILE: '/k' }
  assert.equal(resolveLlm(null, {}, env, files({ '/k': 'sk-file\n' })).key, 'sk-file')
  assert.equal(resolveLlm(null, {}, env, files({ '/k': '' })).key, 'sk-env')
})

test('openai-compatible from the environment, key optional', () => {
  const env = { LLM_PROVIDER: 'openai-compatible', LLM_BASE_URL: 'http://host.containers.internal:8092/v1', LLM_MODEL: 'qwen' }
  const r = resolveLlm(null, {}, env, none)
  assert.deepEqual(r.settings, { provider: 'openai-compatible', baseUrl: env.LLM_BASE_URL, model: 'qwen' })
  assert.deepEqual([r.key, r.sources.key, r.problem], ['', 'none', null])
  // The Anthropic key is not the openai-compatible provider's key.
  assert.equal(resolveLlm(null, {}, { ...env, ANTHROPIC_API_KEY: 'sk-ant' }, none).key, '')
  assert.equal(resolveLlm(null, {}, { ...env, LLM_API_KEY: 'k' }, none).key, 'k')
})

test('openai-compatible needs an endpoint and a model; there is no local default', () => {
  assert.match(resolveLlm(null, {}, { LLM_PROVIDER: 'openai-compatible', LLM_MODEL: 'm' }, none).problem!, /base URL/)
  assert.match(resolveLlm(null, {}, { LLM_PROVIDER: 'openai-compatible', LLM_BASE_URL: 'http://x/v1' }, none).problem!, /model/)
})

test('runtime beats the settings file, which beats the environment', () => {
  const env = { LLM_PROVIDER: 'anthropic', LLM_MODEL: 'env-model', LLM_SETTINGS_FILE: '/s.json' }
  const file = files({ '/s.json': JSON.stringify({ provider: 'openai-compatible', baseUrl: 'http://file/v1', model: 'file-model' }) })
  const fromFile = resolveLlm(null, {}, env, file)
  assert.deepEqual(fromFile.settings, { provider: 'openai-compatible', baseUrl: 'http://file/v1', model: 'file-model' })
  assert.deepEqual([fromFile.sources.provider, fromFile.sources.model], ['file', 'file'])
  const fromRuntime = resolveLlm({ model: 'live' }, {}, env, file)
  assert.deepEqual([fromRuntime.settings.model, fromRuntime.sources.model, fromRuntime.settings.baseUrl],
    ['live', 'override', 'http://file/v1'])
})

test('a runtime key belongs to its provider', () => {
  const keys = { 'openai-compatible': 'local-key' }
  assert.equal(resolveLlm({ provider: 'openai-compatible', baseUrl: 'u', model: 'm' }, keys, {}, none).key, 'local-key')
  assert.equal(resolveLlm({ provider: 'anthropic' }, keys, {}, none).key, '')
})

test('an unknown provider is a problem, not a silent fallback', () => {
  assert.match(resolveLlm(null, {}, { LLM_PROVIDER: 'openai' }, none).problem!, /unknown LLM provider 'openai'/)
})

test('an unreadable settings file is ignored', () => {
  const r = resolveLlm(null, {}, { LLM_SETTINGS_FILE: '/s.json', LLM_MODEL: 'm' }, files({ '/s.json': '{oops' }))
  assert.deepEqual([r.settings.model, r.sources.model], ['m', 'env'])
})

test('a change of provider does not carry the other provider\'s endpoint or model', () => {
  const local = { provider: 'openai-compatible' as const, baseUrl: 'http://h:8092/v1', model: 'qwen' }
  // LLM_MODEL names the local model; it must not reach Anthropic.
  const env = { LLM_MODEL: 'qwen', CLAUDE_MODEL: undefined }
  assert.deepEqual(candidateSettings(local, { provider: 'anthropic' }, env),
    { provider: 'anthropic', baseUrl: '', model: DEFAULT_ANTHROPIC_MODEL })
  assert.equal(candidateSettings(local, { provider: 'anthropic' }, { CLAUDE_MODEL: 'claude-x' }).model, 'claude-x')
  const anthropic = { provider: 'anthropic' as const, baseUrl: '', model: 'claude-x' }
  assert.deepEqual(candidateSettings(anthropic, { provider: 'openai-compatible' }, {}),
    { provider: 'openai-compatible', baseUrl: '', model: '' })
})

test('a change within a provider keeps what it leaves out', () => {
  const local = { provider: 'openai-compatible' as const, baseUrl: 'http://h:8092/v1', model: 'qwen' }
  assert.deepEqual(candidateSettings(local, { model: 'mimo' }, {}), { ...local, model: 'mimo' })
  // An emptied model field is empty, not "keep".
  assert.equal(candidateSettings(local, { model: '' }, {}).model, '')
})

