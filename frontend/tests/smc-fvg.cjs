const { test } = require('node:test')
const assert = require('node:assert/strict')
const { detectFvg, detectNineTurn, detectOb, detectPdz } = require('../src/utils/smc.ts')

// 用 [open, high, low, close] 简写构造 K 线，time 仅作占位。
const bar = ([open, high, low, close], time = 0) => ({ time, open, high, low, close })
const bars = (...rows) => rows.map((row, index) => bar(row, index * 60))

test('FVG：不足三根 K 线时没有缺口', () => {
  assert.deepEqual(detectFvg([]), [])
  assert.deepEqual(detectFvg(bars([1, 3, 0, 2], [2, 4, 1, 3])), [])
})

test('FVG：多头缺口区间为 [high[i-2], low[i]]，回补后定格', () => {
  const zones = detectFvg(bars(
    [10, 12, 9, 11],
    [11, 13, 10, 12],
    [13, 16, 13.5, 15],
    [15, 15.5, 12.5, 13],
    [13, 14, 11, 11.5],
  ))
  assert.equal(zones.length, 1)
  assert.deepEqual([zones[0].bias, zones[0].top, zones[0].bottom, zones[0].endIndex], [1, 13.5, 12, 4])
})

test('OB：上破摆动高点生成看涨 OB', () => {
  // 构造一个摆动高点在 index 3（high 13），index 6 收盘上破
  const rows = bars(
    [10, 11, 9, 10],
    [10, 12, 10, 11],
    [11, 13, 11, 12], // index 2
    [12, 15, 12, 13], // index 3 摆动高点? 需要左右各 2 根都更低
    [13, 14, 11, 12],
    [12, 13, 10, 11],
    [11, 12, 9.5, 10],
    [10, 16, 10, 16], // index 7 收盘上破 15
  )
  const obs = detectOb(rows, { swingLength: 2 })
  assert.ok(obs.length >= 1)
  const bullish = obs.filter((z) => z.bias === 1)
  assert.ok(bullish.length >= 1)
  // OB 根是摆动高点到突破根之间 low 最低的那根，其区间必须是 [low, high]
  for (const z of bullish) {
    assert.ok(z.top > z.bottom)
    assert.equal(obs.some((o) => o.startIndex === z.startIndex && o.top === rows[z.startIndex].high && o.bottom === rows[z.startIndex].low), true)
  }
})

test('OB：下破摆动低点生成看跌 OB', () => {
  const rows = bars(
    [10, 11, 9, 10],
    [10, 11, 8, 9],
    [9, 10, 7, 8], // index 2 摆动低点
    [8, 9, 7.5, 8.5],
    [8.5, 10, 8, 9],
    [9, 10, 8.5, 9.5],
    [9.5, 10, 8, 8],  // index 6 收盘下破 7? 不破
    [8, 8.5, 5, 5], // index 7 收盘下破
  )
  const obs = detectOb(rows, { swingLength: 2 })
  const bearish = obs.filter((z) => z.bias === -1)
  assert.ok(bearish.length >= 1)
})

test('OB：maxZones 限制每个方向的数量', () => {
  const rows = []
  for (let i = 0; i < 60; i++) {
    const drift = i % 2 ? 1 : -1
    rows.push([10 + i * 0.1, 11 + i * 0.1 + drift, 9 + i * 0.1, 10 + i * 0.1])
  }
  const obs = detectOb(rows, { swingLength: 2, maxZones: 1 })
  assert.ok(obs.filter((z) => z.bias === 1).length <= 1)
  assert.ok(obs.filter((z) => z.bias === -1).length <= 1)
})

test('PDZ：刷新极值后旧区间结束、新区间开始', () => {
  const rows = bars(
    [10, 12, 8, 11],
    [11, 14, 10, 13], // 新高 → 旧区间闭合
    [13, 13.5, 12, 12.5],
  )
  const zones = detectPdz(rows)
  assert.ok(zones.length >= 2)
  const premium = zones.filter((z) => z.kind === 'premium')
  const discount = zones.filter((z) => z.kind === 'discount')
  assert.equal(premium.length, 2)
  assert.equal(discount.length, 2)
  // 第一段 [8, 12]：Premium 下沿 0.95*12+0.05*8 = 11.8，Discount 上沿 0.95*8+0.05*12 = 8.2
  assert.ok(Math.abs(premium[0].bottom - 11.8) < 1e-9)
  assert.ok(Math.abs(discount[0].top - 8.2) < 1e-9)
  assert.equal(premium[0].endIndex, 0)
  // 最后一段延伸到末尾
  assert.equal(premium[1].endIndex, 2)
})

test('PDZ：不足两根 K 线返回空', () => {
  assert.deepEqual(detectPdz([]), [])
  assert.deepEqual(detectPdz(bars([1, 2, 0.5, 1])), [])
})

test('九转：连续 9 根低于 4 根前收盘计为买入结构', () => {
  const rows = []
  for (let i = 0; i < 14; i++) rows.push([100 - i, 101 - i, 99 - i, 100 - i])
  const marks = detectNineTurn(bars(...rows))
  const buys = marks.filter((m) => m.direction === 1)
  // 计数到 9 后重置：前 9 个标记为 1..9，紧接着又从 1 开始
  assert.deepEqual(buys.map((m) => m.count), [1, 2, 3, 4, 5, 6, 7, 8, 9, 1])
  assert.equal(buys[0].index, 4)
})

test('九转：计数中断后重新从 1 开始', () => {
  const rows = []
  for (let i = 0; i < 8; i++) rows.push([100 - i, 101 - i, 99 - i, 100 - i])
  rows.push([92, 101, 91, 100]) // 收盘高于 4 根前，买入计数中断
  rows.push([99, 98, 97, 97])
  const marks = detectNineTurn(bars(...rows))
  const buys = marks.filter((m) => m.direction === 1)
  assert.deepEqual(buys.map((m) => m.count), [1, 2, 3, 4])
})

test('九转：卖出结构为看跌方向', () => {
  const rows = []
  for (let i = 0; i < 8; i++) rows.push([100 + i, 101 + i, 99 + i, 100 + i])
  const marks = detectNineTurn(bars(...rows))
  const sells = marks.filter((m) => m.direction === -1)
  assert.ok(sells.length >= 3)
  assert.equal(sells[0].index, 4)
})
