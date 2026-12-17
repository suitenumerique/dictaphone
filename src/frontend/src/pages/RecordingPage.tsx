import { addErrorToast } from '@/features/ui/components/RateLimitNotice'
import { useCooldown } from '@/api/useCooldown'
import ConnectedLayout from '@/layout/ConnectedLayout.tsx'
import { useGetFile } from '@/features/files/api/getFile.ts'
import {
  AudioPlayer,
  AudioPlayerHandle,
} from '@/features/ui/preview/audio-player/AudioPlayer.tsx'
import { useCallback, useMemo, useRef, useState } from 'react'
import { Transcript } from '@/features/recordings/components/Transcript.tsx'
import { TranscriptDetails } from '@/features/recordings/components/TranscriptDetails.tsx'
import { getMainAiJobs } from '@/features/ai-jobs/utils/getMainAiJobs.ts'
import { Badge, Spinner, useResponsive } from '@gouvfr-lasuite/ui-components'
import {
  ArrowLeft,
  ArrowUpRight,
  Calendar2,
  Clock,
  ClockArrowCirclepath,
  Copy,
} from '@gouvfr-lasuite/ui-components/icons'
import { useTranslation } from 'react-i18next'
import { FileActionMenu } from '@/features/recordings/components/FileActionMenu.tsx'
import {
  Button,
  Modal,
  ModalSize,
  Tooltip,
} from '@gouvfr-lasuite/ui-components'
import { ApiAiJob } from '@/features/ai-jobs/api/types.ts'
import {
  useCreateInDocsMutation,
  useOpenInDocsMutation,
  useTranscript,
} from '@/features/ai-jobs/api/fetch.ts'
import { useLocation } from 'wouter'
import { intervalToDuration } from 'date-fns'
import {
  buildTranscriptMarkdown,
  TranscriptViewSegment,
} from '@/features/ai-jobs/utils/transcript.ts'
import {
  addToast,
  ToasterItem,
} from '@/features/ui/components/toaster/Toaster.tsx'
import { useConfig } from '@/api/useConfig'
import { useTranscriptAction } from '@/features/recordings/hooks/useTranscriptAction'

function OpenInDocsButton({
  docsIntegrationEnabled,
  lastAiJobTranscript,
}: {
  docsIntegrationEnabled: boolean
  lastAiJobTranscript: ApiAiJob | null
}) {
  const { t } = useTranslation('recordings')
  const { isBlocked: docsBlocked } = useCooldown('docsCreate')
  const openInDocs = useOpenInDocsMutation()
  const createInDocs = useCreateInDocsMutation()

  const showCreateDocsError = useCallback(
    (error: unknown) => addErrorToast(error, t('transcript.createInDocsError')),
    [t]
  )
  const showOpenDocsError = useCallback(
    (error: unknown) => addErrorToast(error, t('transcript.openInDocsError')),
    [t]
  )

  const canOpenInDocs =
    docsIntegrationEnabled && lastAiJobTranscript?.status === 'success'

  const handleOpenInDocs = useCallback(() => {
    if (!canOpenInDocs || !lastAiJobTranscript?.id) {
      return
    }

    if (lastAiJobTranscript.docs_app_id) {
      openInDocs.mutate(lastAiJobTranscript, {
        onSuccess: (res) => window.open(res.doc_url, '_blank'),
        onError: showOpenDocsError,
      })
      return
    }

    createInDocs.mutate(lastAiJobTranscript, {
      onSuccess: (res) => window.open(res.doc_url, '_blank'),
      onError: showCreateDocsError,
    })
  }, [
    canOpenInDocs,
    createInDocs,
    lastAiJobTranscript,
    openInDocs,
    showCreateDocsError,
    showOpenDocsError,
  ])
  const { isMobile } = useResponsive()
  const isDocsActionPending = openInDocs.isPending || createInDocs.isPending

  if (!docsIntegrationEnabled) return null

  return (
    <>
      <Button
        onClick={handleOpenInDocs}
        size="small"
        variant="secondary"
        disabled={
          isDocsActionPending ||
          !canOpenInDocs ||
          (!lastAiJobTranscript?.docs_app_id && docsBlocked)
        }
        aria-label={t('transcript.openInDocsCta')}
        icon={<ArrowUpRight />}
      >
        {!isMobile ? t('transcript.openInDocsCta') : null}
      </Button>
      <Modal
        size={ModalSize.SMALL}
        isOpen={createInDocs.isPending}
        onClose={() => undefined}
        preventClose={true}
        closeOnEsc={false}
        closeOnClickOutside={false}
        title={t('createInDocsModal.title')}
        hideCloseButton={true}
      >
        <Spinner />
        <p>{t('createInDocsModal.description')}</p>
      </Modal>
    </>
  )
}

export default function RecordingPage({
  recordingId,
}: {
  recordingId: string
}) {
  const { t } = useTranslation(['recordings', 'shared', 'layout'])
  const [, navigate] = useLocation()
  const playerRef = useRef<AudioPlayerHandle>(null)
  const [currentTime, setCurrentTime] = useState(0)
  const [transcriptSegments, setTranscriptSegments] = useState<
    TranscriptViewSegment[]
  >([])

  const recordingQ = useGetFile(recordingId)
  const recording = recordingQ.data
  const { data } = useConfig()
  const transcriptAction = useTranscriptAction()

  const { lastAiJobTranscript } = useMemo(
    () => getMainAiJobs(recordingQ.data?.ai_jobs),
    [recordingQ.data?.ai_jobs]
  )

  const transcriptQ = useTranscript(lastAiJobTranscript)

  const seekTo = useCallback((seconds: number) => {
    playerRef.current?.seekTo(seconds)
    setCurrentTime(seconds)
  }, [])
  const { isMobile } = useResponsive()

  const transcriptMarkdown = useMemo(() => {
    if (!recording) return null
    return buildTranscriptMarkdown({
      title: recording.title,
      transcriptSegments,
      speakerLabel: t('transcript.speaker'),
    })
  }, [recording, transcriptSegments, t])
  const isTranscriptCopyDisabled =
    lastAiJobTranscript?.status !== 'success' || !transcriptMarkdown

  const handleCopy = useCallback(() => {
    navigator.clipboard
      .writeText(transcriptMarkdown!)
      .then(() => {
        addToast(
          <ToasterItem type="info">{t('transcript.copySuccess')}</ToasterItem>
        )
      })
      .catch(() => {
        addToast(
          <ToasterItem type="error">{t('transcript.copyError')}</ToasterItem>
        )
      })
  }, [t, transcriptMarkdown])

  if (recordingQ.isPending) {
    return (
      <ConnectedLayout pageTitle={t('layout:pageTitles.loading')}>
        <div />
      </ConnectedLayout>
    )
  }

  if (!recording || recording.deleted_at !== null) {
    return (
      <ConnectedLayout pageTitle={t('layout:pageTitles.recordingNotFound')}>
        <div className="recording-page__not-found">
          <span className="material-icons" aria-hidden="true">
            search_off
          </span>
          {t('notFound')}
        </div>
      </ConnectedLayout>
    )
  }

  return (
    <ConnectedLayout pageTitle={recording.title}>
      <div className="recording-page">
        <div className="recording-page__header">
          <div className="recording-page__actions-buttons">
            <Button
              aria-label={t('shared:actions.back')}
              variant="bordered"
              icon={<ArrowLeft />}
              size="small"
              onClick={() => navigate('/recordings')}
            >
              {t('shared:actions.back')}
            </Button>

            <div className="recording-page__actions-buttons__right">
              {!isMobile &&
                (transcriptAction ? (
                  <Button
                    size="small"
                    variant="secondary"
                    icon={<ArrowUpRight />}
                    disabled={isTranscriptCopyDisabled}
                    onClick={() => {
                      if (transcriptMarkdown) {
                        void transcriptAction.run(transcriptMarkdown)
                      }
                    }}
                  >
                    <span className="recording-page__transcript-action-label">
                      {transcriptAction.label}
                      {transcriptAction.logo(isTranscriptCopyDisabled)}
                    </span>
                  </Button>
                ) : (
                  <>
                    <Button
                      aria-label={t('shared:actions.copyText')}
                      size="small"
                      variant="tertiary"
                      color="neutral"
                      icon={<Copy />}
                      disabled={isTranscriptCopyDisabled}
                      onClick={handleCopy}
                    >
                      {t('shared:actions.copyText')}
                    </Button>
                    <OpenInDocsButton
                      docsIntegrationEnabled={
                        data?.docs_integration_enabled ?? false
                      }
                      lastAiJobTranscript={lastAiJobTranscript}
                    />
                  </>
                ))}

              <FileActionMenu
                file={recording}
                largeTrigger={isMobile}
                showCopyText={isMobile}
                showTranscriptAction={isMobile}
              />
            </div>
          </div>
          <div className="recording-page__main-content__metadata">
            <h1 className="recording-page__title">{recording.title}</h1>
            <div className="recording-page__metadata-row">
              <div
                className="recording-page__metadata"
                aria-label={t('metadata.ariaLabel')}
              >
                <p className="recording-page__metadata__item">
                  <Calendar2
                    className="recording-page__metadata__item__icon"
                    aria-hidden="true"
                  />
                  <span>
                    {t('shared:utils.formatDate', {
                      value: recording.created_at,
                    })}
                  </span>
                </p>
                <p className="recording-page__metadata__item">
                  <Clock
                    className="recording-page__metadata__item__icon"
                    aria-hidden="true"
                  />
                  <span>
                    {t('shared:utils.duration', {
                      duration: intervalToDuration({
                        start: 0,
                        end:
                          Math.max(recording.duration_seconds || 1, 1) * 1000,
                      }),
                    })}
                  </span>
                </p>
                <Tooltip
                  content={t('metadata.dataPolicyTooltip', {
                    originalDataKeptFor:
                      data?.data_policy?.original_file_data_delete_after_days,
                    transcriptDataKeptFor:
                      data?.data_policy?.file_auto_hard_delete_after_days,
                  })}
                >
                  <p className="recording-page__metadata__item warning">
                    <ClockArrowCirclepath
                      className="recording-page__metadata__item__icon"
                      aria-hidden="true"
                    />
                    <span>
                      {recording.lifecycle_state === 'active'
                        ? t('metadata.audioKeptUntil', {
                            value: recording.original_file_file_delete_at,
                          })
                        : t('metadata.fileKeptUntil', {
                            value: recording.will_auto_delete_at,
                          })}
                    </span>
                  </p>
                </Tooltip>
              </div>
              <TranscriptDetails
                key={lastAiJobTranscript?.id}
                transcript={transcriptQ.data}
              />
            </div>
          </div>
          {recording.lifecycle_state === 'active' && recording.url && (
            <AudioPlayer
              src={recording.playback_url ?? recording.url}
              downloadSrc={recording.url}
              ref={playerRef}
              title={recording.title}
              onTimeUpdate={setCurrentTime}
              durationSecondsEstimate={recording.duration_seconds}
              extraTitle={
                recording.deleted_at ? (
                  <Badge type="warning">{t('deleted')}</Badge>
                ) : undefined
              }
            />
          )}
        </div>
        <div className="recording-page__main-content">
          <Transcript
            lastAiJobTranscript={lastAiJobTranscript}
            transcriptQ={transcriptQ}
            hasAiJobs={recording.ai_jobs.length > 0}
            audioExtractionState={recording.audio_extraction_state}
            seekTo={seekTo}
            currentTime={currentTime}
            setTranscriptSegments={setTranscriptSegments}
          />
        </div>
      </div>
    </ConnectedLayout>
  )
}
