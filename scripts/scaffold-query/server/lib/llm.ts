// The askBar's model, behind one small interface.
//
// The tool loop (agent-loop.ts) speaks these neutral types; each provider
// converts them to and from its own API. Two providers: Anthropic's Messages
// API, and OpenAI-compatible chat completions with tool calls (oMLX, Ollama,
// vLLM, LM Studio, and hosted OpenAI-compatible services).
//
// The SDK clients are passed in, not imported here, so this module and its
// tests run without either SDK installed (only type imports, which are erased).

export type ProviderName = 'anthropic' | 'openai-compatible'
export const PROVIDERS: readonly ProviderName[] = ['anthropic', 'openai-compatible']

export interface ToolSpec {
  name: string
  description: string
  parameters: Record<string, unknown>
}

// args is null when the model sent arguments that are not a JSON object;
// rawArgs keeps what it sent, so the loop can tell it so.
export interface ToolCall {
  id: string
  name: string
  args: Record<string, unknown> | null
  rawArgs?: string
}

export type Message =
  | { role: 'user'; content: string }
  | { role: 'assistant'; content: string; toolCalls: ToolCall[] }
  | { role: 'tool'; toolCallId: string; name: string; content: string; isError: boolean }

export interface CompletionRequest {
  system: string
  messages: Message[]
  tools: ToolSpec[]
  maxTokens?: number
}

export interface Completion {
  text: string
  toolCalls: ToolCall[]
}

export interface Provider {
  name: ProviderName
  model: string
  complete(req: CompletionRequest): Promise<Completion>
}

// An error the askBar reports as the model's, not its own (HTTP 502).
export function providerError(message: string): Error {
  return Object.assign(new Error(message), { status: 502 })
}

// ---------- Anthropic ----------

// Only the call the adapter makes. `any` parameters, because the SDKs' own
// create() is overloaded on stream vs. non-stream and accepts only its exact
// request type; the adapter builds that shape and never streams.
interface AnthropicClient {
  messages: { create(params: any): Promise<any> }
}

function toAnthropicMessages(messages: Message[]): Record<string, unknown>[] {
  const out: Record<string, unknown>[] = []
  for (const m of messages) {
    if (m.role === 'user') {
      out.push({ role: 'user', content: m.content })
    } else if (m.role === 'assistant') {
      const content: Record<string, unknown>[] = []
      if (m.content) content.push({ type: 'text', text: m.content })
      for (const c of m.toolCalls) {
        content.push({ type: 'tool_use', id: c.id, name: c.name, input: c.args ?? {} })
      }
      out.push({ role: 'assistant', content })
    } else {
      // Consecutive tool results travel together in one user turn.
      const block = {
        type: 'tool_result', tool_use_id: m.toolCallId, content: m.content, is_error: m.isError,
      }
      const last = out[out.length - 1]
      if (last && last.role === 'user' && Array.isArray(last.content)) {
        (last.content as unknown[]).push(block)
      } else {
        out.push({ role: 'user', content: [block] })
      }
    }
  }
  return out
}

export function anthropicProvider(client: AnthropicClient, model: string): Provider {
  return {
    name: 'anthropic',
    model,
    async complete(req) {
      const response = await client.messages.create({
        model,
        max_tokens: req.maxTokens ?? 4096,
        // Prompt caching on the blocks that do not change between turns: the
        // system prompt, and the tool list through its last entry.
        system: [{ type: 'text', text: req.system, cache_control: { type: 'ephemeral' } }],
        tools: req.tools.map((t, i, all) => ({
          name: t.name,
          description: t.description,
          input_schema: t.parameters,
          ...(i === all.length - 1 ? { cache_control: { type: 'ephemeral' } } : {}),
        })),
        messages: toAnthropicMessages(req.messages),
      })
      const blocks: any[] = response?.content ?? []
      const text = blocks.filter((b) => b.type === 'text').map((b) => b.text).join('\n')
      const toolCalls: ToolCall[] = response?.stop_reason === 'tool_use'
        ? blocks.filter((b) => b.type === 'tool_use').map((b) => ({
          id: b.id,
          name: b.name,
          args: b.input && typeof b.input === 'object' && !Array.isArray(b.input) ? b.input : null,
        }))
        : []
      return { text, toolCalls }
    },
  }
}

// ---------- OpenAI-compatible ----------

interface OpenAICompatibleClient {
  chat: { completions: { create(params: any): Promise<any> } }
}

function toOpenAIMessages(system: string, messages: Message[]): Record<string, unknown>[] {
  const out: Record<string, unknown>[] = [{ role: 'system', content: system }]
  for (const m of messages) {
    if (m.role === 'user') {
      out.push({ role: 'user', content: m.content })
    } else if (m.role === 'assistant') {
      // Only content and tool_calls go back: a server's extra fields (such as
      // reasoning_content) are not part of the conversation.
      out.push({
        role: 'assistant',
        content: m.content || null,
        ...(m.toolCalls.length ? {
          tool_calls: m.toolCalls.map((c) => ({
            id: c.id,
            type: 'function',
            function: { name: c.name, arguments: c.rawArgs ?? JSON.stringify(c.args ?? {}) },
          })),
        } : {}),
      })
    } else {
      out.push({ role: 'tool', tool_call_id: m.toolCallId, content: m.content })
    }
  }
  return out
}

export function parseToolArguments(raw: string | undefined): Record<string, unknown> | null {
  if (!raw || !raw.trim()) return {}
  try {
    const parsed = JSON.parse(raw)
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : null
  } catch {
    return null
  }
}

// A request the endpoint refuses because of the tools it carries: the model
// or server does not do tool calls, which the askBar cannot work without.
function refusedTools(err: any): boolean {
  const status = Number(err?.status ?? err?.code)
  return status >= 400 && status < 500 && status !== 401 && status !== 403
    && /tool|function/i.test(String(err?.message ?? ''))
}

export function openAICompatibleProvider(client: OpenAICompatibleClient, model: string): Provider {
  return {
    name: 'openai-compatible',
    model,
    async complete(req) {
      let response: any
      try {
        response = await client.chat.completions.create({
          model,
          max_tokens: req.maxTokens ?? 4096,
          messages: toOpenAIMessages(req.system, req.messages),
          ...(req.tools.length ? {
            tools: req.tools.map((t) => ({
              type: 'function',
              function: {
                name: t.name,
                description: t.description,
                parameters: t.parameters ?? { type: 'object', properties: {} },
              },
            })),
          } : {}),
        })
      } catch (err: any) {
        if (refusedTools(err)) {
          throw providerError(
            `the model endpoint refused tool calls (${err?.message}); the askBar needs a model `
            + 'that supports tool calling',
          )
        }
        throw err
      }
      const msg = response?.choices?.[0]?.message
      if (!msg) throw providerError('the model endpoint returned no completion')
      const toolCalls: ToolCall[] = (msg.tool_calls ?? [])
        .filter((c: any) => c?.type === 'function' && c.function?.name)
        .map((c: any) => ({
          id: c.id,
          name: c.function.name,
          args: parseToolArguments(c.function.arguments),
          rawArgs: c.function.arguments,
        }))
      return { text: msg.content ?? '', toolCalls }
    },
  }
}

// ---------- Probe ----------

// One tool, so a model or endpoint that cannot do tool calls is caught before
// it is applied.
export const PROBE_TOOL: ToolSpec = {
  name: 'probe',
  description: 'Not used: present only to check that the endpoint accepts tools.',
  parameters: { type: 'object', properties: {} },
}

export async function probeProvider(provider: Provider): Promise<{ ok: boolean; error?: string }> {
  try {
    await provider.complete({
      system: 'Reply with the single word OK.',
      messages: [{ role: 'user', content: 'ping' }],
      tools: [PROBE_TOOL],
      maxTokens: 16,
    })
    return { ok: true }
  } catch (err: any) {
    return { ok: false, error: err?.message || 'the model endpoint did not answer' }
  }
}
