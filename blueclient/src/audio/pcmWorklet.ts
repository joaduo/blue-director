/** AudioWorklet source (inlined so no bundler worklet wiring is
 * needed — loaded via Blob URL): batches input into ~40 ms mono
 * frames and posts {rms, pcm} to the main thread, transferred not
 * copied. One signal feeds the level meter, VAD and the silence
 * trimmer. */
export const PCM_WORKLET_SRC = `
const FRAME_MS = 40

class PcmGateProcessor extends AudioWorkletProcessor {
  constructor() {
    super()
    this.frameLen = Math.round((sampleRate * FRAME_MS) / 1000)
    this.frame = new Float32Array(this.frameLen)
    this.filled = 0
  }

  process(inputs) {
    const ch = inputs[0] && inputs[0][0]
    if (!ch || !ch.length) return true
    let i = 0
    while (i < ch.length) {
      const n = Math.min(ch.length - i, this.frameLen - this.filled)
      this.frame.set(ch.subarray(i, i + n), this.filled)
      this.filled += n
      i += n
      if (this.filled === this.frameLen) {
        let sum = 0
        for (let k = 0; k < this.frameLen; k++) {
          sum += this.frame[k] * this.frame[k]
        }
        const rms = Math.sqrt(sum / this.frameLen)
        this.port.postMessage({ rms, pcm: this.frame }, [
          this.frame.buffer,
        ])
        this.frame = new Float32Array(this.frameLen)
        this.filled = 0
      }
    }
    return true
  }
}

registerProcessor('pcm-gate', PcmGateProcessor)
`

let blobUrl: string | null = null

/** Blob URL for audioWorklet.addModule — same value every call. */
export function pcmWorkletUrl(): string {
  blobUrl ??= URL.createObjectURL(
    new Blob([PCM_WORKLET_SRC], { type: 'application/javascript' })
  )
  return blobUrl
}
