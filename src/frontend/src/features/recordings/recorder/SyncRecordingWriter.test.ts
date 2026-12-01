import { describe, expect, it, vi } from 'vitest'
import {
  SyncRecordingWriter,
  type SyncAccessHandle,
} from './SyncRecordingWriter'

function setup() {
  const handle = {
    write: vi.fn<SyncAccessHandle['write']>((data) => data.length),
    flush: vi.fn(),
    close: vi.fn(),
  }
  return { handle, writer: new SyncRecordingWriter(handle) }
}

describe('SyncRecordingWriter', () => {
  it('retries short writes at the exact next offset and flushes dirty bytes only', () => {
    const { handle, writer } = setup()
    handle.write.mockReturnValueOnce(2)
    writer.append(Uint8Array.of(1, 2, 3, 4), 0)
    writer.append(Uint8Array.of(5), 4)
    expect(
      handle.write.mock.calls.map(([bytes, { at }]) => [[...bytes], at])
    ).toEqual([
      [[1, 2, 3, 4], 0],
      [[3, 4], 2],
      [[5], 4],
    ])
    expect(writer.flush()).toBe(true)
    expect(writer.bytes).toBe(5)
    expect(writer.flush()).toBe(false)
    expect(handle.flush).toHaveBeenCalledOnce()
  })

  it('rejects gaps and zero progress without attempting further writes', () => {
    const { handle, writer } = setup()
    expect(() => writer.append(Uint8Array.of(1), 1)).toThrow('position')
    expect(handle.write).not.toHaveBeenCalled()
    handle.write.mockReturnValueOnce(1).mockReturnValueOnce(0)
    expect(() => writer.append(Uint8Array.of(1, 2), 0)).toThrow('progress')
    expect(writer.bytes).toBe(1)
    expect(handle.write).toHaveBeenCalledTimes(2)
  })

  it('propagates quota and flush errors and does not acknowledge a failed flush', () => {
    const { handle, writer } = setup()
    const quota = new DOMException('Disk full', 'QuotaExceededError')
    handle.write.mockImplementationOnce(() => {
      throw quota
    })
    expect(() => writer.append(Uint8Array.of(1), 0)).toThrow(quota)
    writer.append(Uint8Array.of(1), 0)
    handle.flush.mockImplementationOnce(() => {
      throw quota
    })
    expect(() => writer.flush()).toThrow(quota)
    expect(writer.flush()).toBe(true)
    expect(handle.flush).toHaveBeenCalledTimes(2)
  })
})
