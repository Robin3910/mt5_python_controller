import { inject, onActivated, onBeforeUnmount, onDeactivated, onMounted, ref } from 'vue'
import { routeLocationKey, routerKey } from 'vue-router'

export function usePageActivity(enter: () => void | Promise<void>, leave?: () => void) {
  const active = ref(false)
  const route = inject(routeLocationKey, null)
  const router = inject(routerKey, null)

  function start() {
    if (active.value || (route && router && route.path !== router.currentRoute.value.path)) return
    active.value = true
    return enter()
  }

  function stop() {
    if (!active.value) return
    active.value = false
    leave?.()
  }

  onMounted(start)
  onActivated(start)
  onDeactivated(stop)
  onBeforeUnmount(stop)
  return active
}
