import { onMounted, onUnmounted, ref } from 'vue'

/** The mobile/desktop split the client already uses: Tailwind's `sm`
 * breakpoint (640 px) — the one `DrawerShell` flips on. Below it
 * drawers overlay the stage (mobile); from it up they sit inline
 * pushing the chat (desktop). Evaluated at call time, so a resize
 * between clicks is honored. */
export function isDesktop(): boolean {
  return window.matchMedia('(min-width: 640px)').matches
}

/** Reactive `isDesktop` for templates/styles — tracks the `sm`
 * media query across window resizes. */
export function useIsDesktop() {
  const desktop = ref(isDesktop())
  const mq = window.matchMedia('(min-width: 640px)')
  const onChange = () => (desktop.value = mq.matches)
  onMounted(() => mq.addEventListener('change', onChange))
  onUnmounted(() => mq.removeEventListener('change', onChange))
  return desktop
}
