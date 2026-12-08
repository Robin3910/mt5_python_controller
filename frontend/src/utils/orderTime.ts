const beijing = new Intl.DateTimeFormat('en-GB', {
  timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
})

/** 仅用于 MT5 实时快照。缺少券商偏移时沿用 0 表示时间未知。 */
export function snapshotTimeUtc(time: number, offset: number | null | undefined): number {
  return time > 0 && offset != null && Number.isFinite(offset) ? time - offset : 0
}

export function formatOrderTime(
  utc: number | null | undefined,
  style: 'minutes' | 'seconds' | 'full' | 'clock' = 'minutes',
): string {
  if (!utc || utc < 0) return '—'
  const date = new Date(utc * 1000)
  if (!Number.isFinite(date.getTime())) return '—'
  const { year, month, day, hour, minute, second } = Object.fromEntries(
    beijing.formatToParts(date).map(part => [part.type, part.value]),
  )
  const clock = `${hour}:${minute}`
  if (style === 'clock') return clock
  const short = `${month}-${day} ${clock}`
  if (style === 'minutes') return short
  return style === 'full' ? `${year}-${short}:${second}` : `${short}:${second}`
}
