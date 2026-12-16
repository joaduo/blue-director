import { ref } from 'vue'
import { useSettingsStore } from '../stores/settings'

/** Default column width — DrawerShell's `w-80`. */
const DEFAULT_WIDTH = 320
const MIN_WIDTH = 220
/** Cap so a drawer can never swallow the chat stage. */
const MAX_VIEWPORT_RATIO = 0.6

/** Edge-drag resize for drawer columns: pointerdown on the handle
 * starts a drag, pointermove previews the new width (viewport-clamped),
 * pointerup persists it in `settings.drawerWidths[key]`; double-click
 * resets to the default. No-op when `key` is undefined. */
export function useResizableWidth(key: string | undefined) {
  const settings = useSettingsStore()
  const width = ref<number | null>(
    key ? (settings.drawerWidths[key] ?? null) : null
  )

  function startResize(ev: PointerEvent) {
    if (!key || ev.button !== 0) return
    ev.preventDefault()
    const startX = ev.clientX
    const startW = width.value ?? DEFAULT_WIDTH
    const max = Math.round(window.innerWidth * MAX_VIEWPORT_RATIO)
    const onMove = (e: PointerEvent) => {
      width.value = Math.min(
        max,
        Math.max(MIN_WIDTH, startW + e.clientX - startX)
      )
    }
    const onUp = () => {
      window.removeEventListener('pointermove', onMove)
      window.removeEventListener('pointerup', onUp)
      document.body.style.cursor = ''
      document.body.style.userSelect = ''
      if (width.value !== null) {
        settings.drawerWidths = {
          ...settings.drawerWidths,
          [key]: width.value,
        }
      }
    }
    document.body.style.cursor = 'col-resize'
    document.body.style.userSelect = 'none'
    window.addEventListener('pointermove', onMove)
    window.addEventListener('pointerup', onUp)
  }

  function resetWidth() {
    if (!key) return
    width.value = null
    const { [key]: _, ...rest } = settings.drawerWidths
    settings.drawerWidths = rest
  }

  return { width, startResize, resetWidth }
}
