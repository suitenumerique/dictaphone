import { recordingDirectory, recordingName } from './opfs'
import {
  SyncRecordingWriter,
  type SyncAccessHandle,
} from './SyncRecordingWriter'
import type { WriterRequest, WriterResponse } from './OpfsWriter'

// Flush during capture so recovery does not depend on a tab receiving a stop
// or unload event. The writer skips intervals without any new data.
const FLUSH_INTERVAL_MS = 1000
let writer: SyncRecordingWriter | undefined
let timer: ReturnType<typeof setInterval> | undefined

const send = (response: WriterResponse) => self.postMessage(response)

function fail(error: unknown, flushBeforeClose = false) {
  clearInterval(timer)
  if (flushBeforeClose) {
    try {
      writer?.flush()
    } catch {
      // Report the append error even if the remaining bytes cannot be flushed.
    }
  }
  try {
    writer?.close()
  } finally {
    writer = undefined
    send({
      type: 'error',
      name: error instanceof Error ? error.name : 'Error',
    })
  }
}

// The main thread waits for an acknowledgement before sending the next command.
// This also keeps an asynchronous open from racing with the first write.
self.onmessage = async ({ data }: MessageEvent<WriterRequest>) => {
  try {
    if (data.type === 'open') {
      const directory = await recordingDirectory(data.ownerId, true)
      const file = await directory.getFileHandle(recordingName(data.id), {
        create: true,
      })
      const syncFile = file as FileSystemFileHandle & {
        createSyncAccessHandle?: () => Promise<SyncAccessHandle>
      }
      if (!syncFile.createSyncAccessHandle) {
        throw new DOMException(
          'OPFS sync access handles are unavailable',
          'NotSupportedError'
        )
      }
      const handle = await syncFile.createSyncAccessHandle()
      writer = new SyncRecordingWriter(handle)
      timer = setInterval(() => {
        try {
          if (writer?.flush()) send({ type: 'flushed', bytes: writer.bytes })
        } catch (error) {
          fail(error)
        }
      }, FLUSH_INTERVAL_MS)
      send({ type: 'ack' })
      return
    }

    if (!writer) throw new Error('OPFS writer is closed')
    if (data.type === 'write') {
      writer.append(data.data, data.position)
    } else {
      clearInterval(timer)
      try {
        if (writer.flush()) send({ type: 'flushed', bytes: writer.bytes })
      } finally {
        writer.close()
        writer = undefined
      }
    }
    send({ type: 'ack' })
  } catch (error) {
    fail(error, data.type === 'write')
  }
}
