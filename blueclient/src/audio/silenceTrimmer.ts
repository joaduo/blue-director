/** Live silence gate for PCM frames — keeps voice frames and natural
 * pauses verbatim, collapses silence runs longer than `maxPauseMs`
 * down to a short breath pad. Also carries the WAV encoder and the
 * resampler for the trimmed take's upload blob. */

export interface TrimmerOptions {
  /** RMS threshold: at/above = voice (shares silenceThreshold). */
  voiceRms: number
  /** Pauses longer than this (ms) collapse to `padMs`. */
  maxPauseMs: number
  /** Silence kept when a long run collapses (ms). */
  padMs?: number
  /** Nominal duration of each frame pushed into the gate (ms). */
  frameMs?: number
}

export class SilenceTrimmer {
  private kept: Float32Array[] = []
  private pending: Float32Array[] = []
  private pendingMs = 0
  private readonly voiceRms: number
  private readonly maxPauseMs: number
  private readonly padMs: number
  private readonly frameMs: number
  /** Ingested / kept audio ms — for meters and tests. */
  inMs = 0
  outMs = 0

  constructor(opts: TrimmerOptions) {
    this.voiceRms = opts.voiceRms
    this.maxPauseMs = opts.maxPauseMs
    this.padMs = opts.padMs ?? 200
    this.frameMs = opts.frameMs ?? 40
  }

  push(rms: number, pcm: Float32Array) {
    this.inMs += this.frameMs
    if (rms >= this.voiceRms) {
      this.flushPending()
      this.kept.push(pcm)
      this.outMs += this.frameMs
    } else {
      this.pending.push(pcm)
      this.pendingMs += this.frameMs
    }
  }

  private flushPending() {
    // A pause within budget survives whole; a longer one collapses
    // to the pad closest to the speech — the breath before the next
    // word, not a hard cut.
    const keep =
      this.pendingMs > this.maxPauseMs
        ? this.pending.slice(
            -Math.max(1, Math.round(this.padMs / this.frameMs))
          )
        : this.pending
    for (const f of keep) this.kept.push(f)
    this.outMs += keep.length * this.frameMs
    this.pending = []
    this.pendingMs = 0
  }

  /** Flush the trailing silence run and concat the kept frames. */
  finish(): Float32Array {
    this.flushPending()
    let len = 0
    for (const f of this.kept) len += f.length
    const out = new Float32Array(len)
    let off = 0
    for (const f of this.kept) {
      out.set(f, off)
      off += f.length
    }
    return out
  }
}

/** Linear-interpolation resampler — speech-grade, no ringing. */
export function resample(
  pcm: Float32Array,
  srcRate: number,
  dstRate: number
): Float32Array {
  if (srcRate === dstRate || pcm.length === 0) return pcm
  const ratio = srcRate / dstRate
  const out = new Float32Array(Math.max(1, Math.round(pcm.length / ratio)))
  for (let i = 0; i < out.length; i++) {
    const pos = i * ratio
    const j = Math.floor(pos)
    const frac = pos - j
    const a = pcm[j]
    const b = j + 1 < pcm.length ? pcm[j + 1] : a
    out[i] = a + (b - a) * frac
  }
  return out
}

/** PCM16 mono WAV blob — the upload format /transcribe already
 * decodes via ffmpeg. */
export function encodeWav(pcm: Float32Array, sampleRate: number): Blob {
  const buf = new ArrayBuffer(44 + pcm.length * 2)
  const v = new DataView(buf)
  const str = (off: number, s: string) => {
    for (let i = 0; i < s.length; i++) v.setUint8(off + i, s.charCodeAt(i))
  }
  str(0, 'RIFF')
  v.setUint32(4, 36 + pcm.length * 2, true)
  str(8, 'WAVE')
  str(12, 'fmt ')
  v.setUint32(16, 16, true)
  v.setUint16(20, 1, true)
  v.setUint16(22, 1, true)
  v.setUint32(24, sampleRate, true)
  v.setUint32(28, sampleRate * 2, true)
  v.setUint16(32, 2, true)
  v.setUint16(34, 16, true)
  str(36, 'data')
  v.setUint32(40, pcm.length * 2, true)
  for (let i = 0; i < pcm.length; i++) {
    const s = Math.max(-1, Math.min(1, pcm[i]))
    v.setInt16(44 + i * 2, s < 0 ? s * 0x8000 : s * 0x7fff, true)
  }
  return new Blob([buf], { type: 'audio/wav' })
}
