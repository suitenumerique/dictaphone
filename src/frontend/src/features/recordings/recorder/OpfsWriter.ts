import type { StreamTargetChunk } from 'mediabunny'

const WORKER_TIMEOUT_MS = 10_000

export type WriterRequest =
  | { type: 'open'; id: string; ownerId: string }
  | { type: 'write'; position: number; data: Uint8Array<ArrayBuffer> }
  | { type: 'close' }

// An acknowledgement completes a single command. A flush reports the highest
// byte offset the worker has explicitly synced and may arrive between commands.
export type WriterResponse =
  | { type: 'ack' }
  | { type: 'flushed'; bytes: number }
  | { type: 'error'; name: string }

/**
 * Connects the muxer's writable stream to the dedicated OPFS worker.
 * Each write waits for its acknowledgement, applying backpressure to the muxer
 * and allowing the protocol to use a single pending request.
 */
export class OpfsWriter {
  private readonly worker = new Worker(
    new URL('./OpfsWriter.worker.ts', import.meta.url),
    {
      type: 'module',
    }
  )
  private pending?: ReturnType<typeof Promise.withResolvers<void>>
  private closed = false
  readonly stream: WritableStream<StreamTargetChunk>

  constructor(
    onFlush: (bytes: number) => void,
    private readonly onError: (error: Error) => void
  ) {
    this.worker.onmessage = ({ data }: MessageEvent<WriterResponse>) => {
      if (data.type === 'flushed') onFlush(data.bytes)
      else if (data.type === 'ack') this.pending?.resolve()
      else this.fail(new DOMException('Recording storage failed', data.name))
    }
    this.worker.onerror = (event) => {
      event.preventDefault()
      this.fail(new Error('Recording storage worker failed'))
    }
    this.worker.onmessageerror = () =>
      this.fail(new Error('Invalid recording storage message'))
    this.stream = new WritableStream({
      write: ({ data, position }) => {
        // Mediabunny owns the incoming buffer. Transfer a copy of only these bytes.
        const copy = new Uint8Array(data)
        return this.send({ type: 'write', position, data: copy }, [copy.buffer])
      },
      close: () => this.close(),
    })
  }

  open(id: string, ownerId: string) {
    return this.send({ type: 'open', id, ownerId })
  }

  /** Ask the worker to flush and close its handle before terminating it. */
  async close() {
    if (this.closed) return
    try {
      await this.send({ type: 'close' })
    } finally {
      this.dispose()
    }
  }

  /** Terminate immediately after close or a failure, rejecting any outstanding request. */
  dispose() {
    if (this.closed) return
    this.closed = true
    this.worker.terminate()
    this.pending?.reject(new Error('Recording storage worker closed'))
  }

  private fail(error: Error) {
    if (this.closed) return
    this.pending?.reject(error)
    this.dispose()
    this.onError(error)
  }

  private async send(request: WriterRequest, transfer: Transferable[] = []) {
    if (this.closed || this.pending)
      throw new Error('Recording storage worker unavailable')
    const pending = Promise.withResolvers<void>()
    this.pending = pending
    const timeout = setTimeout(
      () => this.fail(new Error('Recording storage worker timed out')),
      WORKER_TIMEOUT_MS
    )
    try {
      this.worker.postMessage(request, transfer)
      await pending.promise
    } finally {
      clearTimeout(timeout)
      this.pending = undefined
    }
  }
}
