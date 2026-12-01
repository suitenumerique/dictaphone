import { useUploadsPaused } from '@/api/rateLimits'
import {
  canAccessLocalRecording,
  createLocalRecordingFile,
  discoverLocalRecordings,
  hasLocalAudio,
  useLocalRecordingsStore,
} from '@/features/recordings/store/useLocalRecordingsStore.ts'
import { Button, Tooltip } from '@gouvfr-lasuite/ui-components'
import { intervalToDuration } from 'date-fns'
import { Fragment, useEffect, useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'
import {
  DropdownMenu,
  HorizontalSeparator,
  Spinner,
} from '@gouvfr-lasuite/ui-components'
import {
  Download,
  Retry,
  Trash,
  Warning,
} from '@gouvfr-lasuite/ui-components/icons'
import { CircularProgress } from '@/features/ui/components/circular-progress/CircularProgress'
import type { StoredRecording } from '@/features/recordings/recorder/types'

const downloadFile = (file: File) => {
  const objectUrl = URL.createObjectURL(file)
  const link = document.createElement('a')
  link.href = objectUrl
  link.download = file.name
  link.style.display = 'none'

  document.body.appendChild(link)
  link.click()
  document.body.removeChild(link)

  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 10000)
}

export function RecoverList({ addEndSeparator }: { addEndSeparator: boolean }) {
  const { t } = useTranslation(['recordings', 'shared', 'upload'])
  const uploadsPaused = useUploadsPaused()
  const ownerId = useLocalRecordingsStore((state) => state.activeOwnerId)
  const [openDropdownId, setOpenDropdownId] = useState<string | null>(null)
  const recordingsById = useLocalRecordingsStore(
    (state) => state.recordingsById
  )
  const [actionError, setActionError] = useState<{
    ownerId: string
    recording: StoredRecording
  } | null>(null)
  useEffect(() => {
    if (!ownerId) return
    const refresh = () => {
      if (document.visibilityState === 'visible') void discoverLocalRecordings()
    }
    refresh()
    // A crashed tab cannot notify this tab that its recording lock was released.
    const timer = window.setInterval(refresh, 5000)
    document.addEventListener('visibilitychange', refresh)
    return () => {
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', refresh)
    }
  }, [ownerId])

  const queuedRecordings = useMemo(
    () =>
      Object.values(recordingsById)
        .filter(
          (recording) =>
            canAccessLocalRecording(recording, ownerId) &&
            (recording.status === 'damaged' ||
              ((recording.status === 'stopped' ||
                recording.status === 'uploading' ||
                recording.status === 'exited' ||
                recording.status === 'upload_failed') &&
                hasLocalAudio(recording)))
        )
        .sort((a, b) => b.updatedAt - a.updatedAt),
    [recordingsById, ownerId]
  )

  const showActionError =
    actionError?.ownerId === ownerId &&
    queuedRecordings.includes(actionError.recording)
  if (actionError && !showActionError) setActionError(null)

  if (!ownerId || queuedRecordings.length === 0) {
    return null
  }

  const reportActionError = (recording: StoredRecording) => {
    const store = useLocalRecordingsStore.getState()
    if (
      store.activeOwnerId === ownerId &&
      store.getRecordingById(recording.id) === recording
    )
      setActionError({ ownerId, recording })
  }

  return (
    <section
      className="recordings-recovery-alert"
      aria-label={t('recordings:localQueue.title')}
    >
      {showActionError && (
        <p role="alert">{t('recordings:localQueue.actionError')}</p>
      )}
      <div className="recordings-recovery-alert__list" role="list">
        {queuedRecordings.map((recording, recordingIdx) => {
          const isDamaged = recording.status === 'damaged'
          const isUploading = recording.status === 'uploading'
          const isPaused = uploadsPaused && recording.status === 'stopped'
          const isPendingUpload =
            isUploading || (recording.status === 'stopped' && !isPaused)
          const isFailed =
            isDamaged ||
            isPaused ||
            recording.status === 'upload_failed' ||
            recording.status === 'exited'

          const tooltipLabel = isDamaged
            ? t('recordings:localQueue.damaged')
            : isPaused
              ? t('upload:rateLimit.paused')
              : recording.status === 'upload_failed'
                ? t('recordings:localQueue.tooltip.failedToUpload')
                : recording.status === 'exited'
                  ? t('recordings:localQueue.tooltip.interrupted')
                  : 'Unknown error'

          return (
            <Fragment key={recording.id}>
              {recordingIdx > 0 && <HorizontalSeparator withPadding={false} />}
              <article
                className="recordings-recovery-alert__item"
                role="listitem"
              >
                <div className="recordings-recovery-alert__item-left">
                  <div className="recordings-recovery-alert__item-status">
                    {isUploading ? (
                      <CircularProgress
                        progress={recording.uploadProgress}
                        status={'uploading'}
                      />
                    ) : isPendingUpload ? (
                      <span
                        role="status"
                        aria-label={t(
                          'recordings:transcript.statusPreview.pending'
                        )}
                      >
                        <Spinner />
                      </span>
                    ) : (
                      <Tooltip content={tooltipLabel}>
                        <span
                          role="img"
                          aria-label={tooltipLabel}
                          className="warning"
                        >
                          <Warning />
                        </span>
                      </Tooltip>
                    )}
                  </div>
                  <div className="recordings-recovery-alert__item-info">
                    <div className="recordings-recovery-alert__item-title-row">
                      <span className="recordings-recovery-alert__item-title">
                        {t('recordings:localQueue.recordingLabel', {
                          value: recording.createdAt,
                        })}
                      </span>
                    </div>
                    {isPaused && (
                      <p>
                        {t('upload:rateLimit.paused')}{' '}
                        {t('upload:rateLimit.saved')}
                      </p>
                    )}
                    {isPaused &&
                      recording.ownerId &&
                      recording.finalizationFileId && (
                        <p>{t('upload:rateLimit.finalizing')}</p>
                      )}
                    {isDamaged && <p>{t('recordings:localQueue.damaged')}</p>}
                    <div className="recordings-recovery-alert__item-meta">
                      {!isDamaged && (
                        <>
                          <span>
                            {t('shared:utils.duration', {
                              duration: intervalToDuration({
                                start: 0,
                                end: Math.max(recording.durationMs, 1000),
                              }),
                            })}
                          </span>
                          <span>•</span>
                        </>
                      )}
                      <span>
                        {t('shared:utils.formatDateTime', {
                          value: recording.createdAt,
                        })}
                      </span>
                    </div>
                  </div>
                </div>
                <div className="recordings-recovery-alert__actions">
                  {isFailed && (
                    <>
                      {!isDamaged && (
                        <Button
                          size="small"
                          variant="tertiary"
                          color="neutral"
                          disabled={isUploading || uploadsPaused}
                          aria-label={t(
                            'recordings:localQueue.actions.retryAriaLabel'
                          )}
                          onClick={() =>
                            useLocalRecordingsStore
                              .getState()
                              .requestUpload(recording.id)
                          }
                          icon={<Retry size="small" />}
                        >
                          {t('recordings:localQueue.actions.retry')}
                        </Button>
                      )}
                      <DropdownMenu
                        isOpen={openDropdownId === recording.id}
                        onOpenChange={(open) =>
                          setOpenDropdownId(open ? recording.id : null)
                        }
                        options={[
                          {
                            label: t(
                              isDamaged
                                ? 'recordings:localQueue.actions.downloadOriginal'
                                : 'recordings:localQueue.actions.download'
                            ),
                            icon: <Download size="small" />,
                            callback: () => {
                              setOpenDropdownId(null)
                              setActionError(null)
                              void createLocalRecordingFile(recording.id)
                                .then(downloadFile)
                                .catch(() => reportActionError(recording))
                            },
                          },
                          {
                            label: t('recordings:localQueue.actions.discard'),
                            icon: <Trash size="small" />,
                            callback: () => {
                              const shouldDiscard = window.confirm(
                                t('recordings:localQueue.confirmDiscard')
                              )
                              if (!shouldDiscard) {
                                return
                              }
                              setOpenDropdownId(null)
                              setActionError(null)
                              void useLocalRecordingsStore
                                .getState()
                                .removeRecording(recording.id)
                                .catch(() => reportActionError(recording))
                            },
                          },
                        ]}
                      >
                        <Button
                          size="small"
                          variant="tertiary"
                          color="neutral"
                          disabled={isUploading}
                          onClick={() =>
                            setOpenDropdownId(
                              openDropdownId === recording.id
                                ? null
                                : recording.id
                            )
                          }
                          aria-label={t('actions.moreOptionsAriaLabel', {
                            title: t('recordings:localQueue.recordingLabel', {
                              value: recording.createdAt,
                            }),
                          })}
                          icon={
                            <span
                              className="material-icons more"
                              aria-hidden="true"
                            >
                              more_horiz
                            </span>
                          }
                        />
                      </DropdownMenu>
                    </>
                  )}
                </div>
              </article>
            </Fragment>
          )
        })}
      </div>
      {addEndSeparator && (
        <div className="recordings-recovery-alert__list__end-separator">
          <HorizontalSeparator withPadding={false} />
        </div>
      )}
    </section>
  )
}
