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
  ownerId: string
  createdAt: number
  updatedAt: number
  filename: string
  status: StoredRecordingStatus
  totalBytes: number
  durationMs: number
  uploadProgress: number
  uploadError: string | null
  // Resume server finalization after the audio transfer succeeds.
  finalizationFileId?: string
  source: 'web_recording'
  language: TranscriptionLanguage
  participantCount?: number | null
}
