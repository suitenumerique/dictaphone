import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { fetchApi } from '@/api/fetchApi'
import { getFile } from '@/features/files/api/getFile'
import { ApiError } from '@/api/ApiError'
import {
  clearRateLimit,
  clearRateLimits,
  recordRateLimit,
} from '@/api/rateLimits'
import {
  createPendingAudioFile,
  markUploadEnded,
  uploadFile,
} from '@/features/files/api/createFile'
import {
  deleteRecordingFile,
  listRecordingIds,
  openRecording,
  withRecordingLock,
} from '../recorder/opfs'
import {
  deleteRecordingMetadata,
  readRecordingMetadata,
  saveRecordingMetadata,
} from '../recorder/opfsMetadata'
import { inspectRecording } from '../recorder/recoverOgg'
import type { StoredRecording } from '../recorder/types'

const mocks = vi.hoisted(() => {
  const values = new Map<string, string>()
  const sharedCheckpoints = new Map<string, string | undefined>()
  const storage = {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => {
      values.set(key, value)
    },
    removeItem: (key: string) => {
      values.delete(key)
    },
  }
  return {
    storage,
    sharedCheckpoints,
    hasRecording: vi.fn().mockResolvedValue(true),
    upload: vi.fn().mockResolvedValue(undefined),
    clear: vi.fn().mockResolvedValue(undefined),
    list: vi.fn().mockResolvedValue([]),
    readChunks: vi.fn(),
  }
})
vi.mock('zustand/middleware', async (importOriginal) => {
  const actual = await importOriginal<typeof import('zustand/middleware')>()
  return {
    ...actual,
    persist: ((...args: Parameters<typeof actual.persist>) =>
      actual.persist(args[0], {
        ...args[1],
        storage: actual.createJSONStorage<unknown>(() => mocks.storage),
      })) as typeof actual.persist,
  }
})
vi.mock('@/features/recordings/recorder', () => ({
  IndexedDbChunkStore: class {
    openDatabase = () => Promise.resolve({})
    clearRecording = mocks.clear
    listRecordings = mocks.list
    hasRecording = mocks.hasRecording
    readRecordingChunks = mocks.readChunks
  },
  UploadStreamManager: class {
    uploadRecording = mocks.upload
    isUploading = () => false
  },
}))
vi.mock('@/features/files/api/createFile', () => ({
  createPendingAudioFile: vi.fn(),
  markUploadEnded: vi.fn(),
  uploadFile: vi.fn(),
}))
vi.mock('@/api/fetchApi', () => ({ fetchApi: vi.fn() }))
vi.mock('@/features/files/api/getFile', () => ({ getFile: vi.fn() }))
vi.mock('@/api/queryClient', () => ({
  queryClient: { invalidateQueries: vi.fn() },
}))

vi.mock('../recorder/opfs', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../recorder/opfs')>()),
  deleteRecordingFile: vi.fn(),
  listRecordingIds: vi.fn(async function* () {}),
  openRecording: vi.fn(),
  withRecordingLock: vi.fn(async (_id, operation) => operation()),
}))
vi.mock('../recorder/opfsMetadata', () => ({
  deleteRecordingMetadata: vi.fn(),
  deleteSharedUploadCheckpoints: vi.fn(),
  readRecordingMetadata: vi.fn(() => ({})),
  readSharedUploadCheckpoint: vi.fn((id, accountId) =>
    mocks.sharedCheckpoints.get(`${id}:${accountId}`)
  ),
  saveRecordingMetadata: vi.fn(() => true),
  saveSharedUploadCheckpoint: vi.fn((id, accountId, fileId) =>
    mocks.sharedCheckpoints.set(`${id}:${accountId}`, fileId)
  ),
}))
vi.mock('../recorder/recoverOgg', () => ({
  forgetInspectedRecording: vi.fn(),
  inspectRecording: vi.fn(),
}))

const {
  createLocalRecordingFile,
  discoverLocalRecordings,
  recoverFailedRecording,
  resumeLocalUploads,
  useLocalRecordingsStore,
} = await import('./useLocalRecordingsStore')

const recording: StoredRecording = {
  id: 'local',
  ownerId: 'account-a',
  createdAt: 1,
  updatedAt: 1,
  filename: 'recording.webm',
  mimeType: 'audio/webm',
  status: 'upload_failed',
  chunkCount: 1,
  totalBytes: 10,
  durationMs: 10_000,
  uploadProgress: 0,
  uploadError: null,
  source: 'web_recording',
  language: 'fr',
}

beforeEach(() => {
  clearRateLimits()
  mocks.sharedCheckpoints.clear()
  useLocalRecordingsStore.setState({ recordingsById: {} })
  vi.clearAllMocks()
  useLocalRecordingsStore.getState().setActiveOwner('account-a')
  vi.mocked(fetchApi).mockResolvedValue({ id: 'account-a' })
  vi.mocked(getFile).mockResolvedValue(null)
  vi.mocked(createPendingAudioFile).mockResolvedValue({
    id: 'server',
    creator: { id: 'account-a' },
    policy: '/storage',
    acl: null,
  } as Awaited<ReturnType<typeof createPendingAudioFile>>)
})

afterEach(() => vi.unstubAllGlobals())

const getStatus = (id: string) =>
  useLocalRecordingsStore.getState().getRecordingById(id)?.status

const throttle = async () => {
  recordRateLimit('upload', Date.now() + 60_000)
  throw new ApiError(429, {}, Date.now() + 60_000)
}

describe('local recording recovery', () => {
  it('shares a pending legacy scan and discovers newly saved chunks later', async () => {
    const scan = Promise.withResolvers<[]>()
    mocks.list.mockReturnValueOnce(scan.promise)
    const first = discoverLocalRecordings()
    useLocalRecordingsStore.getState().setActiveOwner('account-b')
    const second = discoverLocalRecordings()
    expect(mocks.list).toHaveBeenCalledOnce()
    scan.resolve([])
    await Promise.all([first, second])

    mocks.list.mockResolvedValueOnce([
      { recordingId: 'new-draft', timestamp: 123, mimeType: 'audio/webm' },
    ])
    await discoverLocalRecordings()
    expect(mocks.list).toHaveBeenCalledTimes(2)
    expect(getStatus('new-draft')).toBe('exited')
  })

  it.each([false, true])(
    'downloads legacy chunks in order (Web Locks: %s)',
    async (hasLocks) => {
      vi.stubGlobal(
        'navigator',
        hasLocks ? { locks: { request: vi.fn() } } : {}
      )
      const store = useLocalRecordingsStore.getState()
      store.upsertRecording({ ...recording, ownerId: undefined })
      mocks.readChunks.mockResolvedValueOnce([
        new Blob(['first']),
        new Blob(['second']),
      ])

      const file = await createLocalRecordingFile(recording.id)
      expect(await file.text()).toBe('firstsecond')
      expect(file.type).toBe(recording.mimeType)
      expect(mocks.readChunks).toHaveBeenCalledWith(recording.id)
      expect(withRecordingLock).toHaveBeenCalledTimes(hasLocks ? 1 : 0)
    }
  )

  it('discovers IndexedDB audio with missing or stale queue metadata', async () => {
    useLocalRecordingsStore.getState().upsertRecording({
      ...recording,
      id: 'stale',
      chunkCount: 0,
      createdAt: 123,
      filename: '',
    })
    const store = useLocalRecordingsStore.getState()
    store.upsertRecording({ ...recording, id: 'empty', chunkCount: 0 })
    store.upsertRecording({ ...recording, id: 'missing-chunks' })
    store.upsertRecording({
      ...recording,
      id: 'checkpoint',
      chunkCount: 0,
      finalizationFileId: 'server-file',
    })
    mocks.list.mockResolvedValueOnce([
      { recordingId: 'stale', timestamp: 456, mimeType: 'audio/ogg' },
      { recordingId: 'orphan', timestamp: 789, mimeType: 'audio/webm' },
    ])
    await discoverLocalRecordings()
    await vi.waitFor(() => {
      expect(store.getRecordingById('empty')).toBeNull()
      expect(store.getRecordingById('missing-chunks')).toBeNull()
      expect(store.getRecordingById('checkpoint')?.finalizationFileId).toBe(
        'server-file'
      )
      expect(store.getRecordingById('stale')).toMatchObject({
        createdAt: 123,
        filename: 'Recording-stale.ogg',
        status: 'exited',
        chunkCount: 1,
      })
      expect(store.getRecordingById('orphan')).toMatchObject({
        createdAt: 789,
        filename: 'Recording-orphan.webm',
        status: 'exited',
        chunkCount: 1,
      })
    })
  })

  it('pauses the remaining local queue on file creation throttling and resumes it manually', async () => {
    vi.mocked(createPendingAudioFile).mockImplementationOnce(throttle)
    vi.mocked(markUploadEnded).mockResolvedValue(
      {} as Awaited<ReturnType<typeof markUploadEnded>>
    )
    useLocalRecordingsStore.getState().upsertRecording({ ...recording })
    await useLocalRecordingsStore.getState().requestUpload('local')
    useLocalRecordingsStore
      .getState()
      .upsertRecording({ ...recording, id: 'second', status: 'stopped' })
    await vi.waitFor(() =>
      expect(createPendingAudioFile).toHaveBeenCalledTimes(1)
    )
    await vi.waitFor(() => expect(getStatus('local')).toBe('stopped'))
    expect(mocks.upload).not.toHaveBeenCalled()
    expect(getStatus('second')).toBe('stopped')
    // An expired cooldown still waits for the user to resume uploads.
    recordRateLimit('upload', 0)
    await useLocalRecordingsStore.getState().requestUpload('local')
    expect(createPendingAudioFile).toHaveBeenCalledTimes(1)
    clearRateLimit('upload')
    resumeLocalUploads()
    await vi.waitFor(() =>
      expect(
        useLocalRecordingsStore.getState().getAllRecordings()
      ).toHaveLength(0)
    )
    expect(createPendingAudioFile).toHaveBeenCalledTimes(3)
    expect(markUploadEnded).toHaveBeenCalledTimes(2)
  })

  it('retains audio and the finalization checkpoint through reload, then resumes only finalization', async () => {
    vi.mocked(markUploadEnded)
      .mockImplementationOnce(throttle)
      .mockResolvedValue({} as Awaited<ReturnType<typeof markUploadEnded>>)
    useLocalRecordingsStore.getState().upsertRecording({ ...recording })
    await useLocalRecordingsStore.getState().requestUpload('local')
    await vi.waitFor(() => expect(markUploadEnded).toHaveBeenCalledTimes(1))
    await vi.waitFor(() => expect(getStatus('local')).toBe('stopped'))
    expect(mocks.clear).not.toHaveBeenCalled()
    expect(
      useLocalRecordingsStore.getState().getRecordingById('local')
        ?.finalizationFileId
    ).toBe('server')
    await useLocalRecordingsStore.persist.rehydrate()
    expect(getStatus('local')).toBe('exited')
    clearRateLimit('upload')
    await useLocalRecordingsStore.getState().requestUpload('local')
    await vi.waitFor(() =>
      expect(
        useLocalRecordingsStore.getState().getRecordingById('local')
      ).toBeNull()
    )
    expect(createPendingAudioFile).toHaveBeenCalledTimes(1)
    expect(mocks.upload).toHaveBeenCalledTimes(1)
    expect(markUploadEnded).toHaveBeenCalledTimes(2)
  })
  it('recovers old stored metadata without the new optional fields', async () => {
    const { language: _language, ...legacyRecording } = recording
    mocks.storage.setItem(
      'local-recordings-metadata-v1',
      JSON.stringify({ state: { recordingsById: { local: legacyRecording } } })
    )
    await useLocalRecordingsStore.persist.rehydrate()
    expect(
      useLocalRecordingsStore.getState().getRecordingById('local')
    ).toMatchObject({ status: 'upload_failed', language: 'fr' })
  })

  it.each(
    (['recording', 'paused', 'uploading', 'stopped'] as const).flatMap(
      (status) => [
        { status, finalizationFileId: undefined },
        { status, finalizationFileId: 'server' },
      ]
    )
  )(
    'recovers $status with checkpoint $finalizationFileId on initial hydration and allows retry',
    async ({ status, finalizationFileId }) => {
      mocks.storage.setItem(
        'local-recordings-metadata-v1',
        JSON.stringify({
          state: {
            recordingsById: {
              local: {
                ...recording,
                status,
                finalizationFileId,
                uploadProgress: 43,
                uploadError: 'previous upload error',
              },
              empty: { ...recording, id: 'empty', status, chunkCount: 0 },
            },
          },
        })
      )

      // Import a fresh store: rehydrate() alone misses initialization-order bugs.
      vi.resetModules()
      const { useLocalRecordingsStore: store } =
        await import('./useLocalRecordingsStore')
      const api = await import('@/features/files/api/createFile')
      vi.mocked(api.createPendingAudioFile).mockResolvedValue({
        id: 'server',
        creator: { id: 'account-a' },
        policy: '/storage',
        acl: null,
      } as Awaited<ReturnType<typeof createPendingAudioFile>>)
      vi.mocked(api.markUploadEnded).mockResolvedValue(
        {} as Awaited<ReturnType<typeof markUploadEnded>>
      )

      store.getState().setActiveOwner('account-a')
      expect(store.persist.hasHydrated()).toBe(true)
      expect(store.getState().getAllRecordings()).toHaveLength(1)
      expect(store.getState().getRecordingById('local')).toMatchObject({
        status: 'exited',
        uploadProgress: finalizationFileId ? 100 : 0,
        uploadError: null,
        chunkCount: 1,
        totalBytes: 10,
      })
      expect(
        store.getState().getRecordingById('local')?.finalizationFileId
      ).toBe(finalizationFileId)
      expect(api.createPendingAudioFile).not.toHaveBeenCalled()
      expect(mocks.clear).not.toHaveBeenCalled()

      await store.getState().requestUpload('local')
      await vi.waitFor(() =>
        expect(store.getState().getAllRecordings()).toEqual([])
      )
      expect(api.createPendingAudioFile).toHaveBeenCalledTimes(
        finalizationFileId ? 0 : 1
      )
      expect(mocks.upload).toHaveBeenCalledTimes(finalizationFileId ? 0 : 1)
      expect(api.markUploadEnded).toHaveBeenCalledWith(
        'server',
        expect.any(AbortSignal)
      )
    }
  )
})

const opfsRecording: StoredRecording = {
  ...recording,
  id: 'opfs-recording',
  ownerId: 'account-a',
  storage: 'opfs',
  filename: 'recording.ogg',
  mimeType: 'audio/ogg',
  chunkCount: 0,
}
const recoveredAudio = {
  file: new File(['audio'], 'recording.ogg', { type: 'audio/ogg' }),
  durationMs: 2000,
}

describe('OPFS lifecycle and upload handoff', () => {
  it('ignores a rejected checkpoint when clearing it on disk fails', async () => {
    vi.mocked(readRecordingMetadata)
      .mockReturnValueOnce({ finalizationFileId: 'expired' })
      .mockReturnValueOnce({ finalizationFileId: 'expired' })
    vi.mocked(openRecording)
      .mockResolvedValueOnce(recoveredAudio.file)
      .mockResolvedValueOnce(recoveredAudio.file)
    vi.mocked(inspectRecording).mockResolvedValueOnce({
      audio: recoveredAudio,
      empty: false,
    })
    vi.mocked(saveRecordingMetadata).mockReturnValueOnce(false)
    vi.mocked(markUploadEnded)
      .mockRejectedValueOnce(new ApiError(404, {}))
      .mockResolvedValueOnce({} as Awaited<ReturnType<typeof markUploadEnded>>)

    const store = useLocalRecordingsStore.getState()
    store.upsertRecording({ ...opfsRecording, status: 'stopped' })
    await vi.waitFor(() =>
      expect(getStatus(opfsRecording.id)).toBe('upload_failed')
    )
    expect(markUploadEnded).toHaveBeenCalledWith(
      'expired',
      expect.any(AbortSignal)
    )
    expect(createPendingAudioFile).not.toHaveBeenCalled()

    await store.requestUpload(opfsRecording.id)
    await vi.waitFor(() => expect(getStatus(opfsRecording.id)).toBeUndefined())
    expect(createPendingAudioFile).toHaveBeenCalledOnce()
    expect(markUploadEnded).toHaveBeenLastCalledWith(
      'server',
      expect.any(AbortSignal)
    )
  })

  it('keeps a clean recording queued while another tab holds the lock', async () => {
    const release = Promise.withResolvers<void>()
    vi.mocked(withRecordingLock).mockImplementationOnce(
      async (_id, operation, options) => {
        if (!options?.wait) return undefined
        await release.promise
        return operation()
      }
    )
    vi.mocked(readRecordingMetadata).mockReturnValueOnce({
      finalizationFileId: 'other-tab-file',
    })
    vi.mocked(openRecording).mockResolvedValueOnce(recoveredAudio.file)
    vi.mocked(markUploadEnded).mockResolvedValue(
      {} as Awaited<ReturnType<typeof markUploadEnded>>
    )

    const store = useLocalRecordingsStore.getState()
    store.upsertRecording({ ...opfsRecording, status: 'stopped' })
    await vi.waitFor(() => expect(withRecordingLock).toHaveBeenCalledOnce())
    expect(getStatus(opfsRecording.id)).toBe('stopped')
    expect(openRecording).not.toHaveBeenCalled()

    release.resolve()
    await vi.waitFor(() => expect(getStatus(opfsRecording.id)).toBeUndefined())
    expect(markUploadEnded).toHaveBeenCalledWith(
      'other-tab-file',
      expect.any(AbortSignal)
    )
    expect(createPendingAudioFile).not.toHaveBeenCalled()
    expect(uploadFile).not.toHaveBeenCalled()
  })

  it('uploads the file after the lock is released when no checkpoint exists', async () => {
    const release = Promise.withResolvers<void>()
    vi.mocked(withRecordingLock).mockImplementationOnce(
      async (_id, operation, options) => {
        if (!options?.wait) return undefined
        await release.promise
        return operation()
      }
    )
    vi.mocked(openRecording).mockResolvedValueOnce(recoveredAudio.file)
    vi.mocked(inspectRecording).mockResolvedValueOnce({
      audio: recoveredAudio,
      empty: false,
    })

    useLocalRecordingsStore
      .getState()
      .upsertRecording({ ...opfsRecording, status: 'stopped' })
    expect(createPendingAudioFile).not.toHaveBeenCalled()
    release.resolve()

    await vi.waitFor(() => expect(getStatus(opfsRecording.id)).toBeUndefined())
    expect(uploadFile).toHaveBeenCalledWith(
      '/storage',
      null,
      recoveredAudio.file,
      expect.any(Function),
      expect.any(AbortSignal)
    )
    expect(markUploadEnded).toHaveBeenCalledWith(
      'server',
      expect.any(AbortSignal)
    )
  })

  it('removes metadata for a failed start that never created a file', async () => {
    vi.mocked(openRecording).mockRejectedValueOnce(
      new DOMException('Missing', 'NotFoundError')
    )
    const store = useLocalRecordingsStore.getState()
    store.upsertRecording({ ...opfsRecording, status: 'recording' })
    await recoverFailedRecording(opfsRecording.id, 'account-a')
    expect(deleteRecordingMetadata).toHaveBeenCalledWith(opfsRecording.id)
    expect(deleteRecordingFile).not.toHaveBeenCalled()
    expect(getStatus(opfsRecording.id)).toBeUndefined()
  })

  it('deletes only an inspected file that contains no audio pages', async () => {
    vi.mocked(openRecording).mockResolvedValueOnce(new File([], 'empty.ogg'))
    vi.mocked(inspectRecording).mockResolvedValueOnce({
      audio: null,
      empty: true,
    })
    await recoverFailedRecording(opfsRecording.id, 'account-a')
    expect(deleteRecordingFile).toHaveBeenCalledWith(
      opfsRecording.id,
      'account-a'
    )
    expect(deleteRecordingMetadata).toHaveBeenCalledWith(opfsRecording.id)
  })

  it('keeps audio written before an initialization error in the recovery list', async () => {
    vi.mocked(openRecording).mockResolvedValueOnce(recoveredAudio.file)
    vi.mocked(inspectRecording).mockResolvedValueOnce({
      audio: recoveredAudio,
      empty: false,
    })
    const store = useLocalRecordingsStore.getState()
    store.upsertRecording({ ...opfsRecording, status: 'recording' })
    await recoverFailedRecording(opfsRecording.id, 'account-a')
    expect(store.getRecordingById(opfsRecording.id)).toMatchObject({
      status: 'exited',
      durationMs: recoveredAudio.durationMs,
    })
    expect(deleteRecordingFile).not.toHaveBeenCalled()
  })

  it('shows damaged audio for raw download or discard without retrying upload', async () => {
    vi.stubGlobal('navigator', {
      storage: { getDirectory: vi.fn() },
      locks: { request: vi.fn() },
    })
    const damagedId = 'damaged-file'
    vi.mocked(listRecordingIds).mockImplementationOnce(async function* () {
      yield damagedId
    })
    vi.mocked(openRecording).mockResolvedValueOnce(recoveredAudio.file)
    vi.mocked(inspectRecording).mockResolvedValueOnce({
      audio: null,
      empty: false,
    })

    await recoverFailedRecording(damagedId, 'account-a')
    await discoverLocalRecordings()
    expect(listRecordingIds).toHaveBeenCalledWith('account-a')
    expect(openRecording).toHaveBeenCalledTimes(1)
    expect(getStatus(damagedId)).toBe('damaged')
    await useLocalRecordingsStore.getState().requestUpload(damagedId)
    expect(createPendingAudioFile).not.toHaveBeenCalled()
    vi.mocked(openRecording).mockResolvedValueOnce(recoveredAudio.file)
    const original = await createLocalRecordingFile(damagedId)
    expect(await original.text()).toBe('audio')
    await useLocalRecordingsStore.getState().removeRecording(damagedId)
    expect(deleteRecordingFile).toHaveBeenCalledWith(damagedId, 'account-a')
  })

  it('preserves a file after a storage read error and lets discovery retry', async () => {
    vi.stubGlobal('navigator', {
      storage: { getDirectory: vi.fn() },
      locks: { request: vi.fn() },
    })
    vi.mocked(openRecording)
      .mockRejectedValueOnce(
        new DOMException('Unavailable', 'NotReadableError')
      )
      .mockResolvedValueOnce(recoveredAudio.file)
    vi.mocked(inspectRecording).mockResolvedValueOnce({
      audio: recoveredAudio,
      empty: false,
    })
    vi.mocked(listRecordingIds).mockImplementationOnce(async function* () {
      yield opfsRecording.id
    })
    await recoverFailedRecording(opfsRecording.id, 'account-a')
    expect(deleteRecordingFile).not.toHaveBeenCalled()
    expect(deleteRecordingMetadata).not.toHaveBeenCalled()
    await discoverLocalRecordings()
    await vi.waitFor(() => expect(getStatus(opfsRecording.id)).toBe('exited'))
    expect(openRecording).toHaveBeenCalledTimes(2)
  })
})

describe('recording upload ownership and finalization', () => {
  it('shows shared audio to either account and limits a checkpoint without audio to its owner', async () => {
    const store = useLocalRecordingsStore.getState()
    store.upsertRecording({
      ...recording,
      id: 'legacy-checkpoint',
      ownerId: undefined,
      chunkCount: 0,
      finalizationFileId: 'legacy-server-file',
    })
    store.upsertRecording({
      ...recording,
      id: 'legacy-unowned',
      ownerId: undefined,
    })
    mocks.list.mockResolvedValueOnce([
      { recordingId: 'legacy-unowned', timestamp: 1, mimeType: 'audio/webm' },
    ])
    vi.mocked(getFile).mockResolvedValueOnce({
      id: 'legacy-server-file',
      creator: { id: 'account-a' },
      upload_state: 'pending',
    } as Awaited<ReturnType<typeof getFile>>)

    await discoverLocalRecordings()
    expect(store.getAllRecordings().map(({ id }) => id)).toEqual([
      'legacy-checkpoint',
      'legacy-unowned',
    ])
    store.setActiveOwner('account-b')
    expect(store.getAllRecordings().map(({ id }) => id)).toEqual([
      'legacy-unowned',
    ])
    store.setActiveOwner(null)
    expect(store.getAllRecordings()).toEqual([])
  })

  it('does not carry a queued shared upload or checkpoint to another account', async () => {
    const store = useLocalRecordingsStore.getState()
    store.upsertRecording({
      ...recording,
      ownerId: undefined,
      finalizationFileId: 'old-server-a',
    })
    vi.mocked(markUploadEnded).mockImplementationOnce(throttle)
    await store.requestUpload(recording.id)
    await vi.waitFor(() => {
      expect(markUploadEnded).toHaveBeenCalledOnce()
      expect(getStatus(recording.id)).toBe('stopped')
    })
    expect(mocks.sharedCheckpoints.get('local:account-a')).toBe('server')

    store.setActiveOwner('account-b')
    vi.mocked(fetchApi).mockResolvedValue({ id: 'account-b' })
    vi.mocked(getFile).mockResolvedValue({
      creator: { id: 'account-a' },
    } as Awaited<ReturnType<typeof getFile>>)
    vi.mocked(createPendingAudioFile).mockResolvedValue({
      id: 'server-b',
      creator: { id: 'account-b' },
      policy: '/storage-b',
      acl: null,
    } as Awaited<ReturnType<typeof createPendingAudioFile>>)
    vi.mocked(markUploadEnded).mockResolvedValue(
      {} as Awaited<ReturnType<typeof markUploadEnded>>
    )
    clearRateLimit('upload')
    resumeLocalUploads()
    expect(getStatus(recording.id)).toBe('exited')
    expect(createPendingAudioFile).toHaveBeenCalledTimes(1)

    await store.requestUpload(recording.id)
    await vi.waitFor(() =>
      expect(store.getRecordingById(recording.id)).toBeNull()
    )
    expect(mocks.upload).toHaveBeenLastCalledWith(
      expect.objectContaining({ url: '/storage-b' })
    )
    expect(vi.mocked(markUploadEnded).mock.calls.map(([id]) => id)).toEqual([
      'server',
      'server-b',
    ])
  })

  it('aborts a transfer after the owner changes and leaves the audio available for retry', async () => {
    const started = Promise.withResolvers<AbortSignal>()
    vi.mocked(uploadFile).mockImplementationOnce(
      async (_url, _acl, _file, _progress, signal) => {
        started.resolve(signal!)
        return new Promise<void>((_resolve, reject) => {
          signal!.addEventListener('abort', () => reject(signal!.reason), {
            once: true,
          })
        })
      }
    )
    vi.mocked(openRecording).mockResolvedValueOnce(recoveredAudio.file)
    vi.mocked(inspectRecording).mockResolvedValueOnce({
      audio: recoveredAudio,
      empty: false,
    })
    const store = useLocalRecordingsStore.getState()
    store.upsertRecording({ ...opfsRecording, status: 'stopped' })

    const signal = await started.promise
    store.setActiveOwner('account-b')
    expect(signal.aborted).toBe(true)
    await vi.waitFor(() => expect(getStatus(opfsRecording.id)).toBe('exited'))
    expect(deleteRecordingFile).not.toHaveBeenCalled()
    expect(markUploadEnded).not.toHaveBeenCalled()
  })

  it('keeps the timed-out recording and proceeds to the next upload', async () => {
    const stalled = Promise.withResolvers<void>()
    vi.mocked(uploadFile)
      .mockReturnValueOnce(stalled.promise)
      .mockResolvedValueOnce(undefined)
    vi.mocked(markUploadEnded).mockResolvedValue(
      {} as Awaited<ReturnType<typeof markUploadEnded>>
    )
    vi.mocked(openRecording)
      .mockResolvedValueOnce(recoveredAudio.file)
      .mockResolvedValueOnce(recoveredAudio.file)
    vi.mocked(inspectRecording)
      .mockResolvedValueOnce({ audio: recoveredAudio, empty: false })
      .mockResolvedValueOnce({ audio: recoveredAudio, empty: false })
    const store = useLocalRecordingsStore.getState()
    const next = {
      ...opfsRecording,
      id: 'next-recording',
      status: 'stopped' as const,
    }
    store.upsertRecording({ ...opfsRecording, status: 'stopped' })
    store.upsertRecording(next)

    await vi.waitFor(() => expect(uploadFile).toHaveBeenCalledOnce())
    stalled.reject(
      new DOMException('Upload stopped making progress', 'TimeoutError')
    )
    await vi.waitFor(() => expect(store.getRecordingById(next.id)).toBeNull())
    expect(getStatus(opfsRecording.id)).toBe('upload_failed')
    expect(uploadFile).toHaveBeenCalledTimes(2)
    expect(deleteRecordingFile).toHaveBeenCalledExactlyOnceWith(
      next.id,
      'account-a'
    )
  })

  it('does not open a file from another account or let it enter the queue', async () => {
    const store = useLocalRecordingsStore.getState()
    store.upsertRecording({ ...opfsRecording, status: 'exited' })
    store.setActiveOwner('account-b')
    await expect(createLocalRecordingFile(opfsRecording.id)).rejects.toThrow(
      'account changed'
    )
    await store.requestUpload(opfsRecording.id)
    await expect(store.removeRecording(opfsRecording.id)).rejects.toThrow(
      'account changed'
    )
    expect(openRecording).not.toHaveBeenCalled()
    expect(createPendingAudioFile).not.toHaveBeenCalled()
    expect(deleteRecordingFile).not.toHaveBeenCalled()
  })

  it('does not PUT audio if the session changed before the upload URL was issued', async () => {
    vi.mocked(createPendingAudioFile).mockResolvedValueOnce({
      id: 'wrong-account-file',
      creator: { id: 'account-b' },
      policy: '/wrong-account-storage',
      acl: null,
    } as Awaited<ReturnType<typeof createPendingAudioFile>>)
    vi.mocked(openRecording).mockResolvedValueOnce(recoveredAudio.file)
    vi.mocked(inspectRecording).mockResolvedValueOnce({
      audio: recoveredAudio,
      empty: false,
    })

    useLocalRecordingsStore
      .getState()
      .upsertRecording({ ...opfsRecording, status: 'stopped' })
    await vi.waitFor(() => expect(getStatus(opfsRecording.id)).toBe('exited'))
    expect(createPendingAudioFile).toHaveBeenCalledOnce()
    expect(uploadFile).not.toHaveBeenCalled()
    expect(deleteRecordingFile).not.toHaveBeenCalled()
  })

  it.each([
    { status: 400, upload_state: 'ready' },
    { status: 502, upload_state: 'ready' },
    { status: 400, upload_state: 'analyzing' },
  ] as const)(
    'reconciles HTTP $status only when the server reports ready ($upload_state)',
    async ({ status, upload_state }) => {
      vi.mocked(readRecordingMetadata).mockReturnValueOnce({
        finalizationFileId: 'checkpoint',
      })
      vi.mocked(openRecording).mockResolvedValueOnce(recoveredAudio.file)
      vi.mocked(markUploadEnded).mockRejectedValueOnce(new ApiError(status, {}))
      vi.mocked(getFile).mockResolvedValueOnce({
        id: 'checkpoint',
        creator: { id: 'account-a' },
        upload_state,
      } as Awaited<ReturnType<typeof getFile>>)

      useLocalRecordingsStore
        .getState()
        .upsertRecording({ ...opfsRecording, status: 'stopped' })
      await vi.waitFor(() => {
        expect(getStatus(opfsRecording.id)).toBe(
          upload_state === 'ready' ? undefined : 'upload_failed'
        )
      })
      expect(createPendingAudioFile).not.toHaveBeenCalled()
      expect(uploadFile).not.toHaveBeenCalled()
      expect(deleteRecordingFile).toHaveBeenCalledTimes(
        upload_state === 'ready' ? 1 : 0
      )
    }
  )
})
