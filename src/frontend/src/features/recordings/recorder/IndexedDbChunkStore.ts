import { StoredChunk } from '@/features/recordings/recorder/types.ts'
import { DBSchema, IDBPDatabase, openDB } from 'idb'

const DATABASE_NAME = 'audio-recorder'
const DATABASE_VERSION = 2
const CHUNKS_STORE = 'chunks'
const BY_RECORDING_SEQUENCE_INDEX = 'byRecordingSequence'
const BY_RECORDING_TIMESTAMP_INDEX = 'byRecordingTimestamp'

type RecordingSequenceKey = [string, number]

export interface RecorderDatabaseSchema extends DBSchema {
  [CHUNKS_STORE]: {
    key: number
    value: StoredChunk
    indexes: {
      [BY_RECORDING_SEQUENCE_INDEX]: RecordingSequenceKey
      [BY_RECORDING_TIMESTAMP_INDEX]: RecordingSequenceKey
    }
  }
}

/**
 * IndexedDB-based chunk store for audio recordings.
 * Helps to keep memory usage low and data safe in regards to browser crashes, etc.
 */
export class IndexedDbChunkStore {
  private dbPromise: Promise<IDBPDatabase<RecorderDatabaseSchema>> | null = null
  public async openDatabase() {
    if (!this.dbPromise) {
      this.dbPromise = openDB<RecorderDatabaseSchema>(
        DATABASE_NAME,
        DATABASE_VERSION,
        {
          upgrade(db) {
            if (!db.objectStoreNames.contains(CHUNKS_STORE)) {
              const chunksStore = db.createObjectStore(CHUNKS_STORE, {
                keyPath: 'id',
                autoIncrement: true,
              })
              chunksStore.createIndex(BY_RECORDING_SEQUENCE_INDEX, [
                'recordingId',
                'sequenceNumber',
              ])
              chunksStore.createIndex(BY_RECORDING_TIMESTAMP_INDEX, [
                'recordingId',
                'timestamp',
              ])
            }
          },
          blocked() {
            console.error('IndexedDB open is blocked')
          },
        }
      )
    }
    return this.dbPromise
  }

  /** Read just the first chunk of each recording, including entries without metadata. */
  public async listRecordings() {
    const db = await this.openDatabase()
    const tx = db.transaction(CHUNKS_STORE, 'readonly')
    const index = tx.store.index(BY_RECORDING_SEQUENCE_INDEX)
    const recordings: {
      recordingId: string
      timestamp: number
      mimeType: string
    }[] = []
    let cursor = await index.openCursor()
    while (cursor) {
      const { recordingId, timestamp, blob } = cursor.value
      recordings.push({ recordingId, timestamp, mimeType: blob.type })
      // Jump past all sequence keys for this recording.
      cursor = await cursor.continue([recordingId, Infinity])
    }
    await tx.done
    return recordings
  }

  /** Check whether any audio remains after waiting for another tab. */
  public async hasRecording(recordingId: string) {
    return (await this.getFirstChunkAtOrAfter(recordingId, 0)) !== null
  }

  /** Read an ordered snapshot before a concurrent discard can remove chunks. */
  public async readRecordingChunks(recordingId: string) {
    const db = await this.openDatabase()
    const chunks = await db.getAllFromIndex(
      CHUNKS_STORE,
      BY_RECORDING_SEQUENCE_INDEX,
      this.getRecordingSequenceRange(recordingId)
    )
    // As with the streaming reader, use the first chunk for each sequence.
    return chunks
      .filter(
        (chunk, index) =>
          index === 0 ||
          chunk.sequenceNumber !== chunks[index - 1].sequenceNumber
      )
      .map((chunk) => chunk.blob)
  }

  public async *getChunkStream(recordingId: string) {
    // Do not keep one transaction open across `yield`.
    // IndexedDB auto-commits transactions once control returns to the event loop,
    // which makes `cursor.continue()` fail on the next pull.
    let nextSequenceNumber = 0

    while (true) {
      const chunk = await this.getFirstChunkAtOrAfter(
        recordingId,
        nextSequenceNumber
      )
      if (!chunk) {
        return
      }

      yield chunk.blob
      nextSequenceNumber = chunk.sequenceNumber + 1
    }
  }

  public async clearRecording(recordingId: string) {
    const db = await this.openDatabase()
    const tx = db.transaction(CHUNKS_STORE, 'readwrite')
    const index = tx.store.index(BY_RECORDING_SEQUENCE_INDEX)
    let cursor = await index.openCursor(
      this.getRecordingSequenceRange(recordingId)
    )

    while (cursor) {
      await cursor.delete()
      cursor = await cursor.continue()
    }

    await tx.done
  }

  private async getFirstChunkAtOrAfter(
    recordingId: string,
    sequenceNumber: number
  ) {
    const db = await this.openDatabase()
    const tx = db.transaction(CHUNKS_STORE, 'readonly')
    const index = tx.store.index(BY_RECORDING_SEQUENCE_INDEX)
    const keyRange = IDBKeyRange.bound(
      [recordingId, sequenceNumber],
      [recordingId, Number.MAX_SAFE_INTEGER]
    )

    const cursor = await index.openCursor(keyRange)
    const chunk = (cursor?.value as StoredChunk | undefined) ?? null

    await tx.done
    return chunk
  }

  private getRecordingSequenceRange(recordingId: string) {
    return IDBKeyRange.bound(
      [recordingId, 0],
      [recordingId, Number.MAX_SAFE_INTEGER]
    )
  }
}
