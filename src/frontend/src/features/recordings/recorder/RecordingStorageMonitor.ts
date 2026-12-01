export const OPUS_BITRATE = 48_000
export const STORAGE_CHECK_INTERVAL_MS = 10_000
const FINALIZATION_RESERVE_BYTES = 1024 * 1024
const WARNING_SECONDS = 15 * 60
const STOP_SECONDS = 2 * 60

// Reserve extra headroom for variable bitrate and container bytes before
// there is enough recorded audio to estimate the observed rate.
export const expectedBytesPerSecond = (OPUS_BITRATE / 8) * 1.25

/** Estimate remaining capture time after setting aside space for finalization. */
export function storageCapacity(
  remainingBytes: number,
  bytesPerSecond: number
) {
  const seconds =
    Math.max(0, remainingBytes - FINALIZATION_RESERVE_BYTES) /
    Math.max(expectedBytesPerSecond, bytesPerSecond)
  return {
    minutes: Math.floor(seconds / 60),
    level:
      seconds <= STOP_SECONDS
        ? 'stop'
        : seconds <= WARNING_SECONDS
          ? 'warn'
          : 'ok',
  } as const
}

/** A missing or rejected estimate leaves the capacity unknown. The writer still handles quota errors. */
export async function estimateRecordingCapacity(bytesPerSecond: number) {
  try {
    const estimate = await navigator.storage?.estimate?.()
    if (estimate?.quota === undefined || estimate.usage === undefined) return
    return storageCapacity(estimate.quota - estimate.usage, bytesPerSecond)
  } catch {
    console.warn('Recording storage estimate unavailable')
  }
}

export function requestPersistentStorage() {
  void navigator.storage
    .persist?.()
    .then((granted) => {
      if (!granted) console.info('Recording storage remains best-effort')
    })
    .catch(() => console.warn('Recording storage persistence request failed'))
}
