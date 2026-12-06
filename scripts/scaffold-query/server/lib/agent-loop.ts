// The askBar's tool loop, the same for every provider (llm.ts).
//
// Each turn asks the model; tool calls it makes are run through callTool and
// their results fed back, until it answers in text or maxTurns runs out. A
// model that ignores the tools simply answers in text, which ends the loop.
// The conversation is kept in neutral messages, so a session survives a
// change of provider.

import type { Message, Provider, ToolSpec } from './llm.ts'

export interface ToolResult {
  content: string
  isError: boolean
}

export interface LoopOptions {
  provider: Provider
  system: string
  tools: ToolSpec[]
  // The session's conversation; the question is already its last message.
  // The loop appends every turn to it.
  history: Message[]
  maxTurns: number
  callTool(name: string, args: Record<string, unknown>): Promise<ToolResult>
}

export const MAX_TURNS_ANSWER = 'Reached maximum number of tool-call turns. Try a more specific question.'

export async function runAgentLoop(opts: LoopOptions): Promise<{ answer: string; toolCalls: number }> {
  let toolCalls = 0
  for (let turn = 0; turn < opts.maxTurns; turn++) {
    const completion = await opts.provider.complete({
      system: opts.system, messages: opts.history, tools: opts.tools,
    })
    opts.history.push({ role: 'assistant', content: completion.text, toolCalls: completion.toolCalls })
    if (completion.toolCalls.length === 0) {
      return { answer: completion.text, toolCalls }
    }
    for (const call of completion.toolCalls) {
      toolCalls++
      let result: ToolResult
      if (call.args === null) {
        // Not run with made-up arguments: the model is told what was wrong.
        result = {
          content: `Tool error: the arguments were not a JSON object: ${call.rawArgs ?? ''}`,
          isError: true,
        }
      } else {
        try {
          result = await opts.callTool(call.name, call.args)
        } catch (err: any) {
          result = { content: `Tool error: ${err?.message ?? String(err)}`, isError: true }
        }
      }
      opts.history.push({
        role: 'tool', toolCallId: call.id, name: call.name, content: result.content, isError: result.isError,
      })
    }
  }
  return { answer: MAX_TURNS_ANSWER, toolCalls }
}
