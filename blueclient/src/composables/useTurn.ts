import { useChatStore } from '../stores/chat'
import { useSettingsStore } from '../stores/settings'
import type { FileMention } from '../types'

/** Shared turn helper: send a prompt over the bus + mark it for
 * speech when wanted (unmuted client / button takes force it —
 * voice mode on its own does not imply speech). The actual
 * rendering happens wherever the secretary assigns the turn —
 * usually this same client, through the live store's SpeechChunker
 * + speechSynthesis queue. */
export function useTurn() {
  const chat = useChatStore()
  const settings = useSettingsStore()

  async function sendAndMaybeSpeak(
    text: string,
    source = 'web',
    forceSpeak = false,
    conversation?: string | null,
    mentions?: FileMention[]
  ): Promise<void> {
    const wantSpeak = forceSpeak || settings.autoSpeak
    await chat.send(text, source, {
      speak: wantSpeak,
      conversation,
      mentions,
    })
  }

  return { sendAndMaybeSpeak }
}
