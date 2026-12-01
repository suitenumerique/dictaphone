import { afterEach, expect, it, vi } from 'vitest'
import {
  acquireRecordingLock,
  recordingDirectory,
  withRecordingLock,
} from './opfs'

afterEach(() => vi.unstubAllGlobals())

it('opens OPFS within the account directory', async () => {
  const ownerDirectory = {}
  const openOwnerDirectory = vi.fn().mockResolvedValue(ownerDirectory)
  const getDirectoryHandle = vi.fn().mockResolvedValue({
    getDirectoryHandle: openOwnerDirectory,
  })
  vi.stubGlobal('navigator', {
    storage: { getDirectory: async () => ({ getDirectoryHandle }) },
  })

  await expect(recordingDirectory('account-a')).resolves.toBe(ownerDirectory)
  expect(getDirectoryHandle).toHaveBeenCalledExactlyOnceWith(
    'web-recordings-v2',
    {
      create: false,
    }
  )
  expect(openOwnerDirectory).toHaveBeenCalledWith('account-a', {
    create: false,
  })
})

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
    'web-recordings-v2/example',
    { ifAvailable: true },
    expect.any(Function)
  )
})
