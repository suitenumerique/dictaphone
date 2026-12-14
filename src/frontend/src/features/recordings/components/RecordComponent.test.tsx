// @vitest-environment happy-dom
import type {
  ButtonProps,
  ModalDefaultVariantProps,
  SelectProps,
} from '@gouvfr-lasuite/ui-components'
import { act, type ReactNode } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { Route } from 'wouter'
import { fetchApi } from '@/api/fetchApi'
import {
  createPendingAudioFile,
  markUploadEnded,
  uploadFile,
} from '@/features/files/api/createFile'
import type { RecorderManager } from '../recorder/RecorderManager'
import type { RecorderLifecycleState } from '../recorder/types'
import { openRecording } from '../recorder/opfs'
import { readRecordingMetadata } from '../recorder/opfsMetadata'
import { inspectRecording } from '../recorder/recoverOgg'
import { useLocalRecordingsStore } from '../store/useLocalRecordingsStore'
import { Toaster } from '@/features/ui/components/toaster/Toaster'
import { useSettingsStore } from '@/features/settings/settingsStore'
import RecordComponent from './RecordComponent'

const config = vi.hoisted(() => ({
  recording_participant_count_enabled: true,
  audio_recording: { max_duration_seconds: 0 },
}))

vi.mock('@/api/useConfig', () => ({ useConfig: () => ({ data: config }) }))
vi.mock('@/api/fetchApi', () => ({ fetchApi: vi.fn() }))
vi.mock('@/features/files/api/createFile', () => ({
  createPendingAudioFile: vi.fn(),
  markUploadEnded: vi.fn(),
  uploadFile: vi.fn(),
}))
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: String }) }))
vi.mock('@gouvfr-lasuite/ui-components', () => ({
  Button: ({ children, disabled, onClick }: ButtonProps) => (
    <button disabled={disabled} onClick={onClick}>
      {children}
    </button>
  ),
  DropdownMenu: ({ children }: { children: ReactNode }) => children,
  Modal: ({ children, rightActions }: ModalDefaultVariantProps) => (
    <div role="dialog">
      {children}
      {rightActions}
    </div>
  ),
  ModalSize: { SMALL: 'small' },
  Select: ({ label, value, options, onChange }: SelectProps) => (
    <select aria-label={label} value={String(value)} onChange={onChange}>
      {options.map((option) => (
        <option key={option.value} value={option.value}>
          {option.label}
        </option>
      ))}
    </select>
  ),
}))
vi.mock('@gouvfr-lasuite/ui-components/icons', () => ({
  ChevronDown: () => null,
}))
vi.mock('./SignalLevelMeter', () => ({ SignalLevelMeter: () => null }))

vi.mock('../recorder/AudioInputManager', () => ({
  AudioInputManager: class {
    subscribe = () => () => {}
    getPermissionState = async () => 'granted'
    dispose = () => {}
  },
}))
vi.mock('../recorder/RecordingStorageMonitor', () => ({
  estimateRecordingCapacity: async () => undefined,
  requestPersistentStorage: () => {},
  STORAGE_CHECK_INTERVAL_MS: 10_000,
}))
vi.mock('../recorder/RecorderManager', () => ({
  supportsOpusRecording: async () => true,
  RecorderManager: class {
    private id = ''
    private state: RecorderLifecycleState = 'idle'

    constructor(
      _inputs: ConstructorParameters<typeof RecorderManager>[0],
      private callbacks: ConstructorParameters<typeof RecorderManager>[1]
    ) {}

    getState = () => this.state
    getAnalyserNode = () => null
    getWrittenBytes = () => audio.file.size
    dispose = async () => {}

    private setState(state: RecorderLifecycleState) {
      this.state = state
      this.callbacks.onStateChange(state)
    }

    async start(id: string) {
      this.id = id
      this.setState('recording')
    }

    async stop() {
      this.setState('stopping')
      this.callbacks.onFinished(this.id, audio, false)
      this.setState('stopped')
      return true
    }
  },
}))

vi.mock('../recorder/opfs', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../recorder/opfs')>()),
  openRecording: vi.fn(),
  deleteRecordingFile: vi.fn(),
  withRecordingLock: async (_id: string, operation: () => Promise<unknown>) =>
    operation(),
}))
vi.mock('../recorder/recoverOgg', () => ({
  inspectRecording: vi.fn(),
  forgetInspectedRecording: vi.fn(),
}))

const audio = {
  file: new File(['recorded audio'], 'recording.ogg', { type: 'audio/ogg' }),
  durationMs: 1000,
}
const pendingFile = {
  id: 'server-file',
  creator: { id: 'owner' },
  policy: '/storage',
  acl: null,
} as Awaited<ReturnType<typeof createPendingAudioFile>>

let root: Root
let container: HTMLDivElement

beforeEach(() => {
  vi.clearAllMocks()
  vi.useFakeTimers()
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  config.audio_recording.max_duration_seconds = 0
  localStorage.clear()
  history.replaceState(null, '', '/record')
  useLocalRecordingsStore.setState({
    recordingsById: {},
    activeOwnerId: 'owner',
  })
  useSettingsStore.setState({ newTranscriptionLanguage: null })
  vi.mocked(fetchApi).mockResolvedValue({ id: 'owner' })
  vi.mocked(openRecording).mockResolvedValue(audio.file)
  vi.mocked(inspectRecording).mockResolvedValue({ audio, empty: false })
  vi.mocked(createPendingAudioFile).mockResolvedValue(pendingFile)
  container = document.body.appendChild(document.createElement('div'))
  root = createRoot(container)
})

afterEach(async () => {
  await act(async () => root.unmount())
  container.remove()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

async function startRecording() {
  await act(async () => {
    root.render(
      <>
        <Route path="/record" component={RecordComponent} />
        <Toaster />
      </>
    )
  })
  await act(async () => vi.advanceTimersByTimeAsync(0))
  expect(container.textContent).toContain('record:status.recordingInProgress')
  return Object.values(useLocalRecordingsStore.getState().recordingsById)[0].id
}

async function clickButton(label: string) {
  const button = [...container.querySelectorAll('button')].find((item) =>
    item.textContent?.includes(label)
  )
  expect(button).toBeDefined()
  await act(async () => button!.click())
}

async function chooseTranscriptionOptions() {
  const language = container.querySelector<HTMLSelectElement>(
    'select[aria-label="actions.changeLanguageModal.selectLangLabel"]'
  )!
  await act(async () => {
    language.value = 'en'
    language.dispatchEvent(new Event('change', { bubbles: true }))
  })
  await clickButton('3')
}

describe('recording upload handoff', () => {
  it.each([
    {
      action: 'confirm',
      button: 'continue',
      language: 'en',
      participantCount: 3,
    },
    { action: 'skip', button: 'skip', language: 'fr', participantCount: null },
  ])(
    'waits for the user to $action before uploading',
    async ({ button, language, participantCount }) => {
      const id = await startRecording()
      await clickButton('record:stopRecording')

      expect(container.querySelector('[role="dialog"]')).not.toBeNull()
      expect(
        useLocalRecordingsStore.getState().getRecordingById(id)?.status
      ).toBe('exited')
      expect(createPendingAudioFile).not.toHaveBeenCalled()
      expect(uploadFile).not.toHaveBeenCalled()

      await chooseTranscriptionOptions()
      let metadataAtUpload
      vi.mocked(createPendingAudioFile).mockImplementationOnce(async () => {
        metadataAtUpload = readRecordingMetadata(id)
        return pendingFile
      })
      await clickButton(`record:participantCount.${button}`)

      expect(createPendingAudioFile).toHaveBeenCalledExactlyOnceWith(
        expect.objectContaining({ language, participantCount })
      )
      expect(metadataAtUpload).toMatchObject({ language, participantCount })
      expect(uploadFile).toHaveBeenCalledOnce()
      expect(markUploadEnded).toHaveBeenCalledOnce()
      expect(location.pathname).toBe('/recordings')
    }
  )

  it('warns when storage is full and still uploads with the selected options', async () => {
    await startRecording()
    await clickButton('record:stopRecording')
    await chooseTranscriptionOptions()
    const setItem = localStorage.setItem
    Object.defineProperty(localStorage, 'setItem', {
      configurable: true,
      value() {
        throw new DOMException('Storage is full', 'QuotaExceededError')
      },
    })

    try {
      await clickButton('record:participantCount.continue')
    } finally {
      Object.defineProperty(localStorage, 'setItem', { value: setItem })
    }

    expect(createPendingAudioFile).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({ language: 'en', participantCount: 3 })
    )
    expect(uploadFile).toHaveBeenCalledOnce()
    expect(location.pathname).toBe('/recordings')
    expect(container.textContent).toContain(
      'record:alerts.transcriptionOptionsNotSaved'
    )
  })

  it('uploads a duration split with the defaults and starts the next segment without prompting', async () => {
    config.audio_recording.max_duration_seconds = 1
    const id = await startRecording()
    await act(async () => vi.advanceTimersByTimeAsync(1000))

    expect(container.querySelector('[role="dialog"]')).toBeNull()
    expect(createPendingAudioFile).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({ language: 'fr', participantCount: undefined })
    )
    expect(uploadFile).toHaveBeenCalledOnce()
    expect(useLocalRecordingsStore.getState().getRecordingById(id)).toBeNull()
    expect(
      Object.values(useLocalRecordingsStore.getState().recordingsById)
    ).toEqual([expect.objectContaining({ status: 'recording' })])
    expect(location.pathname).toBe('/record')
  })
})
