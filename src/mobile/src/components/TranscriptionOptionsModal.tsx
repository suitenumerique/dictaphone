import React, { useState } from 'react'
import { Modal, Pressable, ScrollView, StyleSheet, View } from 'react-native'
import { useTranslation } from 'react-i18next'
import { useCooldown } from '@/api/useCooldown'
import type {
  ApiAiJob,
  TTranscriptionLanguage,
} from '@/features/ai-jobs/api/types'
import { TRANSCRIPTION_LANGUAGES } from '@/features/ai-jobs/constants'
import { useConfigStore } from '@/services/configStore'
import { AppText } from './AppText'
import { colors } from './colors'
import {
  ParticipantCountOptions,
  ParticipantCountPicker,
} from './ParticipantCountPicker'
import { formatRateLimitMessage } from './rateLimitMessage'

type TranscriptionOptionsModalProps = {
  isPending?: boolean
  onClose: () => void
} & (
  | {
      mode: 'recording'
      initialLanguage: TTranscriptionLanguage
      previousJob?: never
      showParticipantCount?: never
      onConfirm: (
        language: TTranscriptionLanguage,
        participantCount: number | null
      ) => void
    }
  | {
      mode: 'retry' | 'changeLanguage'
      previousJob: Pick<ApiAiJob, 'status' | 'language' | 'participant_count'>
      initialLanguage?: never
      showParticipantCount?: boolean
      onConfirm: (
        language: TTranscriptionLanguage,
        participantCount?: number | null
      ) => void
    }
)

/** Mount for each new prompt. Retry starts with the previous job's options. */
export function TranscriptionOptionsModal({
  mode,
  initialLanguage,
  previousJob,
  showParticipantCount = true,
  isPending = false,
  onClose,
  onConfirm,
}: TranscriptionOptionsModalProps) {
  const { t } = useTranslation()
  const { retryAt, isBlocked } = useCooldown('transcriptionRetry')
  const maxParticipantCount = useConfigStore(
    (state) => state.config?.recording_max_participant_count ?? 20
  )
  const previousCount = previousJob?.participant_count ?? null
  const isRecording = mode === 'recording'
  const isChangingLanguage = mode === 'changeLanguage'
  const disabledLanguage = isChangingLanguage ? previousJob.language : undefined
  const [language, setLanguage] = useState(
    isChangingLanguage
      ? TRANSCRIPTION_LANGUAGES.find((value) => value !== disabledLanguage)!
      : isRecording
        ? initialLanguage
        : previousJob.language
  )
  const [selection, setSelection] = useState(previousCount)
  const [isDropdownOpen, setIsDropdownOpen] = useState(false)
  const count =
    selection !== null && selection <= maxParticipantCount ? selection : null
  const retryBlocked = !isRecording && isBlocked
  const isUnchanged =
    previousJob?.status === 'success' &&
    language === previousJob.language &&
    count === previousCount

  const confirm = () => {
    if (isRecording) onConfirm(language, count)
    else onConfirm(language, showParticipantCount ? count : undefined)
  }
  const canDismiss = !isRecording && !isPending
  const confirmDisabled = isPending || retryBlocked || isUnchanged
  const dismissLabel = t(
    isRecording ? 'home.participantCount.skip' : 'recordings.deleteCancel'
  )
  const confirmLabel = t(
    isRecording
      ? 'home.participantCount.continue'
      : isChangingLanguage
        ? 'recordings.menu.retryModal.changeLanguageMainAction'
        : 'recordings.menu.retryModal.retryMainAction'
  )

  return (
    <Modal
      visible
      transparent
      animationType="fade"
      onRequestClose={() => {
        if (isDropdownOpen) setIsDropdownOpen(false)
        else if (canDismiss) onClose()
      }}
    >
      <View style={styles.backdrop}>
        {canDismiss && (
          <Pressable
            accessible={false}
            importantForAccessibility="no"
            style={StyleSheet.absoluteFill}
            onPress={onClose}
          />
        )}
        <View style={styles.card} accessibilityViewIsModal>
          <ScrollView
            style={styles.settingsScroll}
            contentContainerStyle={styles.content}
          >
            <AppText variant="heading" accessibilityRole="header">
              {t(
                isRecording
                  ? 'home.transcriptionSettings'
                  : isChangingLanguage
                    ? 'recordings.menu.retryModal.titleChangeLanguage'
                    : 'recordings.menu.retryModal.title'
              )}
            </AppText>
            <View style={styles.field}>
              <View style={styles.fieldHeading}>
                <AppText variant="bodyBold">
                  {t('recordings.menu.retryModal.languageLabel')}
                </AppText>
                <AppText variant="subtitle">
                  {t('home.transcriptionLanguageDescription')}
                </AppText>
              </View>
              <View style={styles.languageOptions}>
                {TRANSCRIPTION_LANGUAGES.map((value) => (
                  <Pressable
                    key={value}
                    accessibilityRole="radio"
                    accessibilityState={{ checked: value === language }}
                    disabled={isPending || value === disabledLanguage}
                    onPress={() => setLanguage(value)}
                    style={[
                      styles.language,
                      value === language && styles.languageSelected,
                      value === disabledLanguage && styles.buttonDisabled,
                    ]}
                  >
                    <AppText variant="bodyMedium" align="center">
                      {t(`recordings.menu.retryModal.languageOptions.${value}`)}
                    </AppText>
                  </Pressable>
                ))}
              </View>
            </View>
            {showParticipantCount && (
              <View style={styles.field}>
                <View style={styles.fieldHeading}>
                  <AppText variant="bodyBold">
                    {t('home.participantCount.title')}
                  </AppText>
                  <AppText variant="subtitle">
                    {t('home.participantCount.description')}
                  </AppText>
                </View>
                <ParticipantCountPicker
                  maxParticipantCount={maxParticipantCount}
                  participantCount={count}
                  onChange={setSelection}
                  isDropdownOpen={isDropdownOpen}
                  setIsDropdownOpen={setIsDropdownOpen}
                  disabled={isPending}
                  secondary
                />
              </View>
            )}
            {previousJob?.status === 'success' && (
              <AppText variant="subtitle">
                {t('recordings.menu.retryModal.extra')}
              </AppText>
            )}
            {retryBlocked && (
              <AppText accessibilityRole="alert">
                {formatRateLimitMessage(t, retryAt ?? null)}
              </AppText>
            )}
          </ScrollView>
          {/* A sibling viewport keeps the virtualized list out of the settings scroll view. */}
          {showParticipantCount && isDropdownOpen && (
            <View style={styles.participantOptions}>
              <ParticipantCountOptions
                maxParticipantCount={maxParticipantCount}
                participantCount={count}
                onChange={setSelection}
                onClose={() => setIsDropdownOpen(false)}
                disabled={isPending}
              />
            </View>
          )}
          <View style={styles.actions}>
            <Pressable
              accessibilityRole="button"
              accessibilityLabel={dismissLabel}
              disabled={isPending}
              onPress={onClose}
              style={({ pressed }) => [
                styles.action,
                styles.cancel,
                pressed && styles.cancelPressed,
                isPending && styles.buttonDisabled,
              ]}
            >
              <AppText variant="bodyMedium" align="center">
                {dismissLabel}
              </AppText>
            </Pressable>
            <Pressable
              accessibilityRole="button"
              accessibilityLabel={confirmLabel}
              disabled={confirmDisabled}
              onPress={confirm}
              style={({ pressed }) => [
                styles.action,
                styles.confirm,
                pressed && styles.confirmPressed,
                confirmDisabled && styles.buttonDisabled,
              ]}
            >
              <AppText
                variant="bodyMedium"
                align="center"
                color={colors.backgroundBase}
              >
                {confirmLabel}
              </AppText>
            </Pressable>
          </View>
        </View>
      </View>
    </Modal>
  )
}

const styles = StyleSheet.create({
  backdrop: {
    flex: 1,
    justifyContent: 'center',
    alignItems: 'center',
    backgroundColor: colors.overlayBackdrop,
    padding: 16,
  },
  card: {
    width: '100%',
    maxWidth: 420,
    maxHeight: '100%',
    backgroundColor: colors.backgroundBase,
    borderRadius: 12,
    flexShrink: 1,
  },
  settingsScroll: {
    flexGrow: 0,
    flexShrink: 1,
  },
  content: {
    padding: 16,
    gap: 16,
  },
  participantOptions: {
    paddingHorizontal: 16,
    paddingBottom: 16,
    flexShrink: 1,
  },
  field: {
    gap: 8,
  },
  fieldHeading: {
    gap: 2,
  },
  languageOptions: {
    flexDirection: 'row',
    flexWrap: 'wrap',
    gap: 8,
  },
  language: {
    flexBasis: '45%',
    flexGrow: 1,
    minHeight: 44,
    justifyContent: 'center',
    borderWidth: 1,
    borderColor: colors.surfacePrimary,
    borderRadius: 8,
    padding: 8,
  },
  languageSelected: {
    borderColor: colors.primary,
    backgroundColor: colors.backgroundSubtle,
  },
  actions: {
    flexDirection: 'row',
    flexWrap: 'wrap',
    justifyContent: 'flex-end',
    borderTopWidth: 1,
    borderTopColor: colors.surfacePrimary,
    paddingHorizontal: 16,
    paddingVertical: 12,
    gap: 8,
  },
  action: {
    minHeight: 44,
    borderRadius: 8,
    justifyContent: 'center',
    paddingHorizontal: 16,
  },
  cancel: {
    borderWidth: 1,
    borderColor: colors.surfacePrimary,
  },
  cancelPressed: {
    backgroundColor: colors.backgroundSubtlePressed,
  },
  confirm: {
    backgroundColor: colors.primary,
  },
  confirmPressed: {
    backgroundColor: colors.primaryPressed,
  },
  buttonDisabled: {
    opacity: 0.5,
  },
})
