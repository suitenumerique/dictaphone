import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'
import type {
  ModalDefaultVariantProps,
  SelectProps,
} from '@gouvfr-lasuite/ui-components'
import { TranscriptionOptionsModal } from './TranscriptionOptionsModal'

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}))

vi.mock('@/api/useConfig', () => ({
  useConfig: () => ({ data: { recording_max_participant_count: 7 } }),
}))

vi.mock('@gouvfr-lasuite/ui-components', () => ({
  Button: 'button',
  Modal: ({
    children,
    rightActions,
    stickyFooter,
    preventClose,
    closeOnEsc,
    closeOnClickOutside,
  }: ModalDefaultVariantProps) => (
    <div
      data-sticky-footer={stickyFooter}
      data-prevent-close={preventClose}
      data-close-on-esc={closeOnEsc}
      data-close-on-click-outside={closeOnClickOutside}
    >
      {children}
      {rightActions}
    </div>
  ),
  ModalSize: { SMALL: 'small' },
  Select: ({
    value,
    options,
    variant,
    fullWidth,
    labelDescription,
  }: SelectProps) => (
    <select
      value={String(value)}
      data-variant={variant}
      data-full-width={fullWidth}
      data-description={labelDescription}
      onChange={() => {}}
    >
      {options.map(({ value, label, disabled }) => (
        <option key={value} value={value} disabled={disabled}>
          {label}
        </option>
      ))}
    </select>
  ),
}))

describe('TranscriptionOptionsModal', () => {
  it('requires an explicit action to dismiss the post-recording dialog', () => {
    const markup = renderToStaticMarkup(
      <TranscriptionOptionsModal
        mode="recording"
        initialLanguage="en"
        onClose={() => {}}
        onConfirm={() => {}}
      />
    )

    expect(markup).toContain('data-prevent-close="true"')
    expect(markup).toContain('data-close-on-esc="false"')
    expect(markup).toContain('data-close-on-click-outside="false"')
    expect(markup).toContain('record:participantCount.skip')
  })

  it('shows both options and prefills the values from the transcript being changed', () => {
    const markup = renderToStaticMarkup(
      <TranscriptionOptionsModal
        mode="retry"
        previousJob={{
          status: 'success',
          language: 'en',
          participant_count: 3,
        }}
        onClose={() => {}}
        onConfirm={() => {}}
      />
    )

    expect(markup).toContain('data-close-on-esc="true"')
    expect(markup).toContain('data-close-on-click-outside="true"')
    expect(markup).toContain('data-sticky-footer="true"')
    expect(markup).toContain('data-variant="classic" data-full-width="true"')
    expect(markup).toContain('record:transcriptionLanguageDescription')
    expect(markup).toContain('record:participantCount.description')
    expect(markup).toContain('value="en" selected=""')
    expect(markup).toContain('value="3" selected=""')
    expect(markup).toContain('<option value="7">7</option>')
    expect(markup).not.toContain('<option value="8">8</option>')
    expect(markup).toContain('<button disabled="">actions.retry.label</button>')
  })

  it('uses the same layout for language-only regeneration', () => {
    const markup = renderToStaticMarkup(
      <TranscriptionOptionsModal
        mode="retry"
        previousJob={{ status: 'failed', language: 'en', participant_count: 3 }}
        showParticipantCount={false}
        onClose={() => {}}
        onConfirm={() => {}}
      />
    )

    expect(markup).toContain('data-sticky-footer="true"')
    expect(markup).toContain('data-variant="classic" data-full-width="true"')
    expect(markup).toContain('value="fr" selected=""')
    expect(markup).not.toContain('record:participantCount.title')
    expect(markup).toContain('<button>actions.retry.label</button>')
  })
})
