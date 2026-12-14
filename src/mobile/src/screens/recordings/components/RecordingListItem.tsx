import {
  canRetryAiJob,
  getFailureMessageKey,
} from '@/features/ai-jobs/utils/failurePresentation'
import { useCooldown } from '@/api/useCooldown'
import { isRateLimitError } from '@/api/rateLimits'
import React, { useCallback, useMemo, useRef, useState } from 'react'
import {
  ActivityIndicator,
  Alert,
  Pressable,
  StyleSheet,
  View,
} from 'react-native'
import Swipeable from 'react-native-gesture-handler/ReanimatedSwipeable'
import Animated, {
  interpolate,
  type SharedValue,
  useAnimatedStyle,
  useDerivedValue,
  useSharedValue,
} from 'react-native-reanimated'
import type { TFunction } from 'i18next'
import { Lucide } from '@react-native-vector-icons/lucide'
import { intervalToDuration } from 'date-fns'
import { trigger as triggerHaptic } from 'react-native-haptic-feedback'
import { runOnJS } from 'react-native-worklets'
import { useRetryWithLanguageMutation } from '@/features/ai-jobs/api/fetch'
import type {
  LocalOrRemoteRecording,
  RemoteRecording,
} from '@/screens/recordings/types'
import { getMainAiJobs } from '@/features/ai-jobs/utils/getMainAiJobs'
import type { TTranscriptionLanguage } from '@/features/ai-jobs/api/types'
// @ts-expect-error Icon
import FileDisabledIcon from '@/assets/icons/file-disabled.svg'
// @ts-expect-error Icon
import FileIcon from '@/assets/icons/file.svg'
// @ts-expect-error Icon
import WarningIcon from '@/assets/icons/warning.svg'
// @ts-expect-error Icon
import PauseIcon from '@/assets/icons/pause.svg'
import UploadProgress from '@/components/UploadProgress'
import { AppText } from '@/components/AppText'
import { colors } from '@/components/colors'
import { useTranslation } from 'react-i18next'
import { TranscriptionOptionsModal } from '@/components/TranscriptionOptionsModal'
import { useConfigStore } from '@/services/configStore'
import { showRetryTranscriptResult } from '@/components/showRetryTranscriptResult'
import {
  deleteBlockedRecording,
  retryRecordingUpload,
} from '@/services/storage'
import { shareLocalRecording } from '@/utils/shareLocalRecording'
import useFormattedProcessingDuration from '@/features/ai-jobs/utils/useFormattedProcessingDuration'

const OPEN_STATE_THRESHOLD = 60
const DELETE_ACTION_WIDTH = 80
const RETRY_ACTION_WIDTH = 60

const audioExtractionMetaTranslationKeys = {
  pending_audio_extraction: 'recordings.meta.pendingAudioExtraction',
  extracting_audio: 'recordings.meta.extractingAudio',
  audio_extraction_failed: 'recordings.meta.audioExtractionFailed',
} as const

export type SwipeableRowRef = React.ElementRef<typeof Swipeable>

type StatusIndicatorProps = {
  item: LocalOrRemoteRecording
  uploadBlockReason: UploadBlockReason
}

export type UploadBlockReason =
  'not-logged-in' | 'ok' | 'offline' | 'wifiOnly' | 'other' | 'rateLimited'

function StatusIndicator({ item, uploadBlockReason }: StatusIndicatorProps) {
  if (item.kind === 'fake') {
    return <FileDisabledIcon />
  }
  if (item.kind === 'local') {
    if (uploadBlockReason === 'rateLimited') return <PauseIcon />
    if (item.uploadingStatus === 'blocked') return <WarningIcon />
    if (uploadBlockReason === 'not-logged-in') {
      return <Lucide name="user-round-x" size={16} />
    }
    if (uploadBlockReason === 'wifiOnly') {
      return <Lucide name="wifi-off" size={16} color={colors.warning} />
    }
    if (uploadBlockReason === 'offline' || uploadBlockReason === 'other') {
      return <PauseIcon />
    }
    if (item.uploadingStatus === 'uploading') {
      return <ActivityIndicator size="small" />
    }
    return <WarningIcon />
  }

  if (item.audio_extraction_state === 'audio_extraction_failed') {
    return <WarningIcon />
  }
  if (
    item.ai_jobs.length === 0 &&
    item.audio_extraction_state &&
    item.audio_extraction_state !== 'extraction_done'
  ) {
    return <ActivityIndicator size="small" />
  }

  const { lastAiJobTranscript } = getMainAiJobs(item.ai_jobs)
  if (lastAiJobTranscript?.status === 'failed') {
    return <WarningIcon />
  }
  if (lastAiJobTranscript?.status === 'success') {
    return <FileIcon />
  }
  return <ActivityIndicator size="small" />
}

function formatRecordMeta(
  recording: LocalOrRemoteRecording,
  t: TFunction,
  uploadBlockReason: UploadBlockReason,
  formattedProcessingDuration: string | null
): string {
  if (recording.kind === 'fake') {
    return ''
  }

  const dateLabel = t('shared.utils.formatDateTime', {
    value: recording.created_at,
  })
  const durationLabel = t('shared.utils.duration', {
    duration: intervalToDuration({
      start: 0,
      end: recording.duration_seconds * 1000,
    }),
  })

  if (recording.kind === 'local') {
    if (uploadBlockReason === 'rateLimited')
      return `${durationLabel} • ${t('rateLimits.uploadsPausedShort')}`
    if (recording.uploadingStatus === 'blocked') {
      return `${durationLabel} • ${t(`recordings.meta.uploadBlocked.${recording.uploadBlockedReason ?? 'transient'}`)}`
    }
    if (uploadBlockReason === 'wifiOnly') {
      return `${durationLabel} • ${t('recordings.wifiOnlySync')}`
    }
    if (uploadBlockReason === 'offline' || uploadBlockReason === 'other') {
      return `${durationLabel} • ${t('recordings.meta.offline')}`
    }
    if (uploadBlockReason === 'not-logged-in') {
      return `${durationLabel} • ${t('recordings.meta.loginToSync')}`
    }
    if (recording.uploadingStatus === 'uploading') {
      return `${durationLabel} • ${t('recordings.meta.uploading')}`
    }
    if (
      recording.uploadingStatus === 'failed' ||
      recording.uploadingStatus === 'to_upload'
    ) {
      return `${durationLabel} • ${t('recordings.meta.waitingForUpload')}`
    }
    return `${durationLabel} • ${dateLabel}`
  }

  if (
    recording.ai_jobs.length === 0 &&
    recording.audio_extraction_state &&
    recording.audio_extraction_state !== 'extraction_done'
  ) {
    if (recording.audio_extraction_state === 'audio_extraction_failed') {
      return t(audioExtractionMetaTranslationKeys.audio_extraction_failed)
    }

    return `${durationLabel} • ${t(
      audioExtractionMetaTranslationKeys[recording.audio_extraction_state]
    )}`
  }

  const { lastAiJobTranscript } = getMainAiJobs(recording.ai_jobs)
  if (lastAiJobTranscript?.status === 'failed') {
    return `${durationLabel} • ${dateLabel} • ${t(getFailureMessageKey(lastAiJobTranscript)!)}`
  }
  if (lastAiJobTranscript?.status === 'success') {
    return `${durationLabel} • ${dateLabel}`
  }

  if (formattedProcessingDuration) {
    return `${durationLabel} • ${t('recordings.meta.processingLong', { value: formattedProcessingDuration })}`
  }
  return `${durationLabel} • ${dateLabel} • ${t('recordings.meta.processing')}`
}

function RightActions({
  progress,
  canRetry,
  onRetryPress,
  onPress,
}: {
  progress: SharedValue<number>
  canRetry: boolean
  onRetryPress: () => void
  onPress: () => void
}) {
  const { t } = useTranslation()
  const didFireHaptic = useSharedValue(false)
  const rightActionsPanelWidth = canRetry
    ? DELETE_ACTION_WIDTH + RETRY_ACTION_WIDTH
    : DELETE_ACTION_WIDTH
  const progressThreshold = OPEN_STATE_THRESHOLD / rightActionsPanelWidth

  const handleValueChanged = useCallback(
    (value: number) => {
      if (value > progressThreshold) {
        triggerHaptic('impactMedium', {
          enableVibrateFallback: true,
          ignoreAndroidSystemSettings: true,
        })
      }
      if (value < progressThreshold) {
        triggerHaptic('impactLight', {
          enableVibrateFallback: true,
          ignoreAndroidSystemSettings: true,
        })
      }
    },
    [progressThreshold]
  )

  useDerivedValue(() => {
    const isAboveThreshold = progress.value > progressThreshold
    if (isAboveThreshold !== didFireHaptic.value) {
      didFireHaptic.value = isAboveThreshold
      runOnJS(handleValueChanged)(progress.value)
    }
  }, [handleValueChanged, progressThreshold])

  const animatedButtonStyle = useAnimatedStyle(() => ({
    transform: [
      {
        translateX: interpolate(
          progress.value,
          [0, 1],
          [rightActionsPanelWidth + 30, 0]
        ),
      },
    ],
    opacity: interpolate(progress.value, [0, 0.1], [0, 1]),
  }))

  return (
    <Animated.View
      style={[
        styles.rightActionContainer,
        { width: rightActionsPanelWidth },
        animatedButtonStyle,
      ]}
    >
      {canRetry && (
        <Pressable
          onPress={onRetryPress}
          style={({ pressed }) => [
            styles.retryAction,
            pressed && styles.retryActionPressed,
          ]}
          accessibilityLabel={t('recordings.menu.retry')}
          accessibilityRole="button"
        >
          <Lucide name="rotate-cw" size={20} color={colors.textPrimary} />
        </Pressable>
      )}
      <Pressable
        onPress={onPress}
        style={({ pressed }) => [
          styles.deleteAction,
          pressed && styles.deleteActionPressed,
        ]}
        accessibilityLabel={t('recordings.delete')}
        accessibilityRole="button"
      >
        <Lucide name="trash-2" size={20} color={colors.errorSecondary} />
      </Pressable>
    </Animated.View>
  )
}

function SwipeableRemoteRow({
  item,
  canRetry,
  onRetry,
  onDelete,
  onWillOpen,
  onClose,
  children,
}: {
  item: RemoteRecording
  canRetry: boolean
  onRetry: (file: RemoteRecording) => void
  onDelete: (fileId: string) => void
  onWillOpen: (row: SwipeableRowRef) => void
  onClose: (row: SwipeableRowRef) => void
  children: React.ReactNode
}) {
  const swipeableRef = useRef<SwipeableRowRef | null>(null)

  const handleDeletePress = useCallback(() => {
    if (!swipeableRef.current) {
      return
    }
    swipeableRef.current.close()
    onDelete(item.id)
  }, [item.id, onDelete])

  const handleRetryPress = useCallback(() => {
    if (!swipeableRef.current) {
      return
    }
    swipeableRef.current.close()
    onRetry(item)
  }, [item, onRetry])

  const handleSwipeableWillOpen = useCallback(() => {
    if (swipeableRef.current) {
      onWillOpen(swipeableRef.current)
    }
  }, [onWillOpen])

  const handleSwipeableClose = useCallback(() => {
    if (swipeableRef.current) {
      onClose(swipeableRef.current)
    }
  }, [onClose])

  const renderRightActions = useCallback(
    (progress: SharedValue<number>) => (
      <RightActions
        progress={progress}
        canRetry={canRetry}
        onRetryPress={handleRetryPress}
        onPress={handleDeletePress}
      />
    ),
    [canRetry, handleDeletePress, handleRetryPress]
  )

  return (
    <Swipeable
      ref={swipeableRef}
      friction={1.5}
      overshootRight={false}
      rightThreshold={
        canRetry ? OPEN_STATE_THRESHOLD * 2 : OPEN_STATE_THRESHOLD
      }
      enableTrackpadTwoFingerGesture
      onSwipeableWillOpen={handleSwipeableWillOpen}
      onSwipeableClose={handleSwipeableClose}
      renderRightActions={renderRightActions}
    >
      {children}
    </Swipeable>
  )
}

type RecordingListItemProps = {
  item: LocalOrRemoteRecording
  uploadBlockReason: UploadBlockReason
  t: TFunction
  onOpen: (item: LocalOrRemoteRecording) => void
  onDelete: (fileId: string) => void
  onWillOpenRow: (row: SwipeableRowRef) => void
  onCloseRow: (row: SwipeableRowRef) => void
}

export function RecordingListItem({
  item,
  uploadBlockReason,
  t,
  onOpen,
  onDelete,
  onWillOpenRow,
  onCloseRow,
}: RecordingListItemProps) {
  const retryBlocked = useCooldown('transcriptionRetry').isBlocked
  const retryWithLanguageMutation = useRetryWithLanguageMutation()
  const participantCountEnabled = useConfigStore(
    (state) => state.config?.recording_participant_count_enabled
  )
  const [isRetryModalVisible, setIsRetryModalVisible] = useState(false)
  const [isSharingLocalFile, setIsSharingLocalFile] = useState(false)
  const remoteTranscriptJob =
    item.kind === 'remote'
      ? getMainAiJobs(item.ai_jobs).lastAiJobTranscript
      : null
  const hasPendingTranscriptJob = useMemo(
    () =>
      item.kind === 'remote' &&
      item.ai_jobs.some(
        (job) => job.type === 'transcript' && job.status === 'pending'
      ),
    [item]
  )
  const canRetryFromRow =
    item.kind === 'remote' &&
    remoteTranscriptJob?.status === 'failed' &&
    Boolean(remoteTranscriptJob?.id) &&
    !hasPendingTranscriptJob &&
    canRetryAiJob(remoteTranscriptJob) &&
    !retryBlocked
  const isOpenableRemoteRecording =
    item.kind === 'remote' &&
    (remoteTranscriptJob?.status === 'success' ||
      remoteTranscriptJob?.status === 'failed')
  const isShareableLocalRecording =
    item.kind === 'local' &&
    (item.uploadingStatus === 'failed' ||
      item.uploadingStatus === 'blocked' ||
      item.uploadingStatus === 'to_upload')

  const formattedProcessingDuration = useFormattedProcessingDuration(
    item.kind === 'remote' ? item : null
  )

  const handleOpenRetryModal = useCallback((recording: RemoteRecording) => {
    const { lastAiJobTranscript } = getMainAiJobs(recording.ai_jobs)
    if (!lastAiJobTranscript?.id || lastAiJobTranscript.status !== 'failed') {
      return
    }
    setIsRetryModalVisible(true)
  }, [])

  const handleRetry = useCallback(
    async (
      language: TTranscriptionLanguage,
      participantCount?: number | null
    ) => {
      if (!remoteTranscriptJob?.id) {
        return
      }
      try {
        const job = await retryWithLanguageMutation.mutateAsync({
          id: remoteTranscriptJob.id,
          language,
          participantCount,
        })
        setIsRetryModalVisible(false)
        showRetryTranscriptResult(t, job)
      } catch (error) {
        if (isRateLimitError(error)) return
        Alert.alert(
          t('recordings.menu.errorTitle'),
          t('recordings.menu.retryError')
        )
      }
    },
    [remoteTranscriptJob, retryWithLanguageMutation, t]
  )

  const handleShareLocalRecording = useCallback(async () => {
    if (!isShareableLocalRecording) {
      return
    }
    if (isSharingLocalFile) {
      return
    }

    setIsSharingLocalFile(true)
    try {
      const safeTitle = item.title.trim() || item.id
      const extension =
        item.filePath.match(/(\.[^./\\]+)$/)?.[1]?.trim() || '.m4a'
      const normalizedExtension = extension.startsWith('.')
        ? extension
        : `.${extension}`
      await shareLocalRecording(
        item.filePath,
        `${safeTitle}${normalizedExtension}`
      )
    } catch {
      Alert.alert(
        t('recordings.menu.errorTitle'),
        t('recordings.menu.shareError')
      )
    } finally {
      setIsSharingLocalFile(false)
    }
  }, [isShareableLocalRecording, isSharingLocalFile, item, t])

  const handleDeleteBlockedRecording = useCallback(() => {
    Alert.alert(
      t('recordings.menu.deleteLocalTitle'),
      t('recordings.menu.deleteLocalMessage'),
      [
        { style: 'cancel', text: t('recordings.deleteCancel') },
        {
          style: 'destructive',
          text: t('recordings.deleteConfirm'),
          onPress: () => {
            deleteBlockedRecording(item.id).catch(console.error)
          },
        },
      ]
    )
  }, [item.id, t])

  const card = (
    <Pressable
      style={({ pressed }) => [
        styles.itemCard,
        pressed && item.kind === 'remote' && styles.itemCardPressed,
      ]}
      disabled={!isOpenableRemoteRecording}
      onPress={() => onOpen(item)}
    >
      <View style={styles.itemHeader}>
        <View style={styles.cardHeaderLeft}>
          <StatusIndicator item={item} uploadBlockReason={uploadBlockReason} />
        </View>
        <View style={styles.cardHeaderRight}>
          {item.kind !== 'fake' ? (
            <>
              <AppText
                variant="bodyMedium"
                size="lg"
                color={
                  item.kind !== 'remote'
                    ? colors.neutralSecondary
                    : colors.textPrimary
                }
                numberOfLines={1}
              >
                {item.title}
              </AppText>
              <AppText
                variant="muted"
                size="md"
                numberOfLines={
                  item.kind === 'local' && item.uploadingStatus === 'blocked'
                    ? undefined
                    : 1
                }
              >
                {formatRecordMeta(
                  item,
                  t,
                  uploadBlockReason,
                  formattedProcessingDuration
                )}
              </AppText>
              {item.kind === 'local' && item.uploadingStatus === 'blocked' && (
                <View style={styles.blockedUploadActions}>
                  <Pressable
                    onPress={() => retryRecordingUpload(item.id)}
                    accessibilityRole="button"
                    accessibilityLabel={t('recordings.menu.retryUpload')}
                    style={({ pressed }) => [
                      styles.retryUploadAction,
                      pressed && styles.shareActionPressed,
                    ]}
                  >
                    <Lucide
                      name="refresh-cw"
                      size={20}
                      color={colors.textPrimary}
                    />
                    <AppText>{t('recordings.menu.retryUpload')}</AppText>
                  </Pressable>
                  <Pressable
                    onPress={handleDeleteBlockedRecording}
                    accessibilityRole="button"
                    accessibilityLabel={t('recordings.menu.deleteLocal')}
                    style={({ pressed }) => [
                      styles.retryUploadAction,
                      pressed && styles.shareActionPressed,
                    ]}
                  >
                    <Lucide
                      name="trash-2"
                      size={20}
                      color={colors.errorSecondary}
                    />
                    <AppText>{t('recordings.menu.deleteLocal')}</AppText>
                  </Pressable>
                </View>
              )}
              {item.kind === 'local' &&
                uploadBlockReason !== 'rateLimited' &&
                item.uploadingStatus === 'uploading' && (
                  <UploadProgress
                    uploadedBytes={item.uploadProgress?.uploadedBytes ?? 0}
                    totalBytes={item.uploadProgress?.totalBytes ?? 0}
                  />
                )}
            </>
          ) : (
            <>
              <View style={styles.recordingTitleSkeleton} />
              <View style={styles.metaSkeleton} />
            </>
          )}
        </View>
        {isShareableLocalRecording && (
          <View style={styles.shareActionColumn}>
            <Pressable
              onPress={handleShareLocalRecording}
              disabled={isSharingLocalFile}
              style={({ pressed }) => [
                styles.shareAction,
                isSharingLocalFile && styles.shareActionDisabled,
                pressed && styles.shareActionPressed,
              ]}
              accessibilityRole="button"
              accessibilityLabel={t('recordings.menu.share')}
              accessibilityState={{ disabled: isSharingLocalFile }}
              hitSlop={4}
            >
              {isSharingLocalFile ? (
                <ActivityIndicator size="small" color={colors.textPrimary} />
              ) : (
                <Lucide name="share" size={20} color={colors.textPrimary} />
              )}
            </Pressable>
          </View>
        )}
      </View>
    </Pressable>
  )

  if (item.kind !== 'remote') {
    return card
  }

  return (
    <>
      <SwipeableRemoteRow
        item={item}
        canRetry={canRetryFromRow}
        onRetry={handleOpenRetryModal}
        onDelete={onDelete}
        onWillOpen={onWillOpenRow}
        onClose={onCloseRow}
      >
        {card}
      </SwipeableRemoteRow>
      {isRetryModalVisible && remoteTranscriptJob && (
        <TranscriptionOptionsModal
          mode={'retry'}
          previousJob={remoteTranscriptJob}
          showParticipantCount={participantCountEnabled === true}
          isPending={retryWithLanguageMutation.isPending}
          onClose={() => setIsRetryModalVisible(false)}
          onConfirm={handleRetry}
        />
      )}
    </>
  )
}

const styles = StyleSheet.create({
  itemCard: {
    paddingHorizontal: 12,
    paddingVertical: 6,
    borderRadius: 8,
  },
  itemCardPressed: {
    backgroundColor: colors.backgroundSubtlePressed,
  },
  itemHeader: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'flex-start',
    gap: 4,
  },
  cardHeaderLeft: {
    width: 50,
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'center',
  },
  cardHeaderRight: {
    flex: 1,
    gap: 2,
  },
  shareActionColumn: {
    width: 48,
    alignSelf: 'stretch',
    marginLeft: 8,
  },
  blockedUploadActions: {
    flexDirection: 'row',
    flexWrap: 'wrap',
    gap: 8,
    marginTop: 6,
  },
  retryUploadAction: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 6,
    paddingHorizontal: 10,
    minHeight: 44,
    borderRadius: 8,
    backgroundColor: colors.backgroundSubtle,
  },
  shareAction: {
    flex: 1,
    borderRadius: 8,
    alignItems: 'center',
    justifyContent: 'center',
    backgroundColor: colors.backgroundSubtle,
  },
  shareActionPressed: {
    backgroundColor: colors.backgroundSubtlePressed,
  },
  shareActionDisabled: {
    opacity: 0.6,
  },
  recordingTitleSkeleton: {
    width: 140,
    height: 14,
    borderRadius: 6,
    backgroundColor: colors.backgroundNeutralTertiary,
  },
  metaSkeleton: {
    width: 100,
    height: 12,
    borderRadius: 6,
    backgroundColor: colors.backgroundNeutralTertiary,
  },
  rightActionContainer: {
    display: 'flex',
    flexDirection: 'row',
    gap: 8,
    alignItems: 'center',
    justifyContent: 'center',
    marginRight: 16,
  },
  retryAction: {
    width: RETRY_ACTION_WIDTH,
    paddingHorizontal: 4,
    marginVertical: 2,
    borderRadius: 8,
    alignItems: 'center',
    height: 40,
    justifyContent: 'center',
    flexDirection: 'row',
    overflow: 'hidden',
    backgroundColor: colors.backgroundSubtle,
    borderWidth: 1,
    borderColor: colors.surfacePrimary,
  },
  retryActionPressed: {
    backgroundColor: colors.backgroundSubtlePressed,
  },
  deleteAction: {
    width: DELETE_ACTION_WIDTH,
    paddingHorizontal: 4,
    marginVertical: 2,
    borderRadius: 8,
    alignItems: 'center',
    height: 40,
    justifyContent: 'center',
    flexDirection: 'row',
    overflow: 'hidden',
    backgroundColor: colors.backgroundErrorSecondary,
  },
  deleteActionPressed: {
    backgroundColor: colors.backgroundErrorSecondaryPressed,
  },
})
