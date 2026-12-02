import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { AudioSample } from 'mediabunny'
import { AudioInputManager } from './AudioInputManager'
import { MicrophoneUnavailableError, RecorderManager } from './RecorderManager'

const mocks = vi.hoisted(() => ({
  finalize: vi.fn(),
  cancel: vi.fn(),
  releaseLock: vi.fn(),
  disposeWriter: vi.fn(),
  closeSource: vi.fn(),
  pauseSource: vi.fn(),
  resumeSource: vi.fn(),
  resumeContext: vi.fn(async () => {}),
  openWriter: vi.fn(),
  startOutput: vi.fn(async () => {
    mocks.writePage()
    mocks.flush()
  }),
  capture: vi.fn<(timestamp: number, duration: number) => number>(),
  encode: ((_seconds: number) => {}) as (seconds: number) => void,
  flush: (() => {}) as () => void,
  writePage: (() => {}) as () => void,
}))

vi.mock('mediabunny', () => ({
  Quality: class {},
  MediaStreamAudioTrackSource: class {
    close = mocks.closeSource
    pause = mocks.pauseSource
    resume = mocks.resumeSource
    private error = Promise.withResolvers<never>()
    errorPromise = this.error.promise
    constructor(
      _track: MediaStreamTrack,
      options: {
        transform: { process: (sample: AudioSample) => AudioSample }
        onEncodedPacket: (packet: {
          timestamp: number
          duration: number
        }) => void
      }
    ) {
      mocks.encode = (seconds) =>
        options.onEncodedPacket({ timestamp: seconds, duration: 0.02 })
      mocks.capture.mockImplementation((timestamp, duration) => {
        const sample = {
          timestamp,
          duration,
          numberOfChannels: 1,
          setTimestamp(next: number) {
            this.timestamp = next
          },
        }
        try {
          return options.transform.process(sample as AudioSample).timestamp
        } catch (error) {
          this.error.reject(error)
          throw error
        }
      })
    }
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
    start = mocks.startOutput
    finalize = mocks.finalize
    cancel = mocks.cancel
  },
}))

vi.mock('./OpfsWriter', () => ({
  OpfsWriter: class {
    dispose = mocks.disposeWriter
    open = mocks.openWriter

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
      resume = mocks.resumeContext
      async close() {}
      createAnalyser = audioNode
      createMediaStreamSource = audioNode
      createMediaStreamDestination = () => ({ ...audioNode(), stream })
    }
  )
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

function microphone(deviceId: string) {
  const track = {
    readyState: 'live',
    muted: false,
    stop: vi.fn(),
    getSettings: () => ({ deviceId }),
    onended: null as (() => void) | null,
    onmute: null as (() => void) | null,
  }
  const stream = {
    getTracks: () => [track],
    getAudioTracks: () => [track],
  } as unknown as MediaStream
  return { track, stream }
}

function createRecorder() {
  const { track, stream } = microphone('original')
  const inputs = {
    acquireStream: vi.fn().mockResolvedValue(stream),
    selectDevice: vi.fn().mockResolvedValue(undefined),
  }
  const onInputChange = vi.fn()
  const onFinished = vi.fn()
  const manager = new RecorderManager(inputs as unknown as AudioInputManager, {
    onInputChange,
    onStateChange: vi.fn(),
    onFinished,
    onError: vi.fn(),
  })
  return { manager, onFinished, onInputChange, inputs, track }
}

async function startRecorder() {
  const recorder = createRecorder()
  const { manager } = recorder
  await manager.start('id', 'owner', file.name)
  return recorder
}

it('waits for microphone permission before starting Web Audio', async () => {
  const { manager, inputs } = createRecorder()
  const { stream, track } = microphone('allowed')
  const permission = Promise.withResolvers<MediaStream>()
  inputs.acquireStream.mockReturnValueOnce(permission.promise)

  const started = manager.start('id', 'owner', file.name)
  try {
    await vi.waitFor(() => expect(inputs.acquireStream).toHaveBeenCalledOnce())
    expect(mocks.resumeContext).not.toHaveBeenCalled()
    mocks.resumeContext.mockImplementationOnce(async () => {
      expect(track.stop).not.toHaveBeenCalled()
    })
    permission.resolve(stream)

    await started
    expect(manager.getState()).toBe('recording')
    expect(inputs.acquireStream).toHaveBeenCalledOnce()
    expect(mocks.resumeContext).toHaveBeenCalledOnce()
    expect(track.stop).not.toHaveBeenCalled()
  } finally {
    permission.resolve(stream)
    await started.catch(() => undefined)
    await manager.dispose()
  }
})

it.each(['NotFoundError', 'OverconstrainedError'])(
  'starts with the browser default when the preferred microphone fails with %s',
  async (name) => {
    const { manager, inputs, onInputChange } = createRecorder()
    const { stream, track } = microphone('working')
    const getUserMedia = vi
      .fn()
      .mockRejectedValueOnce(
        new DOMException('Requested device not found', name)
      )
      .mockResolvedValueOnce(stream)
    vi.stubGlobal('navigator', { mediaDevices: { getUserMedia } })
    const audioInputs = new AudioInputManager()
    inputs.acquireStream.mockImplementation(
      audioInputs.acquireStream.bind(audioInputs)
    )

    try {
      await manager.start('id', 'owner', file.name, 'missing')
      expect(getUserMedia.mock.calls).toEqual([
        [{ audio: { deviceId: { exact: 'missing' } } }],
        [{ audio: true }],
      ])
      expect(onInputChange).toHaveBeenCalledWith('working')
      expect(manager.getState()).toBe('recording')
      expect(track.stop).not.toHaveBeenCalled()
    } finally {
      await manager.dispose()
      audioInputs.dispose()
    }
  }
)

it('returns to idle when no microphone can be found and allows a later retry', async () => {
  const { manager, inputs } = createRecorder()
  const { stream } = microphone('working')
  const error = new DOMException('Requested device not found', 'NotFoundError')
  const getUserMedia = vi
    .fn()
    .mockRejectedValueOnce(error)
    .mockRejectedValueOnce(error)
    .mockRejectedValueOnce(error)
    .mockResolvedValueOnce(stream)
  vi.stubGlobal('navigator', { mediaDevices: { getUserMedia } })
  const audioInputs = new AudioInputManager()
  inputs.acquireStream.mockImplementation(
    audioInputs.acquireStream.bind(audioInputs)
  )

  try {
    await expect(
      manager.start('id', 'owner', file.name, 'missing')
    ).rejects.toBeInstanceOf(MicrophoneUnavailableError)
    expect(manager.getState()).toBe('idle')
    expect(mocks.openWriter).not.toHaveBeenCalled()

    await manager.start('next', 'owner', file.name, 'missing')
    expect(manager.getState()).toBe('recording')
  } finally {
    await manager.dispose()
    audioInputs.dispose()
  }
})

it('releases the acquired microphone if the audio context cannot be created', async () => {
  const { manager, track } = createRecorder()
  const logError = vi.spyOn(console, 'error').mockImplementation(() => {})
  vi.stubGlobal(
    'AudioContext',
    class {
      constructor() {
        throw new Error('Audio context unavailable')
      }
    }
  )

  try {
    await expect(manager.start('id', 'owner', file.name)).rejects.toThrow(
      'Audio context unavailable'
    )
    expect(logError).toHaveBeenCalledWith(
      '[Recording] Ogg recorder initialization failed',
      { recordingId: 'id', stage: 'audio-graph' },
      expect.objectContaining({ message: 'Audio context unavailable' })
    )
    expect(track.stop).toHaveBeenCalledOnce()
    expect(manager.getState()).toBe('idle')
  } finally {
    logError.mockRestore()
    await manager.dispose()
  }
})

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

it('allows a slow finalization to save the complete recording', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  const { manager } = await startRecorder()
  const finalized = Promise.withResolvers<void>()
  mocks.finalize.mockReturnValueOnce(finalized.promise)
  const stopped = manager.stop()

  try {
    await vi.advanceTimersByTimeAsync(15_000)
    expect(manager.getState()).toBe('stopping')
    finalized.resolve()
    await expect(stopped).resolves.toBe(true)
    expect(mocks.cancel).not.toHaveBeenCalled()
  } finally {
    finalized.resolve()
    await manager.dispose()
  }
})

it('logs the original interruption error with the recording ID', async () => {
  const { manager } = await startRecorder()
  const logError = vi.spyOn(console, 'error').mockImplementation(() => {})
  const error = new DOMException(
    'Recording storage failed',
    'QuotaExceededError'
  )
  mocks.finalize.mockRejectedValueOnce(error)

  try {
    await expect(manager.stop()).resolves.toBe(false)
    expect(logError).toHaveBeenCalledWith(
      '[Recording] Capture interrupted',
      { recordingId: 'id' },
      error
    )
  } finally {
    logError.mockRestore()
    await manager.dispose()
  }
})

it.each([false, true])(
  'waits for the finalization target to close (earlier failure: %s)',
  async (failed) => {
    const closeStarted = Promise.withResolvers<void>()
    const closed = Promise.withResolvers<void>()
    mocks.finalize.mockImplementationOnce(async () => {
      try {
        if (failed) throw new Error('Finalization failed')
      } finally {
        closeStarted.resolve()
        await closed.promise
      }
    })
    const { manager, onFinished } = await startRecorder()
    try {
      const stopped = manager.stop()
      await closeStarted.promise
      expect(mocks.disposeWriter).not.toHaveBeenCalled()
      expect(mocks.cancel).not.toHaveBeenCalled()
      closed.resolve()
      await expect(stopped).resolves.toBe(!failed)
      expect(mocks.disposeWriter).toHaveBeenCalledOnce()
      expect(onFinished).toHaveBeenCalledWith(
        'id',
        { file, durationMs: 1000 },
        failed
      )
    } finally {
      closed.resolve()
      await manager.dispose()
    }
  }
)

it('rejects a fallback stream for an explicit switch and keeps the original input', async () => {
  const { manager, inputs, track, onInputChange } = await startRecorder()
  const fallback = microphone('fallback')
  inputs.acquireStream.mockResolvedValueOnce(fallback.stream)
  try {
    await expect(manager.switchInput('requested')).rejects.toThrow(
      'does not match'
    )
    expect(fallback.track.stop).toHaveBeenCalledOnce()
    expect(track.stop).not.toHaveBeenCalled()
    expect(onInputChange.mock.calls).toEqual([['original']])
  } finally {
    await manager.dispose()
  }
})

it('allows automatic acquisition to fall back and requires an exact explicit request', async () => {
  const fallback = microphone('fallback')
  const getUserMedia = vi
    .fn()
    .mockRejectedValueOnce(new Error('Device unavailable'))
    .mockRejectedValueOnce(new Error('Device unavailable'))
    .mockResolvedValueOnce(fallback.stream)
  vi.stubGlobal('navigator', { mediaDevices: { getUserMedia } })
  const inputs = new AudioInputManager()
  await inputs.selectDevice('requested')
  await expect(inputs.acquireStream('requested')).rejects.toThrow(
    'Device unavailable'
  )
  expect(getUserMedia).toHaveBeenCalledOnce()
  await expect(inputs.acquireStream()).resolves.toBe(fallback.stream)
  expect(getUserMedia).toHaveBeenLastCalledWith({ audio: true })
})

it('does not retry a denied microphone request when startup fallback is enabled', async () => {
  const error = new DOMException('Permission denied', 'NotAllowedError')
  const getUserMedia = vi.fn().mockRejectedValue(error)
  vi.stubGlobal('navigator', { mediaDevices: { getUserMedia } })
  const inputs = new AudioInputManager()

  await expect(
    inputs.acquireStream('requested', { allowFallback: true })
  ).rejects.toBe(error)
  expect(getUserMedia).toHaveBeenCalledOnce()
})

it('stops while microphone acquisition is pending and releases the late stream', async () => {
  const { manager, inputs, onInputChange } = await startRecorder()
  const pending = Promise.withResolvers<MediaStream>()
  const replacement = microphone('replacement')
  inputs.acquireStream.mockReturnValueOnce(pending.promise)
  const switched = manager.switchInput('replacement')
  await expect(manager.stop()).resolves.toBe(true)
  pending.resolve(replacement.stream)
  await switched
  expect(replacement.track.stop).toHaveBeenCalledOnce()
  expect(onInputChange.mock.calls).toEqual([['original']])
  await manager.dispose()
})

it('fails startup if the input ends while opening storage', async () => {
  const { manager, track } = createRecorder()
  const opening = Promise.withResolvers<void>()
  mocks.openWriter.mockReturnValueOnce(opening.promise)
  const started = manager.start('id', 'owner', file.name)
  const failed = expect(started).rejects.toThrow(
    'Microphone disconnected during startup'
  )
  await vi.waitFor(() => expect(mocks.openWriter).toHaveBeenCalledOnce())
  track.readyState = 'ended'
  track.onended?.()
  opening.resolve()
  await failed
  expect(mocks.disposeWriter).toHaveBeenCalledOnce()
  expect(manager.getState()).toBe('idle')
  await manager.dispose()
})

it('closes startup gaps and automatically resumes after pausing for a longer capture gap', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  const { manager, onFinished } = createRecorder()
  const outputStarted = Promise.withResolvers<void>()
  mocks.startOutput.mockImplementationOnce(async () => outputStarted.resolve())
  const started = manager.start('id', 'owner', file.name)

  try {
    await outputStarted.promise
    // The encoder has opened, but the writer has yet to flush any audio.
    expect(mocks.capture(0, 0.02)).toBe(0)
    await vi.advanceTimersByTimeAsync(8000)
    expect(mocks.capture(8, 0.02)).toBeCloseTo(0.02)
    await vi.advanceTimersByTimeAsync(1000)
    expect(mocks.capture(9, 0.02)).toBeCloseTo(0.04)
    expect(manager.getState()).toBe('starting')

    mocks.writePage()
    mocks.flush()
    await started
    expect(manager.getState()).toBe('recording')
    expect(mocks.capture(9.02, 0.02)).toBeCloseTo(0.06)
    // Keep elapsed time in the file after startup, including a 10-second gap.
    expect(mocks.capture(19.04, 0.02)).toBeCloseTo(10.08)
    expect(manager.getState()).toBe('recording')
    expect(mocks.capture(29.08, 0.02)).toBeCloseTo(10.1)
    expect(manager.getState()).toBe('recovering')
    expect(mocks.pauseSource).toHaveBeenCalledOnce()

    await vi.advanceTimersByTimeAsync(1499)
    expect(manager.getState()).toBe('recovering')
    expect(mocks.resumeSource).not.toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(1)
    expect(manager.getState()).toBe('recording')
    expect(mocks.resumeSource).toHaveBeenCalledOnce()
    expect(mocks.capture(29.1, 0.02)).toBeCloseTo(10.12)
    expect(onFinished).not.toHaveBeenCalled()
    expect(mocks.openWriter).toHaveBeenCalledOnce()
  } finally {
    if (manager.getState() === 'starting') {
      mocks.writePage()
      mocks.flush()
    }
    await started.catch(() => undefined)
    await manager.dispose()
  }
})

it('saves the same recording and cancels automatic resume when stopped during recovery', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  const { manager, onFinished } = await startRecorder()

  try {
    mocks.capture(0, 0.02)
    mocks.capture(12, 0.02)
    expect(manager.getState()).toBe('recovering')

    await expect(manager.stop()).resolves.toBe(true)
    await vi.advanceTimersByTimeAsync(1500)
    expect(manager.getState()).toBe('stopped')
    expect(mocks.resumeSource).not.toHaveBeenCalled()
    expect(onFinished).toHaveBeenCalledWith(
      'id',
      { file, durationMs: 1000 },
      false
    )
  } finally {
    await manager.dispose()
  }
})

it('releases the microphone and returns to idle when the first audio flush takes 10 seconds', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  const { manager, track } = createRecorder()
  const outputStarted = Promise.withResolvers<void>()
  mocks.startOutput.mockImplementationOnce(async () => outputStarted.resolve())
  const rejected = expect(
    manager.start('id', 'owner', file.name)
  ).rejects.toThrow('Audio did not reach local storage')

  await outputStarted.promise
  await vi.advanceTimersByTimeAsync(9999)
  expect(manager.getState()).toBe('starting')
  await vi.advanceTimersByTimeAsync(1)
  await rejected
  expect(track.stop).toHaveBeenCalledOnce()
  expect(manager.getState()).toBe('idle')
  await manager.dispose()
})

it('keeps recording while encoding and flushes progress on a lagging timeline', async () => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval', 'performance'] })
  const { manager } = await startRecorder()
  try {
    for (let second = 0; second < 8; second++) {
      mocks.encode(second * 0.1)
      mocks.flush()
      await vi.advanceTimersByTimeAsync(1000)
    }
    expect(manager.getState()).toBe('recording')
    await vi.advanceTimersByTimeAsync(9000)
    expect(manager.getState()).toBe('recording')
    await vi.advanceTimersByTimeAsync(1000)
    expect(manager.getState()).toBe('error')
  } finally {
    await manager.dispose()
  }
})

it('starts the muted-input timeout at resume when the input muted during pause', async () => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval', 'performance'] })
  const { manager, track } = await startRecorder()
  try {
    await manager.pause()
    track.onmute?.()
    await vi.advanceTimersByTimeAsync(10_000)
    await manager.resume()
    for (let second = 0; second < 10; second++) {
      mocks.encode(second)
      mocks.flush()
      await vi.advanceTimersByTimeAsync(1000)
    }
    expect(manager.getState()).toBe('recording')
    mocks.encode(10)
    mocks.flush()
    await vi.advanceTimersByTimeAsync(1000)
    expect(manager.getState()).toBe('error')
  } finally {
    await manager.dispose()
  }
})
