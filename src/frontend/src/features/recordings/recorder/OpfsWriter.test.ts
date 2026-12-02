import { afterEach, expect, it, vi } from 'vitest'
import {
  OpfsWriter,
  type WriterRequest,
  type WriterResponse,
} from './OpfsWriter'

class MockWorker {
  static instance: MockWorker
  onmessage?: (event: { data: WriterResponse }) => void
  postMessage = vi.fn<(request: WriterRequest) => void>()
  terminate = vi.fn()

  constructor() {
    MockWorker.instance = this
  }

  respond(data: WriterResponse) {
    this.onmessage?.({ data })
  }
}

function setup() {
  vi.stubGlobal('Worker', MockWorker)
  const onFlush = vi.fn()
  const onError = vi.fn()
  const writer = new OpfsWriter(onFlush, onError)
  return { writer, worker: MockWorker.instance, onFlush, onError }
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

it('waits for the worker before sending the next write or closing', async () => {
  const { writer, worker, onFlush } = setup()
  const open = writer.open('recording', 'owner')
  worker.respond({ type: 'ack' })
  await open

  const stream = writer.stream.getWriter()
  const first = stream.write({
    type: 'write',
    position: 0,
    data: Uint8Array.of(1),
  })
  const second = stream.write({
    type: 'write',
    position: 1,
    data: Uint8Array.of(2),
  })
  await vi.waitFor(() => expect(worker.postMessage).toHaveBeenCalledTimes(2))
  expect(worker.postMessage.mock.lastCall?.[0]).toMatchObject({
    type: 'write',
    position: 0,
  })

  worker.respond({ type: 'ack' })
  await first
  await vi.waitFor(() =>
    expect(worker.postMessage.mock.lastCall?.[0]).toMatchObject({
      type: 'write',
      position: 1,
    })
  )
  worker.respond({ type: 'ack' })
  await second

  const close = stream.close()
  await vi.waitFor(() =>
    expect(worker.postMessage.mock.lastCall?.[0]).toEqual({ type: 'close' })
  )
  worker.respond({ type: 'flushed', bytes: 2 })
  worker.respond({ type: 'ack' })
  await close
  expect(onFlush).toHaveBeenCalledWith(2)
  expect(worker.terminate).toHaveBeenCalledOnce()
})

it('rejects a stalled worker and reports the failure', async () => {
  vi.useFakeTimers()
  const { writer, worker, onError } = setup()
  const open = writer.open('recording', 'owner')
  const failed = expect(open).rejects.toThrow('timed out')
  await vi.advanceTimersByTimeAsync(9999)
  expect(onError).not.toHaveBeenCalled()
  await vi.advanceTimersByTimeAsync(1)
  await failed
  expect(onError).toHaveBeenCalledOnce()
  expect(worker.terminate).toHaveBeenCalledOnce()
})
