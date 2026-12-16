/** Shared time/date formatting — the app's single place for
 * `toLocale*` rendering so identical timestamps read the same
 * everywhere. Inputs accept whatever `new Date()` takes (epoch ms,
 * ISO strings, Dates); journal frames carry seconds — convert with
 * `ts * 1000` at the call site. */

function asDate(input: number | string | Date): Date {
  return input instanceof Date ? input : new Date(input)
}

/** "14:32" — hour/minute only (frame/tool/activity rows). */
export function formatTime(input: number | string | Date): string {
  return asDate(input).toLocaleTimeString([], {
    hour: '2-digit',
    minute: '2-digit',
  })
}

/** Bare `toLocaleTimeString()` — the locale default with seconds
 * (claim lines, where the extra precision is wanted). */
export function formatTimeSeconds(input: number | string | Date): string {
  return asDate(input).toLocaleTimeString()
}

/** Locale date+time — plan modified stamps, queue `enqueued_at`,
 * search subtitles. */
export function formatDateTime(input: number | string | Date): string {
  return asDate(input).toLocaleString()
}
