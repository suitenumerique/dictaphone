import { z } from 'zod/v4'
import { TRANSCRIPTION_LANGUAGES } from '@/features/ai-jobs/constants'

export const transcriptionLanguageSchema = z.enum(TRANSCRIPTION_LANGUAGES)

export const uploadingStatusSchema = z.enum([
  'awaiting_participant_count',
  'to_upload',
  'uploading',
  'failed',
  'blocked',
])

export const recordingSchema = z.object({
  created_at: z.string(),
  duration_seconds: z.number().nonnegative(),
  // App-private paths are relative to Documents on iOS and filesDir on Android.
  filePath: z.string(),
  id: z.string(),
  title: z.string(),
  language: transcriptionLanguageSchema.default('fr'),
  participantCount: z.number().int().positive().max(2_147_483_647).nullish(),
  uploadingStatus: uploadingStatusSchema,
  source: z.enum(['mobile_recording', 'mobile_file_upload']).optional(),
  fileName: z.string().optional(),
  mimeType: z.string().optional(),
  uploadId: z.string().optional(),
  fileId: z.string().optional(),
  uploadAttemptCount: z.number().int().nonnegative().optional(),
  uploadRetryAt: z.number().optional(),
  uploadBlockedReason: z
    .enum(['transient', 'authentication', 'permission', 'validation'])
    .optional(),
  uploadProgress: z
    .object({
      uploadedBytes: z.number().nonnegative(),
      totalBytes: z.number().nonnegative(),
      progress: z.number().min(0).max(1),
      percentage: z.number().min(0).max(100),
    })
    .optional(),
})

export type LocalRecording = z.infer<typeof recordingSchema>
