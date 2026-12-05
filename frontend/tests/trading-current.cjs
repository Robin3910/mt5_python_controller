const { test } = require('node:test')
const assert = require('node:assert/strict')
const { chromium } = require('playwright')

const baseURL = process.env.TRADING_TEST_URL || 'http://127.0.0.1:5173'
const nodeApi = '/api/nodes/primary'
const gold = 'XAUUSDm'

async function openTrading(t, account) {
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL })
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 390, height: 900 } })
  page.setDefaultTimeout(8000)
  await page.addInitScript(() => localStorage.setItem('token', 'test-fixture'))
  let socket
  await page.routeWebSocket('**/ws/admin*', ws => { socket = ws })
  const writes = []
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    let json = {}
    if (path === '/api/me') json = { user_id: 1, menus: ['trading'], capabilities: [] }
    if (path === '/api/nodes') json = [{ node_id: 'primary', owner_user_id: 1, enabled: true, is_primary: true, status: 'online' }]
    if (path === `${nodeApi}/account`) {
      if (!account) return route.fulfill({ status: 404, json: {} })
      json = account
    }
    if (path.endsWith('/deals')) json = { items: [], total: 0 }
    if (request.method() === 'POST') {
      const body = request.postDataJSON()
      writes.push({ path, body })
      if (path === '/api/trading/task-positions/close') json = { sent: body.tickets.length, failed: [] }
      if (path === `${nodeApi}/pending-orders/cancel`) json = { status: 'ok', cancelled: body.tickets.length, failed: [] }
    }
    await route.fulfill({ json })
  })
  await page.goto(baseURL + '/trading')
  return {
    page, writes,
    report(snapshot) {
      account = snapshot
      socket.send(JSON.stringify({ type: 'account', data: { ...snapshot, node_id: 'primary' } }))
    },
  }
}

function position(ticket, magic, extra = {}) {
  return { ticket, magic, symbol: gold, type: 'BUY', volume: 0.01, price_open: 3598, tp: 3650, sl: 3500, profit: 0, ...extra }
}

function order(ticket, magic, extra = {}) {
  return { ticket, magic, symbol: gold, type: 'BUY', volume: 0.01, price_open: 3590, tp: 3650, sl: 3500, time: 1750000000, pending_kind: 'limit', ...extra }
}

test('顶部品种合并券商后缀，报价和开仓使用实际品种', async t => {
  const positions = [position(91, 0, { symbol: 'BTCUSD.C' })]
  const quotes = { 'BTCUSD.C': { mid: 101 }, BTCUSD: { mid: 100 }, BTCUSDT: { mid: 102 }, [gold]: { mid: 200 } }
  const { page, report } = await openTrading(t, { updated_at: 1, quotes, positions, orders: [] })
  const chips = page.locator('.tr-chips')
  await chips.getByRole('button', { name: 'BTCUSD', exact: true }).waitFor()
  for (const width of [390, 1020]) {
    await page.setViewportSize({ width, height: 900 })
    assert.deepEqual(await chips.getByRole('button').allTextContents(), ['BTCUSD', 'BTCUSDT', 'XAUUSD'])
    assert.ok(await chips.evaluate(el => el.scrollWidth <= el.clientWidth))
  }
  assert.equal(await page.locator('.tr-price').innerText(), '100.00')
  await chips.getByRole('button', { name: 'XAUUSD', exact: true }).click()
  await page.getByText('200.00', { exact: true }).waitFor()

  report({ updated_at: 2, quotes: { BTCUSD: { mid: 100 }, 'XAUUSD.c': { mid: 201 } }, positions, orders: [] })
  await page.getByText('201.00', { exact: true }).waitFor()
  assert.equal(await chips.locator('.on').innerText(), 'XAUUSD')
  await page.getByRole('button', { name: '市价开仓', exact: true }).click()
  assert.equal(await page.locator('.od-title-sym').innerText(), 'XAUUSD.C')
})

test('任务合并后保留分项统计和原有下发范围', async t => {
  const { page, writes } = await openTrading(t, {
    updated_at: 1,
    positions: [
      position(100, 81, { opening_method: 'grid', profit: 6 }),
      position(101, 82, { opening_method: 'grid', profit: -2 }),
      position(102, 0), position(103, 88),
      position(104, 99, { ai_template: 'tpl_1', profit: 50 }),
      position(200, 201, { symbol: 'BTCUSD', profit: 3 }),
    ],
    orders: [
      order(100, 81), order(105, 82, { opening_method: 'grid' }),
      order(106, 0), order(107, 88), order(109, 99, { ai_template: 'tpl_1' }),
      order(300, 301, { symbol: 'EURUSD', opening_method: 'trend_limit' }),
    ],
  })
  const tab = page.getByRole('button', { name: /^当前交易/ })
  await tab.getByText('10', { exact: true }).waitFor()
  const bookFor = symbol => page.locator('.tr-current-book').filter({ has: page.getByText(symbol, { exact: true }) })
  const book = bookFor(gold)
  const groups = label => book.locator('.tr-current-group').filter({ has: page.getByText(label, { exact: true }) })
  const grid = groups('智能吸筹')
  assert.equal(await grid.count(), 2)
  for (const group of await grid.all()) {
    assert.deepEqual(await group.locator('.tr-row-state').allTextContents(), ['持仓', '待成交'])
  }
  for (const name of ['手工单', '开仓方式未知']) {
    const entries = groups(name)
    assert.equal(await entries.count(), 2)
    for (const group of await entries.all()) assert.equal(await group.locator('.tr-row-state').count(), 1)
  }
  assert.deepEqual(await bookFor('BTCUSD').locator('.tr-row-state').allTextContents(), ['持仓'])
  const pendBook = bookFor('EURUSD')
  assert.deepEqual(await pendBook.locator('.tr-row-state').allTextContents(), ['待成交'])
  assert.equal(await pendBook.getByRole('button', { name: '一键平仓', exact: true }).count(), 0)
  assert.match(await book.locator('.tr-book-head').innerText(), /持仓 4 笔.*待成交 4 张/s)
  assert.match(await page.locator('.tr-sum').innerText(), /当前持仓\s*5 笔.*浮动盈亏\s*\+7\.00/s)

  async function confirm(button, label) {
    const dialog = page.getByRole('dialog')
    await button.click()
    await Promise.all([
      page.waitForRequest(r => r.method() === 'POST' && new URL(r.url()).pathname.startsWith(nodeApi)),
      dialog.getByRole('button', { name: label, exact: true }).click(),
    ])
    await dialog.waitFor({ state: 'hidden' })
  }
  await confirm(grid.first().getByRole('button', { name: '平仓', exact: true }), '确认平仓')
  await confirm(grid.first().getByRole('button', { name: '撤单', exact: true }), '确认撤单')
  await confirm(book.getByRole('button', { name: '平盈', exact: true }), '确认')
  await confirm(book.getByRole('button', { name: '一键平仓', exact: true }), '确认')
  await confirm(book.getByRole('button', { name: '删挂单', exact: true }), '确认')
  assert.deepEqual(writes, [
    { path: `${nodeApi}/close`, body: { target: 'ticket', ticket: 100 } },
    { path: `${nodeApi}/pending-orders/100/cancel`, body: null },
    { path: `${nodeApi}/close`, body: { target: 'ticket', ticket: 100 } },
    { path: `${nodeApi}/close`, body: { target: 'symbol', symbol: gold } },
    { path: `${nodeApi}/pending-orders/cancel`, body: { tickets: [100, 105, 106, 107] } },
  ])
})

test('任务平仓锁定确认时的持仓，保留同名任务和挂单', async t => {
  const market = { opening_method: 'trend_market' }
  const account = {
    updated_at: 1,
    positions: [position(11, 81, market), position(12, 81, market), position(21, 82, market), position(31, 0)],
    orders: [order(14, 81, market), order(41, 84, market)],
  }
  const { page, writes, report } = await openTrading(t, account)
  const buttons = page.getByRole('button', { name: '任务平仓', exact: true })
  const first = buttons.first()
  await first.waitFor()
  assert.equal(await buttons.count(), 2)
  const dialog = page.getByRole('dialog')
  await first.click()
  assert.match(await dialog.innerText(), /市价开仓.*魔术号 81.*2 笔持仓/)
  await dialog.getByRole('button', { name: '取消' }).click()
  await dialog.waitFor({ state: 'hidden' })
  assert.deepEqual(writes, [])

  await first.click()
  report({ ...account, updated_at: 2, positions: [...account.positions, position(13, 81, market)] })
  await page.getByText('持仓 3 笔 · 0.03 手', { exact: true }).waitFor()
  await dialog.getByRole('button', { name: '确认', exact: true }).click()
  await page.getByText('已提交 2 笔任务持仓的平仓指令').waitFor()
  assert.deepEqual(writes, [{ path: '/api/trading/task-positions/close', body: {
    node_id: 'primary', symbol: gold, magic: 81, tickets: [11, 12],
  } }])
})

test('区分账户上报状态，挂单折叠保留合计笔数', async t => {
  const { page, report } = await openTrading(t, null)
  await page.getByText('等待主节点上报账户数据…', { exact: true }).waitFor()
  report({ updated_at: 1, positions: [], orders: [] })
  await page.getByText('暂无当前交易', { exact: true }).waitFor()

  const positions = [position(90, 81, { opening_method: 'grid' })]
  report({ updated_at: 2, positions })
  await page.getByText(/客户端未上报挂单/).waitFor()
  assert.equal(await page.getByRole('button', { name: '平仓', exact: true }).isVisible(), true)
  assert.equal(await page.getByText('暂无当前交易', { exact: true }).count(), 0)

  const orders = Array.from({ length: 21 }, (_, index) => order(100 + index, 81))
  report({ updated_at: 3, positions, orders })
  await page.getByRole('button', { name: /^当前交易/ }).getByText('22', { exact: true }).waitFor()
  const group = page.locator('.tr-current-group')
  assert.equal(await group.locator('.tr-current-grid.tr-line').count(), 21)
  await page.getByRole('button', { name: '展开其余 1 张…' }).click()
  assert.equal(await group.locator('.tr-current-grid.tr-line').count(), 22)
})
