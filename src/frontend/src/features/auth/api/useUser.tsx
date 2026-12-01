import { useMutation, useQuery } from '@tanstack/react-query'
import { keys } from '@/api/queryKeys'
import { fetchUser } from './fetchUser'
import { type ApiUser } from './ApiUser'
import { useCallback, useEffect, useMemo, useRef } from 'react'
import { clearRateLimits } from '@/api/rateLimits'
import {
  LOCAL_RECORDING_ACCOUNT_KEY,
  useLocalRecordingsStore,
} from '@/features/recordings/store/useLocalRecordingsStore'
import { logoutUrl } from '../utils/logoutUrl'
import { useConfig } from '@/api/useConfig'
import { updateUserPreferences } from '@/features/auth/api/updateUserPreferences'
import { queryClient } from '@/api/queryClient'
import {
  startAnalyticsSession,
  terminateAnalyticsSession,
} from '@/features/analytics/hooks/useAnalytics'

type TUserInfo = {
  refetch: () => void
  isLoading: boolean
  logout: () => void
} & (
  | {
      isLoggedIn: false
      user: undefined
      updateUser: undefined
    }
  | {
      isLoggedIn: true
      user: ApiUser
      updateUser: (
        userInfo: Partial<
          Pick<ApiUser, 'language' | 'flag_show_mobile_app_popup'>
        >
      ) => void
    }
)

/**
 * returns info about currently logged-in user
 *
 * `isLoggedIn` is undefined while query is loading and true/false when it's done
 */
export const useUser = (
  opts: {
    fetchUserOptions?: Parameters<typeof fetchUser>[0]
  } = {}
) => {
  const { isLoading: isConfigLoading } = useConfig()

  const options = useMemo(() => {
    if (isConfigLoading) return
    return opts.fetchUserOptions
  }, [opts, isConfigLoading])

  const queryKey = [keys.user, options]
  const query = useQuery({
    queryKey,
    queryFn: () => fetchUser(options),
    staleTime: Infinity,
    refetchOnWindowFocus: 'always',
    enabled: !isConfigLoading,
  })

  const previousUserId = useRef<string | false | undefined>(undefined)

  useEffect(() => {
    if (query.status !== 'success' || query.isFetching) return
    const currentUserId = query.data === false ? false : query.data.id
    if (
      previousUserId.current !== undefined &&
      previousUserId.current !== currentUserId
    ) {
      clearRateLimits()
      void queryClient.refetchQueries({ queryKey: [keys.config] })
    }
    previousUserId.current = currentUserId
    useLocalRecordingsStore.getState().setActiveOwner(currentUserId || null)
    try {
      localStorage.setItem(LOCAL_RECORDING_ACCOUNT_KEY, currentUserId || '')
    } catch {
      // Account checks on the server still protect audio if storage is blocked.
    }
  }, [query.data, query.isFetching, query.status])

  const { mutate: updateUserMutation } = useMutation({
    mutationFn: updateUserPreferences,
    onSuccess: (data) => {
      queryClient.setQueryData(queryKey, data)
    },
  })

  const updateUser = useCallback(
    (
      newData: Partial<Pick<ApiUser, 'language' | 'flag_show_mobile_app_popup'>>
    ) => {
      if (!query.data) return

      const currentUser = query.data as ApiUser
      updateUserMutation({
        user: {
          id: currentUser.id,
          timezone: currentUser.timezone,
          ...newData,
        },
      })
    },
    [query.data, updateUserMutation]
  )

  useEffect(() => {
    if (query?.data) {
      startAnalyticsSession(query.data)
      // initializeSupportSession(query.data)
    }
  }, [query.data])

  const logout = useCallback(() => {
    // terminateSupportSession()
    terminateAnalyticsSession()
    useLocalRecordingsStore.getState().setActiveOwner(null)
    try {
      localStorage.setItem(LOCAL_RECORDING_ACCOUNT_KEY, '')
    } catch {
      // Other tabs recheck authentication before opening or uploading audio.
    }
    window.location.href = logoutUrl()
  }, [])

  const isLoggedIn = query.status === 'success' && query.data !== false

  return useMemo<TUserInfo>(
    () =>
      ({
        refetch: query.refetch,
        ...(isLoggedIn
          ? {
              isLoggedIn: true,
              user: query.data as ApiUser,
              updateUser,
            }
          : { isLoggedIn: false, updateUser: undefined, user: undefined }),
        isLoading: query.isLoading,
        logout,
      }) as TUserInfo,
    [query.refetch, query.data, query.isLoading, isLoggedIn, logout, updateUser]
  )
}
