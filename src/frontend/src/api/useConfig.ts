import { fetchApi } from './fetchApi'
import { keys } from './queryKeys'
import { useQuery } from '@tanstack/react-query'

export interface TranscriptAction {
  url: string
  logo_url: string
  disabled_logo_url?: string
  label: string
  translations: Record<string, string>
}

export interface ApiConfig {
  LANGUAGE_CODE: string
  gaufre_api_url: string
  restricted_access_message?: Record<string, string>
  restricted_access_documentation_url?: string
  rate_limit_ai_transcription_audio_hours_per_24h: number
  analytics?: {
    id: string
    host: string
  }
  recording_participant_count_enabled?: boolean
  recording_max_participant_count?: number
  audio_recording: {
    upload_is_enabled: boolean
    max_size: number
    max_count_by_user: number
    allowed_extensions: string[]
    allowed_mimetypes: string[]
    max_duration_seconds: number
  }
  mobile_app: {
    ios_download_link: string
    android_download_link: string
  }
  docs_integration_enabled: boolean
  transcript_action: TranscriptAction | null
  data_policy: {
    file_auto_hard_delete_after_days: number
    original_file_data_delete_after_days: number
    is_relative_to_user: boolean
  }
}

const fetchConfig = (): Promise<ApiConfig> => {
  return fetchApi<ApiConfig>(`config/`)
}

export const useConfig = () => {
  return useQuery({
    queryKey: [keys.config],
    queryFn: fetchConfig,
    staleTime: 10 * 60 * 1000,
  })
}
