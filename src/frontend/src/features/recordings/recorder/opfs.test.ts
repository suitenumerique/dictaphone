import { afterEach, expect, it, vi } from 'vitest'
import { acquireRecordingLock, withRecordingLock } from './opfs'

afterEach(() => vi.unstubAllGlobals())

it('keeps recovery out while recording and allows immediate reuse after release', async () => {
  const held = new Set<string>()
  const request = vi.fn(
    async (
      key: string,
      _options: LockOptions,
      callback: (lock: Pick<Lock, 'name'> | null) => Promise<unknown>
    ) => {
      if (held.has(key)) return callback(null)
      held.add(key)
      try {
        return await callback({ name: key })
      } finally {
        held.delete(key)
      }
    }
  )
  vi.stubGlobal('navigator', { locks: { request } })

  const release = await acquireRecordingLock('example')
  await expect(acquireRecordingLock('example')).rejects.toThrow('already open')
  await expect(
    withRecordingLock('example', async () => 'recovered')
  ).resolves.toBeUndefined()
  await expect(
    withRecordingLock('other', async () => 'recovered')
  ).resolves.toBe('recovered')
  await release()
  await expect(
    withRecordingLock('example', async () => 'recovered')
  ).resolves.toBe('recovered')
  expect(request).toHaveBeenCalledWith(
    'web-recordings-v1/example',
    { ifAvailable: true },
    expect.any(Function)
  )
})
