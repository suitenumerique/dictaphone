import { keys } from '@/api/queryKeys'
import { queryClient } from '@/api/queryClient'
import {
  LOCAL_RECORDING_ACCOUNT_KEY,
  useLocalRecordingsStore,
} from '@/features/recordings/store/useLocalRecordingsStore'
import { useEffect } from 'react'
import { useConfig } from '@/api/useConfig'
import { useAnalytics } from '@/features/analytics/hooks/useAnalytics'
import { invalidateUserSession } from '@/features/auth/api/useUser'

export const AppInitialization = () => {
  const { data } = useConfig()

  useAnalytics(data?.analytics ?? {})

  useEffect(() => {
    const onAccountChange = (event: StorageEvent) => {
      if (event.key !== LOCAL_RECORDING_ACCOUNT_KEY) return
      if (!event.newValue) {
        invalidateUserSession()
        return
      }
      const sessions = useLocalRecordingsStore.getState()
      if (event.newValue === sessions.activeOwnerId) return
      // Hide drafts and abort requests while the new browser session is verified.
      sessions.setActiveOwner(null)
      void queryClient.invalidateQueries({ queryKey: [keys.user] })
    }
    window.addEventListener('storage', onAccountChange)
    return () => window.removeEventListener('storage', onAccountChange)
  }, [])

  return null
}
