export const OGG_MIME_TYPE = 'audio/ogg'
export const ALL_OGG_MIME_TYPES = new Set([
  'application/ogg',
  'audio/ogg',
  'audio/ogg;codecs=opus',
  'audio/vorbis',
  'video/ogg',
] as const)
Object.freeze(ALL_OGG_MIME_TYPES)

// Discovery uses this versioned directory independently of localStorage metadata.
export const RECORDINGS_DIRECTORY = 'web-recordings-v1'
const RECORDING_NAME = /^([a-f0-9-]{36})\.ogg$/

export async function recordingDirectory(create = false) {
  const root = await navigator.storage.getDirectory()
  return root.getDirectoryHandle(RECORDINGS_DIRECTORY, { create })
}

export const recordingName = (id: string) => `${id}.ogg`

export async function openRecording(id: string) {
  const directory = await recordingDirectory()
  return (await directory.getFileHandle(recordingName(id))).getFile()
}

export const isMissingRecording = (error: unknown) =>
  error instanceof DOMException && error.name === 'NotFoundError'

export async function deleteRecordingFile(id: string) {
  try {
    const directory = await recordingDirectory()
    await directory.removeEntry(recordingName(id))
  } catch (error) {
    if (!isMissingRecording(error)) throw error
  }
}

export async function* listRecordingIds() {
  const directory = await recordingDirectory()
  for await (const [name, handle] of directory.entries()) {
    const match = RECORDING_NAME.exec(name)
    if (handle.kind === 'file' && match) yield match[1]
  }
}

/**
 * Hold the recording lock for the duration of the operation. Discovery skips
 * busy recordings by default. Uploads can wait without leaving the queue.
 */
export function withRecordingLock<T>(
  id: string,
  operation: () => Promise<T>,
  { wait = false } = {}
) {
  return navigator.locks.request(
    `${RECORDINGS_DIRECTORY}/${id}`,
    { ifAvailable: !wait },
    async (lock) => (lock ? operation() : undefined)
  )
}

/**
 * Hold the lock across capture, finalization, and file inspection. Await the
 * returned release function before starting another operation on the same ID.
 */
export function acquireRecordingLock(id: string) {
  const ready = Promise.withResolvers<() => Promise<void>>()
  const released = Promise.withResolvers<void>()
  const request = withRecordingLock(id, async () => {
    ready.resolve(async () => {
      released.resolve()
      await request
    })
    await released.promise
  })
  void request.then(
    () => ready.reject(new Error('Recording is already open')),
    ready.reject
  )
  return ready.promise
}
