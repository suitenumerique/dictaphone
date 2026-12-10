import {
  areUploadsPaused,
  clearRateLimit,
  isRateLimitError,
  useRateLimits,
} from '@/api/rateLimits'
import { createJSONStorage, persist } from 'zustand/middleware'
import { create } from 'zustand'
import { type LocalRecording, recordingSchema } from '../types/localRecording'
import { type AppSettings, appSettingsSchema } from '../types/settings'
import { z } from 'zod/v4'
import NetInfo from '@react-native-community/netinfo'
import { createFile, finalizeFileUpload } from '@/features/files/api/createFile'
import { queryClient } from '@/api/queryClient'
import { keys } from '@/api/queryKeys'
import { mmkvStorage } from '@/services/index'
import omit from '@/utils/omit'
import { useUserStore } from '@/services/userStore'
import {
  deleteLocalRecordingFile,
  getFileName,
  getStoredAndroidRecordingPath,
  listDocumentM4AFiles,
  LocalDocumentM4AFile,
  localRecordingFileExists,
} from '@/utils/localRecordingFile'
import i18n from '@/i18n'
import { type TTranscriptionLanguage } from '@/features/ai-jobs/api/types'
import {
  concatSubAudioFiles,
  FILENAME_PREFIX_SEPARATOR,
} from '@/features/recordings/utils/concatSubAudioFiles'
import uuid from 'react-native-uuid'
import { wait } from '@/utils/wait'
import { AppState, Platform } from 'react-native'
import {
  clearUpload,
  getUploadStatuses,
  markUploadFinalized,
  requestUploadNotificationPermission,
  resumeUpload,
  setFileUploadAppActive,
  waitForUpload,
} from '@/utils/fileUpload'
import { selectRecordingToUpload } from '@/services/uploadSelection'
import {
  resetUploadRetry,
  restoreUploadAfterRestart,
  uploadFailureUpdate,
} from './uploadRetry'
import { UploadFinalizationNotFoundError } from '@/api/UploadFinalizationNotFoundError'

const defaultSettings: AppSettings = {
  language: 'en',
  wifiOnlyUpload: true,
}

const recordingListSchema = z.array(recordingSchema)

const withStableRecordingPath = (recording: LocalRecording): LocalRecording => {
  if (Platform.OS === 'android') {
    return {
      ...recording,
      filePath: getStoredAndroidRecordingPath(recording.filePath),
    }
  }
  if (Platform.OS !== 'ios') return recording

  // iOS moves Documents to a new container during updates. Keep the entire
  // path below Documents so recordings and imports keep their original folder.
  const filePath = recording.filePath.replace(
    /^(?:file:\/\/)?\/.*\/Containers\/Data\/Application\/[\da-f-]{36}\/Documents\//i,
    ''
  )
  return { ...recording, filePath }
}

const removeMissingLocalRecordingsAfterHydration = async (
  recordings: LocalRecording[]
): Promise<void> => {
  const missingRecordings: LocalRecording[] = []

  for (const recording of recordings) {
    try {
      const fileExists = await localRecordingFileExists(recording.filePath)
      if (!fileExists) {
        missingRecordings.push(recording)
      }
    } catch (error) {
      console.error(
        `Failed to check local recording file for id "${recording.id}":`,
        error
      )
    }
  }

  if (missingRecordings.length === 0) {
    return
  }

  const missingRecordingIdsSet = new Set(
    missingRecordings.map((recording) => recording.id)
  )
  const removedFileList = missingRecordings
    .map((recording) => {
      const trimmedTitle = recording.title.trim()
      return `• ${
        trimmedTitle.length > 0
          ? trimmedTitle
          : i18n.t('recordings.missingFiles.untitledFallback')
      }`
    })
    .join('\n')

  useRecordingsStore.setState((state) => ({
    recordings: state.recordings.filter(
      (recording) => !missingRecordingIdsSet.has(recording.id)
    ),
    missingFilesPending: state.missingFilesPending
      ? `${state.missingFilesPending}\n${removedFileList}`
      : removedFileList,
  }))
}

export type TRecoverFilesStatus =
  | { status: 'to_run' }
  | { status: 'init' }
  | { status: 'running' }
  | { status: 'done'; recovered: string[] }

export interface RecordingsStore {
  hasHydrated: boolean
  recordings: LocalRecording[]
  missingFilesPending: string | null
  recoverFilesStatus: TRecoverFilesStatus
  addRecording: (recording: LocalRecording) => void
  deleteRecording: (recordingId: string) => Promise<void>
  updateRecording: (
    id: string,
    data: Partial<Omit<LocalRecording, 'id'>>
  ) => void
}

export interface SettingsStore {
  hasHydrated: boolean
  settings: AppSettings
  newTranscriptionLanguage: TTranscriptionLanguage | null
  androidBatteryWarningShown: boolean
  setSettings: (settings: AppSettings) => void
  setNewTranscriptionLanguage: (language: TTranscriptionLanguage) => void
  setAndroidBatteryWarningShown: (shown: boolean) => void
  resetSettings: () => void
}

export interface UploadStore {
  bypassWifiOnly: boolean
  setBypassWifiOnly: (value: boolean) => void
}

const checkCanUpload = async (): Promise<boolean> => {
  let state
  try {
    state = await NetInfo.fetch()
  } catch (error) {
    console.error('Failed to fetch network state:', error)
    return false
  }
  if (state.isConnected !== true || state.isInternetReachable === false) {
    return false
  }
  const { settings } = useSettingsStore.getState()
  const { bypassWifiOnly } = useUploadStore.getState()
  if (settings.wifiOnlyUpload && !bypassWifiOnly) {
    return state.type === 'wifi'
  }
  return true
}

let isUploadInProgress = false
// Native upload the manager is waiting on, so Sync now can lift its Wi-Fi-only
// policy; otherwise a Wi-Fi-only transfer waits for connectivity indefinitely.
let activeNativeUploadId: string | undefined
let uploadRetryTimer: ReturnType<typeof setTimeout> | undefined

const scheduleUploadRetry = () => {
  clearTimeout(uploadRetryTimer)
  uploadRetryTimer = undefined
  if (areUploadsPaused()) return
  const retryTimes = useRecordingsStore
    .getState()
    .recordings.filter(
      (recording) =>
        recording.uploadingStatus === 'to_upload' &&
        recording.uploadRetryAt !== undefined
    )
    .map((recording) => recording.uploadRetryAt!)
  if (retryTimes.length > 0) {
    uploadRetryTimer = setTimeout(
      () => {
        triggerUpload().catch(console.error)
      },
      Math.max(0, Math.min(...retryTimes) - Date.now())
    )
  }
}

const triggerUpload = async (): Promise<void> => {
  if (isUploadInProgress || areUploadsPaused()) {
    return
  }

  const { user, authExpired } = useUserStore.getState()
  if (!user || authExpired) {
    return
  }

  isUploadInProgress = true

  const canUpload = await checkCanUpload()
  if (!canUpload || areUploadsPaused()) {
    isUploadInProgress = false
    return
  }

  const { recordings, updateRecording, deleteRecording } =
    useRecordingsStore.getState()
  const { settings } = useSettingsStore.getState()
  const { bypassWifiOnly } = useUploadStore.getState()
  const recordingToUpload = selectRecordingToUpload(recordings)

  if (!recordingToUpload) {
    // reset bypass wifiOnly
    if (
      !recordings.some((recording) => recording.uploadingStatus === 'to_upload')
    ) {
      setBypassWifiOnly(false)
    }
    isUploadInProgress = false
    scheduleUploadRetry()
    return
  }
  let uploadIdForRecording = recordingToUpload.uploadId
  let shouldTriggerNextUpload = false
  updateRecording(recordingToUpload.id, {
    uploadingStatus: 'uploading',
    uploadRetryAt: undefined,
  })

  try {
    if (recordingToUpload.uploadId && recordingToUpload.fileId) {
      const nativeStatus = (await getUploadStatuses()).find(
        (status) => status.uploadId === recordingToUpload.uploadId
      )

      if (!nativeStatus) {
        updateRecording(recordingToUpload.id, {
          uploadId: undefined,
          fileId: undefined,
          uploadProgress: undefined,
          uploadingStatus: 'to_upload' as const,
        })
        shouldTriggerNextUpload = true
        return
      }

      if (nativeStatus.status === 'failed') {
        await clearUpload(recordingToUpload.uploadId)
        updateRecording(recordingToUpload.id, {
          uploadId: undefined,
          fileId: undefined,
          uploadProgress: undefined,
          uploadingStatus: 'to_upload',
        })
        shouldTriggerNextUpload = true
        return
      }

      updateRecording(recordingToUpload.id, {
        uploadProgress: {
          uploadedBytes: nativeStatus.uploadedBytes,
          totalBytes: nativeStatus.totalBytes,
          progress:
            nativeStatus.totalBytes > 0
              ? nativeStatus.uploadedBytes / nativeStatus.totalBytes
              : 0,
          percentage:
            nativeStatus.totalBytes > 0
              ? (nativeStatus.uploadedBytes / nativeStatus.totalBytes) * 100
              : 0,
        },
      })

      if (nativeStatus.status === 'uploading') {
        activeNativeUploadId = recordingToUpload.uploadId
        await resumeUpload(
          recordingToUpload.uploadId,
          settings.wifiOnlyUpload && !bypassWifiOnly
        )
        await waitForUpload(recordingToUpload.uploadId)
      }

      await finalizeFileUpload(recordingToUpload.fileId)
      await markUploadFinalized(recordingToUpload.uploadId)
    } else {
      const uploadId = `${recordingToUpload.id}-${Date.now()}`
      uploadIdForRecording = uploadId
      await requestUploadNotificationPermission()
      await createFile({
        durationSeconds: recordingToUpload.duration_seconds,
        createdAt: recordingToUpload.created_at,
        file: {
          name: recordingToUpload.fileName ?? `${recordingToUpload.title}.m4a`,
          type: recordingToUpload.mimeType ?? 'audio/mp4',
          uri: recordingToUpload.filePath,
        },
        source: recordingToUpload.source ?? 'mobile_recording',
        language: recordingToUpload.language,
        participantCount: recordingToUpload.participantCount,
        uploadId,
        wifiOnly: settings.wifiOnlyUpload && !bypassWifiOnly,
        onUploadPrepared: ({ fileId, uploadId: preparedUploadId }) => {
          activeNativeUploadId = preparedUploadId
          updateRecording(recordingToUpload.id, {
            fileId,
            uploadId: preparedUploadId,
          })
        },
        onProgress: (progress) => {
          updateRecording(recordingToUpload.id, {
            uploadProgress: progress,
          })
        },
      })
      await markUploadFinalized(uploadId)
    }
    await deleteRecording(recordingToUpload.id)
    shouldTriggerNextUpload = true
    // Wait for every files query to finish refetching before moving on. This keeps the
    // recording list in sync with the just-finalized upload instead of showing it only
    // after the next focus or manual refresh.
    await queryClient.invalidateQueries({
      queryKey: [keys.files],
      refetchType: 'all',
    })
  } catch (error) {
    console.error('Error creating file:', error)
    const failureUpdate = uploadFailureUpdate(recordingToUpload, error)
    if (
      error instanceof UploadFinalizationNotFoundError &&
      uploadIdForRecording
    ) {
      // The backend file is gone: start over with a new one. A leftover native
      // state is harmless, so a cleanup failure must not keep the recording stuck.
      await clearUpload(uploadIdForRecording).catch(console.error)
      Object.assign(failureUpdate, {
        fileId: undefined,
        uploadId: undefined,
        uploadProgress: undefined,
      })
    }
    updateRecording(recordingToUpload.id, failureUpdate)
    shouldTriggerNextUpload = !isRateLimitError(error)
  } finally {
    isUploadInProgress = false
    activeNativeUploadId = undefined
    scheduleUploadRetry()
    if (shouldTriggerNextUpload) {
      triggerUpload().catch(console.error)
    }
  }
}

/** Resumes uploads once the cooldown expires, or on user action without Retry-After. */
export const resumeRateLimitedUploads = () => {
  clearRateLimit('upload')
  triggerUpload().catch(console.error)
}

export const retryRecordingUpload = (recordingId: string) => {
  useRecordingsStore.getState().updateRecording(recordingId, resetUploadRetry())
  triggerUpload().catch(console.error)
}

/** Requeue blocked recordings whose cause may have gone away (all when omitted). */
export const unblockUploads = (
  reasons?: NonNullable<LocalRecording['uploadBlockedReason']>[]
) => {
  const { recordings, updateRecording } = useRecordingsStore.getState()
  recordings
    .filter(
      (recording) =>
        recording.uploadingStatus === 'blocked' &&
        (!reasons ||
          reasons.includes(recording.uploadBlockedReason ?? 'transient'))
    )
    .forEach((recording) => updateRecording(recording.id, resetUploadRetry()))
  triggerUpload().catch(console.error)
}

/** Lets the user discard a recording the server keeps rejecting. */
export const deleteBlockedRecording = async (recordingId: string) => {
  const { recordings, deleteRecording } = useRecordingsStore.getState()
  const recording = recordings.find((item) => item.id === recordingId)
  if (recording?.uploadingStatus !== 'blocked') return
  if (recording.uploadId) {
    await clearUpload(recording.uploadId).catch(console.error)
  }
  await deleteRecording(recordingId)
}

export const setBypassWifiOnly = (value: boolean) => {
  useUploadStore.getState().setBypassWifiOnly(value)
  if (value) {
    if (activeNativeUploadId) {
      resumeUpload(activeNativeUploadId, false).catch(console.error)
    }
    // Sync now is an explicit retry: also requeue recordings that were blocked.
    unblockUploads()
  }
}

let isRecordingsUploadManagerStarted = false
export const startRecordingsUploadManager = () => {
  console.info('Start recordings upload manager')
  if (isRecordingsUploadManagerStarted) {
    return
  }
  isRecordingsUploadManagerStarted = true

  setFileUploadAppActive(AppState.currentState === 'active')
  AppState.addEventListener('change', (state) => {
    const active = state === 'active'
    setFileUploadAppActive(active)
    if (active) {
      unblockUploads(['transient'])
    }
  })

  useRecordingsStore.subscribe((state) => {
    if (state.recordings.some((r) => r.uploadingStatus === 'to_upload')) {
      triggerUpload().catch(console.error)
    }
  })

  // Transient failures are often caused by a flaky connection: retry them once
  // the device reconnects instead of waiting for a manual retry.
  let wasConnected: boolean | null | undefined
  NetInfo.addEventListener((state) => {
    const reconnected = state.isConnected === true && wasConnected === false
    wasConnected = state.isConnected
    if (reconnected) {
      unblockUploads(['transient'])
    } else {
      triggerUpload().catch(console.error)
    }
  })

  let uploadResumeTimer: ReturnType<typeof setTimeout> | undefined
  useRateLimits.subscribe(({ cooldowns }, previous) => {
    const retryAt = cooldowns.upload
    if (retryAt === previous.cooldowns.upload) return
    clearTimeout(uploadResumeTimer)
    // Without Retry-After, uploads stay paused until the user resumes them.
    if (retryAt == null) return
    uploadResumeTimer = setTimeout(
      resumeRateLimitedUploads,
      Math.min(Math.max(0, retryAt - Date.now()), 2_147_483_647)
    )
  })

  triggerUpload().catch(console.error)
}

export const useRecordingsStore = create<RecordingsStore>()(
  persist(
    (set, get) => ({
      hasHydrated: false,
      recordings: [],
      missingFilesPending: null,
      recoverFilesStatus: { status: 'to_run' },
      addRecording: (recording) =>
        set((state) => ({
          recordings: [withStableRecordingPath(recording), ...state.recordings],
        })),
      deleteRecording: async (recordingId) => {
        const recording = get().recordings.find(
          (item) => item.id === recordingId
        )
        if (recording) {
          deleteLocalRecordingFile(recording.filePath).catch((error) => {
            console.error(
              `Failed to delete local recording file for id "${recordingId}":`,
              error
            )
          })
        }
        set((state) => ({
          recordings: state.recordings.filter(
            (stateRecording) => stateRecording.id !== recordingId
          ),
        }))
      },
      updateRecording: (id, data) =>
        set((state) => ({
          recordings: state.recordings.map((recording) =>
            recording.id === id ? { ...recording, ...data } : recording
          ),
        })),
      clearMissingFilesPending: () => set({ missingFilesPending: null }),
    }),
    {
      name: 'recordings',
      storage: createJSONStorage(() => mmkvStorage),
      version: 1,
      partialize: (state) =>
        omit(state, [
          'hasHydrated',
          'missingFilesPending',
          'recoverFilesStatus',
        ]),
      // MMKV hydrates during create(), before useRecordingsStore is assigned.
      // Normalize in merge so even the first published state is ready to use.
      merge: (persistedState, currentState) => {
        const mergedState = {
          ...currentState,
          ...(persistedState as Partial<RecordingsStore>),
        }
        const parsed = recordingListSchema.safeParse(mergedState.recordings)
        return {
          ...mergedState,
          recordings: parsed.success
            ? parsed.data.map((recording) =>
                restoreUploadAfterRestart(withStableRecordingPath(recording))
              )
            : [],
          recoverFilesStatus: { status: 'to_run' },
          hasHydrated: true,
        }
      },
      onRehydrateStorage: (initialState) => (state) => {
        if (state) {
          removeMissingLocalRecordingsAfterHydration(state.recordings).catch(
            (error) => {
              console.error(
                'Failed to cleanup missing local recordings after rehydration:',
                error
              )
            }
          )
        } else {
          // No store API during construction, and no write of empty defaults
          // over saved recordings when storage could not be read.
          initialState.hasHydrated = true
        }
      },
    }
  )
)

export const useSettingsStore = create<SettingsStore>()(
  persist(
    (set) => ({
      hasHydrated: false,
      settings: { ...defaultSettings },
      newTranscriptionLanguage: null,
      androidBatteryWarningShown: false,
      setSettings: (settings) => set({ settings }),
      setNewTranscriptionLanguage: (newTranscriptionLanguage) =>
        set({ newTranscriptionLanguage }),
      setAndroidBatteryWarningShown: (androidBatteryWarningShown) =>
        set({ androidBatteryWarningShown }),
      resetSettings: () => set({ settings: defaultSettings }),
    }),
    {
      name: 'settings',
      storage: createJSONStorage(() => mmkvStorage),
      version: 1,
      partialize: (state) => omit(state, ['hasHydrated']),
      onRehydrateStorage: (initialState) => (state) => {
        if (state) {
          const parsed = appSettingsSchema.safeParse(state.settings)
          state.settings = parsed.success ? parsed.data : { ...defaultSettings }
          state.newTranscriptionLanguage =
            state.newTranscriptionLanguage ?? 'fr'
          state.hasHydrated = true
          state.androidBatteryWarningShown =
            state.androidBatteryWarningShown ?? false
        } else {
          // Mark the initial state without overwriting unread persisted data.
          initialState.hasHydrated = true
        }
      },
    }
  )
)

export const useUploadStore = create<UploadStore>()((set) => ({
  bypassWifiOnly: false,
  setBypassWifiOnly: (value) => set({ bypassWifiOnly: value }),
}))

useUserStore.subscribe((newState, oldState) => {
  if (
    (newState.user && !oldState.user) ||
    (!newState.authExpired && oldState.authExpired)
  ) {
    unblockUploads(['authentication'])
  }
})

type TRecoverableFiles = Map<
  string,
  [LocalDocumentM4AFile, ...LocalDocumentM4AFile[]]
>

const appStartTime = Date.now()

const getFilesToRecover = async (): Promise<TRecoverableFiles> => {
  let localM4AFiles = await listDocumentM4AFiles()
  if (localM4AFiles.length === 0) {
    console.info(
      'No local M4A files found, waiting 1 second to double check in case of race condition'
    )
    await wait(1000)
    localM4AFiles = await listDocumentM4AFiles()
  }
  console.info('localM4AFiles', localM4AFiles)
  const rotatedFilesByFile: TRecoverableFiles = new Map()
  // We make sure not to include files that were created after the start of the app to avoid
  // including new recordings if the list takes time to create
  localM4AFiles = localM4AFiles.filter((el) => el.createdAtMs < appStartTime)

  localM4AFiles.forEach((file) => {
    const [fileId] = file.name.split(FILENAME_PREFIX_SEPARATOR)
    const existingFiles = rotatedFilesByFile.get(fileId)
    if (existingFiles) {
      existingFiles.push(file)
    } else {
      rotatedFilesByFile.set(fileId, [file])
    }
  })

  const knownRecordings = useRecordingsStore.getState().recordings
  const storedFileNamesSet = new Set(
    knownRecordings.map((recording) =>
      getFileName(recording.filePath).toLowerCase()
    )
  )

  // We remove files that are already in the recordings list
  for (const [key, files] of rotatedFilesByFile) {
    if (
      files.length === 1 &&
      storedFileNamesSet.has(getFileName(files[0].path))
    ) {
      rotatedFilesByFile.delete(key)
    }
  }

  return rotatedFilesByFile
}

const recoverFile = async (
  subFiles: [LocalDocumentM4AFile, ...LocalDocumentM4AFile[]]
): Promise<string | null> => {
  const recoveryLanguage: TTranscriptionLanguage =
    i18n.language === 'en' ? 'en' : 'fr'

  // We assume that the subfiles are sequentially ordered according to their name
  subFiles.sort((a, b) => a.name.localeCompare(b.name))
  const [concatenatedPath, usedSubFiles] = await concatSubAudioFiles(subFiles)
  if (concatenatedPath === null) {
    console.error('Failed to concatenate the audio files')
    return null
  }

  const createdAtDate =
    subFiles[0].createdAtMs > 0 ? new Date(subFiles[0].createdAtMs) : new Date()
  const title = `${i18n.t('home.recordingPrefix')} ${i18n.t(
    'shared.utils.formatDateTimeStatic',
    { value: createdAtDate }
  )}`

  useRecordingsStore.getState().addRecording({
    created_at: createdAtDate.toISOString(),
    duration_seconds: usedSubFiles.reduce(
      (acc, file) => acc + file.durationSeconds,
      0
    ),
    filePath: concatenatedPath,
    title,
    id: uuid.v4().toString(),
    language: recoveryLanguage,
    uploadingStatus: 'to_upload' as const,
  })
  return title
}

const recoverFiles = async (
  orphanedFiles: TRecoverableFiles
): Promise<string[]> => {
  const recovered = []

  for (const [, subFiles] of orphanedFiles) {
    try {
      const recoveredTitle = await recoverFile(subFiles)
      if (recoveredTitle === null) {
        console.error('Failed to recover file, skipping, deleted. ', subFiles)
        continue
      }
      recovered.push(recoveredTitle)
    } catch (e) {
      console.error(
        `Failed to recover file, skipping. ${JSON.stringify(subFiles)}`,
        e
      )
    }
  }

  return recovered
}

let restoreCheckHasRun = false
export const runRecovery = async (state?: RecordingsStore) => {
  if (!state) {
    state = useRecordingsStore.getState()
  }

  if (restoreCheckHasRun) return
  if (!state.hasHydrated) return
  console.info('Running recovery')

  restoreCheckHasRun = true
  useRecordingsStore.setState({
    recoverFilesStatus: { status: 'init' } satisfies TRecoverFilesStatus,
  })
  const orphanFiles = await getFilesToRecover()
  if (orphanFiles.size > 0) {
    console.info('Orphan files detected', orphanFiles)
    useRecordingsStore.setState({
      recoverFilesStatus: { status: 'running' } satisfies TRecoverFilesStatus,
    })
    const recovered = await recoverFiles(orphanFiles)
    useRecordingsStore.setState({
      recoverFilesStatus: {
        status: 'done',
        recovered,
      } satisfies TRecoverFilesStatus,
    })
  } else {
    console.info('No orphan files detected')
    useRecordingsStore.setState({
      recoverFilesStatus: {
        status: 'done',
        recovered: [],
      } satisfies TRecoverFilesStatus,
    })
  }
}

useRecordingsStore.subscribe(runRecovery)
