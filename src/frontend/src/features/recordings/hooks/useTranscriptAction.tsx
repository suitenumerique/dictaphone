import { useTranslation } from 'react-i18next'
import { useConfig } from '@/api/useConfig'
import { addErrorToast } from '@/features/ui/components/RateLimitNotice'
import { addToast, ToasterItem } from '@/features/ui/components/toaster/Toaster'

/** Copy the transcript on activation and navigate the new tab only after copying. */
async function copyAndOpen(url: string, markdown: string | Promise<string>) {
  let destination: Window | null = null
  try {
    // Promise-backed clipboard data lets Safari start the write before a menu
    // action's transcript fetch completes and the user activation expires.
    const copy =
      typeof markdown === 'string'
        ? navigator.clipboard.writeText(markdown)
        : typeof ClipboardItem !== 'undefined' && navigator.clipboard?.write
          ? navigator.clipboard.write([
              new ClipboardItem({
                'text/plain': markdown.then(
                  (text) => new Blob([text], { type: 'text/plain' })
                ),
              }),
            ])
          : markdown.then((text) => navigator.clipboard.writeText(text))

    // Reserve the tab during the click since browsers can block delayed opens.
    destination = window.open('about:blank', '_blank')
    if (destination) destination.opener = null
    await copy
  } catch (error) {
    destination?.close()
    throw error
  }
  if (!destination || destination.closed) return false
  destination.location.replace(url)
  return true
}

export function useTranscriptAction() {
  const { data } = useConfig()
  const { t, i18n } = useTranslation('recordings')
  const action = data?.transcript_action
  if (!action) return null

  const locale = (i18n.resolvedLanguage ?? i18n.language).toLowerCase()
  return {
    label:
      action.translations[locale] ??
      action.translations[locale.split('-')[0]] ??
      action.label,
    logo: (isDisabled: boolean) => (
      <img
        className="transcript-action-logo"
        src={(isDisabled ? action.disabled_logo_url : null) ?? action.logo_url}
        alt=""
        width={16}
        height={16}
        referrerPolicy="no-referrer"
      />
    ),
    run: async (markdown: string | Promise<string>) => {
      try {
        const opened = await copyAndOpen(action.url, markdown)
        addToast(
          opened ? (
            <ToasterItem type="info">{t('transcript.copySuccess')}</ToasterItem>
          ) : (
            <ToasterItem type="error">
              {t('transcript.openExternalError')}
            </ToasterItem>
          )
        )
      } catch (error) {
        addErrorToast(error, t('transcript.copyError'))
      }
    },
  }
}
