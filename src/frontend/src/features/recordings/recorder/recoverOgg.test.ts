import { describe, expect, it } from 'vitest'
import { inspectRecording, recoverOgg } from './recoverOgg'

function page(
  sequence: number,
  granule: number,
  payload: Uint8Array,
  flags = 0
) {
  const bytes = new Uint8Array(28 + payload.length)
  const header = new DataView(bytes.buffer)
  bytes.set(new TextEncoder().encode('OggS'))
  bytes[5] = flags
  header.setBigInt64(6, BigInt(granule), true)
  header.setUint32(14, 381, true)
  header.setUint32(18, sequence, true)
  bytes[26] = 1
  bytes[27] = payload.length
  bytes.set(payload, 28)
  // Straightforward bitwise implementation independent of the production lookup table.
  let crc = 0
  for (const byte of bytes) {
    crc ^= byte << 24
    for (let bit = 0; bit < 8; bit++) {
      crc = crc & 0x80000000 ? (crc << 1) ^ 0x04c11db7 : crc << 1
    }
  }
  header.setUint32(22, crc >>> 0, true)
  return bytes
}

const encode = (text: string) => new TextEncoder().encode(text)
const head = new Uint8Array(19)
head.set(encode('OpusHead'))
head[8] = 1
head[9] = 1
new DataView(head.buffer).setUint16(10, 312, true)
// An empty vendor string and zero comments each use a four-byte length field.
const tags = new Uint8Array(16)
tags.set(encode('OpusTags'))
const headers = [page(0, 0, head, 2), page(1, 0, tags)]
// Each silence packet decodes to 960 samples (20 ms).
const silence = Uint8Array.of(0xf8, 0xff, 0xfe)
const audio = page(2, 960, silence)
const final = page(3, 1920, silence, 4)

describe('Ogg recovery', () => {
  it.each([
    final.subarray(0, final.length - 1),
    Uint8Array.from(final, (byte, index) =>
      index === final.length - 1 ? byte ^ 1 : byte
    ),
    page(5, 1920, silence, 4),
  ])(
    'salvages the checksummed prefix and leaves the original intact',
    async (tail) => {
      const original = new Blob([...headers, audio, tail])
      const originalBytes = await original.arrayBuffer()
      const recovered = await recoverOgg(original, 'meeting.ogg')
      expect(recovered?.durationMs).toBe(13.5)
      expect(recovered?.file.size).toBe(
        headers[0].length + headers[1].length + audio.length
      )
      expect(recovered?.file.type).toBe('audio/ogg')
      expect(await original.arrayBuffer()).toEqual(originalBytes)
      const again = await recoverOgg(recovered!.file, 'meeting.ogg')
      expect(again?.durationMs).toBe(13.5)
      expect(await again?.file.arrayBuffer()).toEqual(
        await recovered?.file.arrayBuffer()
      )
    }
  )

  it('keeps already finalized output byte for byte', async () => {
    const original = new Blob([...headers, audio, final])
    const recovered = await recoverOgg(original, 'meeting.ogg')
    expect(recovered?.durationMs).toBe(33.5)
    expect(await recovered?.file.arrayBuffer()).toEqual(
      await original.arrayBuffer()
    )
  })

  it('requires complete headers and audio', async () => {
    expect(await recoverOgg(new Blob(headers), 'meeting.ogg')).toBeNull()
    expect(await recoverOgg(new Blob([audio]), 'meeting.ogg')).toBeNull()
  })
})

it('distinguishes confirmed empty files from unrecognized or truncated audio', async () => {
  for (const parts of [[], [headers[0]], headers]) {
    expect(
      await inspectRecording(new File(parts, 'empty.ogg'), 'empty.ogg')
    ).toEqual({
      audio: null,
      empty: true,
    })
  }
  for (const parts of [[audio], [...headers, audio.subarray(0, -1)]]) {
    expect(
      await inspectRecording(new File(parts, 'invalid.ogg'), 'invalid.ogg')
    ).toEqual({
      audio: null,
      empty: false,
    })
  }
})
