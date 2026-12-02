import {
  AudioSample,
  canEncodeAudio,
  MediaStreamAudioTrackSource,
  OggOutputFormat,
  Output,
  Quality,
  StreamTarget,
} from 'mediabunny'
import {
  isMissingAudioInputError,
  type AudioInputManager,
} from './AudioInputManager'
import { acquireRecordingLock, openRecording } from './opfs'
import { OpfsWriter } from './OpfsWriter'
import { inspectRecording } from './recoverOgg'
import { OPUS_BITRATE } from './RecordingStorageMonitor'
import { isRecordingSessionActive, type RecorderLifecycleState } from './types'

const SAMPLE_RATE = 48_000
const STALL_TIMEOUT_MS = 10_000
const FIRST_FLUSH_TIMEOUT_MS = 10_000
// Leave time to drain the encoder as well as close the storage worker.
const FINALIZE_TIMEOUT_MS = 20_000
const MONITOR_INTERVAL_MS = 1000
const MAX_UNFLUSHED_BYTES = 512 * 1024
const STARTUP_GAP_TRIM_SECONDS = 0.25
const CAPTURE_RECOVERY_GAP_SECONDS = 10
const CAPTURE_RECOVERY_PAUSE_MS = 1500
const quality = new Quality({ bitrate: OPUS_BITRATE })

/** Microphone acquisition failed before the audio graph or storage was opened. */
export class MicrophoneUnavailableError extends Error {}

/**
 * Probe native mono Opus encoding and the APIs needed to save it during capture.
 * The storage worker still has to open a real sync handle before recording can start.
 */
export async function supportsOpusRecording() {
  if (
    !globalThis.isSecureContext ||
    !navigator.mediaDevices?.getUserMedia ||
    !navigator.storage?.getDirectory ||
    !navigator.locks?.request ||
    typeof Worker === 'undefined' ||
    typeof AudioContext === 'undefined' ||
    typeof AudioData === 'undefined' ||
    typeof AudioDecoder === 'undefined' ||
    typeof AudioEncoder === 'undefined'
  )
    return false

  try {
    return await canEncodeAudio('opus', {
      numberOfChannels: 1,
      sampleRate: SAMPLE_RATE,
      quality,
    })
  } catch {
    return false
  }
}

function withTimeout<T>(
  operation: Promise<T>,
  timeoutMs: number,
  message: string
) {
  let timer: ReturnType<typeof setTimeout>
  return Promise.race([
    operation,
    new Promise<never>((_, reject) => {
      timer = setTimeout(() => reject(new Error(message)), timeoutMs)
    }),
  ]).finally(() => clearTimeout(timer))
}

const playSound = (name: 'start' | 'stop') => {
  void new Audio(`/assets/sounds/${name}_recording.ogg`)
    .play()
    .catch(() => undefined)
}

type RecordingResult = Awaited<ReturnType<typeof inspectRecording>>['audio']
type Callbacks = {
  onInputChange: (deviceId: string) => void
  onStateChange: (state: RecorderLifecycleState) => void
  onFinished: (
    id: string,
    result: RecordingResult,
    interrupted: boolean
  ) => void
  onError: (error: unknown) => void
}

type Session = {
  id: string
  ownerId: string
  filename: string
  output: Output
  source: MediaStreamAudioTrackSource
  writer: OpfsWriter
  releaseLock: () => Promise<void>
  lastFlush: number
  bytes: number
  audioSeconds: number
  lastEncodedProgress: number
  flushedAudioSeconds: number
  resumedAt: number
  monitor?: ReturnType<typeof setInterval>
  recoveryTimer?: ReturnType<typeof setTimeout>
  error?: Error
}

/**
 * Owns the audio graph and one recording session at a time. The analyser and
 * the encoder share a stable destination graph so the input can change mid-file.
 * Lifecycle operations share a queue with asynchronous failure cleanup.
 */
export class RecorderManager {
  private state: RecorderLifecycleState = 'idle'
  private disposed = false
  private operationQueue = Promise.resolve()
  private session?: Session
  private audioContext?: AudioContext
  private destination?: MediaStreamAudioDestinationNode
  private analyser?: AnalyserNode
  private sourceNode?: MediaStreamAudioSourceNode
  private inputStream?: MediaStream
  private inputMutedSince?: number
  private onStartingInputEnded?: () => void
  private switchRequest = 0

  constructor(
    private readonly inputs: AudioInputManager,
    private readonly callbacks: Callbacks
  ) {
    document.addEventListener('visibilitychange', this.handleVisibilityChange)
  }

  getState() {
    return this.state
  }

  isDisposed() {
    return this.disposed
  }

  getAnalyserNode() {
    return this.analyser ?? null
  }

  getWrittenBytes() {
    return this.session?.bytes ?? 0
  }

  private setState(state: RecorderLifecycleState) {
    this.state = state
    this.callbacks.onStateChange(state)
  }

  private enqueue<T>(operation: () => T | Promise<T>) {
    const run = this.operationQueue.then(operation)
    // A failed operation still leaves the queue available for cleanup or retry.
    this.operationQueue = run.then(
      () => undefined,
      () => undefined
    )
    return run
  }

  /** Take ownership of the stream and stop its tracks if connecting fails. */
  private connectInput(stream: MediaStream, requestedDeviceId?: string) {
    if (
      this.disposed ||
      !this.audioContext ||
      !this.analyser ||
      !this.destination
    ) {
      stream.getTracks().forEach((track) => track.stop())
      throw new Error('Recording audio graph has closed')
    }

    const track = stream.getAudioTracks()[0]
    if (!track || track.readyState === 'ended') {
      stream.getTracks().forEach((track) => track.stop())
      throw new Error('Microphone is unavailable')
    }
    const device = track.getSettings().deviceId
    if (requestedDeviceId !== undefined && device !== requestedDeviceId) {
      stream.getTracks().forEach((inputTrack) => inputTrack.stop())
      throw new Error(
        'The acquired microphone does not match the requested device'
      )
    }

    let source: MediaStreamAudioSourceNode
    try {
      source = this.audioContext.createMediaStreamSource(stream)
      source.connect(this.analyser)
      source.connect(this.destination)
    } catch (error) {
      stream.getTracks().forEach((inputTrack) => inputTrack.stop())
      throw error
    }
    this.disconnectInput()
    this.inputStream = stream
    this.sourceNode = source
    this.inputMutedSince = track.muted ? performance.now() : undefined
    track.onmute = () => {
      this.inputMutedSince = performance.now()
      console.warn('[Recording] Microphone muted')
    }
    track.onunmute = () => {
      this.inputMutedSince = undefined
    }
    track.onended = this.handleInputEnded
    if (device) {
      this.callbacks.onInputChange(device)
      // Refresh device labels without holding up recorder lifecycle operations.
      void this.inputs.selectDevice(device).catch(() => undefined)
    }
    return track
  }

  private disconnectInput() {
    this.sourceNode?.disconnect()
    this.sourceNode = undefined
    this.inputStream?.getTracks().forEach((track) => {
      track.onended = null
      track.onmute = null
      track.onunmute = null
      track.stop()
    })
    this.inputStream = undefined
    this.inputMutedSince = undefined
  }

  private async closeAudioGraph() {
    this.disconnectInput()
    this.destination?.stream.getTracks().forEach((track) => track.stop())
    this.destination?.disconnect()
    this.analyser?.disconnect()
    const context = this.audioContext
    this.audioContext = undefined
    this.destination = undefined
    this.analyser = undefined
    if (context && context.state !== 'closed') {
      await context
        .close()
        .catch(() => console.warn('[Recording] Audio context could not close'))
    }
  }

  private handleInputEnded = () => {
    if (this.onStartingInputEnded) {
      this.onStartingInputEnded()
      return
    }
    const session = this.session
    if (!session) return
    console.warn('[Recording] Microphone disconnected', {
      recordingId: session.id,
    })
    void this.switchInput().catch(() =>
      this.fail(session, new Error('Microphone disconnected'))
    )
  }

  private handleVisibilityChange = () => {
    if (document.visibilityState !== 'visible' || this.state !== 'recording')
      return
    const session = this.session
    void this.audioContext?.resume().catch(() => {
      if (session)
        this.fail(session, new Error('Microphone capture could not resume'))
    })
  }

  /**
   * Resolve after the first page containing audio has been flushed to OPFS.
   * The preferred input can fall back to the browser's default if unavailable.
   * Reject with MicrophoneUnavailableError if no microphone could be found.
   */
  async start(
    id: string,
    ownerId: string,
    filename: string,
    preferredDeviceId?: string
  ) {
    return this.enqueue(async () => {
      if (this.disposed || this.session)
        throw new Error('Recorder is unavailable')
      this.setState('starting')
      console.info('[Recording] Opening microphone and local storage', {
        recordingId: id,
      })
      const firstFlush = Promise.withResolvers<void>()
      // Errors can arrive while setup is still opening the worker or the audio source.
      void firstFlush.promise.catch(() => undefined)
      this.onStartingInputEnded = () =>
        firstFlush.reject(new Error('Microphone disconnected during startup'))
      let stage = 'microphone'
      let pendingInput: MediaStream | undefined
      let releaseLock: (() => Promise<void>) | undefined
      let writer: OpfsWriter | undefined
      let output: Output | undefined
      try {
        // WebKit can start Web Audio without a fresh gesture while the page
        // is actively capturing. Keep the stream that grants permission open.
        const stream = await this.inputs.acquireStream(preferredDeviceId, {
          allowFallback: true,
        })
        pendingInput = stream
        if (this.disposed) throw new Error('Recorder is unavailable')

        stage = 'audio-graph'
        this.audioContext = new AudioContext({ sampleRate: SAMPLE_RATE })
        this.destination = this.audioContext.createMediaStreamDestination()
        this.destination.channelCount = 1
        this.analyser = this.audioContext.createAnalyser()
        this.analyser.fftSize = 512
        this.analyser.smoothingTimeConstant = 0.2
        pendingInput = undefined // connectInput takes ownership
        const inputTrack = this.connectInput(stream)
        await withTimeout(
          this.audioContext.resume(),
          STALL_TIMEOUT_MS,
          'Audio context did not start'
        )
        const ensureInputIsLive = () => {
          if (inputTrack.readyState === 'ended')
            throw new Error('Microphone disconnected during startup')
        }
        ensureInputIsLive()

        stage = 'storage-lock'
        releaseLock = await acquireRecordingLock(id)
        if (this.disposed) throw new Error('Recorder is unavailable')

        let session: Session | undefined
        // Match each completed page with a durable byte offset. The worker
        // acknowledges writes separately from flushes, and headers carry no audio.
        const pendingPages: { end: number; seconds: number }[] = []
        let nextSampleAt: number | undefined
        let skippedGapSeconds = 0
        let preSkip = 0
        const fail = (error: Error) => {
          firstFlush.reject(error)
          if (session) this.fail(session, error)
        }
        writer = new OpfsWriter((bytes) => {
          if (!session) return
          session.bytes = bytes
          session.lastFlush = performance.now()
          while (pendingPages[0] && pendingPages[0].end <= bytes) {
            session.flushedAudioSeconds = pendingPages.shift()!.seconds
          }
          if (session.flushedAudioSeconds > 0) firstFlush.resolve()
        }, fail)
        stage = 'storage-open'
        await writer.open(id, ownerId)
        ensureInputIsLive()

        const source = new MediaStreamAudioTrackSource(
          this.destination.stream.getAudioTracks()[0],
          {
            codec: 'opus',
            quality,
            transform: {
              process: (sample) => {
                const gap =
                  nextSampleAt === undefined
                    ? 0
                    : sample.timestamp - nextSampleAt
                if (session && session.flushedAudioSeconds > 0) {
                  console.log(gap)
                  if (gap > CAPTURE_RECOVERY_GAP_SECONDS) {
                    // Skip the missing input so the encoder can drain its
                    // backlog without first encoding several seconds of silence.
                    skippedGapSeconds += gap
                    this.pauseForGap(session, gap)
                  }
                } else if (gap > STARTUP_GAP_TRIM_SECONDS) {
                  // Encoder warm-up can drop samples. Close startup gaps so
                  // silence inserted by Mediabunny cannot trigger first flush.
                  skippedGapSeconds += gap
                }
                nextSampleAt = sample.timestamp + sample.duration
                if (skippedGapSeconds > 0) {
                  sample.setTimestamp(sample.timestamp - skippedGapSeconds)
                }
                // The destination is mono. Mediabunny's ScriptProcessor path can
                // duplicate it into two channels, so take one plane if needed.
                // Its general resampler batches five seconds even at equal rates.
                if (sample.numberOfChannels === 1) return sample
                const mono = new Float32Array(sample.numberOfFrames)
                sample.copyTo(mono, { planeIndex: 0, format: 'f32-planar' })
                return new AudioSample({
                  data: mono,
                  format: 'f32-planar',
                  numberOfChannels: 1,
                  sampleRate: sample.sampleRate,
                  timestamp: sample.timestamp,
                })
              },
            },
            onEncodedPacket: (packet) => {
              const end = packet.timestamp + packet.duration
              if (session && end > session.audioSeconds) {
                session.audioSeconds = end
                session.lastEncodedProgress = performance.now()
              }
            },
          }
        )
        void source.errorPromise.catch(fail)
        output = new Output({
          format: new OggOutputFormat({
            maximumPageDuration: 0.5,
            onPage: (data, position) => {
              const header = new DataView(
                data.buffer,
                data.byteOffset,
                data.byteLength
              )
              // Page zero contains OpusHead. Later granule positions count
              // 48 kHz samples, including encoder delay recorded as pre-skip.
              if (header.getUint32(18, true) === 0)
                preSkip = header.getUint16(27 + data[26] + 10, true)
              const seconds =
                (Number(header.getBigInt64(6, true)) - preSkip) / SAMPLE_RATE
              if (seconds <= 0) return
              const end = position + data.byteLength
              if (session && end - session.bytes > MAX_UNFLUSHED_BYTES) {
                throw new Error('Unflushed recording data exceeded the limit')
              }
              pendingPages.push({ end, seconds })
            },
          }),
          target: new StreamTarget(writer.stream),
        })
        output.addAudioTrack(source)
        const now = performance.now()
        session = {
          id,
          ownerId,
          filename,
          output,
          source,
          writer,
          releaseLock,
          bytes: 0,
          lastFlush: now,
          audioSeconds: 0,
          lastEncodedProgress: now,
          flushedAudioSeconds: 0,
          resumedAt: now,
        }
        this.session = session
        stage = 'first-flush'
        await withTimeout(
          Promise.all([output.start(), firstFlush.promise]),
          // Give slow devices more time to warm up the encoder and flush audio.
          FIRST_FLUSH_TIMEOUT_MS,
          'Audio did not reach local storage'
        )
        ensureInputIsLive()
        if (this.disposed || session.error)
          throw session.error ?? new Error('Recorder is unavailable')
        session.monitor = setInterval(
          () => this.checkProgress(session!),
          MONITOR_INTERVAL_MS
        )
        console.info('[Recording] Ogg Opus capture started', {
          recordingId: id,
          startupGapMs: Math.round(skippedGapSeconds * 1000),
        })
        playSound('start')
        this.setState('recording')
      } catch (error) {
        console.error(
          '[Recording] Ogg recorder initialization failed',
          { recordingId: id, stage },
          error
        )
        this.session = undefined
        // Cancel before terminating the worker so the stream can close and flush.
        if (output) await this.cancelOutput(output)
        writer?.dispose()
        pendingInput?.getTracks().forEach((track) => track.stop())
        await this.closeAudioGraph()
        await releaseLock?.()
        this.setState('idle')
        if (stage === 'microphone' && isMissingAudioInputError(error)) {
          throw new MicrophoneUnavailableError('No microphone could be found', {
            cause: error,
          })
        }
        throw error
      } finally {
        this.onStartingInputEnded = undefined
      }
    })
  }

  /** Detect stalled capture or storage even when neither reports an error. */
  private checkProgress(session: Session) {
    if (this.state !== 'recording') return
    const now = performance.now()
    // ScriptProcessor timestamps count delivered buffers. Dropped input can
    // leave the timeline behind wall time even while encoding and flushes progress.
    const encodingIdleMs = now - session.lastEncodedProgress
    if (
      now - session.lastFlush > STALL_TIMEOUT_MS ||
      encodingIdleMs > STALL_TIMEOUT_MS ||
      (this.inputMutedSince !== undefined &&
        now - Math.max(this.inputMutedSince, session.resumedAt) >
          STALL_TIMEOUT_MS)
    ) {
      console.warn('[Recording] Capture stalled', {
        recordingId: session.id,
        encodingIdleSeconds: Math.round(encodingIdleMs / 1000),
        persistenceLagSeconds: Math.round(
          session.audioSeconds - session.flushedAudioSeconds
        ),
      })
      this.fail(
        session,
        new Error('Microphone capture or recording storage stopped progressing')
      )
    }
  }

  private fail(session: Session, error: Error) {
    if (session !== this.session || session.error) return
    session.error = error
    if (isRecordingSessionActive(this.state)) {
      this.setState('stopping')
    }
    void this.enqueue(async () => {
      if (session === this.session) await this.finish(session, true)
    })
  }

  /** Pause intake while already queued audio continues through the pipeline. */
  private pauseForGap(session: Session, gap: number) {
    if (this.disposed || session !== this.session || this.state !== 'recording')
      return
    // Pause synchronously so incoming samples cannot add to the encoder queue
    // before the warning is shown. Stop and any automatic resume share the queue.
    session.source.pause()
    this.setState('recovering')
    console.warn('[Recording] Capture paused to recover from an audio gap', {
      recordingId: session.id,
      audioGapMs: Math.round(gap * 1000),
    })
    session.recoveryTimer = setTimeout(() => {
      void this.enqueue(() => {
        if (
          !this.disposed &&
          this.session === session &&
          this.state === 'recovering'
        ) {
          this.resumeSession(session)
        }
      })
    }, CAPTURE_RECOVERY_PAUSE_MS)
  }

  async pause() {
    await this.enqueue(async () => {
      if (!this.session || this.state !== 'recording') return
      this.session.source.pause()
      console.info('[Recording] Capture paused', {
        recordingId: this.session.id,
      })
      playSound('stop')
      this.setState('paused')
    })
  }

  async resume() {
    await this.enqueue(async () => {
      if (!this.session || this.state !== 'paused') return
      this.resumeSession(this.session)
    })
  }

  private resumeSession(session: Session) {
    // Start a new watchdog window so time spent paused does not count as lag.
    session.resumedAt = performance.now()
    session.lastFlush = session.resumedAt
    session.lastEncodedProgress = session.resumedAt
    playSound('start')
    session.source.resume()
    console.info('[Recording] Capture resumed', { recordingId: session.id })
    this.setState('recording')
  }

  /**
   * Keep the current input connected until its replacement is ready and verified.
   * A newer switch or the end of the session invalidates pending acquisitions.
   */
  async switchInput(deviceId?: string) {
    const session = this.session
    if (!session || this.disposed) return
    const request = ++this.switchRequest
    const isCurrent = () =>
      session === this.session &&
      request === this.switchRequest &&
      !this.disposed &&
      isRecordingSessionActive(this.state)
    if (!isCurrent()) return
    const operation = {
      recordingId: session.id,
      fallback: deviceId === undefined,
    }
    console.info('[Recording] Acquiring replacement microphone', operation)
    let stream: MediaStream
    try {
      stream = await this.inputs.acquireStream(deviceId)
    } catch (error) {
      if (isCurrent()) throw error
      return
    }
    const connected =
      isCurrent() &&
      (await this.enqueue(() => {
        if (!isCurrent()) return false
        this.connectInput(stream, deviceId)
        return true
      }))
    if (connected) {
      console.info('[Recording] Microphone switched', operation)
    } else {
      stream.getTracks().forEach((track) => track.stop())
    }
  }

  async stop() {
    return this.enqueue(async () =>
      this.session ? this.finish(this.session, false) : false
    )
  }

  private async cancelOutput(output: Output) {
    try {
      await withTimeout(
        output.cancel(),
        FINALIZE_TIMEOUT_MS,
        'Recording cancellation timed out'
      )
    } catch {
      console.warn('[Recording] Output could not be cancelled cleanly')
    }
  }

  /**
   * Drain capture and close the writer before inspecting the on-disk audio.
   * If finalization fails, still publish any valid prefix as an interrupted recording.
   */
  private async finish(session: Session, interrupted: boolean) {
    const wasRecording = this.state === 'recording'
    this.setState('stopping')
    clearInterval(session.monitor)
    clearTimeout(session.recoveryTimer)
    console.info('[Recording] Saving audio locally', {
      recordingId: session.id,
      interrupted,
    })
    let error = session.error
    let result: RecordingResult = null
    try {
      session.source.close()
      await withTimeout(
        session.output.finalize(),
        FINALIZE_TIMEOUT_MS,
        'Recording finalization timed out'
      )
    } catch (reason) {
      error ??=
        reason instanceof Error
          ? reason
          : new Error('Recording finalization failed')
      // If finalization is in flight, Mediabunny cancellation waits for its
      // target close. Otherwise cancellation closes the target itself.
      await this.cancelOutput(session.output)
    } finally {
      session.writer.dispose()
      await this.closeAudioGraph()
    }

    let failure: Error | undefined
    try {
      try {
        const file = await openRecording(session.id, session.ownerId)
        result = (await inspectRecording(file, session.filename)).audio
        if (result && result.file.size !== file.size) {
          error ??= new Error('Recording ended with an incomplete Ogg page')
        }
      } catch (reason) {
        error ??=
          reason instanceof Error
            ? reason
            : new Error('Recording could not be read')
      }
      if (!result) error ??= new Error('No complete audio was found')
      failure = error ?? session.error
      if (failure) {
        console.error(
          '[Recording] Capture interrupted',
          { recordingId: session.id },
          failure
        )
        this.callbacks.onError(failure)
      }
      if (result) {
        console.info('[Recording] Audio saved locally', {
          recordingId: session.id,
          durationMs: Math.round(result.durationMs),
          bytes: result.file.size,
          interrupted: interrupted || Boolean(failure),
          durationDifferenceSeconds: Math.round(
            session.audioSeconds - result.durationMs / 1000
          ),
        })
      }
      // Publish before release so an available upload queue can request the
      // lock before another tab discovers the file.
      this.callbacks.onFinished(
        session.id,
        result,
        interrupted || Boolean(failure)
      )
    } finally {
      this.session = undefined
      await session.releaseLock()
    }
    this.setState(failure ? 'error' : 'stopped')
    if (wasRecording && !this.disposed) playSound('stop')
    return !failure
  }

  async dispose() {
    if (this.disposed) return
    this.disposed = true
    document.removeEventListener(
      'visibilitychange',
      this.handleVisibilityChange
    )
    await this.enqueue(async () => {
      if (this.session) await this.finish(this.session, true)
    })
  }
}
