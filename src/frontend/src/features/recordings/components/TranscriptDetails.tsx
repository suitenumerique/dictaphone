import {
  Button,
  Modal,
  ModalSize,
  Tooltip,
} from '@gouvfr-lasuite/ui-components'
import { Info } from '@gouvfr-lasuite/ui-components/icons'
import { useState } from 'react'
import { useTranslation } from 'react-i18next'

import type { WhisperXResponse } from '@/features/ai-jobs/api/types.ts'
import './TranscriptDetails.scss'

export function TranscriptDetails({
  transcript,
}: {
  transcript: WhisperXResponse | undefined
}) {
  const { t } = useTranslation('recordings')
  const [isOpen, setIsOpen] = useState(false)

  const metadata = transcript?.schema_version === 1 ? transcript.metadata : null
  if (!metadata) return null

  const language = metadata.transcription_language

  const detailsContent = (
    <span className="transcript__details">
      <span className="transcript__details-field">
        <strong>{t('transcript.model')}</strong>
        <br />
        {metadata.transcription_model}
      </span>
      {language !== undefined && (
        <span className="transcript__details-field">
          <strong>{t('transcript.requestedLanguage')}</strong>
          <br />
          {language === null
            ? t('transcript.automaticDetection')
            : t(`actions.changeLanguageModal.languageOptions.${language}`, {
                defaultValue: language,
              })}
        </span>
      )}
      {metadata.diarization_num_speakers !== undefined && (
        <span className="transcript__details-field">
          <strong>{t('transcript.requestedSpeakerCount')}</strong>
          <br />
          {metadata.diarization_num_speakers ??
            t('transcript.automaticDetection')}
        </span>
      )}
      {metadata.transcription_prompt && (
        <span className="transcript__details-field">
          <strong>{t('transcript.prompt')}</strong>
          <br />
          {metadata.transcription_prompt}
        </span>
      )}
    </span>
  )

  return (
    <div className="transcript__details-control">
      <Tooltip
        className="transcript__details-tooltip"
        content={detailsContent}
        placement="left"
      >
        <Button
          aria-label={t('transcript.details')}
          aria-haspopup="dialog"
          color="neutral"
          icon={<Info aria-hidden="true" size={16} />}
          onClick={() => setIsOpen(true)}
          size="nano"
          type="button"
          variant="tertiary"
        />
      </Tooltip>
      <Modal
        isOpen={isOpen}
        onClose={() => setIsOpen(false)}
        size={ModalSize.SMALL}
        title={t('transcript.details')}
      >
        {detailsContent}
      </Modal>
    </div>
  )
}
