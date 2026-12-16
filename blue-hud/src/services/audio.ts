import { authQuery, markAuthRequired } from './auth'

/** HUD audio-link states surfaced to the UI — the socket lifecycle
 * plus the upstream STT link the voice server reports on the socket
 * (`{"type":"state","stt":"up"|"down"}`). */
export type AudioState =
  | 'connecting' // socket opening or reconnecting
  | 'live' // frames flowing, STT link up
  | 'stt-down' // session up, STT link down (server reconnecting)
  | 'busy' // another HUD client owns the stream (close 4409)
  | 'auth' // credentials refused (close 4401)

export interface AudioSession {
  stop: () => void
}

/** When the socket's unsent buffer passes this many bytes the next
 * captured frame is dropped — real-time audio must glitch, never
 * backlog (~0.5 s at 64 KB/s). */
const MAX_BUFFERED_BYTES = 32 * 1024

/** Capture the browser mic and stream f32le 16 kHz mono frames to
 * the voice server's `/hud/audio` — the socket IS the stream: opening
 * starts the STT session, closing stops it. Throws when the mic
 * can't be had (permission denied / no device / insecure context);
 * after that all failures are runtime states: the socket reconnects
 * with backoff while the mic keeps capturing (frames drop while the
 * link is down). */
export async function startAudio(
  onState: (state: AudioState) => void,
  onError?: (detail: string) => void
): Promise<AudioSession> {
  const media = await navigator.mediaDevices.getUserMedia({
    audio: {
      channelCount: 1,
      echoCancellation: true,
      noiseSuppression: true,
      autoGainControl: true,
    },
  })

  const ctx = new AudioContext()
  await ctx.audioWorklet.addModule('/capture-worklet.js')
  const src = ctx.createMediaStreamSource(media)
  const node = new AudioWorkletNode(ctx, 'pcm-capture', {
    numberOfInputs: 1,
    numberOfOutputs: 1,
    processorOptions: { targetRate: 16000, chunkSamples: 1024 },
  })
  src.connect(node)
  node.connect(ctx.destination)

  let ws: WebSocket | null = null
  let stopped = false
  let retry = 0
  let timer: ReturnType<typeof setTimeout> | null = null
  let sttUp = false
  let opened = false

  function report() {
    if (!opened || !ws || ws.readyState !== WebSocket.OPEN) {
      onState('connecting')
    } else {
      onState(sttUp ? 'live' : 'stt-down')
    }
  }

  function stopInternal() {
    if (stopped) return
    stopped = true
    if (timer) clearTimeout(timer)
    ws?.close()
    node.port.onmessage = null
    src.disconnect()
    node.disconnect()
    for (const t of media.getTracks()) t.stop()
    void ctx.close()
  }

  function open() {
    const proto = location.protocol === 'https:' ? 'wss' : 'ws'
    ws = new WebSocket(
      `${proto}://${location.host}/voice/hud/audio${authQuery()}`
    )
    sttUp = false
    report()
    ws.onopen = () => {
      retry = 0
      opened = true
      report()
    }
    ws.onmessage = (m) => {
      let ev: { type?: string; stt?: string; detail?: string }
      try {
        ev = JSON.parse(m.data as string)
      } catch {
        return
      }
      if (ev.type === 'state') {
        sttUp = ev.stt === 'up'
        report()
      } else if (ev.type === 'error' && ev.detail) {
        onError?.(ev.detail)
      }
    }
    ws.onclose = (ev) => {
      opened = false
      if (ev.code === 4401) {
        markAuthRequired()
        onState('auth')
        stopInternal()
        return
      }
      if (ev.code === 4409) {
        onState('busy')
        stopInternal()
        return
      }
      report()
      if (!stopped) {
        timer = setTimeout(open, Math.min(1000 * 2 ** retry++, 10000))
      }
    }
    ws.onerror = () => ws?.close()
  }

  node.port.onmessage = (m: MessageEvent<ArrayBuffer>) => {
    if (
      ws &&
      ws.readyState === WebSocket.OPEN &&
      ws.bufferedAmount <= MAX_BUFFERED_BYTES
    ) {
      ws.send(m.data)
    }
  }

  open()
  return { stop: stopInternal }
}
