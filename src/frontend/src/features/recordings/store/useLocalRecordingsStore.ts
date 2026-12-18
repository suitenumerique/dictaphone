import { areUploadsPaused, isRateLimitError } from '@/api/rateLimits'
import { fetchApi } from '@/api/fetchApi'
import { getFile } from '@/features/files/api/getFile'
import type { ApiUser } from '@/features/auth/api/ApiUser'
import { ApiError } from '@/api/ApiError'
import { keys } from '@/api/queryKeys.ts'
import { queryClient } from '@/api/queryClient.ts'
import {
  createPendingAudioFile,
  markUploadEnded,
  uploadFile,
} from '@/features/files/api/createFile.ts'
import { StoredRecording } from '@/features/recordings/recorder/types.ts'
import { create } from 'zustand'
import {
  deleteRecordingFile,
  isMissingRecording,
  listRecordingIds,
  OGG_MIME_TYPE,
  openRecording,
  withRecordingLock,
} from '../recorder/opfs'
import {
  deleteRecordingMetadata,
  readRecordingMetadata,
  saveRecordingMetadata,
} from '../recorder/opfsMetadata'
import {
  forgetInspectedRecording,
  inspectRecording,
} from '../recorder/recoverOgg'

export const hasLocalAudio = (recording: StoredRecording) =>
  recording.status !== 'damaged' &&
  (recording.totalBytes > 0 || Boolean(recording.finalizationFileId))

export const canAccessLocalRecording = (
  recording: StoredRecording,
  accountId: string | null
) => recording.ownerId === accountId

export const LOCAL_RECORDING_ACCOUNT_KEY = 'web-recording-session-account'
const uploadsInProgress = new Map<string, AbortController>()
// An explicit null masks a rejected checkpoint that could not be cleared on disk.
const opfsCheckpointsInMemory = new Map<string, string | null>()
const API_TIMEOUT_MS = 60_000
function getOpfsCheckpoint(recordingId: string, diskCheckpoint?: string) {
  const override = opfsCheckpointsInMemory.get(recordingId)
  return override === undefined ? diskCheckpoint : (override ?? undefined)
}

/** Check the server session before exposing or transferring local audio. */
export async function requireRecordingOwner(
  ownerId: string,
  signal?: AbortSignal
) {
  const accountChanged = () =>
    new DOMException('Recording account changed', 'AbortError')
  const activeOwner = () => useLocalRecordingsStore.getState().activeOwnerId
  if (activeOwner() !== ownerId) throw accountChanged()
  const user = await fetchApi<Pick<ApiUser, 'id'>>('/users/me', {
    cache: 'no-store',
    signal: AbortSignal.any([
      AbortSignal.timeout(API_TIMEOUT_MS),
      ...(signal ? [signal] : []),
    ]),
  })
  if (user?.id !== ownerId || activeOwner() !== ownerId) throw accountChanged()
}

const uploadRecording = async (recordingId: string) => {
  const storeState = useLocalRecordingsStore.getState()
  const recording = storeState.getRecordingById(recordingId)
  const ownerId = storeState.activeOwnerId
  if (!ownerId || !recording || !canAccessLocalRecording(recording, ownerId))
    return
  if (!hasLocalAudio(recording) || uploadsInProgress.has(recordingId)) return
  const controller = new AbortController()
  const requestSignal = () =>
    AbortSignal.any([controller.signal, AbortSignal.timeout(API_TIMEOUT_MS)])

  const saveCheckpoint = (fileId?: string) => {
    storeState.updateRecording(recordingId, { finalizationFileId: fileId })
    if (
      saveRecordingMetadata(recordingId, {
        ...recording,
        finalizationFileId: fileId,
      })
    ) {
      opfsCheckpointsInMemory.delete(recordingId)
    } else {
      opfsCheckpointsInMemory.set(recordingId, fileId ?? null)
    }
  }

  const upload = async () => {
    // The upload may have waited for a recording or another tab's recovery.
    if (areUploadsPaused()) return
    await requireRecordingOwner(ownerId, controller.signal)
    let fileId = getOpfsCheckpoint(
      recordingId,
      readRecordingMetadata(recordingId).finalizationFileId ??
        recording.finalizationFileId
    )
    // A previous tab may have already finished and removed this recording.
    const storedFile = await openRecording(recordingId, ownerId)

    storeState.updateRecording(recordingId, {
      status: 'uploading',
      uploadProgress: fileId ? 100 : 0,
      uploadError: null,
    })

    console.info(
      fileId
        ? '[Recording] Resuming upload from saved checkpoint'
        : '[Recording] Starting audio upload',
      { recordingId }
    )
    if (!fileId) {
      const { audio } = await inspectRecording(storedFile, recording.filename)
      if (!audio) throw new Error('No complete audio was found')

      const pendingFile = await createPendingAudioFile({
        filename: recording.filename,
        durationSeconds: Math.max(0, audio.durationMs / 1000),
        createdAt: new Date(recording.createdAt).toISOString(),
        source: recording.source,
        language: recording.language,
        participantCount: recording.participantCount,
        signal: requestSignal(),
      })
      // Another tab can switch the session between /users/me and the POST.
      // Verify the signed upload belongs to the owner before sending audio.
      controller.signal.throwIfAborted()
      if (pendingFile.creator?.id !== ownerId)
        throw new DOMException('Upload owner changed', 'AbortError')

      await uploadFile(
        pendingFile.policy,
        pendingFile.acl,
        audio.file,
        (percent) =>
          storeState.updateRecording(recordingId, { uploadProgress: percent }),
        controller.signal
      )
      fileId = pendingFile.id
      // Persist the checkpoint immediately after the PUT so a throttled
      // finalization can retry without transferring the audio again.
      saveCheckpoint(fileId)
    }

    await requireRecordingOwner(ownerId, controller.signal)
    console.info('[Recording] Confirming upload with the server', {
      recordingId,
    })
    try {
      await markUploadEnded(fileId, requestSignal())
    } catch (error) {
      if (error instanceof ApiError && error.statusCode === 404) {
        // A 404 can also mean that the active session changed after the PUT.
        await requireRecordingOwner(ownerId, controller.signal)
        saveCheckpoint(undefined)
        throw error
      }
      const ambiguous =
        error instanceof ApiError
          ? error.statusCode === 400 || error.statusCode >= 500
          : error instanceof TypeError ||
            (error instanceof DOMException && error.name === 'TimeoutError')
      if (!ambiguous) throw error
      // The server might have finalized the file before its response was lost.
      // Analyzing is provisional, so only discard local audio after confirmed READY.
      const current = await getFile(fileId, requestSignal())
      if (current?.upload_state !== 'ready' || current.creator?.id !== ownerId)
        throw error
    }

    await deleteRecordingFile(recordingId, ownerId)
    deleteRecordingMetadata(recordingId)
    storeState.forgetRecording(recordingId)
    console.info('[Recording] Upload complete and local audio removed', {
      recordingId,
    })
    void queryClient.invalidateQueries({ queryKey: [keys.files] })
  }

  try {
    uploadsInProgress.set(recordingId, controller)

    await withRecordingLock(recordingId, upload, {
      wait: true,
      signal: controller.signal,
    })
  } catch (error) {
    if (isMissingRecording(error)) {
      storeState.forgetRecording(recordingId)
      return
    }
    // Rate-limited uploads go back to the queue, which is paused until the user resumes.
    const requeue = isRateLimitError(error)
    const accountChanged =
      controller.signal.aborted ||
      (error instanceof DOMException && error.name === 'AbortError')
    console.info(
      accountChanged
        ? '[Recording] Upload stopped because the account changed'
        : requeue
          ? '[Recording] Upload paused by rate limit'
          : '[Recording] Upload failed',
      {
        recordingId,
        httpStatus: error instanceof ApiError ? error.statusCode : undefined,
        category: error instanceof Error ? error.name : undefined,
      }
    )
    useLocalRecordingsStore.getState().updateRecording(recordingId, {
      status: accountChanged ? 'exited' : requeue ? 'stopped' : 'upload_failed',
      uploadError: requeue || !(error instanceof Error) ? null : error.message,
    })
  } finally {
    uploadsInProgress.delete(recordingId)
    checkUploads()
  }
}

/**
 * Open an owned recording for download, or return the original file if damaged.
 * The recording lock coordinates reads with capture, upload, and discard.
 */
export const createLocalRecordingFile = async (
  recordingId: string
): Promise<File> => {
  const recording = useLocalRecordingsStore
    .getState()
    .getRecordingById(recordingId)
  if (!recording) throw new Error('Recording not found')
  const { ownerId } = recording
  await requireRecordingOwner(ownerId)

  const file = await withRecordingLock(recordingId, async () => {
    const original = await openRecording(recordingId, ownerId)
    if (recording.status === 'damaged') {
      return new File([original], recording.filename, { type: OGG_MIME_TYPE })
    }
    return (await inspectRecording(original, recording.filename)).audio?.file
  })
  if (!file)
    throw new Error('No complete audio was found or the recording is in use')
  if (useLocalRecordingsStore.getState().activeOwnerId !== ownerId)
    throw new DOMException('Recording account changed', 'AbortError')
  console.info('[Recording] Local audio ready for download', {
    recordingId,
    original: recording.status === 'damaged',
  })
  return file
}

type LocalRecordingsState = {
  activeOwnerId: string | null
  setActiveOwner: (id: string | null) => void
  recordingsById: Record<string, StoredRecording>
  upsertRecording: (recording: StoredRecording) => void
  updateRecording: (
    recordingId: string,
    patch: Partial<Omit<StoredRecording, 'id' | 'createdAt' | 'ownerId'>>
  ) => void
  removeRecording: (recordingId: string) => Promise<void>
  forgetRecording: (recordingId: string) => void
  getRecordingById: (recordingId: string) => StoredRecording | null
  getAllRecordings: () => StoredRecording[]
  requestUpload: (recordingId: string) => Promise<void>
}

export const useLocalRecordingsStore = create<LocalRecordingsState>(
  (set, get) => ({
    activeOwnerId: null,
    setActiveOwner: (activeOwnerId) => {
      if (get().activeOwnerId === activeOwnerId) return
      for (const controller of uploadsInProgress.values()) controller.abort()
      set({ activeOwnerId })
    },
    recordingsById: {},
    upsertRecording: (recording) => {
      if (recording.status === 'recording') {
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
      const { ownerId } = recording
      await requireRecordingOwner(ownerId)
      const removed = await withRecordingLock(recordingId, async () => {
        await deleteRecordingFile(recordingId, ownerId)
        deleteRecordingMetadata(recordingId)
        get().forgetRecording(recordingId)
        console.info('[Recording] Local audio discarded', { recordingId })
        return true
      })
      if (!removed) throw new Error('Recording is in use')
    },
    forgetRecording: (recordingId) =>
      set((state) => {
        const recording = state.recordingsById[recordingId]
        if (!recording) return state
        opfsCheckpointsInMemory.delete(recordingId)
        forgetInspectedRecording(recordingId)
        const next = { ...state.recordingsById }
        delete next[recordingId]
        return { recordingsById: next }
      }),
    getRecordingById: (recordingId) =>
      get().recordingsById[recordingId] ?? null,
    getAllRecordings: () => {
      const { activeOwnerId, recordingsById } = get()
      return activeOwnerId
        ? Object.values(recordingsById).filter(
            (recording) =>
              canAccessLocalRecording(recording, activeOwnerId) &&
              hasLocalAudio(recording)
          )
        : []
    },
    requestUpload: async (recordingId) => {
      const recording = get().recordingsById[recordingId]
      const ownerId = get().activeOwnerId
      if (
        !recording ||
        !ownerId ||
        !canAccessLocalRecording(recording, ownerId) ||
        !hasLocalAudio(recording) ||
        recording.status === 'uploading' ||
        recording.status === 'recording' ||
        recording.status === 'paused' ||
        areUploadsPaused()
      ) {
        return
      }
      console.info('[Recording] Upload retry queued', { recordingId })
      get().updateRecording(recordingId, {
        status: 'stopped',
        uploadError: null,
        uploadProgress: 0,
      })
    },
  })
)

function checkUploads() {
  if (areUploadsPaused() || uploadsInProgress.size > 0) return
  const { activeOwnerId, recordingsById } = useLocalRecordingsStore.getState()
  if (!activeOwnerId) return
  const recordings = Object.values(recordingsById).filter(
    (recording) => recording.ownerId === activeOwnerId
  )
  const isUploading = recordings.some(
    (recording) => recording.status === 'uploading'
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
  if (
    newState.recordingsById !== prevState?.recordingsById ||
    newState.activeOwnerId !== prevState.activeOwnerId
  ) {
    checkUploads()
  }
})

/** Called only by an explicit user action after the upload cooldown. */
export const resumeLocalUploads = checkUploads

/** Inspect a closed file under its lock, retaining a row for damaged audio. */
async function recoverOpfsRecording(id: string, ownerId: string) {
  const store = useLocalRecordingsStore.getState()
  const current = store.getRecordingById(id)
  const saved = readRecordingMetadata(id)
  let file: File
  try {
    file = await openRecording(id, ownerId)
  } catch (error) {
    if (!isMissingRecording(error)) throw error
    deleteRecordingMetadata(id)
    return false
  }

  const filename = saved.filename ?? current?.filename ?? `Recording-${id}.ogg`
  const finalizationFileId = getOpfsCheckpoint(id, saved.finalizationFileId)
  const { audio, empty } = await inspectRecording(file, filename)
  if (empty) {
    await deleteRecordingFile(id, ownerId)
    deleteRecordingMetadata(id)
    return false
  }

  store.upsertRecording({
    id,
    ownerId,
    createdAt: saved.createdAt ?? current?.createdAt ?? file.lastModified,
    updatedAt: file.lastModified,
    filename,
    status: audio ? 'exited' : 'damaged',
    totalBytes: audio?.file.size ?? file.size,
    durationMs: audio?.durationMs ?? 0,
    uploadProgress: finalizationFileId ? 100 : 0,
    uploadError: null,
    finalizationFileId,
    source: 'web_recording',
    language: saved.language ?? current?.language ?? 'fr',
    participantCount:
      saved.participantCount === undefined
        ? current?.participantCount
        : saved.participantCount,
  })
  console.info(
    audio
      ? '[Recording] Interrupted audio recovered'
      : '[Recording] Damaged audio kept for original download',
    { recordingId: id }
  )
  return true
}

/** Preserve any audio from a failed session and remove only confirmed empty artifacts. */
export async function recoverFailedRecording(id: string, ownerId: string) {
  const store = useLocalRecordingsStore.getState()
  const failed = store.getRecordingById(id)
  try {
    const recovered = await withRecordingLock(
      id,
      () => recoverOpfsRecording(id, ownerId),
      { wait: true }
    )
    if (recovered) return
  } catch {
    // Leave the file and its metadata for discovery to retry after a read error.
    console.warn('Failed recording could not be inspected')
  }
  if (store.getRecordingById(id) === failed) store.forgetRecording(id)
}

const discoveryByOwner = new Map<string, Promise<void>>()
/** Recover available local recordings for the signed-in account. */
export async function discoverLocalRecordings() {
  const ownerId = useLocalRecordingsStore.getState().activeOwnerId
  if (
    !ownerId ||
    typeof navigator.storage?.getDirectory !== 'function' ||
    typeof navigator.locks?.request !== 'function'
  )
    return
  const running = discoveryByOwner.get(ownerId)
  if (running) return running

  const discovery = discoverOpfsRecordings(ownerId).finally(() =>
    discoveryByOwner.delete(ownerId)
  )
  discoveryByOwner.set(ownerId, discovery)
  return discovery
}

async function discoverOpfsRecordings(ownerId: string) {
  const store = useLocalRecordingsStore.getState()
  const known = Object.values(store.recordingsById).filter(
    (recording) =>
      recording.ownerId === ownerId &&
      ['exited', 'upload_failed', 'damaged'].includes(recording.status)
  )
  const ids = new Set<string>()
  try {
    for await (const id of listRecordingIds(ownerId)) {
      ids.add(id)
      if (store.getRecordingById(id)) continue
      try {
        // Files are visible while being written. Only inspect a file after
        // claiming its recording lock, which also prevents upload or discard.
        await withRecordingLock(id, async () => {
          if (!store.getRecordingById(id))
            await recoverOpfsRecording(id, ownerId)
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
