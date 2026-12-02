const CONSOLE_ERROR_LIMIT = 10
const CONSOLE_ERROR_WINDOW_MS = 10_000
const contextKeys = ['recordingId', 'stage', 'category'] as const

/** Forward console errors to analytics for the lifetime of the page. */
export function captureConsoleErrors(
  capture: (error: Error | string, properties: Record<string, unknown>) => void
) {
  const originalError = console.error.bind(console)
  let windowStartedAt = performance.now()
  let captured = 0
  let isCapturing = false

  console.error = (...args: unknown[]) => {
    originalError(...args)
    if (isCapturing || args.length === 0) return
    const [first] = args
    // Keep SDK diagnostics out of error tracking, as its console capture does.
    if (
      typeof first === 'string' &&
      (first === '[PostHog.js]' ||
        first.startsWith('[PostHog.js] ') ||
        first === 'rrweb logger error:')
    )
      return

    const now = performance.now()
    if (now - windowStartedAt >= CONSOLE_ERROR_WINDOW_MS) {
      windowStartedAt = now
      captured = 0
    }
    // Manual exception capture bypasses the SDK's console rate limiter.
    if (captured >= CONSOLE_ERROR_LIMIT) return

    isCapturing = true
    try {
      const error = args.find((arg) => arg instanceof Error)
      const message = args
        .filter((arg) => ['string', 'number', 'boolean'].includes(typeof arg))
        .join(' ')
      const context: Record<string, string> = {}
      // Copy known diagnostic fields without uploading arbitrary logged objects
      // or invoking their getters and serialization hooks.
      for (const arg of args) {
        if (arg === null || typeof arg !== 'object' || arg instanceof Error)
          continue
        for (const key of contextKeys) {
          const value = Object.getOwnPropertyDescriptor(arg, key)?.value
          if (typeof value === 'string') context[key] = value
        }
      }

      captured += 1
      capture(error ?? (message || 'Console error'), {
        ...context,
        ...(error && message ? { console_message: message } : {}),
      })
    } catch {
      // Console logging still works when analytics or a logged object throws.
    } finally {
      isCapturing = false
    }
  }
}
