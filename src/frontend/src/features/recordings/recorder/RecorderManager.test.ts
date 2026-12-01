import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { AudioInputManager } from './AudioInputManager'
import { RecorderManager } from './RecorderManager'

const mocks = vi.hoisted(() => ({
  finalize: vi.fn(),
  cancel: vi.fn(),
  releaseLock: vi.fn(),
  disposeWriter: vi.fn(),
  closeSource: vi.fn(),
  flush: (() => {}) as () => void,
  writePage: (() => {}) as () => void,
}))

vi.mock('mediabunny', () => ({
  Quality: class {},
  MediaStreamAudioTrackSource: class {
    close = mocks.closeSource
    errorPromise = new Promise(() => {})
  },
  OggOutputFormat: class {
    constructor({
      onPage,
    }: {
      onPage: (payload: Uint8Array, offset: number) => void
    }) {
      mocks.writePage = () => {
        const payload = new Uint8Array(30)
        const header = new DataView(payload.buffer)
        header.setUint32(18, 2, true)
        header.setBigInt64(6, 48_000n, true)
        onPage(payload, 0)
      }
    }
  },
  StreamTarget: class {},
  Output: class {
    addAudioTrack() {}
    async start() {
      mocks.writePage()
      mocks.flush()
    }
    finalize = mocks.finalize
    cancel = mocks.cancel
  },
}))

vi.mock('./OpfsWriter', () => ({
  OpfsWriter: class {
    dispose = mocks.disposeWriter
    async open() {}

    constructor(onFlush: (bytes: number) => void) {
      mocks.flush = () => onFlush(30)
    }
  },
}))

const file = new File(['recorded audio'], 'meeting.ogg', { type: 'audio/ogg' })
vi.mock('./opfs', () => ({
  acquireRecordingLock: async () => mocks.releaseLock,
  openRecording: async () => file,
}))
vi.mock('./recoverOgg', () => ({
  inspectRecording: async () => ({
    audio: { file, durationMs: 1000 },
    empty: false,
  }),
}))

beforeEach(() => {
  vi.clearAllMocks()
  const track = {
    readyState: 'live',
    muted: false,
    stop: vi.fn(),
    getSettings: () => ({}),
  }
  const stream = { getTracks: () => [track], getAudioTracks: () => [track] }
  const audioNode = () => ({ connect: vi.fn(), disconnect: vi.fn() })
  vi.stubGlobal('document', new EventTarget())
  vi.stubGlobal(
    'Audio',
    class {
      async play() {}
    }
  )
  vi.stubGlobal(
    'AudioContext',
    class {
      async resume() {}
      async close() {}
      createAnalyser = audioNode
      createMediaStreamSource = audioNode
      createMediaStreamDestination = () => ({ ...audioNode(), stream })
    }
  )
})

afterEach(() => vi.unstubAllGlobals())

async function startRecorder() {
  const track = {
    readyState: 'live',
    muted: false,
    stop: vi.fn(),
    getSettings: () => ({}),
  }
  const inputs = {
    acquireStream: async () => ({
      getTracks: () => [track],
      getAudioTracks: () => [track],
    }),
  } as unknown as AudioInputManager
  const onFinished = vi.fn()
  const manager = new RecorderManager(inputs, {
    onStateChange: vi.fn(),
    onFinished,
    onError: vi.fn(),
  })
  await manager.start('id', 'owner', file.name)
  return { manager, onFinished }
}

it('publishes the finished recording before releasing the capture lock', async () => {
  mocks.finalize.mockResolvedValueOnce(undefined)
  const { manager, onFinished } = await startRecorder()
  try {
    await expect(manager.stop()).resolves.toBe(true)
    expect(onFinished).toHaveBeenCalledWith(
      'id',
      { file, durationMs: 1000 },
      false
    )
    expect(onFinished.mock.invocationCallOrder[0]).toBeLessThan(
      mocks.releaseLock.mock.invocationCallOrder[0]
    )
  } finally {
    await manager.dispose()
  }
})

it('allows output cancellation to flush before disposing the worker', async () => {
  mocks.finalize.mockRejectedValueOnce(new Error('Finalization failed'))
  const cancelled = Promise.withResolvers<void>()
  mocks.cancel.mockReturnValueOnce(cancelled.promise)
  const { manager, onFinished } = await startRecorder()
  try {
    const stopped = manager.stop()
    await vi.waitFor(() => expect(mocks.cancel).toHaveBeenCalledOnce())
    expect(mocks.disposeWriter).not.toHaveBeenCalled()
    cancelled.resolve()
    await expect(stopped).resolves.toBe(false)
    expect(mocks.disposeWriter).toHaveBeenCalledOnce()
    expect(onFinished).toHaveBeenCalledWith(
      'id',
      { file, durationMs: 1000 },
      true
    )
  } finally {
    cancelled.resolve()
    await manager.dispose()
  }
})
