import { useConfig } from '@/api/useConfig.ts'
import { AudioInputManager } from '@/features/recordings/recorder'
import { saveRecordingMetadata } from '@/features/recordings/recorder/opfsMetadata'
import { OGG_MIME_TYPE } from '@/features/recordings/recorder/opfs'
import {
  MicrophoneUnavailableError,
  RecorderManager,
  supportsOpusRecording,
} from '@/features/recordings/recorder/RecorderManager'
import {
  estimateRecordingCapacity,
  requestPersistentStorage,
  STORAGE_CHECK_INTERVAL_MS,
} from '@/features/recordings/recorder/RecordingStorageMonitor'
import {
  isRecordingSessionActive,
  type RecorderLifecycleState,
} from '@/features/recordings/recorder/types'
import {
  recoverFailedRecording,
  requireRecordingOwner,
  useLocalRecordingsStore,
} from '@/features/recordings/store/useLocalRecordingsStore.ts'
import {
  useSettingsStore,
  type TranscriptionLanguage,
} from '@/features/settings/settingsStore'
import { useCallback, useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'

type RecordingError =
  | 'record:alerts.storageQuotaExceeded'
  | 'record:errors.insufficientRecordingStorage'
  | 'record:errors.microphonePermissionDenied'
  | 'record:errors.microphonePermissionRequired'
  | 'record:errors.microphoneSwitchFailed'
  | 'record:errors.microphoneUnavailable'
  | 'record:errors.recordingFailed'
  | 'record:errors.recordingAccountChanged'
  | 'record:errors.recordingAccountVerificationFailed'
  | 'record:errors.recordingFormatDisabled'
  | 'record:errors.recordingInterrupted'
  | 'record:errors.unsupportedRecording'

type StorageWarning =
  | { key: 'record:alerts.recordingStorageWarning'; count: number }
  | { key: 'record:alerts.recordingStorageStopped'; count?: never }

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
  const participantPromptEnabled = useRef(false)
  const [
    recordingAwaitingParticipantCount,
    setRecordingAwaitingParticipantCount,
  ] = useState<string | null>(null)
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
  const [recordingWarning, setRecordingWarning] =
    useState<StorageWarning | null>(null)
  const maxDuration = appConfig?.audio_recording?.max_duration_seconds ?? 0

  useEffect(() => {
    participantPromptEnabled.current =
      appConfig?.recording_participant_count_enabled === true
  }, [appConfig?.recording_participant_count_enabled])

  useEffect(() => {
    const inputs = new AudioInputManager()
    const recorder = new RecorderManager(inputs, {
      onInputChange: setSelectedAudioInputId,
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
          isRecordingSessionActive(nextState)
            ? recorder.getAnalyserNode()
            : null
        )
      },
      onFinished: (id, result, interrupted) => {
        const store = useLocalRecordingsStore.getState()
        if (result) {
          const canQueue =
            !interrupted &&
            store.getRecordingById(id)?.ownerId === store.activeOwnerId
          const promptForCount =
            canQueue &&
            recorderRef.current === recorder &&
            participantPromptEnabled.current &&
            !splitInFlight.current
          // Keep the finalized audio recoverable and out of the upload queue
          // while the count is unknown. A duration split continues recording.
          store.updateRecording(id, {
            status: canQueue && !promptForCount ? 'stopped' : 'exited',
            totalBytes: result.file.size,
            durationMs: result.durationMs,
          })
          if (promptForCount) setRecordingAwaitingParticipantCount(id)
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
      const state = recorder.getState()
      if (
        state === 'starting' ||
        state === 'stopping' ||
        isRecordingSessionActive(state)
      )
        return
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
      const state = recorder.getState()
      if (state === 'starting' || isRecordingSessionActive(state))
        console.info('[Recording] Stopping capture because the account changed')
      void recorder.stop()
    }
  }, [ownerId])

  useEffect(() => {
    if (recorderState !== 'recording') return
    const durationLimitMs = maxDuration * 1000
    let lastPublished = accumulatedMs.current
    const timer = window.setInterval(() => {
      if (startedAt.current === null) return
      const elapsed =
        accumulatedMs.current + performance.now() - startedAt.current
      const reachedLimit =
        durationLimitMs > 0 &&
        lastPublished < durationLimitMs &&
        elapsed >= durationLimitMs
      // The display shows whole seconds. A fractional duration limit still
      // needs to trigger the recording split on the first tick past it.
      if (
        !reachedLimit &&
        Math.floor(lastPublished / 1000) === Math.floor(elapsed / 1000)
      )
        return
      lastPublished = elapsed
      setRecordingDurationMs(elapsed)
    }, 250)
    return () => window.clearInterval(timer)
  }, [maxDuration, recorderState])

  const startRecording = useCallback(async () => {
    const recorder = recorderRef.current
    const inputs = inputsRef.current
    if (
      !recorder ||
      !inputs ||
      !appConfig ||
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
    const reportStartError = (reason: RecordingError) => {
      console.info('[Recording] Capture start blocked', { reason })
      setRecordingError(reason)
    }
    console.info('[Recording] Checking whether capture can start')
    setRecorderState('starting')
    setRecordingDurationMs(0)
    setRecordingError(null)
    setRecordingWarning(null)
    accumulatedMs.current = 0
    startedAt.current = null
    try {
      if (!(await supportsOpusRecording())) {
        if (isCurrent()) reportStartError('record:errors.unsupportedRecording')
        return
      }
      const formats = appConfig.audio_recording
      if (
        (formats?.allowed_extensions &&
          !formats.allowed_extensions.includes('.ogg')) ||
        (formats?.allowed_mimetypes &&
          !formats.allowed_mimetypes.includes(OGG_MIME_TYPE))
      ) {
        if (isCurrent())
          reportStartError('record:errors.recordingFormatDisabled')
        return
      }
      const capacity = await estimateRecordingCapacity(0)
      if (!isCurrent()) return
      if (capacity?.level === 'stop') {
        reportStartError('record:errors.insufficientRecordingStorage')
        return
      }
      if (capacity?.level === 'warn')
        setRecordingWarning({
          key: 'record:alerts.recordingStorageWarning',
          count: capacity.minutes,
        })

      const permission = await inputs.getPermissionState()
      if (!isCurrent()) return
      if (permission === 'denied') {
        reportStartError('record:errors.microphonePermissionDenied')
        return
      }
      try {
        await requireRecordingOwner(ownerId)
      } catch (error) {
        if (recorderRef.current === recorder) {
          reportStartError(
            error instanceof DOMException && error.name === 'AbortError'
              ? 'record:errors.recordingAccountChanged'
              : 'record:errors.recordingAccountVerificationFailed'
          )
        }
        return
      }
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
        const name = error instanceof DOMException ? error.name : undefined
        if (name === 'QuotaExceededError')
          reportStartError('record:errors.insufficientRecordingStorage')
        else if (name === 'NotSupportedError')
          reportStartError('record:errors.unsupportedRecording')
        else if (name === 'NotAllowedError')
          reportStartError('record:errors.microphonePermissionRequired')
        else if (error instanceof MicrophoneUnavailableError)
          reportStartError('record:errors.microphoneUnavailable')
        else reportStartError('record:errors.recordingFailed')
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

  const active = isRecordingSessionActive(recorderState)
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
          console.info('[Recording] Stopping capture because storage is low', {
            estimatedMinutesRemaining: capacity.minutes,
          })
          setRecordingWarning(null)
          if ((await recorder.stop()) && recorderRef.current === recorder)
            setRecordingWarning({
              key: 'record:alerts.recordingStorageStopped',
            })
        } else {
          setRecordingWarning(
            capacity.level === 'warn'
              ? {
                  key: 'record:alerts.recordingStorageWarning',
                  count: capacity.minutes,
                }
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
  }, [active, recorderState])

  const autoStarted = useRef(false)
  useEffect(() => {
    if (!autoStart || !ownerId || !appConfig || autoStarted.current) return
    const timer = window.setTimeout(() => {
      autoStarted.current = true
      void startRecording()
    }, 0)
    return () => window.clearTimeout(timer)
  }, [appConfig, autoStart, ownerId, startRecording])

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
    console.info('[Recording] Splitting capture at the duration limit', {
      maxDurationSeconds: maxDuration,
    })
    void (async () => {
      if ((await recorder.stop()) && recorderRef.current === recorder)
        await startRecording()
    })().finally(() => {
      splitInFlight.current = false
    })
  }, [maxDuration, recordingDurationMs, recorderState, startRecording])

  const switchAudioInput = useCallback(async (id: string) => {
    const recorder = recorderRef.current
    if (!recorder) return
    try {
      const state = recorder.getState()
      if (isRecordingSessionActive(state)) {
        await recorder.switchInput(id)
      } else if (['idle', 'stopped', 'error'].includes(state)) {
        // With no connected track, this is a preference for the next start.
        setSelectedAudioInputId(id)
      }
    } catch {
      if (recorderRef.current === recorder) {
        console.info('[Recording] Microphone switch failed')
        setRecordingError('record:errors.microphoneSwitchFailed')
      }
    }
  }, [])

  /**
   * Save the options for recovery before queueing the recording. Return false
   * if the upload will use options that could only be kept in memory.
   */
  const finishParticipantPrompt = (
    language: TranscriptionLanguage,
    participantCount: number | null
  ) => {
    if (!recordingAwaitingParticipantCount) return
    const store = useLocalRecordingsStore.getState()
    const recording = store.getRecordingById(recordingAwaitingParticipantCount)
    setRecordingAwaitingParticipantCount(null)
    if (!recording || recording.ownerId !== store.activeOwnerId) return

    const saved =
      recording.storage !== 'opfs' ||
      saveRecordingMetadata(recording.id, {
        ...recording,
        language,
        participantCount,
      })
    store.updateRecording(recording.id, {
      language,
      participantCount,
      status: 'stopped',
    })
    try {
      useSettingsStore.getState().setNewTranscriptionLanguage(language)
    } catch {
      // Saving the language preference is best effort when local storage is full.
      console.warn('Transcription language preference could not be saved')
    }
    return saved
  }

  return {
    recorderState,
    recordingAwaitingParticipantCount,
    recordingLanguage: recordingAwaitingParticipantCount
      ? (useLocalRecordingsStore
          .getState()
          .getRecordingById(recordingAwaitingParticipantCount)?.language ??
        'fr')
      : 'fr',
    finishParticipantPrompt,
    selectedAudioInputId,
    audioInputs,
    recordingDurationMs,
    analyserNode,
    recordingError: recordingError ? t(recordingError) : null,
    recordingWarning: recordingWarning
      ? t(recordingWarning.key, { count: recordingWarning.count })
      : null,
    canStart: Boolean(appConfig),
    isRecordingInProgress: active,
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
    switchAudioInput,
  }
}
