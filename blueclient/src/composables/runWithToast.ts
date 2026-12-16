import { apiErrorText } from '../services/api'
import { useUiStore } from '../stores/ui'

/** Run `action`; on failure report `<label> failed: <api error text>`
 * through `report` (an error toast by default — the plan detail
 * drawer's inline feedback overrides it) and resolve to `fallback`,
 * `undefined` when not given, so the awaiter can branch on result
 * vs failure. */
export async function runWithToast<T, F = undefined>(
  action: () => Promise<T>,
  label: string,
  fallback?: F,
  report?: (message: string) => void
): Promise<T | F | undefined> {
  try {
    return await action()
  } catch (e) {
    const tell = report ?? ((m: string) => useUiStore().toast(m, 'error'))
    tell(`${label} failed: ${apiErrorText(e)}`)
    return fallback
  }
}
