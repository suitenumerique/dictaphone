import { TranscriptionLanguage } from '@/features/settings/settingsStore'

export type RecorderLifecycleState =
  | 'idle'
  | 'starting'
  | 'recording'
  | 'paused'
  | 'recovering'
  | 'stopping'
  | 'stopped'
  | 'error'

/** Whether a started session can still be stopped, including during a pause. */
export function isRecordingSessionActive(state: RecorderLifecycleState) {
  return state === 'recording' || state === 'paused' || state === 'recovering'
}

export type StoredRecordingStatus =
  | 'recording'
  | 'paused'
  | 'stopped'
  | 'uploading'
  | 'exited'
  | 'upload_failed'
  | 'damaged'

export type StoredRecording = {
  id: string
  createdAt: number
  updatedAt: number
  filename: string
  mimeType: string
  status: StoredRecordingStatus
  chunkCount: number
  totalBytes: number
  durationMs: number
  uploadProgress: number
  uploadError: string | null
  // Owned drafts resume here after the audio is stored. Shared drafts store
  // new checkpoints separately by destination account.
  finalizationFileId?: string
  source: 'web_recording'
  language: TranscriptionLanguage
  participantCount?: number | null
} & (
  | { storage: 'opfs'; ownerId: string }
  // Only legacy IndexedDB drafts can be shared within the browser profile.
  | { storage?: undefined; ownerId?: string }
)

export type StoredChunk = {
  id?: number
  recordingId: string
  sequenceNumber: number
  timestamp: number
  blob: Blob
}

export type UploadProgress = {
  uploadedBytes: number
  totalBytes: number
  percent: number
}

export type UploadResult = {
  ok: boolean
  status: number
  responseText?: string
}

export type UploadOptions = {
  recordingId: string
  url: string
  method?: 'POST' | 'PUT'
  totalBytes: number
  contentType?: string
  headers?: Record<string, string>
  signal?: AbortSignal
  onProgress?: (progress: UploadProgress) => void
}
