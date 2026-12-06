/**
 * Runtime configuration endpoints.
 *
 * Admin-only — gated by requireAdmin() at the mount in index.ts. Lets an
 * operator choose the askBar's model in a running app without a redeploy:
 * provider (anthropic or openai-compatible), endpoint, model and key. The
 * endpoint and model are not secrets and are shown. The key is a SECRET: it is
 * never stored in a WIP document (that would sync to the Postgres reporting
 * layer and land in backups) and is never echoed back to the caller —
 * responses carry only configured/source/last4.
 */
import { Router } from 'express'
import { applyLlmChange, getLlmStatus } from './agent.js'

const router = Router()

// Provider, endpoint, model and their sources; the key masked.
router.get('/llm', (_req, res) => {
  res.json(getLlmStatus())
})

// Change any of provider, baseUrl, model, key. The candidate is probed (one
// completion carrying one tool) before it is applied; persisted to
// LLM_SETTINGS_FILE and the provider's key file by default, when configured.
router.post('/llm', async (req, res) => {
  const body = req.body ?? {}
  const text = (v: unknown) => (typeof v === 'string' ? v.trim() : undefined)
  const result = await applyLlmChange({
    provider: text(body.provider),
    baseUrl: text(body.baseUrl),
    model: text(body.model),
    key: text(body.key) || undefined,
    persist: body.persist !== false,
  })
  if (!result.ok) {
    res.status(400).json({ error: result.error })
    return
  }
  res.json({ ...result.status, persisted: result.persisted })
})

export default router
