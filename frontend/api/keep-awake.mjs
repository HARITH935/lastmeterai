/**
 * Daily keep-alive, called by the `crons` entries in vercel.json.
 *
 * Supabase pauses a free database after about a week without use, and then
 * nobody can log in until someone resumes it by hand. This opens the backend's
 * /health, which reads the database, so the app keeps itself alive when nobody
 * visits. It runs here because Vercel's schedule keeps going without new
 * commits; GitHub switches scheduled jobs off after 60 quiet days.
 */

const BACKEND = process.env.VITE_API_BASE || 'https://lastmeterai.onrender.com'

// Vercel stops a function after 300 seconds. A sleeping backend usually needs
// about one minute, and has needed five.
const GIVE_UP_AFTER_MS = 240_000
const ATTEMPT_TIMEOUT_MS = 60_000
const PAUSE_MS = 10_000

async function checkHealth() {
  try {
    const res = await fetch(`${BACKEND}/health`, { signal: AbortSignal.timeout(ATTEMPT_TIMEOUT_MS) })
    return res.status
  } catch {
    return null
  }
}

export default async function handler(_req, res) {
  const startedAt = Date.now()
  let attempts = 0
  let status = null

  do {
    if (attempts > 0) await new Promise(resolve => setTimeout(resolve, PAUSE_MS))
    attempts += 1
    status = await checkHealth()
  } while (status !== 200 && Date.now() - startedAt + PAUSE_MS + ATTEMPT_TIMEOUT_MS < GIVE_UP_AFTER_MS)

  const ok = status === 200
  const result = { ok, attempts, seconds: Math.round((Date.now() - startedAt) / 1000), backend_status: status }
  if (!ok) console.error('Keep-alive could not reach a healthy backend', result)

  res.setHeader('Cache-Control', 'no-store')
  res.status(ok ? 200 : 503).json(result)
}
