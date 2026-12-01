import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { uploadFile } from './createFile'

class TestRequest {
  static latest: TestRequest
  setRequestHeader = vi.fn()
  open = vi.fn()
  send = vi.fn()
  status = 200
  onload?: () => void
  onabort?: () => void
  upload: {
    onprogress?: (event: {
      loaded: number
      total: number
      lengthComputable: boolean
    }) => void
  } = {}
  abort = vi.fn(() => this.onabort?.())

  constructor() {
    TestRequest.latest = this
  }
}

beforeEach(() => {
  vi.useFakeTimers()
  vi.stubGlobal('XMLHttpRequest', TestRequest)
})
afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

const audio = new File(['audio'], 'recording.ogg', { type: 'audio/ogg' })

it('omits the ACL header when it was omitted from the signed upload', async () => {
  const progress = vi.fn()
  const uploaded = uploadFile('/storage', null, audio, progress)
  const xhr = TestRequest.latest
  expect(xhr.setRequestHeader.mock.calls).toEqual([
    ['Content-Type', 'audio/ogg'],
  ])
  xhr.status = 204
  xhr.onload?.()
  await uploaded
  expect(progress).toHaveBeenLastCalledWith(100)
  expect(vi.getTimerCount()).toBe(0)
})

it('allows ongoing progress and aborts an idle upload', async () => {
  const progress = vi.fn()
  const uploaded = uploadFile('/storage', 'private', audio, progress)
  const timedOut = expect(uploaded).rejects.toMatchObject({
    name: 'TimeoutError',
  })
  const xhr = TestRequest.latest
  await vi.advanceTimersByTimeAsync(59_000)
  xhr.upload.onprogress?.({ loaded: 1, total: 2, lengthComputable: true })
  expect(progress).toHaveBeenCalledWith(50)
  await vi.advanceTimersByTimeAsync(59_000)
  expect(xhr.abort).not.toHaveBeenCalled()
  await vi.advanceTimersByTimeAsync(1000)
  await timedOut
  expect(xhr.abort).toHaveBeenCalledOnce()
  expect(vi.getTimerCount()).toBe(0)
})

it('cancels the request when its owner leaves the session', async () => {
  const controller = new AbortController()
  const uploaded = uploadFile(
    '/storage',
    null,
    audio,
    vi.fn(),
    controller.signal
  )
  const xhr = TestRequest.latest
  controller.abort()
  await expect(uploaded).rejects.toMatchObject({ name: 'AbortError' })
  expect(xhr.abort).toHaveBeenCalledOnce()
  expect(vi.getTimerCount()).toBe(0)
})

it.each([false, 0, '', null, NaN])(
  'rejects with the abort reason %j',
  async (reason) => {
    const controller = new AbortController()
    const uploaded = uploadFile(
      '/storage',
      null,
      audio,
      vi.fn(),
      controller.signal
    )
    controller.abort(reason)
    await expect(uploaded).rejects.toBe(reason)
    expect(vi.getTimerCount()).toBe(0)
  }
)
