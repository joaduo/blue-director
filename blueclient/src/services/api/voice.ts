import { authHeaders } from '../auth'

import { AGENT, VOICE, get, j } from './http'

/** Sync `POST /transcribe` answer — also what a `forward=1` request
 * falls back to (200) when the server can't dispatch (agent off / bus
 * down): the caller finishes the take through the sync flow. */
export interface TranscriptResult {
  transcript: string
  language: string | null
  forwarded: false
  /** Server VAD gate verdict — absent when the gate didn't run. */
  speech_detected?: boolean
  speech_ms?: number
  total_ms?: number
}

/** `POST /transcribe?forward=1` accept-and-forget answer (202): the
 * server minted the turn and runs STT + dispatch on its own thread —
 * the transcript arrives over the bus as this turn's `user_message`. */
export interface ForwardedTake {
  forwarded: true
  turn_id: string
  /** Conversation the take's prompt was pinned to — the requested
   * `?conversation`, else the server's current ref. */
  ref?: string
  conversation_version?: number
}

export const voice = {
  /** Mic takes post to the director (`/agent/transcribe`) — the
   * voice server is an optional satellite; its `/voice/transcribe`
   * still answers as a compat delegate for older clients. */
  transcribe: (blob: Blob, lang?: string | null) =>
    fetch(
      `${AGENT}/transcribe${lang ? `?language=${encodeURIComponent(lang)}` : ''}`,
      {
        method: 'POST',
        headers: {
          'Content-Type': blob.type || 'application/octet-stream',
          ...authHeaders(),
        },
        body: blob,
      }
    ).then((r) => j<TranscriptResult>(r)),
  /** Accept-and-forget take: STT + the prompt run server-side, pinned
   * to `conversation` so a switch while the upload is in flight can't
   * reroute the transcript. `clientId` is our bus identity — the turn
   * is submitted on our behalf, so its reply streams/speaks like a
   * normal own send. Answers 202 `ForwardedTake`. */
  forwardTake: (
    blob: Blob,
    opts: {
      clientId: string
      language?: string | null
      conversation?: string | null
      origin?: string
    }
  ) => {
    const p = new URLSearchParams({
      forward: '1',
      client_id: opts.clientId,
    })
    if (opts.language) p.set('language', opts.language)
    if (opts.conversation) p.set('conversation', opts.conversation)
    if (opts.origin) p.set('origin', opts.origin)
    return fetch(`${AGENT}/transcribe?${p}`, {
      method: 'POST',
      headers: {
        'Content-Type': blob.type || 'application/octet-stream',
        ...authHeaders(),
      },
      body: blob,
    }).then((r) => j<ForwardedTake | TranscriptResult>(r))
  },
  health: () => get<{ ok: boolean }>(VOICE, '/health'),
}
