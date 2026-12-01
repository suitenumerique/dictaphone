import { OGG_MIME_TYPE, recordingName } from './opfs'

// An Ogg page has a 27-byte header and up to 255 lacing values of up to
// 255 payload bytes each. A read window needs to fit the largest possible page.
const MAX_PAGE_BYTES = 27 + 255 + 255 * 255
const READ_BYTES = 256 * 1024
const CHECKSUM_OFFSET = 22

const crcTable = Uint32Array.from({ length: 256 }, (_, value) => {
  let crc = value << 24
  for (let bit = 0; bit < 8; bit++) {
    crc = (crc << 1) ^ (crc < 0 ? 0x04c11db7 : 0)
  }
  return crc
})

/** Compute the Ogg CRC with the checksum field treated as zero. */
function pageChecksum(page: Uint8Array) {
  let crc = 0
  for (let index = 0; index < page.length; index++) {
    const byte =
      index >= CHECKSUM_OFFSET && index < CHECKSUM_OFFSET + 4 ? 0 : page[index]
    crc = (crc << 8) ^ crcTable[(crc >>> 24) ^ byte]
  }
  return crc >>> 0
}

const matches = (bytes: Uint8Array, offset: number, tag: string) =>
  Array.from(tag).every(
    (character, index) => bytes[offset + index] === character.charCodeAt(0)
  )

type RecoveredAudio = { file: File; durationMs: number }

async function scanOgg(
  file: Blob,
  filename: string
): Promise<{
  audio: RecoveredAudio | null
  empty: boolean
}> {
  let offset = 0
  let windowStart = 0
  let bytes = new Uint8Array(new ArrayBuffer(0))
  let serial = 0
  let sequence = 0
  let preSkip = 0
  let continued = false
  let onlyHeaderPackets = true
  let lastGranule = 0n
  let lastPage:
    | { start: number; bytes: Uint8Array<ArrayBuffer>; durationMs: number }
    | undefined

  while (offset < file.size) {
    if (
      windowStart + bytes.length <
      Math.min(offset + MAX_PAGE_BYTES, file.size)
    ) {
      windowStart = offset
      bytes = new Uint8Array(
        await file.slice(offset, offset + READ_BYTES).arrayBuffer()
      )
    }
    const start = offset - windowStart
    if (
      bytes.length - start < 27 ||
      !matches(bytes, start, 'OggS') ||
      bytes[start + 4] !== 0
    )
      break

    const segmentCount = bytes[start + 26]
    const payloadStart = start + 27 + segmentCount
    if (payloadStart > bytes.length || segmentCount === 0) break
    let end = payloadStart
    for (let index = start + 27; index < payloadStart; index++)
      end += bytes[index]
    if (end > bytes.length) break

    const page = bytes.subarray(start, end)
    const header = new DataView(page.buffer, page.byteOffset, page.byteLength)
    const flags = page[5]
    const pageSerial = header.getUint32(14, true)
    const granule = header.getBigInt64(6, true)
    if (
      flags > 7 ||
      Boolean(flags & 1) !== continued ||
      Boolean(flags & 2) !== (sequence === 0) ||
      header.getUint32(18, true) !== sequence ||
      (sequence > 0 && pageSerial !== serial) ||
      header.getUint32(CHECKSUM_OFFSET, true) !== pageChecksum(page)
    )
      break

    // A final lacing value of 255 means the packet continues onto the next
    // page. Such a page cannot be used as the end of the recovered file.
    continued = bytes[payloadStart - 1] === 255
    if (sequence < 2) {
      // A header page can prove the file empty only if it holds a single
      // packet. Earlier terminating laces could mark additional audio packets.
      onlyHeaderPackets &&= bytes
        .subarray(start + 27, payloadStart - 1)
        .every((size) => size === 255)
    }
    if (sequence === 0) {
      if (
        continued ||
        end - payloadStart < 19 ||
        !matches(bytes, payloadStart, 'OpusHead')
      )
        break
      serial = pageSerial
      preSkip = header.getUint16(payloadStart - start + 10, true)
    } else if (sequence === 1) {
      // The recorder adds no tags, so the comment header fits on one page.
      if (continued || !matches(bytes, payloadStart, 'OpusTags')) break
    } else if (granule !== -1n) {
      // A granule of -1 indicates that no packet ends on the page. Other
      // granules count 48 kHz samples, including the Opus pre-skip.
      if (granule < lastGranule || granule > BigInt(Number.MAX_SAFE_INTEGER))
        break
      lastGranule = granule
      if (!continued && granule > BigInt(preSkip)) {
        lastPage = {
          start: offset,
          bytes: page,
          durationMs: (Number(granule) - preSkip) / 48,
        }
      }
    }

    offset += page.length
    sequence++
    if (flags & 4) break
  }

  if (!lastPage) {
    // Only fully checked header pages prove there is no audio. An invalid
    // or partial file may contain audio we could not inspect.
    return {
      audio: null,
      empty:
        file.size === 0 ||
        (onlyHeaderPackets &&
          sequence > 0 &&
          sequence <= 2 &&
          offset === file.size),
    }
  }
  const { start, bytes: tail, durationMs } = lastPage
  let recoveredFile: File
  if (tail[5] & 4) {
    recoveredFile = new File([file.slice(0, start + tail.length)], filename, {
      type: OGG_MIME_TYPE,
    })
  } else {
    // Patch only the last complete page of the returned view. Leave OPFS untouched.
    const finalPage = tail.slice()
    finalPage[5] |= 4
    new DataView(finalPage.buffer).setUint32(
      CHECKSUM_OFFSET,
      pageChecksum(finalPage),
      true
    )
    recoveredFile = new File([file.slice(0, start), finalPage], filename, {
      type: OGG_MIME_TYPE,
    })
  }
  return { audio: { file: recoveredFile, durationMs }, empty: false }
}

/**
 * Find the complete, checksummed prefix of a single-track Ogg Opus recording
 * using bounded reads. Return null if no complete audio can be recovered.
 */
export async function recoverOgg(file: Blob, filename: string) {
  return (await scanOgg(file, filename)).audio
}

const recentFiles = new Map<
  string,
  {
    size: number
    lastModified: number
    audio: RecoveredAudio
  }
>()

/**
 * Reuse the last validated snapshot when recovery and upload inspect the same
 * file. Call with the recording lock held and the writer closed.
 */
export async function inspectRecording(file: File, filename: string) {
  const cached = recentFiles.get(file.name)
  if (
    cached?.size === file.size &&
    cached.lastModified === file.lastModified &&
    cached.audio.file.name === filename
  ) {
    return { audio: cached.audio, empty: false }
  }

  const result = await scanOgg(file, filename)
  if (result.audio) {
    // The snapshots reference OPFS data and retain at most one copied page each.
    recentFiles.delete(file.name)
    recentFiles.set(file.name, {
      size: file.size,
      lastModified: file.lastModified,
      audio: result.audio,
    })
    if (recentFiles.size > 4)
      recentFiles.delete(recentFiles.keys().next().value!)
  }
  return result
}

export function forgetInspectedRecording(id: string) {
  recentFiles.delete(recordingName(id))
}
