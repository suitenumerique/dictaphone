import { expect, it } from 'vitest'
import {
  expectedBytesPerSecond,
  storageCapacity,
} from './RecordingStorageMonitor'

it('stops at zero quota and retains space to finalize', () => {
  const reserve = 1024 * 1024
  expect(storageCapacity(0, 0)).toEqual({ level: 'stop', minutes: 0 })
  expect(storageCapacity(reserve + expectedBytesPerSecond * 120, 0)).toEqual({
    level: 'stop',
    minutes: 2,
  })
  expect(storageCapacity(reserve + expectedBytesPerSecond * 600, 0)).toEqual({
    level: 'warn',
    minutes: 10,
  })
  expect(
    storageCapacity(reserve + expectedBytesPerSecond * 1000, 0).level
  ).toBe('ok')
  expect(
    storageCapacity(
      reserve + expectedBytesPerSecond * 1000,
      expectedBytesPerSecond * 2
    ).level
  ).toBe('warn')
})
