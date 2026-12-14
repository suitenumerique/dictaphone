import { Button, Select } from '@gouvfr-lasuite/ui-components'
import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import './ParticipantCountModal.scss'

const PRESET_LIMIT = 5
const MAX_VISIBLE_OPTIONS = 100

// Group large configured ranges so the select never has to render every option at once.
function getCountOptions(start: number, end: number) {
  let step = 1
  while (Math.ceil((end - start + 1) / step) > MAX_VISIBLE_OPTIONS) {
    step *= MAX_VISIBLE_OPTIONS
  }

  return Array.from(
    { length: Math.ceil((end - start + 1) / step) },
    (_, index) => {
      const first = start + index * step
      const last = Math.min(first + step - 1, end)
      return first === last
        ? { value: String(first), label: String(first) }
        : { value: `range:${first}:${last}`, label: `${first}–${last}` }
    }
  )
}

export function ParticipantCountPicker({
  maxParticipantCount,
  participantCount,
  onChange,
  disabled = false,
  secondary = false,
}: {
  maxParticipantCount: number
  participantCount: number | null
  onChange: (participantCount: number | null) => void
  disabled?: boolean
  secondary?: boolean
}) {
  const { t } = useTranslation('record')
  const [range, setRange] = useState<[number, number] | null>(null)
  const count = participantCount ?? 0
  const autoOption = { value: '0', label: t('participantCount.auto') }
  const presets = [
    autoOption,
    ...getCountOptions(1, Math.min(PRESET_LIMIT, maxParticipantCount)),
  ]
  const [start, end] =
    range && range[0] <= maxParticipantCount
      ? [range[0], Math.min(range[1], maxParticipantCount)]
      : [1, maxParticipantCount]
  const countOptions = getCountOptions(start, end)
  const options = [autoOption, ...countOptions]
  if (count && !countOptions.some(({ value }) => value === String(count))) {
    options.splice(1, 0, { value: String(count), label: String(count) })
  }
  if (range) {
    options.push({ value: 'all', label: t('participantCount.allCounts') })
  }

  const selectCount = (value: string) => {
    if (value.startsWith('range:')) {
      const [, first, last] = value.split(':')
      setRange([Number(first), Number(last)])
      return
    }

    setRange(null)
    if (value !== 'all') onChange(Number(value) || null)
  }

  return (
    <div className="participant-count-grid">
      {presets.map(({ value, label }) => (
        <Button
          key={value}
          className={
            secondary ? 'participant-count-grid__secondary-preset' : undefined
          }
          disabled={disabled}
          aria-pressed={value === String(count)}
          variant={
            secondary
              ? 'secondary'
              : value === String(count)
                ? 'primary'
                : 'bordered'
          }
          color={value === String(count) ? 'brand' : 'neutral'}
          onClick={() => selectCount(value)}
        >
          {label}
        </Button>
      ))}
      <div className="participant-count-grid__other">
        <Select
          label={t('participantCount.other')}
          fullWidth={secondary}
          value={String(count)}
          options={options}
          clearable={false}
          disabled={disabled}
          onChange={({ target: { value } }) => {
            if (typeof value === 'string') selectCount(value)
          }}
        />
      </div>
    </div>
  )
}
