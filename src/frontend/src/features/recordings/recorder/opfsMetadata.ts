import { TRANSCRIPTION_LANGUAGES } from '@/features/settings/settingsStore'
import { z } from 'zod'
import type { StoredRecording } from './types'

// One key per recording lets different tabs update unrelated upload checkpoints
// without writing a shared queue snapshot.
const METADATA_PREFIX = 'web-recording-v1:'
type Metadata = Pick<
  StoredRecording,
  | 'createdAt'
  | 'filename'
  | 'language'
  | 'participantCount'
  | 'finalizationFileId'
>

// Keep valid fields when another field is stale or corrupt. In particular,
// losing a valid upload checkpoint could cause the audio to be uploaded again.
const recordingMetadataSchema = z.object({
  // Date.toISOString() throws outside the JavaScript Date range.
  createdAt: z.number().min(-8.64e15).max(8.64e15).optional().catch(undefined),
  filename: z.string().endsWith('.ogg').optional().catch(undefined),
  language: z.enum(TRANSCRIPTION_LANGUAGES).optional().catch(undefined),
  participantCount: z
    .number()
    .int()
    .positive()
    .max(2_147_483_647)
    .nullish()
    .catch(undefined),
  finalizationFileId: z.string().min(1).optional().catch(undefined),
})

/** Read optional display and upload metadata. Recovery can rebuild the row without it. */
export function readRecordingMetadata(id: string): Partial<Metadata> {
  try {
    const saved: unknown = JSON.parse(
      localStorage.getItem(METADATA_PREFIX + id) ?? 'null'
    )
    return recordingMetadataSchema.safeParse(saved).data ?? {}
  } catch {
    // Invalid JSON and inaccessible storage both leave discovery to the audio file.
    return {}
  }
}

/** Return whether the metadata, including a cleared checkpoint, reached disk. */
export function saveRecordingMetadata(id: string, metadata: Metadata) {
  const {
    createdAt,
    filename,
    language,
    participantCount,
    finalizationFileId,
  } = metadata
  try {
    localStorage.setItem(
      METADATA_PREFIX + id,
      JSON.stringify({
        createdAt,
        filename,
        language,
        participantCount,
        finalizationFileId,
      })
    )
    return true
  } catch {
    console.warn('Recording metadata could not be saved')
    return false
  }
}

export function deleteRecordingMetadata(id: string) {
  try {
    localStorage.removeItem(METADATA_PREFIX + id)
  } catch {
    console.warn('Recording metadata could not be removed')
  }
}
