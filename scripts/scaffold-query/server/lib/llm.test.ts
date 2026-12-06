import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  anthropicProvider, openAICompatibleProvider, parseToolArguments, probeProvider, PROBE_TOOL,
} from './llm.ts'
import type { Message } from './llm.ts'

function recorder(answer: unknown) {
  const sent: any[] = []
  return { sent, create: async (params: any) => { sent.push(params); return answer } }
}

const TOOLS = [
  { name: 'a', description: 'A', parameters: { type: 'object', properties: {} } },
  { name: 'b', description: 'B', parameters: { type: 'object', properties: { x: { type: 'string' } } } },
]

const HISTORY: Message[] = [
  { role: 'user', content: 'q' },
  { role: 'assistant', content: 'checking', toolCalls: [
    { id: 't1', name: 'a', args: {} },
    { id: 't2', name: 'b', args: { x: '1' }, rawArgs: '{"x": "1"}' },
  ] },
  { role: 'tool', toolCallId: 't1', name: 'a', content: 'ra', isError: false },
  { role: 'tool', toolCallId: 't2', name: 'b', content: 'rb', isError: true },
]

// ---------- Anthropic ----------

test('anthropic: tools, system and history in the Messages API shape', async () => {
  const r = recorder({ stop_reason: 'end_turn', content: [{ type: 'text', text: 'done' }] })
  const out = await anthropicProvider({ messages: r }, 'claude-x').complete({ system: 'sys', messages: HISTORY, tools: TOOLS })
  assert.deepEqual(out, { text: 'done', toolCalls: [] })
  const p = r.sent[0]
  assert.equal(p.model, 'claude-x')
  assert.deepEqual(p.system, [{ type: 'text', text: 'sys', cache_control: { type: 'ephemeral' } }])
  assert.deepEqual(p.tools.map((t: any) => [t.name, t.input_schema === TOOLS.find((x) => x.name === t.name)!.parameters, 'cache_control' in t]),
    [['a', true, false], ['b', true, true]])
  // The two tool results travel in one user turn, after the assistant's tool_use blocks.
  assert.deepEqual(p.messages.map((m: any) => m.role), ['user', 'assistant', 'user'])
  assert.deepEqual(p.messages[1].content.map((b: any) => b.type), ['text', 'tool_use', 'tool_use'])
  assert.deepEqual(p.messages[2].content, [
    { type: 'tool_result', tool_use_id: 't1', content: 'ra', is_error: false },
    { type: 'tool_result', tool_use_id: 't2', content: 'rb', is_error: true },
  ])
})

test('anthropic: tool_use blocks become tool calls only when the turn stops for them', async () => {
  const blocks = [{ type: 'text', text: 'let me look' }, { type: 'tool_use', id: 'u1', name: 'a', input: { k: 1 } }]
  const asTool = await anthropicProvider({ messages: recorder({ stop_reason: 'tool_use', content: blocks }) }, 'm')
    .complete({ system: '', messages: [], tools: [] })
  assert.deepEqual(asTool, { text: 'let me look', toolCalls: [{ id: 'u1', name: 'a', args: { k: 1 } }] })
  const ended = await anthropicProvider({ messages: recorder({ stop_reason: 'end_turn', content: blocks }) }, 'm')
    .complete({ system: '', messages: [], tools: [] })
  assert.deepEqual(ended.toolCalls, [])
})

// ---------- OpenAI-compatible ----------

test('openai-compatible: system first, function tools, history with tool_calls and tool messages', async () => {
  const r = recorder({ choices: [{ message: { content: 'done' } }] })
  const out = await openAICompatibleProvider({ chat: { completions: r } }, 'qwen').complete({ system: 'sys', messages: HISTORY, tools: TOOLS })
  assert.deepEqual(out, { text: 'done', toolCalls: [] })
  const p = r.sent[0]
  assert.equal(p.model, 'qwen')
  assert.deepEqual(p.tools[1], { type: 'function', function: { name: 'b', description: 'B', parameters: TOOLS[1]!.parameters } })
  assert.deepEqual(p.messages.map((m: any) => m.role), ['system', 'user', 'assistant', 'tool', 'tool'])
  // The model's own argument text is sent back as it was.
  assert.deepEqual(p.messages[2].tool_calls.map((c: any) => c.function.arguments), ['{}', '{"x": "1"}'])
  assert.deepEqual(p.messages[4], { role: 'tool', tool_call_id: 't2', content: 'rb' })
})

test('openai-compatible: tool calls are parsed, unparseable arguments kept as null with the raw text', async () => {
  const message = {
    content: null,
    reasoning_content: 'thinking',
    tool_calls: [
      { id: 'c1', type: 'function', function: { name: 'a', arguments: '{"n": 2}' } },
      { id: 'c2', type: 'function', function: { name: 'b', arguments: '{"n": ' } },
      { id: 'c3', type: 'custom', custom: { name: 'z' } },
    ],
  }
  const out = await openAICompatibleProvider({ chat: { completions: recorder({ choices: [{ message }] }) } }, 'm')
    .complete({ system: '', messages: [], tools: TOOLS })
  assert.deepEqual(out, {
    text: '',
    toolCalls: [
      { id: 'c1', name: 'a', args: { n: 2 }, rawArgs: '{"n": 2}' },
      { id: 'c2', name: 'b', args: null, rawArgs: '{"n": ' },
    ],
  })
})

test('openai-compatible: no tools key when there are no tools', async () => {
  const r = recorder({ choices: [{ message: { content: 'x' } }] })
  await openAICompatibleProvider({ chat: { completions: r } }, 'm').complete({ system: '', messages: [], tools: [] })
  assert.equal('tools' in r.sent[0], false)
})

test('openai-compatible: an empty answer is an error, not an empty reply', async () => {
  await assert.rejects(
    openAICompatibleProvider({ chat: { completions: recorder({ choices: [] }) } }, 'm').complete({ system: '', messages: [], tools: [] }),
    (err: any) => err.status === 502 && /no completion/.test(err.message),
  )
})

test('openai-compatible: a rejected key is passed through, not read as missing tool support', async () => {
  const client = { chat: { completions: { async create() {
    throw Object.assign(new Error('401 invalid api key for function access'), { status: 401 })
  } } } }
  await assert.rejects(
    openAICompatibleProvider(client, 'm').complete({ system: '', messages: [], tools: TOOLS }),
    (err: any) => err.status === 401,
  )
})

test('tool arguments: empty is no arguments, a non-object is unparseable', () => {
  assert.deepEqual(parseToolArguments(''), {})
  assert.deepEqual(parseToolArguments(undefined), {})
  assert.deepEqual(parseToolArguments('{"a":1}'), { a: 1 })
  assert.equal(parseToolArguments('[1]'), null)
  assert.equal(parseToolArguments('not json'), null)
})

// ---------- Probe ----------

test('the probe sends one tool and reports a refusal', async () => {
  const r = recorder({ choices: [{ message: { content: 'OK' } }] })
  assert.deepEqual(await probeProvider(openAICompatibleProvider({ chat: { completions: r } }, 'm')), { ok: true })
  assert.deepEqual(r.sent[0].tools.map((t: any) => t.function.name), [PROBE_TOOL.name])

  const refusing = { chat: { completions: { async create() {
    throw Object.assign(new Error('tool_choice is not supported'), { status: 400 })
  } } } }
  const out = await probeProvider(openAICompatibleProvider(refusing, 'm'))
  assert.equal(out.ok, false)
  assert.match(out.error!, /supports tool calling/)
})
