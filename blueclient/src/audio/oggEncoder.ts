/** Ogg Vorbis encoder (wasm, lazy-loaded) — the "network saver"
 * path: trimmed PCM → ogg blob before upload (~10× smaller than
 * WAV). Any failure is handled by the caller falling back to the
 * WAV. The wasm payload only downloads on first use. */

type OggEncoder = Awaited<
  ReturnType<
    typeof import('wasm-media-encoders/esnext').createOggEncoder
  >
>

let encPromise: Promise<OggEncoder> | null = null

function encoder(): Promise<OggEncoder> {
  encPromise ??= import('wasm-media-encoders/esnext').then((m) =>
    m.createOggEncoder()
  )
  return encPromise
}

/** Encode mono float PCM to an ogg/vorbis blob. vbrQuality 2 keeps
 * speech transparent to Whisper at roughly half the default rate. */
export async function encodeOgg(
  pcm: Float32Array,
  sampleRate: number
): Promise<Blob> {
  const enc = await encoder()
  enc.configure({ channels: 1, sampleRate, vbrQuality: 2 })
  const parts: Uint8Array[] = []
  const CHUNK = 8192
  for (let off = 0; off < pcm.length; off += CHUNK) {
    // encode()/finalize() return encoder-owned memory — copy it.
    parts.push(
      enc.encode([pcm.subarray(off, off + CHUNK)]).slice()
    )
  }
  parts.push(enc.finalize().slice())
  return new Blob(parts as BlobPart[], { type: 'audio/ogg' })
}
