/** Whisper word-level timing, stream-relative ms. */
export interface WordTiming {
  w: string
  start_ms: number
  end_ms: number
}

/** Per-segment annotations from the STT stream — docs/reference/event-bus.md. */
export interface Annotations {
  start_ms?: number
  end_ms?: number
  pause_before_ms?: number
  pause_after_ms?: number | null
  vad_conf?: number | null
  rms?: number
  wps?: number | null
  lang?: string | null
  has_question_mark?: boolean
  speaker?: 'me' | 'other' | null
  speaker_score?: number | null
  speaker_threshold?: number | null
  /** Time the job waited in the STT worker queue. */
  queue_ms?: number
  /** Speaker-embedding cost — null without a verifier. */
  speaker_ms?: number | null
  words?: WordTiming[]
}

/** The bus events BlueHUD cares about — docs/reference/event-bus.md. */
export interface BusEvent {
  id?: number
  type: string
  server_time?: number
  // hud_transcript
  phase?: 'partial' | 'final'
  utterance?: number
  text?: string
  language?: string | null
  audio_ms?: number
  whisper_ms?: number
  lag_ms?: number
  annotations?: Annotations
}

/** Speaker-verification settings on the shared STT service. */
export interface SpeakerSettings {
  enabled: boolean
  /** `stt.speaker_ref` as written — empty disables verification. */
  ref: string
  threshold: number
  /** Read-only (effective only): verification actually running. */
  active?: boolean
  /** Read-only (effective only): the ref resolved on the service's
   * home dir — null when unset or not found. */
  ref_path?: string | null
}

/** `/stream` segmentation / partials / transcription settings — bound
 * per STT connection (the voice server reconnects after a PATCH). */
export interface StreamSettings {
  threshold: number
  min_silence_ms: number
  pad_ms: number
  min_speech_ms: number
  max_utterance_s: number
  partial_min_s: number
  partial_interval_s: number
  word_timestamps: boolean
}

export interface HudSettings {
  speaker: SpeakerSettings
  stream: StreamSettings
}

/** `GET/PATCH /voice/hud/settings` — live values vs config.yaml. */
export interface HudSettingsResponse {
  effective: HudSettings
  persisted: HudSettings
  shared?: boolean
  /** PATCH only: the HUD stream bounced onto the new settings. */
  reconnected?: boolean
  reconnect_error?: string
}
