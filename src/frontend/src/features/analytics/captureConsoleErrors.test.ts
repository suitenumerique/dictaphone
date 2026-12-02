import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { captureConsoleErrors } from './captureConsoleErrors'

const capture = vi.fn()

beforeEach(() => {
  vi.spyOn(console, 'error').mockImplementation(() => {})
  capture.mockReset()
})

afterEach(() => vi.restoreAllMocks())

it('preserves the original error and sends only known diagnostic fields', () => {
  const browserError = console.error
  captureConsoleErrors(capture)
  const error = new DOMException('Storage failed', 'QuotaExceededError')
  const metadata = {
    recordingId: 'id',
    stage: 'storage-open',
    filename: 'meeting.ogg',
    get category() {
      throw new Error('Getter must not be invoked')
    },
  }

  console.error('Capture interrupted', metadata, error)

  expect(browserError).toHaveBeenCalledWith(
    'Capture interrupted',
    metadata,
    error
  )
  expect(capture).toHaveBeenCalledExactlyOnceWith(error, {
    console_message: 'Capture interrupted',
    recordingId: 'id',
    stage: 'storage-open',
  })
})

it('keeps object metadata on console messages without an Error', () => {
  captureConsoleErrors(capture)

  console.error('Capture interrupted', { category: 'StorageError' })

  expect(capture).toHaveBeenCalledExactlyOnceWith('Capture interrupted', {
    category: 'StorageError',
  })
})

it('skips SDK diagnostics and errors logged during exception capture', () => {
  const browserError = console.error
  capture.mockImplementation(() => {
    console.error('Transport failed')
    throw new Error('Transport failed')
  })
  captureConsoleErrors(capture)

  console.error('[PostHog.js] SDK diagnostic', new Error('Internal error'))
  console.error('Capture interrupted')

  expect(browserError).toHaveBeenCalledTimes(3)
  expect(capture).toHaveBeenCalledExactlyOnceWith('Capture interrupted', {})
})

it('limits telemetry during bursts without dropping browser console logs', () => {
  const browserError = console.error
  const now = vi.spyOn(performance, 'now').mockReturnValue(0)
  captureConsoleErrors(capture)

  for (let index = 0; index < 11; index++) console.error('Capture interrupted')
  expect(capture).toHaveBeenCalledTimes(10)
  expect(browserError).toHaveBeenCalledTimes(11)

  now.mockReturnValue(10_000)
  console.error('Capture interrupted')
  expect(capture).toHaveBeenCalledTimes(11)
})
