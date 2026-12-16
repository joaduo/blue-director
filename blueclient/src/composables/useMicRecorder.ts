import { ref } from 'vue'
import {
  SilenceTrimmer,
  encodeWav,
  resample,
} from '../audio/silenceTrimmer'
import { encodeOgg } from '../audio/oggEncoder'
import { pcmWorkletUrl } from '../audio/pcmWorklet'

const MIME_CANDIDATES = [
  'audio/webm;codecs=opus',
  'audio/webm',
  'audio/mp4',
  'audio/ogg;codecs=opus',
]

/** Network-saver bitrates (kbps) for the native Opus upload. */
export const UPLOAD_BITRATES = [16, 24, 32] as const
export const DEFAULT_UPLOAD_KBPS = 24

const VOICE_RMS = 0.02
const DEFAULT_NO_SPEECH_MS = 8000
const UPLOAD_RATE = 16000 // Whisper's native rate

export interface VadOptions {
  /** RMS voice threshold (default VOICE_RMS) — shared by the VAD
   * trigger, the `voiced` flag and the silence trimmer. */
  voiceRms?: number
  /** Silence (ms) that ends a voiced take → onSilence. */
  silenceMs?: number
  /** Fired once when post-voice silence hits silenceMs. */
  onSilence?: () => void
  /** Fired once when no voice was detected at all within
   * noSpeechTimeoutMs — caller should discard the take. */
  onNoSpeech?: () => void
  noSpeechTimeoutMs?: number
}

export interface RecordOptions {
  /** Silence trimming (PCM capture path): pauses longer than
   * maxPauseMs collapse to a short breath. Requires AudioWorklet —
   * silently falls back to the compressed-blob path without it. */
  trim?: { maxPauseMs: number }
  /** Network saver: upload the browser's native MediaRecorder blob
   * (Opus in webm/ogg on Chrome/Firefox) instead of PCM WAV. Takes
   * priority over `trim` — the server's VAD gate drops the silence
   * instead. Without MediaRecorder the trimmed PCM is re-encoded as
   * ogg/vorbis (WAV if that fails too). */
  compress?: boolean
  /** Native encoder bitrate in kbps (`audioBitsPerSecond`) for the
   * compressed path — default DEFAULT_UPLOAD_KBPS. */
  bitrateKbps?: number
}

function pickMime(): string | undefined {
  if (typeof MediaRecorder === 'undefined') return undefined
  return MIME_CANDIDATES.find((m) => MediaRecorder.isTypeSupported(m))
}

/** Records mic audio — trimmed WAV (AudioWorklet PCM path) or the
 * compressed MediaRecorder blob — uploaded as-is to the voice
 * server's /transcribe for ffmpeg decode + whisper. The same energy
 * signal feeds the VAD (hands-free silence end-of-turn), the
 * `voiced` flag and the live `level` meter. */
export function useMicRecorder() {
  const recording = ref(false)
  const seconds = ref(0)
  /** 0-1 RMS level for meters. */
  const level = ref(0)
  /** True once the take crossed the voice threshold — pure-silence
   * takes can be skipped before uploading. */
  const voiced = ref(false)
  const supported = typeof MediaRecorder !== 'undefined'

  let recorder: MediaRecorder | null = null
  let chunks: Blob[] = []
  let timer: ReturnType<typeof setInterval> | null = null
  let audioCtx: AudioContext | null = null
  let raf: number | null = null
  // PCM path state
  let workletNode: AudioWorkletNode | null = null
  let pcmStream: MediaStream | null = null
  let trimmer: SilenceTrimmer | null = null
  let pcmRate = 0
  let compressWanted = false

  function cleanupMonitor() {
    if (raf !== null) cancelAnimationFrame(raf)
    raf = null
    level.value = 0
    workletNode?.disconnect()
    workletNode = null
    void audioCtx?.close().catch(() => {})
    audioCtx = null
  }

  /** Shared voice/silence state machine — one instance per take,
   * driven by analyser rAF ticks (legacy path) or worklet frames
   * (PCM path). Returns false once a VAD callback fired (the caller
   * stops feeding frames; the take ends elsewhere). */
  function makeFrameHandler(vad: VadOptions) {
    const t0 = performance.now()
    const noSpeechMs = vad.noSpeechTimeoutMs ?? DEFAULT_NO_SPEECH_MS
    const voiceRms = vad.voiceRms ?? VOICE_RMS
    let voiced_ = false
    let silenceStart = 0
    return (rms: number): boolean => {
      level.value = Math.min(1, rms * 6)
      const now = performance.now()
      if (rms >= voiceRms) {
        voiced_ = true
        voiced.value = true
        silenceStart = 0
      } else if (voiced_ && vad.silenceMs) {
        if (!silenceStart) {
          silenceStart = now
        } else if (now - silenceStart >= vad.silenceMs) {
          cleanupMonitor()
          vad.onSilence?.()
          return false
        }
      } else if (!voiced_ && vad.onNoSpeech && now - t0 > noSpeechMs) {
        cleanupMonitor()
        vad.onNoSpeech?.()
        return false
      }
      return true
    }
  }

  function startMonitor(stream: MediaStream, vad: VadOptions) {
    audioCtx = new AudioContext()
    const src = audioCtx.createMediaStreamSource(stream)
    const analyser = audioCtx.createAnalyser()
    analyser.fftSize = 2048
    src.connect(analyser)
    const data = new Float32Array(analyser.fftSize)
    const onFrame = makeFrameHandler(vad)

    const tick = () => {
      analyser.getFloatTimeDomainData(data)
      let sum = 0
      for (let i = 0; i < data.length; i++) sum += data[i] * data[i]
      const rms = Math.sqrt(sum / data.length)
      if (!onFrame(rms)) return
      raf = requestAnimationFrame(tick)
    }
    raf = requestAnimationFrame(tick)
  }

  async function getStream(
    deviceId?: string | null
  ): Promise<MediaStream | null> {
    try {
      return await navigator.mediaDevices.getUserMedia({
        audio: deviceId ? { deviceId: { exact: deviceId } } : true,
      })
    } catch {
      // Saved device gone (e.g. BT mic disconnected) → default.
      if (!deviceId) return null
      try {
        return await navigator.mediaDevices.getUserMedia({
          audio: true,
        })
      } catch {
        return null
      }
    }
  }

  /** PCM capture: AudioWorklet frames → VAD handler + trimmer.
   * Throws before consuming the stream on setup failure so the
   * caller can fall back to MediaRecorder with it. */
  async function startPcm(
    stream: MediaStream,
    vad: VadOptions,
    maxPauseMs: number
  ): Promise<void> {
    audioCtx = new AudioContext()
    pcmRate = audioCtx.sampleRate
    const src = audioCtx.createMediaStreamSource(stream)
    await audioCtx.audioWorklet.addModule(pcmWorkletUrl())
    const node = new AudioWorkletNode(audioCtx, 'pcm-gate')
    // The graph must reach the destination to render — through a
    // zero gain so the mic never plays back.
    const mute = audioCtx.createGain()
    mute.gain.value = 0
    src.connect(node)
    node.connect(mute)
    mute.connect(audioCtx.destination)
    workletNode = node
    pcmStream = stream
    trimmer = new SilenceTrimmer({
      voiceRms: vad.voiceRms ?? VOICE_RMS,
      maxPauseMs,
    })
    const onFrame = makeFrameHandler(vad)
    node.port.onmessage = (e: MessageEvent) => {
      const { rms, pcm } = e.data as { rms: number; pcm: Float32Array }
      if (onFrame(rms)) trimmer?.push(rms, pcm)
    }
  }

  /** Flip the recording flags + start the seconds timer — shared by
   * the PCM-worklet and MediaRecorder start paths. */
  function beginRecording() {
    recording.value = true
    voiced.value = false
    seconds.value = 0
    timer = setInterval(() => seconds.value++, 1000)
  }

  async function start(
    vad: VadOptions = {},
    deviceId?: string | null,
    opts: RecordOptions = {}
  ): Promise<boolean> {
    const stream = await getStream(deviceId)
    if (!stream) return false
    compressWanted = Boolean(opts.compress)
    const mime = pickMime()
    // Native compression wins over trimming: the MediaRecorder blob
    // is the upload (real Opus, no wasm re-encode).
    const nativeCompress = compressWanted && mime !== undefined
    if (
      opts.trim &&
      !nativeCompress &&
      typeof AudioWorkletNode !== 'undefined'
    ) {
      try {
        await startPcm(stream, vad, opts.trim.maxPauseMs)
        beginRecording()
        return true
      } catch {
        // PCM path failed mid-setup — drop the half-built graph;
        // the stream is unconsumed and feeds MediaRecorder below.
        cleanupMonitor()
      }
    }
    try {
      const recOpts: MediaRecorderOptions = mime ? { mimeType: mime } : {}
      if (nativeCompress) {
        recOpts.audioBitsPerSecond =
          (opts.bitrateKbps ?? DEFAULT_UPLOAD_KBPS) * 1000
      }
      recorder = new MediaRecorder(
        stream,
        Object.keys(recOpts).length ? recOpts : undefined
      )
      chunks = []
      recorder.ondataavailable = (e) => {
        if (e.data.size) chunks.push(e.data)
      }
      recorder.onstop = () =>
        stream.getTracks().forEach((t) => t.stop())
      recorder.start()
      beginRecording()
      startMonitor(stream, vad)
      return true
    } catch {
      stream.getTracks().forEach((t) => t.stop())
      return false
    }
  }

  async function stop(): Promise<Blob | null> {
    cleanupMonitor()
    if (timer) clearInterval(timer)
    recording.value = false
    // PCM path: the take already lives in the trimmer.
    if (pcmStream) {
      pcmStream.getTracks().forEach((t) => t.stop())
      pcmStream = null
      const t = trimmer
      trimmer = null
      if (!t) return null
      const pcm = resample(t.finish(), pcmRate, UPLOAD_RATE)
      if (!pcm.length) return null
      if (compressWanted) {
        try {
          return await encodeOgg(pcm, UPLOAD_RATE)
        } catch {
          // Encoder unavailable/failed — the WAV still transcribes.
        }
      }
      return encodeWav(pcm, UPLOAD_RATE)
    }
    return new Promise((resolve) => {
      if (!recorder || recorder.state === 'inactive') {
        resolve(null)
        return
      }
      recorder.onstop = () => {
        recorder?.stream.getTracks().forEach((t) => t.stop())
        resolve(
          chunks.length
            ? new Blob(chunks, { type: recorder!.mimeType })
            : null
        )
      }
      recorder.stop()
    })
  }

  /** Stop and throw the take away — same teardown as `stop()`, but
   * nothing is encoded or returned (cancel / no-speech discard). */
  function cancel() {
    cleanupMonitor()
    if (timer) clearInterval(timer)
    timer = null
    recording.value = false
    voiced.value = false
    seconds.value = 0
    if (pcmStream) {
      pcmStream.getTracks().forEach((t) => t.stop())
      pcmStream = null
      trimmer = null
      return
    }
    const r = recorder
    recorder = null
    chunks = []
    if (r && r.state !== 'inactive') {
      r.ondataavailable = null
      r.onstop = () => r.stream.getTracks().forEach((t) => t.stop())
      r.stop()
    }
  }

  return { recording, seconds, level, voiced, supported, start, stop, cancel }
}
