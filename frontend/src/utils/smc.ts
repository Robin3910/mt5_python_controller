// SMC 区间识别（纯函数，无副作用）：
// 在给定 K 线序列上识别 FVG / Order Block / Premium-Discount Zone / 神奇九转，
// 供 K 线图绘制方块和数字标记。只做前端展示用，不参与任何交易决策。
export interface SmcBar {
  time: number
  open: number
  high: number
  low: number
  close: number
}

/** 价格区间：方块左沿 / 右沿（K 线下标）与上下沿。 */
export interface SmcZone {
  /** 区间起点 K 线下标（方块左沿） */
  startIndex: number
  /** 区间终点 K 线下标；null 表示延伸到最新 K 线（方块右沿） */
  endIndex: number | null
  /** 区间上沿 */
  top: number
  /** 区间下沿 */
  bottom: number
  /** 1 = 看涨/支撑，-1 = 看跌/阻力 */
  bias: 1 | -1
}

export type FvgZone = SmcZone

export interface PdzZone extends SmcZone {
  kind: 'premium' | 'discount'
}

/** 神奇九转：某根 K 线上的计数（1~9）。 */
export interface NineTurnMark {
  index: number
  count: number
  /** 1 = 买入结构（看涨，数字画在 K 线下方），-1 = 卖出结构（看跌，画在上方） */
  direction: 1 | -1
}

// ---------------------------- FVG ----------------------------

export interface DetectFvgOptions {
  /**
   * 最小缺口高度（价格单位）。缺口小于该值时忽略，用来滤掉噪音缺口。
   * 默认 0，即不过滤。
   */
  minHeight?: number
}

/**
 * 识别 FVG 缺口。
 *
 * 经典三根 K 线定义（第 i 根为确认根）：
 * - 多头 FVG：low[i] > high[i-2]，区间为 [high[i-2], low[i]]；
 * - 空头 FVG：high[i] < low[i-2]，区间为 [low[i-2], high[i]]。
 *
 * 回补规则：多头缺口被后续 low 跌破下沿、空头缺口被后续 high 越过上沿即视为完全回补，
 * endIndex 定格在回补发生的那根 K 线；从未回补的缺口 endIndex 为 null，
 * 由绘图侧延伸到最后一根 K 线。部分回补不缩短区间（与 Pine 端整块删除的行为一致）。
 */
export function detectFvg(bars: SmcBar[], options: DetectFvgOptions = {}): FvgZone[] {
  const minHeight = Math.max(0, options.minHeight ?? 0)
  const zones: FvgZone[] = []
  if (!Array.isArray(bars) || bars.length < 3) return zones

  for (let i = 2; i < bars.length; i++) {
    const prev2 = bars[i - 2]
    const current = bars[i]
    if (!isFiniteBar(prev2) || !isFiniteBar(current)) continue

    let zone: FvgZone | null = null
    if (current.low > prev2.high) {
      zone = { startIndex: i - 2, endIndex: null, top: current.low, bottom: prev2.high, bias: 1 }
    } else if (current.high < prev2.low) {
      zone = { startIndex: i - 2, endIndex: null, top: prev2.low, bottom: current.high, bias: -1 }
    }
    if (!zone || zone.top - zone.bottom < minHeight) continue
    zones.push(zone)
  }

  // 第二遍：确定每块缺口回补到哪一根。
  for (const zone of zones) {
    for (let j = zone.startIndex + 2; j < bars.length; j++) {
      const bar = bars[j]
      if (!isFiniteBar(bar)) continue
      const filled = zone.bias === 1 ? bar.low < zone.bottom : bar.high > zone.top
      if (filled) {
        zone.endIndex = j
        break
      }
    }
  }
  return zones
}

// ---------------------------- Order Block ----------------------------

export interface DetectObOptions {
  /** 摆动点确认半径（左右各看多少根 K 线），默认 5 */
  swingLength?: number
  /** 每个方向最多保留多少个 OB，默认 10 */
  maxZones?: number
}

/**
 * 识别 Order Block（简化版，与 Pine 端同思路）：
 * - 收盘价上破前一个摆动高点 → 看涨 OB（支撑）：取摆动高点至突破根之间最低的低点那根 K 线，
 *   区间为该根的 [low, high]；
 * - 收盘价下破前一个摆动低点 → 看跌 OB（阻力）：取区间内最高的高点那根 K 线。
 *
 * 失效（mitigation）：看涨 OB 被后续 low 跌破下沿、看跌 OB 被后续 high 越过上沿后停止延伸。
 */
export function detectOb(bars: SmcBar[], options: DetectObOptions = {}): SmcZone[] {
  const swingLength = Math.max(1, Math.floor(options.swingLength ?? 5))
  const maxZones = Math.max(1, Math.floor(options.maxZones ?? 10))
  const zones: SmcZone[] = []
  if (!Array.isArray(bars) || bars.length <= swingLength * 2) return zones

  let pivotHigh: { level: number; index: number } | null = null
  let pivotLow: { level: number; index: number } | null = null

  for (let i = swingLength; i < bars.length; i++) {
    // 当前根往前 swingLength 根刚好凑齐「左右各 swingLength 根」的确认窗口
    const candidateIndex = i - swingLength
    if (candidateIndex - swingLength >= 0) {
      const candidate = bars[candidateIndex]
      if (isFiniteBar(candidate)) {
        let isHigh = true
        let isLow = true
        for (let k = candidateIndex - swingLength; k <= candidateIndex + swingLength; k++) {
          const other = bars[k]
          if (k === candidateIndex || !isFiniteBar(other)) continue
          if (other.high >= candidate.high) isHigh = false
          if (other.low <= candidate.low) isLow = false
        }
        if (isHigh) pivotHigh = { level: candidate.high, index: candidateIndex }
        if (isLow) pivotLow = { level: candidate.low, index: candidateIndex }
      }
    }

    const bar = bars[i]
    if (!isFiniteBar(bar)) continue
    if (pivotHigh && bar.close > pivotHigh.level) {
      const ob = extremeBar(bars, pivotHigh.index, i, 'low')
      if (ob) zones.push({ startIndex: ob, endIndex: null, top: bars[ob].high, bottom: bars[ob].low, bias: 1 })
      pivotHigh = null
    }
    if (pivotLow && bar.close < pivotLow.level) {
      const ob = extremeBar(bars, pivotLow.index, i, 'high')
      if (ob) zones.push({ startIndex: ob, endIndex: null, top: bars[ob].high, bottom: bars[ob].low, bias: -1 })
      pivotLow = null
    }
  }

  // 失效：看涨跌破下沿 / 看跌越过上沿
  for (const zone of zones) {
    for (let j = zone.startIndex + 1; j < bars.length; j++) {
      const bar = bars[j]
      if (!isFiniteBar(bar)) continue
      const mitigated = zone.bias === 1 ? bar.low < zone.bottom : bar.high > zone.top
      if (mitigated) {
        zone.endIndex = j
        break
      }
    }
  }

  // 只保留每方向最近 maxZones 个
  const keep = (bias: 1 | -1) => zones.filter((z) => z.bias === bias).sort((a, b) => a.startIndex - b.startIndex).slice(-maxZones)
  return keep(1).concat(keep(-1)).sort((a, b) => a.startIndex - b.startIndex)
}

// ---------------------------- Premium / Discount Zone ----------------------------

/**
 * 识别 Premium / Discount 区间。
 *
 * trailing 极值 = 截至当前的历史最高 high 与最低 low；一旦刷新极值，
 * 之前的区间结束、新区间开始（与 Pine 端 trailingExtremes 的更新方式一致）。
 * - Premium：  [0.95*top + 0.05*bottom, top]
 * - Discount： [bottom, 0.95*bottom + 0.05*top]
 *
 * 区间过于扁平（上下沿间距为 0）时跳过。
 */
export function detectPdz(bars: SmcBar[]): PdzZone[] {
  const zones: PdzZone[] = []
  if (!Array.isArray(bars) || bars.length < 2) return zones

  let top = Number.NEGATIVE_INFINITY
  let bottom = Number.POSITIVE_INFINITY
  let segStart = 0

  const closeSegment = (end: number) => {
    if (!Number.isFinite(top) || !Number.isFinite(bottom) || top <= bottom) return
    zones.push({ startIndex: segStart, endIndex: end, top, bottom: 0.95 * top + 0.05 * bottom, bias: -1, kind: 'premium' })
    zones.push({ startIndex: segStart, endIndex: end, top: 0.95 * bottom + 0.05 * top, bottom, bias: 1, kind: 'discount' })
  }

  for (let i = 0; i < bars.length; i++) {
    const bar = bars[i]
    if (!isFiniteBar(bar)) continue
    const nextTop = Math.max(top, bar.high)
    const nextBottom = Math.min(bottom, bar.low)
    if (nextTop !== top || nextBottom !== bottom) {
      if (i > segStart) closeSegment(i - 1)
      segStart = i
      top = nextTop
      bottom = nextBottom
    }
  }
  closeSegment(bars.length - 1)
  return zones
}

// ---------------------------- 神奇九转 ----------------------------

/**
 * 神奇九转（TD Setup 简化版）：
 * - 买入结构（看涨）：close < close[4] 连续计数；
 * - 卖出结构（看跌）：close > close[4] 连续计数；
 * 计数到 9 后重置。返回每根 K 线的计数（1~9），供图上标数字。
 */
export function detectNineTurn(bars: SmcBar[]): NineTurnMark[] {
  const marks: NineTurnMark[] = []
  if (!Array.isArray(bars) || bars.length < 5) return marks

  let buyCount = 0
  let sellCount = 0
  for (let i = 4; i < bars.length; i++) {
    const prev = bars[i - 4]
    const bar = bars[i]
    if (!isFiniteBar(prev) || !isFiniteBar(bar)) {
      buyCount = 0
      sellCount = 0
      continue
    }
    const isBuy = bar.close < prev.close
    const isSell = bar.close > prev.close
    buyCount = isBuy ? buyCount + 1 : 0
    sellCount = isSell ? sellCount + 1 : 0
    if (buyCount > 0) marks.push({ index: i, count: buyCount, direction: 1 })
    if (sellCount > 0) marks.push({ index: i, count: sellCount, direction: -1 })
    if (buyCount >= 9) buyCount = 0
    if (sellCount >= 9) sellCount = 0
  }
  return marks
}

// ---------------------------- helpers ----------------------------

/** 在 [from, to] 闭区间内找 low 最低 / high 最高的那根 K 线下标。 */
function extremeBar(bars: SmcBar[], from: number, to: number, field: 'low' | 'high'): number | null {
  let best: number | null = null
  for (let i = Math.max(0, from); i <= Math.min(to, bars.length - 1); i++) {
    const bar = bars[i]
    if (!isFiniteBar(bar)) continue
    if (best === null || (field === 'low' ? bar.low < bars[best].low : bar.high > bars[best].high)) {
      best = i
    }
  }
  return best
}

function isFiniteBar(bar: SmcBar | undefined): bar is SmcBar {
  if (!bar) return false
  return [bar.high, bar.low].every((value) => Number.isFinite(value))
}
