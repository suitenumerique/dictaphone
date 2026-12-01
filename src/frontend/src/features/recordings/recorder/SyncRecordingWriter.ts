export type SyncAccessHandle = {
  write: (data: Uint8Array<ArrayBuffer>, options: { at: number }) => number
  flush: () => void
  close: () => void
}

/** The worker owns this handle and processes one write at a time. */
export class SyncRecordingWriter {
  private written = 0
  private flushed = 0

  constructor(private readonly handle: SyncAccessHandle) {}

  get bytes() {
    return this.written
  }

  /**
   * Append at the next expected byte offset. A sync access handle may accept
   * only part of a write, so advance by the actual count before retrying.
   */
  append(data: Uint8Array<ArrayBuffer>, position: number) {
    if (position !== this.written)
      throw new Error('Unexpected OPFS write position')
    let consumed = 0
    while (consumed < data.byteLength) {
      const count = this.handle.write(data.subarray(consumed), {
        at: this.written,
      })
      if (count <= 0 || count > data.byteLength - consumed) {
        throw new Error('OPFS write made invalid progress')
      }
      consumed += count
      this.written += count
    }
  }

  /** Return true only when new bytes have been successfully flushed. */
  flush() {
    if (this.written === this.flushed) return false
    this.handle.flush()
    this.flushed = this.written
    return true
  }

  close() {
    this.handle.close()
  }
}
