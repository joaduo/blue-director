/** Echo bookkeeping shared by the chat store's live-stream ↔ stored
 * record reconciliation: a live `message_end` boundary and the stored
 * `agent_message` that lands behind it describe the same reply —
 * whichever arrives second must reconcile, not render (or speak) a
 * second copy. Pure helpers + the per-turn ledger, unit-tested. */

/** Bound on turns tracked simultaneously — a turn that never ends
 * can't grow the maps forever. */
export const MAX_ECHO_TURNS = 64

/** Whitespace-insensitive comparison key: a streamed reply and its
 * stored record can differ in whitespace/newlines only. */
export function normText(text: string): string {
  return text.trim().replace(/\s+/g, ' ')
}

export interface EchoKey {
  /** The server's per-turn message index; -1 = not carried. */
  n: number
  /** `normText` of the message body. */
  norm: string
}

/** A boundary and an echo match when both carry the server's `n` and
 * it agrees; when either side lacks it (`-1`), normalized text is the
 * fallback key. */
export function echoMatches(e: EchoKey, n: number, norm: string): boolean {
  return n >= 0 && e.n >= 0 ? e.n === n : e.norm === norm
}

/** Bound a turn→list map at MAX_ECHO_TURNS entries (oldest dropped
 * first). */
export function trimEchoes<T>(map: Map<string, T[]>): void {
  while (map.size > MAX_ECHO_TURNS) map.delete(map.keys().next().value!)
}

/** Per-turn reconciliation ledger: `pending` — bubbles a live
 * `message_end` closed, waiting for their stored `agent_message`
 * echo (same `n`, or same text); `early` — `agent_message`s rendered
 * with no boundary seen, so a live `message_end` arriving late (a
 * buffered burst, a REST catch-up race) reconciles instead of
 * rendering a second copy. */
export class EchoLedger {
  private pending = new Map<string, { bubbleId: number; n: number; norm: string }[]>()
  private early = new Map<string, EchoKey[]>()

  /** A live `message_end` boundary arrived: true when the stored echo
   * already rendered this message (the boundary must render nothing). */
  boundarySeen(turnId: string, n: number, norm: string): boolean {
    const keys = this.early.get(turnId)
    if (!keys) return false
    const i = keys.findIndex((k) => echoMatches(k, n, norm))
    if (i < 0) return false
    keys.splice(i, 1)
    return true
  }

  /** A live boundary closed `bubbleId` — remember it so the stored
   * echo arriving later reconciles instead of double-rendering. */
  noteBoundary(turnId: string, bubbleId: number, n: number, norm: string): void {
    const queue = this.pending.get(turnId) ?? []
    queue.push({ bubbleId, n, norm })
    this.pending.set(turnId, queue)
    trimEchoes(this.pending)
  }

  /** A stored `agent_message` arrived: the bubbleId of the
   * boundary-closed bubble it echoes (fill-in — no second render),
   * or undefined when it is a new message. A consumed match is
   * removed whether or not the bubble is still around. */
  takeEcho(turnId: string, n: number, norm: string): number | undefined {
    const queue = this.pending.get(turnId)
    if (!queue) return undefined
    const i = queue.findIndex((p) => echoMatches(p, n, norm))
    if (i < 0) return undefined
    return queue.splice(i, 1)[0].bubbleId
  }

  /** The stored echo rendered with no boundary seen — remember it so
   * a late `message_end` reconciles instead of rendering again. */
  noteEcho(turnId: string, n: number, norm: string): void {
    const keys = this.early.get(turnId) ?? []
    keys.push({ n, norm })
    this.early.set(turnId, keys)
    trimEchoes(this.early)
  }

  /** Turn closed — its echo bookkeeping dies with it. */
  forgetTurn(turnId: string): void {
    this.pending.delete(turnId)
    this.early.delete(turnId)
  }

  /** Conversation switch — every turn's bookkeeping resets. */
  clear(): void {
    this.pending.clear()
    this.early.clear()
  }
}
