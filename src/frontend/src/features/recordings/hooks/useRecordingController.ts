import { useConfig } from '@/api/useConfig.ts'
import { AudioInputManager } from '@/features/recordings/recorder'
import { OGG_MIME_TYPE } from '@/features/recordings/recorder/opfs'
import {
  RecorderManager,
  supportsOpusRecording,
} from '@/features/recordings/recorder/RecorderManager'
import {
  estimateRecordingCapacity,
  requestPersistentStorage,
  STORAGE_CHECK_INTERVAL_MS,
} from '@/features/recordings/recorder/RecordingStorageMonitor'
import type { RecorderLifecycleState } from '@/features/recordings/recorder/types'
import {
  recoverFailedRecording,
  requireRecordingOwner,
  useLocalRecordingsStore,
} from '@/features/recordings/store/useLocalRecordingsStore.ts'
import { useSettingsStore } from '@/features/settings/settingsStore'
import { useCallback, useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'

type RecordingError =
  | 'record:alerts.storageQuotaExceeded'
  | 'record:errors.insufficientRecordingStorage'
  | 'record:errors.microphonePermissionDenied'
  | 'record:errors.microphonePermissionRequired'
  | 'record:errors.microphoneSwitchFailed'
  | 'record:errors.recordingFailed'
  | 'record:errors.recordingAccountChanged'
  | 'record:errors.recordingFormatDisabled'
  | 'record:errors.recordingInterrupted'
  | 'record:errors.unsupportedRecording'

/**
 * Connects the recording UI to the recorder lifecycle and the local upload queue.
 * The UI timer tracks elapsed capture time. The queue receives the duration
 * and byte count from the inspected file after recording stops.
 */
export function useRecordingController(autoStart = false) {
  const { t } = useTranslation(['record'])
  const { data: appConfig } = useConfig()
  const ownerId = useLocalRecordingsStore((state) => state.activeOwnerId)
  const recorderRef = useRef<RecorderManager | null>(null)
  const inputsRef = useRef<AudioInputManager | null>(null)
  const startingRef = useRef(false)
  const captureOwner = useRef<string | null>(null)
  const splitInFlight = useRef(false)
  const startedAt = useRef<number | null>(null)
  const accumulatedMs = useRef(0)
  const [recorderState, setRecorderState] =
    useState<RecorderLifecycleState>('idle')
  const [selectedAudioInputId, setSelectedAudioInputId] = useState('')
  const [audioInputs, setAudioInputs] = useState<MediaDeviceInfo[]>([])
  const [recordingDurationMs, setRecordingDurationMs] = useState(0)
  const [analyserNode, setAnalyserNode] = useState<AnalyserNode | null>(null)
  const [recordingError, setRecordingError] = useState<RecordingError | null>(
    null
  )
  const [recordingWarning, setRecordingWarning] = useState<string | null>(null)

  useEffect(() => {
    const inputs = new AudioInputManager()
    const recorder = new RecorderManager(inputs, {
      onStateChange: (nextState) => {
        if (recorderRef.current !== recorder) return
        const now = performance.now()
        if (nextState === 'recording') {
          startedAt.current ??= now
        } else if (startedAt.current !== null) {
          accumulatedMs.current += now - startedAt.current
          startedAt.current = null
          setRecordingDurationMs(accumulatedMs.current)
        }
        setRecorderState(nextState)
        setAnalyserNode(
          nextState === 'recording' || nextState === 'paused'
            ? recorder.getAnalyserNode()
            : null
        )
      },
      onFinished: (id, result, interrupted) => {
        const store = useLocalRecordingsStore.getState()
        if (result) {
          // A clean stop enters the upload queue. Interrupted audio stays local
          // until the user chooses to retry it from the recordings list.
          store.updateRecording(id, {
            status:
              interrupted ||
              store.getRecordingById(id)?.ownerId !== store.activeOwnerId
                ? 'exited'
                : 'stopped',
            totalBytes: result.file.size,
            durationMs: result.durationMs,
          })
        } else {
          const owner = store.getRecordingById(id)?.ownerId
          if (owner) void recoverFailedRecording(id, owner)
        }
        if (recorderRef.current === recorder && result)
          setRecordingDurationMs(result.durationMs)
      },
      onError: (error) => {
        if (recorderRef.current !== recorder) return
        setRecordingError(
          error instanceof DOMException && error.name === 'QuotaExceededError'
            ? 'record:alerts.storageQuotaExceeded'
            : 'record:errors.recordingInterrupted'
        )
      },
    })
    recorderRef.current = recorder
    inputsRef.current = inputs
    const unsubscribe = inputs.subscribe((devices) => {
      setAudioInputs(devices)
      setSelectedAudioInputId((id) =>
        devices.some((device) => device.deviceId === id)
          ? id
          : (devices[0]?.deviceId ?? '')
      )
    })
    return () => {
      recorderRef.current = null
      inputsRef.current = null
      unsubscribe()
      void recorder.dispose().finally(() => inputs.dispose())
    }
    // Error keys are translated at render time so locale changes keep this session.
  }, [])

  // Stop the original session when switching accounts. Its audio remains
  // attached to the original owner, and an auth refresh cannot restart capture.
  useEffect(() => {
    const recorder = recorderRef.current
    if (captureOwner.current && captureOwner.current !== ownerId && recorder) {
      void recorder.stop()
    }
  }, [ownerId])

  useEffect(() => {
    if (recorderState !== 'recording') return
    const timer = window.setInterval(() => {
      if (startedAt.current !== null) {
        setRecordingDurationMs(
          accumulatedMs.current + performance.now() - startedAt.current
        )
      }
    }, 250)
    return () => window.clearInterval(timer)
  }, [recorderState])

  const startRecording = useCallback(async () => {
    const recorder = recorderRef.current
    const inputs = inputsRef.current
    if (
      !recorder ||
      !inputs ||
      !ownerId ||
      startingRef.current ||
      !['idle', 'stopped', 'error'].includes(recorder.getState())
    )
      return

    startingRef.current = true
    captureOwner.current = ownerId
    let recordingId: string | undefined
    const isCurrent = () =>
      recorderRef.current === recorder &&
      useLocalRecordingsStore.getState().activeOwnerId === ownerId
    setRecorderState('starting')
    setRecordingDurationMs(0)
    setRecordingError(null)
    setRecordingWarning(null)
    accumulatedMs.current = 0
    startedAt.current = null
    try {
      if (!(await supportsOpusRecording())) {
        if (isCurrent()) setRecordingError('record:errors.unsupportedRecording')
        return
      }
      const formats = appConfig?.audio_recording
      if (
        (formats?.allowed_extensions &&
          !formats.allowed_extensions.includes('.ogg')) ||
        (formats?.allowed_mimetypes &&
          !formats.allowed_mimetypes.includes(OGG_MIME_TYPE))
      ) {
        if (isCurrent())
          setRecordingError('record:errors.recordingFormatDisabled')
        return
      }
      const capacity = await estimateRecordingCapacity(0)
      if (!isCurrent()) return
      if (capacity?.level === 'stop') {
        setRecordingError('record:errors.insufficientRecordingStorage')
        return
      }
      if (capacity?.level === 'warn')
        setRecordingWarning(
          t('record:alerts.recordingStorageWarning', {
            count: capacity.minutes,
          })
        )

      const permission = await inputs.getPermissionState()
      if (!isCurrent()) return
      if (permission === 'denied') {
        setRecordingError('record:errors.microphonePermissionDenied')
        return
      }
      if (permission === 'prompt' && !(await inputs.requestPermission())) {
        if (isCurrent())
          setRecordingError('record:errors.microphonePermissionRequired')
        return
      }
      if (!isCurrent()) return

      await requireRecordingOwner(ownerId)
      if (!isCurrent()) return
      requestPersistentStorage()
      recordingId = crypto.randomUUID()
      const createdAt = Date.now()
      // @ts-expect-error bad inference on formatDateTimeStatic
      const filename = `${t('record:recordingPrefix')} ${t('shared:utils.formatDateTimeStatic', { value: createdAt })}.ogg`
      useLocalRecordingsStore.getState().upsertRecording({
        id: recordingId,
        ownerId,
        storage: 'opfs',
        createdAt,
        updatedAt: createdAt,
        filename,
        mimeType: OGG_MIME_TYPE,
        status: 'recording',
        chunkCount: 0,
        totalBytes: 0,
        durationMs: 0,
        uploadProgress: 0,
        uploadError: null,
        source: 'web_recording',
        language: useSettingsStore.getState().newTranscriptionLanguage ?? 'fr',
      })
      await recorder.start(
        recordingId,
        ownerId,
        filename,
        selectedAudioInputId || undefined
      )
    } catch (error) {
      if (recordingId) void recoverFailedRecording(recordingId, ownerId)
      if (isCurrent()) {
        setRecordingError(
          error instanceof DOMException && error.name === 'QuotaExceededError'
            ? 'record:errors.insufficientRecordingStorage'
            : error instanceof DOMException &&
                error.name === 'NotSupportedError'
              ? 'record:errors.unsupportedRecording'
              : error instanceof DOMException && error.name === 'AbortError'
                ? 'record:errors.recordingAccountChanged'
                : 'record:errors.recordingFailed'
        )
      }
    } finally {
      startingRef.current = false
      if (
        recorderRef.current === recorder &&
        recorder.getState() !== 'recording'
      )
        setRecorderState('idle')
    }
  }, [appConfig, ownerId, selectedAudioInputId, t])

  const active = recorderState === 'recording' || recorderState === 'paused'
  useEffect(() => {
    const recorder = recorderRef.current
    if (!active || !recorder) return
    let cancelled = false
    let checking = false
    const check = async () => {
      if (checking) return
      checking = true
      try {
        const duration =
          accumulatedMs.current +
          (startedAt.current === null
            ? 0
            : performance.now() - startedAt.current)
        const bytesPerSecond =
          duration >= 5000 ? (recorder.getWrittenBytes() * 1000) / duration : 0
        const capacity = await estimateRecordingCapacity(bytesPerSecond)
        if (cancelled || !capacity) return
        if (capacity.level === 'stop') {
          setRecordingWarning(t('record:alerts.recordingStorageStopped'))
          await recorder.stop()
        } else {
          setRecordingWarning(
            capacity.level === 'warn'
              ? t('record:alerts.recordingStorageWarning', {
                  count: capacity.minutes,
                })
              : null
          )
        }
      } finally {
        checking = false
      }
    }
    const timer = window.setInterval(
      () => void check(),
      STORAGE_CHECK_INTERVAL_MS
    )
    // Background tabs can throttle timers. Get a fresh estimate on return.
    const onVisible = () => {
      if (document.visibilityState === 'visible') void check()
    }
    document.addEventListener('visibilitychange', onVisible)
    void check()
    return () => {
      cancelled = true
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', onVisible)
    }
  }, [active, recorderState, t])

  const autoStarted = useRef(false)
  useEffect(() => {
    if (!autoStart || !ownerId || autoStarted.current) return
    const timer = window.setTimeout(() => {
      autoStarted.current = true
      void startRecording()
    }, 0)
    return () => window.clearTimeout(timer)
  }, [autoStart, ownerId, startRecording])

  const maxDuration = appConfig?.audio_recording?.max_duration_seconds ?? 0
  useEffect(() => {
    const recorder = recorderRef.current
    if (
      !recorder ||
      recorderState !== 'recording' ||
      !(maxDuration > 0) ||
      recordingDurationMs < maxDuration * 1000 ||
      splitInFlight.current
    )
      return
    splitInFlight.current = true
    void (async () => {
      if ((await recorder.stop()) && recorderRef.current === recorder)
        await startRecording()
    })().finally(() => {
      splitInFlight.current = false
    })
  }, [maxDuration, recordingDurationMs, recorderState, startRecording])

  return {
    recorderState,
    selectedAudioInputId,
    audioInputs,
    recordingDurationMs,
    analyserNode,
    recordingError: recordingError ? t(recordingError) : null,
    recordingWarning,
    canPauseOrStop: active,
    isPaused: recorderState === 'paused',
    startRecording,
    pauseRecording: async () => {
      await recorderRef.current?.pause()
    },
    resumeRecording: async () => {
      await recorderRef.current?.resume()
    },
    stopRecording: async () => {
      return (await recorderRef.current?.stop()) ?? false
    },
    switchAudioInput: async (id: string) => {
      try {
        await inputsRef.current?.selectDevice(id)
        await recorderRef.current?.switchInput(id)
        setSelectedAudioInputId(id)
      } catch {
        setRecordingError('record:errors.microphoneSwitchFailed')
      }
    },
  }
}
