import { Button, Input, Modal, ModalSize } from '@gouvfr-lasuite/ui-components'
import { useState } from 'react'
import { useTranslation } from 'react-i18next'

export function ParticipantCountModal({
  maxParticipantCount,
  onComplete,
}: {
  maxParticipantCount: number
  onComplete: (participantCount: number | null) => void
}) {
  const { t } = useTranslation('record')
  const [value, setValue] = useState('')
  const count = Number(value)
  const isValid =
    /^\d+$/.test(value) && count > 0 && count <= maxParticipantCount

  return (
    <Modal
      isOpen
      size={ModalSize.SMALL}
      title={t('participantCount.title')}
      onClose={() => onComplete(null)}
      rightActions={
        <>
          <Button
            variant="bordered"
            color="neutral"
            onClick={() => onComplete(null)}
          >
            {t('participantCount.skip')}
          </Button>
          <Button disabled={!isValid} onClick={() => onComplete(count)}>
            {t('participantCount.continue')}
          </Button>
        </>
      }
    >
      <Input
        label={t('participantCount.label', { max: maxParticipantCount })}
        inputMode="numeric"
        value={value}
        onChange={(event) => setValue(event.target.value)}
      />
    </Modal>
  )
}
