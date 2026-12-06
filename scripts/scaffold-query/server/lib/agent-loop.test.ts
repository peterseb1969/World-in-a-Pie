import { test } from 'node:test'
import assert from 'node:assert/strict'
import { MAX_TURNS_ANSWER, runAgentLoop } from './agent-loop.ts'
import { openAICompatibleProvider } from './llm.ts'
import type { Completion, Message, Provider } from './llm.ts'

// A provider that answers from a script, one completion per turn.
function scripted(...turns: Completion[]): Provider & { seen: Message[][] } {
  const seen: Message[][] = []
  return {
    name: 'openai-compatible',
    model: 'fake',
    seen,
    async complete(req) {
      seen.push(structuredClone(req.messages))
      const next = turns.shift()
      if (!next) throw new Error('no more scripted turns')
      return next
    },
  }
}

const TOOLS = [{ name: 'list_terms', description: 'List terms', parameters: { type: 'object', properties: {} } }]

test('a text answer ends the loop without calling a tool', async () => {
  const provider = scripted({ text: 'There are three.', toolCalls: [] })
  const called: string[] = []
  const history: Message[] = [{ role: 'user', content: 'How many?' }]
  const out = await runAgentLoop({
    provider, system: 's', tools: TOOLS, history, maxTurns: 5,
    callTool: async (name) => { called.push(name); return { content: '', isError: false } },
  })
  assert.deepEqual(out, { answer: 'There are three.', toolCalls: 0 })
  assert.deepEqual(called, [])
  assert.deepEqual(history.at(-1), { role: 'assistant', content: 'There are three.', toolCalls: [] })
})

test('a tool call is run and its result fed back before the answer', async () => {
  const provider = scripted(
    { text: '', toolCalls: [{ id: 'c1', name: 'list_terms', args: { terminology: 'COLOR' } }] },
    { text: 'red, green', toolCalls: [] },
  )
  const calls: unknown[] = []
  const history: Message[] = [{ role: 'user', content: 'Which colors?' }]
  const out = await runAgentLoop({
    provider, system: 's', tools: TOOLS, history, maxTurns: 5,
    callTool: async (name, args) => { calls.push([name, args]); return { content: '["red","green"]', isError: false } },
  })
  assert.deepEqual(out, { answer: 'red, green', toolCalls: 1 })
  assert.deepEqual(calls, [['list_terms', { terminology: 'COLOR' }]])
  // The second turn saw the tool result.
  assert.deepEqual(provider.seen[1]!.at(-1), {
    role: 'tool', toolCallId: 'c1', name: 'list_terms', content: '["red","green"]', isError: false,
  })
})

test('arguments that are not a JSON object are reported to the model, not run', async () => {
  const provider = scripted(
    { text: '', toolCalls: [{ id: 'c1', name: 'list_terms', args: null, rawArgs: '{"terminology": COLOR' }] },
    { text: 'sorry', toolCalls: [] },
  )
  let called = false
  const history: Message[] = [{ role: 'user', content: 'q' }]
  await runAgentLoop({
    provider, system: 's', tools: TOOLS, history, maxTurns: 5,
    callTool: async () => { called = true; return { content: '', isError: false } },
  })
  assert.equal(called, false)
  const result = provider.seen[1]!.at(-1) as Extract<Message, { role: 'tool' }>
  assert.equal(result.isError, true)
  assert.match(result.content, /not a JSON object/)
})

test('a failing tool is an error result, and the loop goes on', async () => {
  const provider = scripted(
    { text: '', toolCalls: [{ id: 'c1', name: 'list_terms', args: {} }] },
    { text: 'could not list', toolCalls: [] },
  )
  const out = await runAgentLoop({
    provider, system: 's', tools: TOOLS, history: [{ role: 'user', content: 'q' }], maxTurns: 5,
    callTool: async () => { throw new Error('MCP down') },
  })
  assert.equal(out.answer, 'could not list')
  const result = provider.seen[1]!.at(-1) as Extract<Message, { role: 'tool' }>
  assert.deepEqual([result.isError, result.content], [true, 'Tool error: MCP down'])
})

test('a model that keeps calling tools stops at maxTurns', async () => {
  const always: Completion = { text: '', toolCalls: [{ id: 'c', name: 'list_terms', args: {} }] }
  const provider = scripted(always, always, always)
  const out = await runAgentLoop({
    provider, system: 's', tools: TOOLS, history: [{ role: 'user', content: 'q' }], maxTurns: 3,
    callTool: async () => ({ content: '[]', isError: false }),
  })
  assert.deepEqual(out, { answer: MAX_TURNS_ANSWER, toolCalls: 3 })
})

test('an endpoint that refuses tool calls fails the question with a clear error', async () => {
  const client = {
    chat: { completions: { async create() {
      throw Object.assign(new Error('400 tools are not supported by this model'), { status: 400 })
    } } },
  }
  await assert.rejects(
    runAgentLoop({
      provider: openAICompatibleProvider(client, 'm'), system: 's', tools: TOOLS,
      history: [{ role: 'user', content: 'q' }], maxTurns: 5,
      callTool: async () => ({ content: '', isError: false }),
    }),
    (err: any) => err.status === 502 && /supports tool calling/.test(err.message),
  )
})
