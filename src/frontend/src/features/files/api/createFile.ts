import { fetchApi } from '@/api/fetchApi'
import { ApiFileItem } from '@/features/files/api/types.ts'
import { TranscriptionLanguage } from '@/features/settings/settingsStore'
import { queryClient } from '@/api/queryClient'
import { uploadLimitQueryKey } from './uploadLimit'

const UPLOAD_IDLE_TIMEOUT_MS = 60_000

/**
 * PUT an audio file with progress updates. Abort on cancellation or after a
 * minute without transfer progress, including while awaiting the PUT response.
 */
export const uploadFile = (
  url: string,
  acl: string | null,
  file: File,
  progressHandler: (progress: number) => void,
  signal?: AbortSignal
) =>
  new Promise<void>((resolve, reject) => {
    signal?.throwIfAborted()
    const xhr = new XMLHttpRequest()
    xhr.open('PUT', url)
    if (acl !== null) xhr.setRequestHeader('X-amz-acl', acl)
    xhr.setRequestHeader('Content-Type', file.type)

    let timeout: ReturnType<typeof setTimeout>
    let abortReason: unknown
    const cancel = () => {
      abortReason = signal?.reason
      xhr.abort()
    }
    const finish = (...failure: [] | [unknown]) => {
      clearTimeout(timeout)
      signal?.removeEventListener('abort', cancel)
      if (failure.length) reject(failure[0])
      else resolve()
    }
    const resetTimeout = () => {
      clearTimeout(timeout)
      timeout = setTimeout(() => {
        abortReason = new DOMException(
          'Upload stopped making progress',
          'TimeoutError'
        )
        xhr.abort()
      }, UPLOAD_IDLE_TIMEOUT_MS)
    }

    xhr.onload = () => {
      if (xhr.status < 200 || xhr.status >= 300) {
        finish(new Error(`Upload failed with HTTP ${xhr.status}`))
        return
      }
      finish()
      progressHandler(100)
    }
    xhr.onerror = () => finish(new Error('Audio upload failed'))
    xhr.onabort = () =>
      finish(
        abortReason === undefined
          ? new DOMException('Audio upload aborted', 'AbortError')
          : abortReason
      )
    xhr.upload.onprogress = ({ loaded, total, lengthComputable }) => {
      resetTimeout()
      if (lengthComputable && total > 0)
        progressHandler(Math.floor((loaded / total) * 100))
    }

    signal?.addEventListener('abort', cancel, { once: true })
    resetTimeout()
    try {
      xhr.send(file)
    } catch (error) {
      finish(error)
    }
  })

export const createPendingAudioFile = async ({
  filename,
  durationSeconds,
  createdAt,
  source,
  language,
  participantCount = null,
  signal,
}: {
  filename: string
  durationSeconds: number
  createdAt: string
  source: 'web_recording' | 'web_file_upload'
  language: TranscriptionLanguage
  participantCount?: number | null
  signal?: AbortSignal
}) => {
  const pendingFile = await fetchApi<ApiFileItem>(`/files/`, {
    method: 'POST',
    signal,
    body: JSON.stringify({
      created_at: createdAt,
      filename,
      type: 'audio_recording',
      duration_seconds: durationSeconds,
      source,
      language,
      participant_count: participantCount,
    }),
    rateLimitScope: 'upload',
  }).finally(() => {
    // Refresh after creation rejections so
    // usage changes in another tab also produce the limit alert.
    void queryClient.invalidateQueries({ queryKey: uploadLimitQueryKey })
  })

  if (pendingFile.upload_state !== 'pending') {
    throw new Error('State should be pending right after creation')
  }

  return pendingFile
}

export const markUploadEnded = async (fileId: string, signal?: AbortSignal) => {
  const file = await fetchApi<ApiFileItem>(`/files/${fileId}/upload-ended/`, {
    method: 'POST',
    signal,
    rateLimitScope: 'upload',
  })
  void queryClient.invalidateQueries({ queryKey: uploadLimitQueryKey })
  return file
}

/**
 * Creates a pending file on the server and uploads the audio to storage.
 * Finalization is left to the caller, so it can be retried on its own.
 *
 * @returns The id of the server file, to pass to `markUploadEnded`.
 */
export const transferAudioFile = async ({
  file,
  durationSeconds,
  onProgress,
  createdAt,
  source,
  language,
}: {
  file: File
  durationSeconds: number
  onProgress: (progress: number) => void
  createdAt: string
  source: 'web_recording' | 'web_file_upload'
  language: TranscriptionLanguage
}): Promise<string> => {
  const pendingFile = await createPendingAudioFile({
    filename: file.name,
    durationSeconds,
    createdAt,
    source,
    language,
  })
  await uploadFile(pendingFile.policy, pendingFile.acl, file, onProgress)
  return pendingFile.id
}
