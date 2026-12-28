/**
 * `fetch` for the LastMeter backend, which sleeps after 15 idle minutes on
 * Render's free plan and then needs a minute or more to wake. Until it is up,
 * requests fail in ways that look like faults: refused connections, HTML error
 * pages. So requests wait here until /health answers, and pages keep showing
 * their loading state instead of an error.
 */
const API_BASE = import.meta.env.VITE_API_BASE ?? 'http://localhost:5001'

// Safely inside Render's 15 minutes.
const TRUSTED_FOR_MS = 10 * 60_000
const GIVE_UP_AFTER_MS = 5 * 60_000
// Awake but without its database: waiting rarely helps, so give up sooner.
const GIVE_UP_WITHOUT_DATABASE_MS = 60_000
const ATTEMPT_TIMEOUT_MS = 20_000
const PAUSE_MS = 4_000
// A server that is already awake answers well before this, so no notice flashes.
const SHOW_NOTICE_AFTER_MS = 1_500

let lastAnswerAt = 0
let waking: Promise<boolean> | null = null

// ── "Waking up" notice ─────────────────────────────────────────────────────────

let waitingRequests = 0
let noticeVisible = false
let noticeTimer: ReturnType<typeof setTimeout> | undefined
const listeners = new Set<() => void>()

function setNotice(visible: boolean) {
  if (visible === noticeVisible) return
  noticeVisible = visible
  listeners.forEach(notify => notify())
}

export function subscribeToWakeNotice(listener: () => void): () => void {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

export const isWakeNoticeVisible = () => noticeVisible

// ── Waking the server ──────────────────────────────────────────────────────────

const pause = (ms: number) => new Promise(resolve => setTimeout(resolve, ms))

async function wake(): Promise<boolean> {
  let giveUpAt = Date.now() + GIVE_UP_AFTER_MS
  let databaseDown = false

  while (navigator.onLine) {
    try {
      const res = await fetch(`${API_BASE}/health`, {
        cache: 'no-store',
        signal: AbortSignal.timeout(ATTEMPT_TIMEOUT_MS),
      })
      // Below 500 the app itself answered; a 429 here is Render's, not ours.
      if (res.status < 500 && res.status !== 429) {
        lastAnswerAt = Date.now()
        return true
      }
      if (!databaseDown && res.status === 503 && isJson(res)) {
        databaseDown = true
        giveUpAt = Math.min(giveUpAt, Date.now() + GIVE_UP_WITHOUT_DATABASE_MS)
      }
    } catch {
      // Still asleep.
    }
    if (Date.now() + PAUSE_MS >= giveUpAt) break
    await pause(PAUSE_MS)
  }
  return false
}

/** Resolves true once the server answers, or false if it never does. */
export function serverReady(): Promise<boolean> {
  if (Date.now() - lastAnswerAt < TRUSTED_FOR_MS) return Promise.resolve(true)
  waking ??= wake().finally(() => { waking = null })
  return waking
}

async function waitForServer(): Promise<boolean> {
  waitingRequests += 1
  if (waitingRequests === 1) noticeTimer = setTimeout(() => setNotice(true), SHOW_NOTICE_AFTER_MS)
  try {
    return await serverReady()
  } finally {
    waitingRequests -= 1
    if (waitingRequests === 0) {
      clearTimeout(noticeTimer)
      setNotice(false)
    }
  }
}

// ── Requests ───────────────────────────────────────────────────────────────────

const isJson = (res: Response) => (res.headers.get('content-type') ?? '').includes('json')

/** The backend's error shape, so pages can show `message` as they always do. */
function errorResponse(status: number, error: string, message: string): Response {
  return new Response(JSON.stringify({ error, message, details: {} }), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

export function serverUnavailable(): Response {
  return navigator.onLine
    ? errorResponse(503, 'SERVER_UNAVAILABLE', "The server isn't answering right now. Please wait a few minutes, then reload the page.")
    : errorResponse(503, 'OFFLINE', "You're offline. Reconnect to the internet, then reload the page.")
}

/** null means no answer reached us at all. */
async function attempt(url: string, init: RequestInit): Promise<Response | null> {
  try {
    const res = await fetch(url, init)
    if (res.ok) lastAnswerAt = Date.now()
    return res
  } catch {
    return null
  }
}

const looksAsleep = (res: Response | null) =>
  res === null || [502, 503, 504].includes(res.status) || (res.status === 429 && !isJson(res))

/**
 * Never throws and never returns an HTML error page: a failure comes back as a
 * JSON response with a readable `message`.
 */
export async function serverFetch(url: string, init: RequestInit = {}): Promise<Response> {
  // Offline, go straight to the service worker, which may have a saved copy.
  if (navigator.onLine && !(await waitForServer())) return serverUnavailable()

  let res = await attempt(url, init)

  // Only reads are repeated: a write may have been saved before its answer was lost.
  const isRead = (init.method ?? 'GET').toUpperCase() === 'GET'
  if (looksAsleep(res)) {
    lastAnswerAt = 0
    if (isRead && navigator.onLine) {
      if (!(await waitForServer())) return serverUnavailable()
      res = await attempt(url, init)
    }
  }

  if (res === null) return serverUnavailable()
  if (!res.ok && !isJson(res)) {
    return errorResponse(res.status, 'SERVER_ERROR', 'Something went wrong on the server. Please try again in a moment.')
  }
  return res
}
