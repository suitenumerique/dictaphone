import { areUploadsPaused, isRateLimitError } from '@/api/rateLimits'
import { ApiError } from '@/api/ApiError'
import { keys } from '@/api/queryKeys.ts'
import { queryClient } from '@/api/queryClient.ts'
import {
  createPendingAudioFile,
  markUploadEnded,
  uploadFile,
} from '@/features/files/api/createFile.ts'
import {
  IndexedDbChunkStore,
  UploadStreamManager,
} from '@/features/recordings/recorder'
import { StoredRecording } from '@/features/recordings/recorder/types.ts'
import { create } from 'zustand'
import { createJSONStorage, persist } from 'zustand/middleware'
import {
  deleteRecordingFile,
  isMissingRecording,
  listRecordingIds,
  OGG_MIME_TYPE,
  openRecording,
  withRecordingLock,
} from '../recorder/opfs'
import {
  clearOpfsFinalizationCheckpoints,
  deleteRecordingMetadata,
  readRecordingMetadata,
  saveRecordingMetadata,
} from '../recorder/opfsMetadata'
import {
  forgetInspectedRecording,
  inspectRecording,
} from '../recorder/recoverOgg'

const chunkStore = new IndexedDbChunkStore()
const uploadManager = new UploadStreamManager(chunkStore)

export const hasLocalAudio = (recording: StoredRecording) =>
  (recording.storage === 'opfs'
    ? recording.totalBytes > 0
    : recording.chunkCount > 0) || Boolean(recording.finalizationFileId)

const uploadsInProgress = new Set<string>()

// Only legacy metadata goes through Zustand persistence. Updating an OPFS row
// must not overwrite legacy metadata that another tab may have changed.
const legacyMetadataStorage = createJSONStorage(() => {
  let lastValue: string | null = null
  return {
    getItem: (key) => {
      lastValue = localStorage.getItem(key)
      return lastValue
    },
    setItem: (key, value) => {
      if (value === lastValue) return
      try {
        localStorage.setItem(key, value)
        lastValue = value
      } catch {
        console.warn('Legacy recording metadata could not be saved')
      }
    },
    removeItem: (key) => {
      localStorage.removeItem(key)
      lastValue = null
    },
  }
})

const uploadRecording = async (recordingId: string) => {
  const storeState = useLocalRecordingsStore.getState()
  const recording = storeState.getRecordingById(recordingId)
  if (!recording) return
  if (!hasLocalAudio(recording) || uploadsInProgress.has(recordingId)) return
  const isOpfs = recording.storage === 'opfs'

  const upload = async () => {
    // The upload may have waited for a recording or another tab's recovery.
    if (areUploadsPaused()) return
    let fileId = isOpfs
      ? readRecordingMetadata(recordingId).finalizationFileId
      : recording.finalizationFileId

    // A previous tab may have already finished and removed this recording.
    const storedFile = isOpfs ? await openRecording(recordingId) : undefined
    const recovered =
      storedFile && !fileId
        ? (await inspectRecording(storedFile, recording.filename)).audio
        : undefined
    if (storedFile && !fileId && !recovered)
      throw new Error('No complete audio was found')

    storeState.updateRecording(recordingId, {
      status: 'uploading',
      uploadProgress: fileId ? 100 : 0,
      uploadError: null,
    })

    if (!fileId) {
      const pendingFile = await createPendingAudioFile({
        filename: recording.filename,
        durationSeconds: Math.max(
          0,
          (recovered?.durationMs ?? recording.durationMs) / 1000
        ),
        createdAt: new Date(recording.createdAt).toISOString(),
        source: recording.source,
        language: recording.language,
      })

      const onProgress = (percent: number) =>
        storeState.updateRecording(recordingId, {
          uploadProgress: percent,
        })
      if (recovered) {
        await uploadFile(
          pendingFile.policy,
          pendingFile.acl ?? 'private',
          recovered.file,
          onProgress
        )
      } else {
        await uploadManager.uploadRecording({
          recordingId,
          url: pendingFile.policy,
          method: 'PUT',
          totalBytes: recording.totalBytes,
          contentType: recording.mimeType || 'audio/webm',
          headers:
            pendingFile.acl === null
              ? {}
              : { 'X-amz-acl': pendingFile.acl ?? 'private' },
          onProgress: (progress) => onProgress(progress.percent),
        })
      }
      fileId = pendingFile.id
      // Persist the checkpoint immediately after the PUT so a throttled
      // finalization can retry without transferring the audio again.
      if (isOpfs)
        saveRecordingMetadata(recordingId, {
          ...recording,
          finalizationFileId: fileId,
        })
      storeState.updateRecording(recordingId, { finalizationFileId: fileId })
    }

    try {
      await markUploadEnded(fileId)
    } catch (error) {
      if (error instanceof ApiError && error.statusCode === 404) {
        if (isOpfs)
          saveRecordingMetadata(recordingId, {
            ...recording,
            finalizationFileId: undefined,
          })
        storeState.updateRecording(recordingId, {
          finalizationFileId: undefined,
        })
      }
      throw error
    }

    if (isOpfs) {
      await deleteRecordingFile(recordingId)
      deleteRecordingMetadata(recordingId)
    } else {
      await chunkStore.clearRecording(recordingId)
    }
    storeState.forgetRecording(recordingId)
    void queryClient.invalidateQueries({ queryKey: [keys.files] })
  }

  try {
    uploadsInProgress.add(recordingId)

    if (isOpfs) {
      await withRecordingLock(recordingId, upload, { wait: true })
    } else {
      await upload()
    }
  } catch (error) {
    if (isOpfs && isMissingRecording(error)) {
      storeState.forgetRecording(recordingId)
      return
    }
    // Rate-limited uploads go back to the queue, which is paused until the user resumes.
    const requeue =
      isRateLimitError(error) ||
      (error instanceof DOMException && error.name === 'AbortError')
    useLocalRecordingsStore.getState().updateRecording(recordingId, {
      status: requeue ? 'stopped' : 'upload_failed',
      uploadError: requeue || !(error instanceof Error) ? null : error.message,
    })
  } finally {
    uploadsInProgress.delete(recordingId)
    checkUploads()
  }
}

/**
 * Open a downloadable file from OPFS or assemble a legacy IndexedDB recording.
 * OPFS recovery reads a closed file while holding the same lock used by capture.
 */
export const createLocalRecordingFile = async (
  recordingId: string
): Promise<File> => {
  const recording = useLocalRecordingsStore
    .getState()
    .getRecordingById(recordingId)
  if (!recording) {
    throw new Error('Recording not found')
  }

  if (recording.storage === 'opfs') {
    const recovered = await withRecordingLock(
      recordingId,
      async () =>
        (
          await inspectRecording(
            await openRecording(recordingId),
            recording.filename
          )
        ).audio
    )
    if (!recovered)
      throw new Error('No complete audio was found or the recording is in use')
    return recovered.file
  }

  const chunks: Blob[] = []
  for await (const chunk of chunkStore.getChunkStream(recordingId)) {
    chunks.push(chunk)
  }

  return new File(chunks, recording.filename, {
    type: recording.mimeType || 'audio/webm',
  })
}

type LocalRecordingsState = {
  recordingsById: Record<string, StoredRecording>
  upsertRecording: (recording: StoredRecording) => void
  updateRecording: (
    recordingId: string,
    patch: Partial<Omit<StoredRecording, 'id' | 'createdAt'>>
  ) => void
  removeRecording: (recordingId: string) => Promise<void>
  forgetRecording: (recordingId: string) => void
  getRecordingById: (recordingId: string) => StoredRecording | null
  getAllRecordings: () => StoredRecording[]
  requestUpload: (recordingId: string) => Promise<void>
  clearFinalizationCheckpoints: () => void
}

export const useLocalRecordingsStore = create<LocalRecordingsState>()(
  persist(
    (set, get) => ({
      recordingsById: {},
      upsertRecording: (recording) => {
        if (recording.storage === 'opfs' && recording.status === 'recording') {
          saveRecordingMetadata(recording.id, recording)
        }
        set((state) => ({
          recordingsById: {
            ...state.recordingsById,
            [recording.id]: recording,
          },
        }))
      },
      updateRecording: (recordingId, patch) =>
        set((state) => {
          const current = state.recordingsById[recordingId]
          if (!current) {
            return state
          }
          return {
            recordingsById: {
              ...state.recordingsById,
              [recordingId]: {
                ...current,
                ...patch,
                updatedAt: Date.now(),
              },
            },
          }
        }),
      removeRecording: async (recordingId) => {
        const recording = get().recordingsById[recordingId]
        if (!recording || uploadsInProgress.has(recordingId)) return
        if (recording.storage === 'opfs') {
          const removed = await withRecordingLock(recordingId, async () => {
            await deleteRecordingFile(recordingId)
            deleteRecordingMetadata(recordingId)
            return true
          })
          if (!removed) throw new Error('Recording is in use')
        } else {
          await chunkStore.clearRecording(recordingId)
        }
        get().forgetRecording(recordingId)
      },
      forgetRecording: (recordingId) =>
        set((state) => {
          const recording = state.recordingsById[recordingId]
          if (!recording) return state
          if (recording.storage === 'opfs')
            forgetInspectedRecording(recordingId)
          const next = { ...state.recordingsById }
          delete next[recordingId]
          return { recordingsById: next }
        }),
      getRecordingById: (recordingId) =>
        get().recordingsById[recordingId] ?? null,
      getAllRecordings: () =>
        Object.values(get().recordingsById).filter(hasLocalAudio),
      clearFinalizationCheckpoints: () => {
        clearOpfsFinalizationCheckpoints()
        set((state) => ({
          recordingsById: Object.fromEntries(
            Object.entries(state.recordingsById).map(([id, recording]) => [
              id,
              { ...recording, finalizationFileId: undefined },
            ])
          ),
        }))
      },
      requestUpload: async (recordingId) => {
        const recording = get().recordingsById[recordingId]
        if (
          !recording ||
          !hasLocalAudio(recording) ||
          recording.status === 'uploading' ||
          recording.status === 'recording' ||
          recording.status === 'paused' ||
          areUploadsPaused()
        ) {
          return
        }
        get().updateRecording(recordingId, {
          status: 'stopped',
          uploadError: null,
          uploadProgress: 0,
        })
      },
    }),
    {
      name: 'local-recordings-metadata-v1',
      storage: legacyMetadataStorage,
      partialize: (state) => ({
        recordingsById: Object.fromEntries(
          Object.entries(state.recordingsById).filter(
            ([, recording]) => recording.storage !== 'opfs'
          )
        ),
      }),
      // localStorage hydrates synchronously, before the store variable and upload
      // subscription exist. Recover during the merge without referencing either.
      merge: (persistedState, currentState) => {
        const saved = persistedState as
          | Partial<LocalRecordingsState>
          | undefined
        const recordingsById = Object.fromEntries(
          Object.entries(saved?.recordingsById ?? {}).map(([id, recording]) => {
            const interrupted =
              recording.status === 'recording' ||
              recording.status === 'uploading' ||
              recording.status === 'paused' ||
              recording.status === 'stopped'
            return [
              id,
              {
                ...recording,
                ...(interrupted && {
                  status: 'exited' as const,
                  uploadProgress: recording.finalizationFileId ? 100 : 0,
                  uploadError: null,
                }),
                language: recording.language ?? 'fr',
              },
            ]
          })
        )
        return { ...currentState, recordingsById }
      },
    }
  )
)

function checkUploads() {
  if (areUploadsPaused() || uploadsInProgress.size > 0) return
  const recordings = Object.values(
    useLocalRecordingsStore.getState().recordingsById
  )
  const isUploading = recordings.some(
    (recording) =>
      recording.status === 'uploading' ||
      uploadManager.isUploading(recording.id)
  )
  if (!isUploading) {
    const nextUpload = recordings.find(
      (recording) =>
        recording.status === 'stopped' &&
        hasLocalAudio(recording) &&
        !uploadsInProgress.has(recording.id)
    )
    if (nextUpload) {
      void uploadRecording(nextUpload.id)
    }
  }
}

useLocalRecordingsStore.subscribe((newState, prevState) => {
  if (newState.recordingsById !== prevState?.recordingsById) {
    checkUploads()
  }
})

/** Called only by an explicit user action after the upload cooldown. */
export const resumeLocalUploads = checkUploads

let legacyDiscovery: Promise<void> | undefined

/** Recover legacy chunks that survived a missing or stale localStorage update. */
function discoverLegacyRecordings() {
  legacyDiscovery ??= (async () => {
    const store = useLocalRecordingsStore.getState()
    const beforeScan = Object.values(store.recordingsById)
    const recordings = await chunkStore.listRecordings()
    const idsWithChunks = new Set(
      recordings.map(({ recordingId }) => recordingId)
    )
    for (const { recordingId, timestamp, mimeType } of recordings) {
      const current = store.getRecordingById(recordingId)
      if (current && hasLocalAudio(current)) continue
      const type = mimeType || current?.mimeType || 'audio/webm'
      const extension = type.includes('ogg')
        ? 'ogg'
        : type.includes('mp4')
          ? 'mp4'
          : 'webm'
      store.upsertRecording({
        id: recordingId,
        createdAt: current?.createdAt ?? timestamp,
        updatedAt: current?.updatedAt ?? timestamp,
        filename: current?.filename || `Recording-${recordingId}.${extension}`,
        mimeType: type,
        status: 'exited',
        chunkCount: 1,
        totalBytes: current?.totalBytes ?? 0,
        durationMs: current?.durationMs ?? 0,
        uploadProgress: 0,
        uploadError: null,
        source: 'web_recording',
        language: current?.language ?? 'fr',
      })
    }

    // Only prune after IndexedDB confirms the chunks are absent. A stale
    // chunk count can coexist with saved audio, and checkpoints may be retried.
    for (const recording of beforeScan) {
      if (
        recording.storage !== 'opfs' &&
        !recording.finalizationFileId &&
        !idsWithChunks.has(recording.id) &&
        store.getRecordingById(recording.id) === recording
      ) {
        store.forgetRecording(recording.id)
      }
    }
  })().catch(() => {
    console.warn('Legacy recording discovery failed')
    legacyDiscovery = undefined
  })
  return legacyDiscovery
}

// Once closed, a recording ID is never written again. Skip files that were
// inspected successfully but could not be decoded. Read errors still retry.
const unrecoverableOpfsFiles = new Set<string>()

/** Inspect and clean up a closed OPFS recording while holding its lock. */
async function recoverOpfsRecording(id: string) {
  const store = useLocalRecordingsStore.getState()
  const current = store.getRecordingById(id)
  const saved = readRecordingMetadata(id)
  let file: File
  try {
    file = await openRecording(id)
  } catch (error) {
    if (!isMissingRecording(error)) throw error
    deleteRecordingMetadata(id)
    return false
  }

  const filename = saved.filename ?? current?.filename ?? `Recording-${id}.ogg`
  const { audio, empty } = await inspectRecording(file, filename)
  if (empty) {
    await deleteRecordingFile(id)
    deleteRecordingMetadata(id)
    return false
  }
  if (!audio) {
    unrecoverableOpfsFiles.add(id)
    return false
  }

  store.upsertRecording({
    id,
    storage: 'opfs',
    createdAt: saved.createdAt ?? current?.createdAt ?? file.lastModified,
    updatedAt: file.lastModified,
    filename,
    mimeType: OGG_MIME_TYPE,
    status: 'exited',
    chunkCount: 0,
    totalBytes: audio.file.size,
    durationMs: audio.durationMs,
    uploadProgress: saved.finalizationFileId ? 100 : 0,
    uploadError: null,
    finalizationFileId: saved.finalizationFileId,
    source: 'web_recording',
    language: saved.language ?? current?.language ?? 'fr',
  })
  console.info('Interrupted Ogg recording recovered')
  return true
}

/** Preserve any audio from a failed session and remove only confirmed empty artifacts. */
export async function recoverFailedRecording(id: string) {
  const store = useLocalRecordingsStore.getState()
  const failed = store.getRecordingById(id)
  try {
    const recovered = await withRecordingLock(
      id,
      () => recoverOpfsRecording(id),
      { wait: true }
    )
    if (recovered) return
  } catch {
    // Leave the file and its metadata for discovery to retry after a read error.
    console.warn('Failed recording could not be inspected')
  }
  if (store.getRecordingById(id) === failed) store.forgetRecording(id)
}

let opfsDiscovery: Promise<void> | undefined

/**
 * Refresh the recovery queue from both stores. Calls share any in-progress
 * scan so polling and visibility changes cannot start overlapping discovery.
 */
export async function discoverLocalRecordings() {
  const legacyScan = discoverLegacyRecordings()
  if (!navigator.storage?.getDirectory || !navigator.locks?.request)
    return legacyScan
  opfsDiscovery ??= discoverOpfsRecordings().finally(() => {
    opfsDiscovery = undefined
  })
  await Promise.all([legacyScan, opfsDiscovery])
}

async function discoverOpfsRecordings() {
  const store = useLocalRecordingsStore.getState()
  const known = store
    .getAllRecordings()
    .filter(
      (recording) =>
        recording.storage === 'opfs' &&
        (recording.status === 'exited' || recording.status === 'upload_failed')
    )
  const ids = new Set<string>()
  try {
    for await (const id of listRecordingIds()) {
      ids.add(id)
      if (store.getRecordingById(id) || unrecoverableOpfsFiles.has(id)) continue
      try {
        // Files are visible while being written. Only inspect a file after
        // claiming its recording lock, which also prevents upload or discard.
        await withRecordingLock(id, async () => {
          if (!store.getRecordingById(id)) await recoverOpfsRecording(id)
        })
      } catch (error) {
        if (!isMissingRecording(error))
          console.warn('Local Ogg recording recovery failed')
      }
    }
  } catch (error) {
    if (!isMissingRecording(error)) {
      console.warn('OPFS recording discovery failed')
      return
    }
  }
  for (const id of unrecoverableOpfsFiles) {
    if (!ids.has(id)) unrecoverableOpfsFiles.delete(id)
  }
  // Another tab may have uploaded or discarded these rows. Only forget a row
  // if it still matches the snapshot taken before the scan.
  for (const recording of known) {
    if (
      !ids.has(recording.id) &&
      store.getRecordingById(recording.id) === recording
    ) {
      store.forgetRecording(recording.id)
    }
  }
}
