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
  deleteRecordingMetadata,
  deleteSharedUploadCheckpoints,
  readRecordingMetadata,
  readSharedUploadCheckpoint,
  saveRecordingMetadata,
  saveSharedUploadCheckpoint,
} from '../recorder/opfsMetadata'
import {
  forgetInspectedRecording,
  inspectRecording,
} from '../recorder/recoverOgg'

const chunkStore = new IndexedDbChunkStore()
const uploadManager = new UploadStreamManager(chunkStore)

export const hasLocalAudio = (recording: StoredRecording) =>
  recording.status !== 'damaged' &&
  ((recording.storage === 'opfs'
    ? recording.totalBytes > 0
    : recording.chunkCount > 0) ||
    Boolean(recording.ownerId && recording.finalizationFileId))

/** Unowned audio is shared within the browser profile once signed in. */
export const canAccessLocalRecording = (
  recording: StoredRecording,
  accountId: string | null
) =>
  Boolean(accountId && (!recording.ownerId || recording.ownerId === accountId))

export const LOCAL_RECORDING_ACCOUNT_KEY = 'web-recording-session-account'
const uploadsInProgress = new Map<string, AbortController>()
// A manual retry of shared audio authorizes only the current account and tab.
const sharedUploadRequests = new Map<string, string>()
const sharedCheckpointsInMemory = new Map<string, Map<string, string | null>>()
// An explicit null masks a rejected checkpoint that could not be cleared on disk.
const opfsCheckpointsInMemory = new Map<string, string | null>()
const API_TIMEOUT_MS = 60_000
const LEGACY_TRANSFER_TIMEOUT_MS = 20 * 60_000
const hasRecordingLocks = () => typeof navigator.locks?.request === 'function'

function getOpfsCheckpoint(recordingId: string, diskCheckpoint?: string) {
  const override = opfsCheckpointsInMemory.get(recordingId)
  return override === undefined ? diskCheckpoint : (override ?? undefined)
}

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
  const isShared = !recording.ownerId
  if (isShared && sharedUploadRequests.get(recordingId) !== ownerId) return
  if (!hasLocalAudio(recording) || uploadsInProgress.has(recordingId)) return
  const isOpfs = recording.storage === 'opfs'
  const controller = new AbortController()
  const requestSignal = () =>
    AbortSignal.any([controller.signal, AbortSignal.timeout(API_TIMEOUT_MS)])

  const saveCheckpoint = (fileId?: string) => {
    if (isShared) {
      try {
        saveSharedUploadCheckpoint(recordingId, ownerId, fileId)
        sharedCheckpointsInMemory.get(recordingId)?.delete(ownerId)
      } catch {
        // A full localStorage must not prevent finalizing the current transfer.
        const checkpoints =
          sharedCheckpointsInMemory.get(recordingId) ?? new Map()
        // A failed clear must also override the stale value on disk.
        checkpoints.set(ownerId, fileId ?? null)
        sharedCheckpointsInMemory.set(recordingId, checkpoints)
      }
      return
    }
    storeState.updateRecording(recordingId, { finalizationFileId: fileId })
    if (isOpfs) {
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
  }

  const upload = async () => {
    // The upload may have waited for a recording or another tab's recovery.
    if (areUploadsPaused()) return
    await requireRecordingOwner(ownerId, controller.signal)
    const savedCheckpoint = isOpfs
      ? getOpfsCheckpoint(
          recordingId,
          readRecordingMetadata(recordingId).finalizationFileId ??
            recording.finalizationFileId
        )
      : recording.finalizationFileId
    let fileId = savedCheckpoint
    if (isShared) {
      const cached = sharedCheckpointsInMemory.get(recordingId)?.get(ownerId)
      fileId =
        cached === undefined
          ? readSharedUploadCheckpoint(recordingId, ownerId)
          : (cached ?? undefined)
      // Older versions saved a file ID without an account. Resume it only
      // after checking the server owner, and leave the draft shared.
      if (!fileId && savedCheckpoint) {
        const file = await getFile(savedCheckpoint, requestSignal())
        if (file?.creator?.id === ownerId) fileId = savedCheckpoint
      }
    }

    // A previous tab may have already finished and removed this recording.
    const storedFile = isOpfs
      ? await openRecording(recordingId, recording.ownerId)
      : undefined
    if (isShared && !fileId && !(await chunkStore.hasRecording(recordingId))) {
      storeState.forgetRecording(recordingId)
      return
    }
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

    console.info(
      fileId
        ? '[Recording] Resuming upload from saved checkpoint'
        : '[Recording] Starting audio upload',
      { recordingId, storage: isOpfs ? 'opfs' : 'indexeddb' }
    )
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
        participantCount: recording.participantCount,
        signal: requestSignal(),
      })
      // Another tab can switch the session between /users/me and the POST.
      // Verify the signed upload belongs to the owner before sending audio.
      controller.signal.throwIfAborted()
      if (pendingFile.creator?.id !== ownerId)
        throw new DOMException('Upload owner changed', 'AbortError')

      const onProgress = (percent: number) =>
        storeState.updateRecording(recordingId, {
          uploadProgress: percent,
        })
      if (recovered) {
        await uploadFile(
          pendingFile.policy,
          pendingFile.acl,
          recovered.file,
          onProgress,
          controller.signal
        )
      } else {
        await uploadManager.uploadRecording({
          recordingId,
          url: pendingFile.policy,
          method: 'PUT',
          signal: AbortSignal.any([
            controller.signal,
            AbortSignal.timeout(LEGACY_TRANSFER_TIMEOUT_MS),
          ]),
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

    if (isOpfs) {
      await deleteRecordingFile(recordingId, recording.ownerId)
      deleteRecordingMetadata(recordingId)
    } else {
      await chunkStore.clearRecording(recordingId)
    }
    if (isShared) deleteSharedUploadCheckpoints(recordingId)
    storeState.forgetRecording(recordingId)
    console.info('[Recording] Upload complete and local audio removed', {
      recordingId,
    })
    void queryClient.invalidateQueries({ queryKey: [keys.files] })
  }

  try {
    uploadsInProgress.set(recordingId, controller)

    if (isOpfs || hasRecordingLocks()) {
      await withRecordingLock(recordingId, upload, {
        wait: true,
        signal: controller.signal,
      })
    } else {
      await upload()
    }
  } catch (error) {
    if (isOpfs && isMissingRecording(error)) {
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
    if (
      isShared &&
      controller.signal.aborted &&
      sharedUploadRequests.has(recordingId)
    )
      // The next account has already requested its own upload of this draft.
      return
    if (!requeue || accountChanged) sharedUploadRequests.delete(recordingId)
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
 * Open a downloadable file from OPFS or assemble a legacy IndexedDB recording.
 * Coordinate with capture, upload, and discard using the recording lock.
 * IndexedDB reads one snapshot even when Web Locks are unavailable.
 */
export const createLocalRecordingFile = async (
  recordingId: string
): Promise<File> => {
  const store = useLocalRecordingsStore.getState()
  const recording = store.getRecordingById(recordingId)
  const ownerId = recording?.ownerId ?? store.activeOwnerId
  if (!recording || !ownerId) throw new Error('Recording not found')
  await requireRecordingOwner(ownerId)

  if (recording.storage === 'opfs') {
    const file = await withRecordingLock(recordingId, async () => {
      const original = await openRecording(recordingId, recording.ownerId)
      if (recording.status === 'damaged') {
        return new File([original], recording.filename, {
          type: OGG_MIME_TYPE,
        })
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

  const readChunks = () => chunkStore.readRecordingChunks(recordingId)
  const chunks = hasRecordingLocks()
    ? await withRecordingLock(recordingId, readChunks)
    : await readChunks()
  if (!chunks) throw new Error('Recording is in use')

  if (useLocalRecordingsStore.getState().activeOwnerId !== ownerId)
    throw new DOMException('Recording account changed', 'AbortError')
  console.info('[Recording] Local audio ready for download', {
    recordingId,
    storage: 'indexeddb',
  })
  return new File(chunks, recording.filename, {
    type: recording.mimeType || 'audio/webm',
  })
}

type LocalRecordingsState = {
  activeOwnerId: string | null
  setActiveOwner: (id: string | null) => void
  recordingsById: Record<string, StoredRecording>
  upsertRecording: (recording: StoredRecording) => void
  updateRecording: (
    recordingId: string,
    patch: Partial<
      Omit<StoredRecording, 'id' | 'createdAt' | 'ownerId' | 'storage'>
    >
  ) => void
  removeRecording: (recordingId: string) => Promise<void>
  forgetRecording: (recordingId: string) => void
  getRecordingById: (recordingId: string) => StoredRecording | null
  getAllRecordings: () => StoredRecording[]
  requestUpload: (recordingId: string) => Promise<void>
}

export const useLocalRecordingsStore = create<LocalRecordingsState>()(
  persist(
    (set, get) => ({
      activeOwnerId: null,
      setActiveOwner: (activeOwnerId) => {
        if (get().activeOwnerId === activeOwnerId) return
        for (const controller of uploadsInProgress.values()) controller.abort()
        const recordingsById = { ...get().recordingsById }
        for (const id of sharedUploadRequests.keys()) {
          const recording = recordingsById[id]
          if (
            recording &&
            (recording.status === 'stopped' || recording.status === 'uploading')
          ) {
            recordingsById[id] = {
              ...recording,
              status: 'exited',
              uploadProgress: 0,
            }
          }
        }
        sharedUploadRequests.clear()
        set({ activeOwnerId, recordingsById })
      },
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
        const ownerId = recording?.ownerId ?? get().activeOwnerId
        if (!recording || !ownerId || uploadsInProgress.has(recordingId)) return
        await requireRecordingOwner(ownerId)
        const isShared = !recording.ownerId
        const remove = async () => {
          if (recording.storage === 'opfs') {
            await deleteRecordingFile(recordingId, recording.ownerId)
            deleteRecordingMetadata(recordingId)
          } else {
            await chunkStore.clearRecording(recordingId)
          }
          if (isShared) deleteSharedUploadCheckpoints(recordingId)
          get().forgetRecording(recordingId)
          console.info('[Recording] Local audio discarded', { recordingId })
          return true
        }
        if (recording.storage === 'opfs' || hasRecordingLocks()) {
          const removed = await withRecordingLock(recordingId, remove)
          if (!removed) throw new Error('Recording is in use')
        } else {
          await remove()
        }
      },
      forgetRecording: (recordingId) =>
        set((state) => {
          const recording = state.recordingsById[recordingId]
          if (!recording) return state
          sharedUploadRequests.delete(recordingId)
          sharedCheckpointsInMemory.delete(recordingId)
          opfsCheckpointsInMemory.delete(recordingId)
          if (recording.storage === 'opfs')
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
        if (!recording.ownerId) sharedUploadRequests.set(recordingId, ownerId)
        console.info('[Recording] Upload retry queued', { recordingId })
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
  const { activeOwnerId, recordingsById } = useLocalRecordingsStore.getState()
  if (!activeOwnerId) return
  const recordings = Object.values(recordingsById).filter(
    ({ id, ownerId }) =>
      (ownerId ?? sharedUploadRequests.get(id)) === activeOwnerId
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
  if (
    newState.recordingsById !== prevState?.recordingsById ||
    newState.activeOwnerId !== prevState.activeOwnerId
  ) {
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
        ownerId: current?.ownerId,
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
        finalizationFileId: current?.finalizationFileId,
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
  })()
    .catch(() => {
      console.warn('Legacy recording discovery failed')
    })
    .finally(() => {
      legacyDiscovery = undefined
    })
  return legacyDiscovery
}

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
    storage: 'opfs',
    createdAt: saved.createdAt ?? current?.createdAt ?? file.lastModified,
    updatedAt: file.lastModified,
    filename,
    mimeType: OGG_MIME_TYPE,
    status: audio ? 'exited' : 'damaged',
    chunkCount: 0,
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
const checkedLegacyCheckpoints = new Set<string>()

/**
 * With no chunks left, there is no shared audio to upload. Only the server
 * file's owner can use the remaining checkpoint to retry finalization.
 */
async function verifyLegacyOwnership(ownerId: string) {
  const store = useLocalRecordingsStore.getState()
  for (const recording of Object.values(store.recordingsById)) {
    if (useLocalRecordingsStore.getState().activeOwnerId !== ownerId) return
    if (
      recording.storage === 'opfs' ||
      recording.ownerId ||
      recording.chunkCount > 0 ||
      !recording.finalizationFileId
    )
      continue
    const key = `${ownerId}:${recording.id}:${recording.finalizationFileId}`
    if (checkedLegacyCheckpoints.has(key)) continue
    try {
      const file = await getFile(
        recording.finalizationFileId,
        AbortSignal.timeout(API_TIMEOUT_MS)
      )
      if (useLocalRecordingsStore.getState().activeOwnerId !== ownerId) return
      checkedLegacyCheckpoints.add(key)
      if (
        file?.creator?.id === ownerId &&
        store.getRecordingById(recording.id) === recording
      ) {
        store.upsertRecording({ ...recording, ownerId, updatedAt: Date.now() })
      }
    } catch {
      // Retry transient verification failures during a later discovery pass.
    }
  }
}

/** Recover legacy IndexedDB drafts and scan OPFS for the signed-in account. */
export async function discoverLocalRecordings() {
  const ownerId = useLocalRecordingsStore.getState().activeOwnerId
  if (!ownerId) return
  const running = discoveryByOwner.get(ownerId)
  if (running) return running

  const discovery = Promise.all([
    discoverLegacyRecordings().then(() => verifyLegacyOwnership(ownerId)),
    typeof navigator.storage?.getDirectory === 'function' &&
    typeof navigator.locks?.request === 'function'
      ? discoverOpfsRecordings(ownerId)
      : undefined,
  ])
    .then(() => undefined)
    .finally(() => discoveryByOwner.delete(ownerId))
  discoveryByOwner.set(ownerId, discovery)
  return discovery
}

async function discoverOpfsRecordings(ownerId: string) {
  const store = useLocalRecordingsStore.getState()
  const known = Object.values(store.recordingsById).filter(
    (recording) =>
      recording.ownerId === ownerId &&
      recording.storage === 'opfs' &&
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
