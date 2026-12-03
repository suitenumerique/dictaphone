import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { LocalRecording } from '@/types/localRecording'

const mocks = vi.hoisted(() => ({
  createFile: vi.fn(),
  finalizeFileUpload: vi.fn(),
  getStoredRecordingPath: vi.fn((path: string) => path),
  getUploadStatuses: vi.fn(),
  clearUpload: vi.fn(),
  deleteLocalRecordingFile: vi.fn(),
  markUploadFinalized: vi.fn(),
  platform: { OS: 'android' },
  values: new Map<string, string>(),
  localRecordingFileExists: vi.fn(),
  readError: false,
}))

vi.mock('@/services/index', () => ({
  mmkvStorage: {
    getItem: (key: string) => {
      if (mocks.readError) throw new Error('Storage unavailable')
      return mocks.values.get(key) ?? null
    },
    setItem: (key: string, value: string) => {
      mocks.values.set(key, value)
    },
    removeItem: (key: string) => {
      mocks.values.delete(key)
    },
  },
}))
vi.mock('@react-native-community/netinfo', () => ({
  default: {
    fetch: async () => ({ isConnected: true, type: 'wifi' }),
    addEventListener: vi.fn(),
  },
}))
vi.mock('react-native', () => ({
  AppState: { currentState: 'active', addEventListener: vi.fn() },
  NativeModules: {
    FileUploadModule: {
      getStoredRecordingPath: mocks.getStoredRecordingPath,
      deleteLocalFile: mocks.deleteLocalRecordingFile,
      listDocumentM4AFiles: async () => [],
      localFileExists: mocks.localRecordingFileExists,
    },
  },
  Platform: mocks.platform,
}))
vi.mock('@/features/files/api/createFile', () => ({
  createFile: mocks.createFile,
  finalizeFileUpload: mocks.finalizeFileUpload,
}))
vi.mock('@/utils/fileUpload', () => ({
  clearUpload: mocks.clearUpload,
  getUploadStatuses: mocks.getUploadStatuses,
  markUploadFinalized: mocks.markUploadFinalized,
  requestUploadNotificationPermission: async () => {},
  setFileUploadAppActive: vi.fn(),
}))
vi.mock('@/features/recordings/utils/concatSubAudioFiles', () => ({
  FILENAME_PREFIX_SEPARATOR: '__',
}))
vi.mock('@/api/queryClient', () => ({
  queryClient: { invalidateQueries: async () => {} },
}))
vi.mock('@/i18n', () => ({
  default: { language: 'fr', changeLanguage: vi.fn(), t: (key: string) => key },
}))
vi.mock('@/utils/wait', () => ({ wait: async () => {} }))
vi.mock('react-native-uuid', () => ({ default: { v4: () => 'uuid' } }))

const recording = {
  id: 'local-recording',
  filePath: '/documents/audio.m4a',
  title: 'Audio',
  language: 'fr',
  duration_seconds: 42,
  created_at: '2026-10-21T10:00:00Z',
  uploadingStatus: 'blocked',
  uploadAttemptCount: 3,
  uploadBlockedReason: 'transient',
  fileId: 'old-file',
  uploadId: 'old-upload',
} satisfies LocalRecording

describe('synchronous store initialization', () => {
  beforeEach(() => {
    vi.resetModules()
    vi.clearAllMocks()
    mocks.values.clear()
    mocks.readError = false
    mocks.platform.OS = 'android'
    mocks.getStoredRecordingPath.mockReset()
    mocks.deleteLocalRecordingFile.mockResolvedValue(undefined)
    mocks.localRecordingFileExists.mockResolvedValue(true)
  })

  it('finishes hydration with empty storage', async () => {
    const { useRecordingsStore } = await import('./storage')
    expect(useRecordingsStore.getState().hasHydrated).toBe(true)
    expect(useRecordingsStore.persist.hasHydrated()).toBe(true)
    expect(useRecordingsStore.getState().recordings).toEqual([])
  })

  it('normalizes persisted recordings and checks their files during initial hydration', async () => {
    mocks.values.set(
      'recordings',
      JSON.stringify({ version: 1, state: { recordings: [recording] } })
    )
    const { useRecordingsStore } = await import('./storage')
    expect(useRecordingsStore.persist.hasHydrated()).toBe(true)
    expect(useRecordingsStore.getState()).toMatchObject({
      hasHydrated: true,
      recoverFilesStatus: { status: 'to_run' },
      recordings: [
        {
          ...recording,
          uploadingStatus: 'uploading',
          uploadAttemptCount: 0,
          uploadBlockedReason: undefined,
        },
      ],
    })
    expect(mocks.localRecordingFileExists).toHaveBeenCalledExactlyOnceWith(
      recording.filePath
    )
  })

  it.each([
    [
      'ios',
      '/var/mobile/Containers/Data/Application/01234567-89AB-CDEF-0123-456789ABCDEF/Documents',
    ],
    [
      'android',
      '/mnt/expand/volume-id/user/10/fr.gouv.assistant_transcripts/files',
    ],
  ])(
    'finalizes the existing %s upload after app storage moves',
    async (platform, oldDirectory) => {
      mocks.platform.OS = platform
      const relativePath = 'Assistant Transcripts/audio-concat.m4a'
      const oldPath = `${oldDirectory}/${relativePath}`
      mocks.getStoredRecordingPath.mockImplementation((path) =>
        path === oldPath ? relativePath : path
      )
      mocks.values.set(
        'recordings',
        JSON.stringify({
          version: 1,
          state: {
            recordings: [{ ...recording, filePath: oldPath }],
          },
        })
      )
      mocks.localRecordingFileExists.mockImplementation(
        async (path) => path === relativePath
      )
      mocks.getUploadStatuses.mockResolvedValue([
        { uploadId: recording.uploadId, status: 'uploadedAwaitingFinalize' },
      ])

      const { startRecordingsUploadManager, useRecordingsStore } =
        await import('./storage')
      expect(mocks.localRecordingFileExists).toHaveBeenCalledExactlyOnceWith(
        relativePath
      )
      expect(useRecordingsStore.getState().recordings).toMatchObject([
        {
          ...recording,
          filePath: relativePath,
          uploadingStatus: 'uploading',
          uploadAttemptCount: 0,
          uploadBlockedReason: undefined,
        },
      ])
      expect(mocks.deleteLocalRecordingFile).not.toHaveBeenCalled()

      const { useUserStore } = await import('./userStore')
      useUserStore.getState().setCachedUser({
        id: 'user',
        email: 'user@example.com',
        full_name: 'Mobile User',
        language: 'fr-fr',
        timezone: 'Europe/Paris',
      })
      startRecordingsUploadManager()
      await vi.waitFor(() =>
        expect(useRecordingsStore.getState().recordings).toEqual([])
      )
      expect(mocks.markUploadFinalized).toHaveBeenCalledWith(recording.uploadId)
      expect(mocks.finalizeFileUpload).toHaveBeenCalledExactlyOnceWith(
        recording.fileId
      )
      expect(mocks.createFile).not.toHaveBeenCalled()
      expect(mocks.deleteLocalRecordingFile).toHaveBeenCalledExactlyOnceWith(
        relativePath
      )
    }
  )

  it.each([
    [
      'ios',
      '/private/var/mobile/Containers/Data/Application/12345678-9ABC-DEF0-1234-56789ABCDEF0/Documents',
    ],
    ['android', '/data/user/10/fr.gouv.assistant_transcripts/files'],
  ])(
    'persists new %s recordings and imports relative to app storage',
    async (platform, directory) => {
      mocks.platform.OS = platform
      mocks.getStoredRecordingPath.mockImplementation((path) =>
        path.slice(directory.length + 1)
      )
      const { useRecordingsStore } = await import('./storage')
      const importedPath = 'Assistant Transcripts/Imported/Original audio.mp3'
      const recordedPath = 'Transcripts/audio-concat.m4a'
      useRecordingsStore.getState().addRecording({
        ...recording,
        source: 'mobile_file_upload',
        filePath: `${directory}/${importedPath}`,
      })
      useRecordingsStore.getState().addRecording({
        ...recording,
        id: 'new-recording',
        filePath: `${directory}/${recordedPath}`,
      })

      const stored = JSON.parse(mocks.values.get('recordings')!)
      expect(stored.state.recordings).toMatchObject([
        { filePath: recordedPath },
        { filePath: importedPath, source: 'mobile_file_upload' },
      ])
    }
  )

  it('loads and rewrites the existing version-1 format without losing recording metadata', async () => {
    // Older entries predate the optional language, upload and retry fields.
    const legacyRecording = {
      id: 'legacy-recording',
      filePath: '/documents/legacy.m4a',
      title: 'Old recording',
      duration_seconds: 120,
      created_at: '2025-01-01T10:00:00Z',
      uploadingStatus: 'failed',
    }
    const importedRecording = {
      ...recording,
      source: 'mobile_file_upload',
      fileName: 'Original filename.mp3',
      mimeType: 'audio/mpeg',
      uploadBlockedReason: 'permission',
      uploadProgress: {
        uploadedBytes: 50,
        totalBytes: 100,
        progress: 0.5,
        percentage: 50,
      },
    }
    const saved = JSON.stringify({
      state: { recordings: [legacyRecording, importedRecording] },
      version: 1,
    })
    mocks.values.set('recordings', saved)

    const { useRecordingsStore } = await import('./storage')
    const expectedRecordings = [
      {
        ...legacyRecording,
        language: 'fr',
        uploadingStatus: 'to_upload',
        uploadAttemptCount: 0,
      },
      {
        ...importedRecording,
        uploadProgress: undefined,
      },
    ]
    expect(useRecordingsStore.getState().recordings).toMatchObject(
      expectedRecordings
    )
    expect(mocks.values.get('recordings')).toBe(saved)

    // A normal edit must still write the same Zustand envelope and field names.
    useRecordingsStore.getState().updateRecording(legacyRecording.id, {
      title: 'Renamed recording',
    })
    expectedRecordings[0].title = 'Renamed recording'
    expect(JSON.parse(mocks.values.get('recordings')!)).toEqual(
      JSON.parse(
        JSON.stringify({
          state: { recordings: expectedRecordings },
          version: 1,
        })
      )
    )

    vi.resetModules()
    const restarted = await import('./storage')
    expect(restarted.useRecordingsStore.getState().recordings).toEqual(
      useRecordingsStore.getState().recordings
    )
    expect(mocks.deleteLocalRecordingFile).not.toHaveBeenCalled()
  })

  it('removes missing files after initial hydration', async () => {
    mocks.values.set(
      'recordings',
      JSON.stringify({ version: 1, state: { recordings: [recording] } })
    )
    mocks.localRecordingFileExists.mockResolvedValue(false)
    const { useRecordingsStore } = await import('./storage')
    await vi.waitFor(() => {
      expect(useRecordingsStore.getState().recordings).toEqual([])
      expect(useRecordingsStore.getState().missingFilesPending).toBe('• Audio')
    })
    expect(useRecordingsStore.persist.hasHydrated()).toBe(true)
  })

  it('discards invalid persisted recordings', async () => {
    mocks.values.set(
      'recordings',
      JSON.stringify({ version: 1, state: { recordings: [{ id: 'invalid' }] } })
    )
    const { useRecordingsStore } = await import('./storage')
    expect(useRecordingsStore.getState().hasHydrated).toBe(true)
    expect(useRecordingsStore.persist.hasHydrated()).toBe(true)
    expect(useRecordingsStore.getState().recordings).toEqual([])
  })

  it.each(['invalid JSON', 'read failure'])(
    'releases all hydration gates after %s during construction',
    async (failure) => {
      for (const key of ['recordings', 'settings', 'user-info', 'config']) {
        mocks.values.set(
          key,
          failure === 'invalid JSON'
            ? '{'
            : JSON.stringify({ version: 1, state: { recordings: [recording] } })
        )
      }
      mocks.readError = failure === 'read failure'
      const savedValues = new Map(mocks.values)

      const { useRecordingsStore, useSettingsStore } = await import('./storage')
      const { useUserStore } = await import('./userStore')
      const { useConfigStore } = await import('./configStore')
      await vi.waitFor(() => {
        for (const store of [
          useRecordingsStore,
          useSettingsStore,
          useUserStore,
          useConfigStore,
        ]) {
          expect(store.getState().hasHydrated).toBe(true)
        }
      })
      expect(useRecordingsStore.getState().recordings).toEqual([])
      expect(useSettingsStore.getState().settings).toMatchObject({
        language: 'en',
        wifiOnlyUpload: true,
      })
      expect(useUserStore.getState().user).toBeNull()
      expect(useConfigStore.getState().config).toBeNull()
      expect(mocks.values).toEqual(savedValues)
    }
  )
})
