/**
 * pcm-capture AudioWorkletProcessor — the HUD's mic path.
 *
 * Downmixes the input to mono, resamples the context rate (usually
 * 48 kHz) down to `processorOptions.targetRate` (16 kHz) by linear
 * interpolation, and posts `chunkSamples`-sized Float32 frames to the
 * main thread as transferable ArrayBuffers — the exact f32le mono
 * wire format the voice server's `/hud/audio` forwards to the STT
 * service. Output channels are kept silent (the node is only a tap).
 */
class PcmCapture extends AudioWorkletProcessor {
  constructor(options) {
    super()
    const opts = (options && options.processorOptions) || {}
    this.targetRate = opts.targetRate || 16000
    this.chunkSamples = opts.chunkSamples || 1024
    this.ratio = sampleRate / this.targetRate
    this.inBuf = [] // mono samples at the context rate
    this.readPos = 0 // fractional read position into inBuf
    this.outBuf = [] // resampled samples awaiting a full frame
  }

  process(inputs, outputs) {
    const input = inputs[0]
    if (input && input.length) {
      const channels = input.filter((ch) => ch && ch.length)
      if (channels.length) {
        const n = channels[0].length
        for (let i = 0; i < n; i++) {
          let s = 0
          for (let c = 0; c < channels.length; c++) s += channels[c][i]
          this.inBuf.push(s / channels.length)
        }
      }
    }
    while (this.readPos < this.inBuf.length - 1) {
      const i = Math.floor(this.readPos)
      const f = this.readPos - i
      this.outBuf.push(this.inBuf[i] + (this.inBuf[i + 1] - this.inBuf[i]) * f)
      this.readPos += this.ratio
    }
    const consumed = Math.floor(this.readPos) - 1
    if (consumed > 0) {
      this.inBuf.splice(0, consumed)
      this.readPos -= consumed
    }
    while (this.outBuf.length >= this.chunkSamples) {
      const frame = new Float32Array(this.outBuf.splice(0, this.chunkSamples))
      this.port.postMessage(frame.buffer, [frame.buffer])
    }
    const out = outputs[0]
    if (out) for (const ch of out) ch.fill(0)
    return true
  }
}

registerProcessor('pcm-capture', PcmCapture)
