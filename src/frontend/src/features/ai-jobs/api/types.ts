export type TTranscriptionLanguage = 'en' | 'fr' | 'de' | 'nl'

export type ApiAiJob = {
  id: string | null // UUID
  type: 'transcript' | 'summary'
  status: 'pending' | 'success' | 'failed'
  failure_reason?:
    | 'AUDIO_TOO_LONG'
    | 'RATE_LIMIT_TRANSCRIPTION_EXCEEDED'
    | 'UNKNOWN_FAILURE'
    | (string & {})
  created_at: string // ISO datetime string
  updated_at: string // ISO datetime string
  docs_app_id: string | null
  language: TTranscriptionLanguage
  participant_count?: number | null
  processing_expected_end_at: string | null // ISO datetime string
}

export type ApiOpenInDocsResponse = {
  doc_url: string
}

export type WordSegment = {
  word: string
  start: number | null
  end: number | null
  score: number | null
  speaker: string | null
}

export type Segment = {
  start: number | null
  end: number | null
  text: string
  words: WordSegment[] | null
  speaker: string | null
}

export type WhisperXResponse = {
  segments: Segment[]
  word_segments: WordSegment[]
} & (
  | {
      schema_version?: never
      metadata?: never
    }
  | {
      schema_version: 1
      metadata: {
        transcription_model: string
        transcription_language?: string | null
        transcription_prompt?: string
        diarization_num_speakers?: number | null
      }
    }
)
