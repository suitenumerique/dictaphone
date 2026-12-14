import { useConfig } from '@/api/useConfig'
import type {
  ApiAiJob,
  TTranscriptionLanguage,
} from '@/features/ai-jobs/api/types'
import { TRANSCRIPTION_LANGUAGES } from '@/features/settings/settingsStore'
import { Button, Modal, ModalSize, Select } from '@gouvfr-lasuite/ui-components'
import { useId, useState, type ReactNode } from 'react'
import { useTranslation } from 'react-i18next'
import { ParticipantCountPicker } from './ParticipantCountPicker'
import './TranscriptionOptionsModal.scss'

type TranscriptionOptionsModalProps = {
  isPending?: boolean
  isConfirmBlocked?: boolean
  onClose: () => void
  onConfirm: (
    language: TTranscriptionLanguage,
    participantCount: number | null
  ) => void
  children?: ReactNode
} & (
  | {
      mode: 'recording'
      initialLanguage: TTranscriptionLanguage
      previousJob?: never
      showParticipantCount?: never
    }
  | {
      mode: 'retry' | 'changeLanguage'
      previousJob: Pick<ApiAiJob, 'status' | 'language' | 'participant_count'>
      initialLanguage?: never
      showParticipantCount?: boolean
    }
)

/** Mount for each prompt. Regeneration starts with the previous job's settings when speaker count is enabled. */
export function TranscriptionOptionsModal({
  mode,
  initialLanguage,
  previousJob,
  showParticipantCount = true,
  isPending = false,
  isConfirmBlocked = false,
  onClose,
  onConfirm,
  children,
}: TranscriptionOptionsModalProps) {
  const { t } = useTranslation(['recordings', 'record', 'shared'])
  const { data: config } = useConfig()
  const maxParticipantCount = config?.recording_max_participant_count ?? 20
  const previousCount = previousJob?.participant_count ?? null
  const isRecording = mode === 'recording'
  const isChangingLanguage = mode === 'changeLanguage'
  const disabledLanguage = isChangingLanguage ? previousJob.language : undefined
  const [language, setLanguage] = useState(
    initialLanguage ??
      (showParticipantCount
        ? previousJob?.language
        : TRANSCRIPTION_LANGUAGES.find(
            (value) => value !== disabledLanguage
          )) ??
      TRANSCRIPTION_LANGUAGES[0]
  )
  const [selection, setSelection] = useState(previousCount)
  const count =
    selection !== null && selection <= maxParticipantCount ? selection : null
  const participantCountLabelId = useId()
  const participantCountDescriptionId = useId()
  const isUnchanged =
    previousJob?.status === 'success' &&
    language === previousJob.language &&
    count === previousCount
  const canDismiss = !isRecording && !isPending

  return (
    <Modal
      isOpen
      size={ModalSize.SMALL}
      stickyFooter
      preventClose={!canDismiss}
      closeOnEsc={canDismiss}
      closeOnClickOutside={canDismiss}
      onClose={onClose}
      title={t(
        isRecording
          ? 'record:transcriptionSettings'
          : isChangingLanguage
            ? 'actions.changeLanguageModal.title'
            : 'actions.retryModal.title'
      )}
      rightActions={
        <>
          <Button
            variant="bordered"
            color="neutral"
            disabled={isPending}
            onClick={onClose}
          >
            {t(
              isRecording
                ? 'record:participantCount.skip'
                : 'shared:actions.cancel'
            )}
          </Button>
          <Button
            disabled={isPending || isConfirmBlocked || isUnchanged}
            onClick={() => onConfirm(language, count)}
          >
            {t(
              isRecording
                ? 'record:participantCount.continue'
                : 'actions.retry.label'
            )}
          </Button>
        </>
      }
    >
      <div className="transcription-options">
        {children}
        <Select
          label={t('actions.changeLanguageModal.selectLangLabel')}
          variant="classic"
          fullWidth
          labelDescription={t('record:transcriptionLanguageDescription')}
          value={language}
          clearable={false}
          disabled={isPending}
          options={TRANSCRIPTION_LANGUAGES.map((value) => ({
            value,
            label: t(`actions.changeLanguageModal.languageOptions.${value}`),
            disabled: value === disabledLanguage,
          }))}
          onChange={(event) =>
            setLanguage(event.target.value as TTranscriptionLanguage)
          }
        />
        {showParticipantCount && (
          <div
            role="group"
            aria-labelledby={participantCountLabelId}
            aria-describedby={participantCountDescriptionId}
            className="transcription-options__participants"
          >
            <div className="transcription-options__heading">
              <p
                id={participantCountLabelId}
                className="transcription-options__label"
              >
                {t('record:participantCount.title')}
              </p>
              <p
                id={participantCountDescriptionId}
                className="transcription-options__description"
              >
                {t('record:participantCount.description')}
              </p>
            </div>
            <ParticipantCountPicker
              maxParticipantCount={maxParticipantCount}
              participantCount={count}
              onChange={setSelection}
              disabled={isPending}
              secondary
            />
          </div>
        )}
        {previousJob?.status === 'success' && (
          <p className="transcription-options__description">
            {t('actions.changeLanguageModal.extra')}
          </p>
        )}
      </div>
    </Modal>
  )
}
