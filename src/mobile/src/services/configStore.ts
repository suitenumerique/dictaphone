import { create } from 'zustand'
import { createJSONStorage, persist } from 'zustand/middleware'
import { z } from 'zod/v4'
import { mmkvStorage } from '@/services/index'
import omit from '@/utils/omit'

export const DEFAULT_MAX_RECORDING_DURATION_SECONDS = 60 * 60 * 3
export const DEFAULT_DATA_POLICY = {
  file_auto_hard_delete_after_days: 365,
  original_file_data_delete_after_days: 30,
} as const

const apiConfigSchema = z.object({
  rate_limit_ai_transcription_audio_hours_per_24h: z.number().optional(),
  analytics: z
    .object({
      id: z.string(),
      host: z.string(),
    })
    .optional(),
  recording_participant_count_enabled: z.boolean().optional(),
  recording_max_participant_count: z.number().int().positive().optional(),
  audio_recording: z.object({
    upload_is_enabled: z.boolean(),
    max_size: z.number(),
    max_duration_seconds: z.number(),
    max_count_by_user: z.number(),
    allowed_extensions: z.array(z.string()),
    allowed_mimetypes: z.array(z.string()),
  }),
  mobile_app: z.object({
    ios_download_link: z.string(),
    android_download_link: z.string(),
    ios_version: z.string(),
    ios_min_version: z.string(),
    android_version: z.string(),
    android_min_version: z.string(),
  }),
  docs_integration_enabled: z.boolean().default(false),
  transcript_action: z
    .object({
      url: z.string(),
      logo_url: z.string(),
      disabled_logo_url: z.string().optional(),
      label: z.string(),
      translations: z.record(z.string(), z.string()),
    })
    .nullish(),
  data_policy: z
    .object({
      file_auto_hard_delete_after_days: z.number(),
      original_file_data_delete_after_days: z.number(),
      is_relative_to_user: z.boolean().optional(),
      // adding default if missing during release
    })
    .default(DEFAULT_DATA_POLICY),
})

type ConfigStoreSchema = z.infer<typeof apiConfigSchema>

export interface ConfigStore {
  hasHydrated: boolean
  config: ConfigStoreSchema | null
  setCachedConfig: (config: ConfigStoreSchema) => void
  clearCachedConfig: () => void
  maxDurationSeconds: number
}

export const useConfigStore = create<ConfigStore>()(
  persist(
    (set) => ({
      hasHydrated: false,
      config: null,
      setCachedConfig: (config) =>
        set({
          config,
          maxDurationSeconds: config.audio_recording.max_duration_seconds,
        }),
      clearCachedConfig: () => set({ config: null }),
      maxDurationSeconds: DEFAULT_MAX_RECORDING_DURATION_SECONDS,
    }),
    {
      name: 'config',
      storage: createJSONStorage(() => mmkvStorage),
      version: 1,
      partialize: (state) => omit(state, ['hasHydrated']),
      onRehydrateStorage: (initialState) => (state) => {
        if (state) {
          const parsed = apiConfigSchema.safeParse(state.config)
          state.config = parsed.success ? parsed.data : null
          state.maxDurationSeconds =
            state.config?.audio_recording?.max_duration_seconds ??
            DEFAULT_MAX_RECORDING_DURATION_SECONDS
          state.hasHydrated = true
        } else {
          // Safe during construction; do not overwrite unread persisted data.
          initialState.hasHydrated = true
        }
      },
    }
  )
)
