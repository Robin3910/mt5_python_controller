import { computed, ref, watch } from 'vue'
import { defineStore } from 'pinia'
import { useAuthStore } from './auth'
import { useHubStore } from './hub'

function quoteSymbolLabel(symbol: string): string {
  return symbol.toUpperCase()
    .replace(/\.(?:C|M|PRO|RAW)?$/, '')
    .replace(/^([A-Z]{6})(?:M|MICRO)$/, '$1')
}

export const usePrimaryQuotesStore = defineStore('primary-quotes', () => {
  const hub = useHubStore()
  const auth = useAuthStore()
  const primaryNode = computed(() => hub.nodes.find(n => n.is_primary && n.enabled
    && n.owner_user_id != null && n.owner_user_id === auth.me?.user_id))
  const account = computed(() => primaryNode.value ? hub.accounts[primaryNode.value.node_id] ?? null : null)

  const quoteSymbols = computed(() => {
    const quotes = Object.entries(account.value?.quotes ?? {})
      .filter(([, q]) => q.bid > 0 || q.ask > 0 || q.mid > 0)
      .map(([symbol]) => symbol)
    const positions = (account.value?.positions ?? []).map(p => p.symbol).filter(Boolean)
    const byLabel = new Map<string, string>()
    // 按钮归并券商后缀，取数保留原始代码；有效报价优先于仅有持仓的品种。
    const byName = (a: string, b: string) => a.toUpperCase().localeCompare(b.toUpperCase())
    for (const symbol of [...quotes.sort(byName), ...positions.sort(byName)]) {
      const label = quoteSymbolLabel(symbol)
      if (!byLabel.has(label)) byLabel.set(label, symbol)
    }
    return byLabel
  })
  const availableSymbols = computed(() => [...quoteSymbols.value.keys()].sort())
  const storageKey = computed(() => primaryNode.value
    ? `primary-quote:${primaryNode.value.owner_user_id}:${primaryNode.value.node_id}` : '')
  const preference = ref('')
  watch([storageKey, availableSymbols], ([key, labels], [previousKey]) => {
    if (key !== previousKey) {
      try { preference.value = key ? localStorage.getItem(key) || '' : '' }
      catch { preference.value = '' }
    }
    if (labels.length && !labels.includes(preference.value)) selectLabel(labels[0])
  }, { immediate: true })
  const selectedLabel = computed(() => quoteSymbols.value.has(preference.value)
    ? preference.value : availableSymbols.value[0] ?? '')
  const currentSymbol = computed(() => quoteSymbols.value.get(selectedLabel.value) ?? '')

  function selectLabel(label: string): void {
    if (!quoteSymbols.value.has(label)) return
    preference.value = label
    try { localStorage.setItem(storageKey.value, label) } catch { /* 本次会话仍共享选中项 */ }
  }

  return { primaryNode, account, availableSymbols, selectedLabel, currentSymbol, selectLabel }
})
