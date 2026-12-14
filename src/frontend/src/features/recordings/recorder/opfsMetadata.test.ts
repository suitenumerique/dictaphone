import { afterEach, expect, it, vi } from 'vitest'
import {
  deleteSharedUploadCheckpoints,
  readRecordingMetadata,
  readSharedUploadCheckpoint,
  saveRecordingMetadata,
  saveSharedUploadCheckpoint,
} from './opfsMetadata'

function stubMetadata(value: string | null) {
  vi.stubGlobal('localStorage', {
    getItem: vi.fn().mockReturnValue(value),
  })
}

afterEach(() => vi.unstubAllGlobals())

it('validates existing metadata and ignores unknown fields', () => {
  const metadata = {
    createdAt: 1_755_000_000_000,
    filename: 'recording.ogg',
    language: 'nl',
    finalizationFileId: 'server-file',
  }
  stubMetadata(JSON.stringify({ ...metadata, unexpected: true }))
  expect(readRecordingMetadata('recording')).toEqual(metadata)
  expect(localStorage.getItem).toHaveBeenCalledWith(
    'web-recording-v1:recording'
  )
})

it('preserves a valid upload checkpoint when display metadata is malformed', () => {
  stubMetadata(
    JSON.stringify({
      createdAt: 9e15,
      filename: 'recording.webm',
      language: 'unknown',
      participantCount: 0,
      finalizationFileId: 'server-file',
    })
  )
  expect(readRecordingMetadata('recording')).toEqual({
    finalizationFileId: 'server-file',
  })
})

it.each([null, 'invalid JSON', '[]', 'false'])(
  'treats missing or invalid metadata %j as empty',
  (value) => {
    stubMetadata(value)
    expect(readRecordingMetadata('recording')).toEqual({})
  }
)

it.each([3, null])(
  'persists participant count %s for recovery',
  (participantCount) => {
    const values = new Map<string, string>()
    vi.stubGlobal('localStorage', {
      getItem: (key: string) => values.get(key),
      setItem: (key: string, value: string) => values.set(key, value),
    })

    expect(
      saveRecordingMetadata('draft', {
        createdAt: 123,
        filename: 'recording.ogg',
        language: 'fr',
        participantCount,
      })
    ).toBe(true)
    expect(readRecordingMetadata('draft').participantCount).toBe(
      participantCount
    )
  }
)

it('treats inaccessible localStorage as empty', () => {
  vi.stubGlobal('localStorage', {
    getItem: () => {
      throw new DOMException('Storage denied', 'SecurityError')
    },
  })
  expect(readRecordingMetadata('recording')).toEqual({})
})

it('keeps checkpoints scoped to each account until the shared draft is removed', () => {
  const values = new Map<string, string>()
  vi.stubGlobal('localStorage', {
    getItem: (key: string) => values.get(key),
    setItem: (key: string, value: string) => values.set(key, value),
    removeItem: (key: string) => values.delete(key),
  })

  saveSharedUploadCheckpoint('draft', 'account-a', 'file-a')
  expect(readSharedUploadCheckpoint('draft', 'account-b')).toBeUndefined()
  saveSharedUploadCheckpoint('draft', 'account-b', 'file-b')
  expect(readSharedUploadCheckpoint('draft', 'account-a')).toBe('file-a')

  saveSharedUploadCheckpoint('draft', 'account-a', undefined)
  expect(readSharedUploadCheckpoint('draft', 'account-a')).toBeUndefined()
  expect(readSharedUploadCheckpoint('draft', 'account-b')).toBe('file-b')

  deleteSharedUploadCheckpoints('draft')
  expect(readSharedUploadCheckpoint('draft', 'account-b')).toBeUndefined()
})
