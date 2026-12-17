const { test } = require('node:test')
const assert = require('node:assert/strict')
const { chromium } = require('playwright')

const baseURL = process.env.ROUTE_TEST_URL || 'http://127.0.0.1:5173'
const nodes = ['甲', '乙'].map((name, index) => ({
  node_id: `n${index + 1}`, name: `${name}节点`, mt5_login: index + 1, owner_user_id: 1,
  status: 'online', enabled: true, is_primary: index === 0,
}))

async function openPage(t, width, options = {}) {
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL })
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width, height: 900 } })
  page.setDefaultTimeout(6000)
  await page.addInitScript(() => localStorage.setItem('token', 'test-fixture'))
  let socket
  let price = 3150.09
  const trends = []
  const accounts = []
  await page.routeWebSocket('**/ws/admin*', ws => { socket = ws })
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const url = new URL(route.request().url())
    const path = url.pathname
    let json = {}
    if (path === '/api/me') json = { user_id: 1, username: 'test', menus: ['home', 'nodes', 'trading'], capabilities: [] }
    if (path === '/api/nodes') json = options.nodes ?? nodes
    if (path.endsWith('/follow-channels')) json = { magics: [], ai_history: [], follow_history: [], manual_history: [] }
    if (path.endsWith('/account')) {
      const nodeId = path.split('/')[3]
      accounts.push(nodeId)
      json = options.account?.(nodeId) ?? { node_id: nodeId, positions: [], orders: [], updated_at: 1, balance: 100,
        quotes: { BTCUSD: { bid: price, ask: price, mid: price, change: 0 } } }
    }
    if (path.endsWith('/trend') && path.startsWith('/api/nodes/')) {
      const symbol = url.searchParams.get('symbol')
      trends.push(symbol)
      json = { symbol, price, ready: true, trend: 'bullish', score: 70, ema: {}, rsi: {}, config: { timeframe: 'M15' },
        bars: [{ time: 1750000000, open: 3140, high: 3160, low: 3130, close: price }],
        ema_series: [], rsi_series: [], bar_count: 1 }
    }
    if (path.endsWith('/dispatches')) json = { items: [], total: 0, page: 1 }
    if (path === '/api/groups' || path === '/api/strategies') json = []
    await route.fulfill({ json })
  })
  return { page, trends, accounts, updatePrice: next => { price = next }, getSocket: () => socket }
}

for (const width of [390, 1440]) {
  test(`首页与交易共用本人主节点的币种和选择 · ${width}px`, async t => {
    const quote = mid => ({ mid, bid: mid, ask: mid })
    const snapshot = {
      updated_at: 1, node_id: 'n1', quotes: { BTCUSD: quote(100), 'BTCUSD.C': quote(101), 'XAUUSD.c': quote(200), EMPTY: quote(0) },
      positions: [{ symbol: 'EURUSDm', ticket: 1, magic: 0, type: 'BUY', volume: 0.01, price_open: 1.1, profit: 0 }], orders: [],
    }
    const { page, getSocket } = await openPage(t, width, {
      nodes: [{ ...nodes[1], owner_user_id: 2, is_primary: true }, nodes[0]],
      account: id => id === 'n1' ? snapshot : { node_id: id, quotes: { USDJPY: quote(150) }, positions: [] },
    })
    const home = page.locator('.home-symbols')
    const trading = page.locator('.tr-chips')
    const nav = page.getByRole('navigation', { name: '顶部导航' })
    const labels = ['BTCUSD', 'EURUSD', 'XAUUSD']
    await page.goto(baseURL + '/home')
    await home.locator('.active').filter({ hasText: 'BTCUSD' }).waitFor()
    assert.deepEqual(await home.getByRole('button').allTextContents(), labels)
    const trendRequest = page.waitForResponse(r => {
      const url = new URL(r.url())
      return url.pathname === '/api/nodes/n1/trend' && url.searchParams.get('symbol') === 'XAUUSD.c'
    })
    await home.getByRole('button', { name: 'XAUUSD', exact: true }).click()
    await trendRequest
    await page.getByText('K线 · XAUUSD', { exact: true }).waitFor()
    await nav.getByRole('link', { name: '交易', exact: true }).click()
    await trading.locator('.on').filter({ hasText: 'XAUUSD' }).waitFor()
    assert.deepEqual(await trading.getByRole('button').allTextContents(), labels)
    assert.equal(await page.locator('.tr-price').innerText(), '200.00')
    await trading.getByRole('button', { name: 'BTCUSD', exact: true }).click()
    assert.equal(await page.locator('.tr-price').innerText(), '100.00')
    await nav.getByRole('link', { name: '首页', exact: true }).click()
    await home.locator('.active').filter({ hasText: 'BTCUSD' }).waitFor()
    await page.getByText('K线 · BTCUSD', { exact: true }).waitFor()
    await home.getByRole('button', { name: 'EURUSD', exact: true }).click()
    await page.goto(baseURL + '/trading')
    await trading.locator('.on').filter({ hasText: 'EURUSD' }).waitFor()
    getSocket().send(JSON.stringify({ type: 'account', data: { ...snapshot, updated_at: 2, positions: [] } }))
    await trading.locator('.on').filter({ hasText: 'BTCUSD' }).waitFor()
    await nav.getByRole('link', { name: '首页', exact: true }).click()
    await home.locator('.active').filter({ hasText: 'BTCUSD' }).waitFor()
    assert.deepEqual(await home.getByRole('button').allTextContents(), ['BTCUSD', 'XAUUSD'])
  })

  test(`首页返回后保留筛选并刷新趋势 · ${width}px`, async t => {
    const { page, trends, updatePrice } = await openPage(t, width)
    await page.clock.install()
    await page.goto(baseURL + '/home')
    const search = page.getByPlaceholder('搜索节点编号 / 名称')
    await search.fill('甲')
    await page.getByRole('button', { name: 'BTCUSD', exact: true }).click()
    await page.getByText('K线 · BTCUSD', { exact: true }).waitFor()
    const nav = page.getByRole('navigation', { name: '顶部导航' })
    await nav.getByRole('link', { name: '我的', exact: true }).click()
    await page.getByText(/我的模块/).waitFor()
    const before = trends.length
    await page.clock.fastForward(10000)
    assert.equal(trends.length, before)

    updatePrice(3170.09)
    await nav.getByRole('link', { name: '首页', exact: true }).click()
    await page.getByText('3170.09', { exact: true }).waitFor()
    assert.equal(await search.inputValue(), '甲')
    assert.equal(await page.locator('.home-sym.active').innerText(), 'BTCUSD')
    assert.equal(trends[before], 'BTCUSD')
  })
}

test('首页滚动后打开节点主页，首次进入、切换和再次进入均从顶部显示', async t => {
  const { page } = await openPage(t, 449)
  await page.setViewportSize({ width: 449, height: 733 })
  await page.goto(baseURL + '/home')
  await page.getByText('K线 · BTCUSD', { exact: true }).waitFor()
  const app = page.locator('#app')
  for (const name of ['甲节点', '乙节点', '甲节点']) {
    const card = page.locator('.home-node').filter({ hasText: name })
    await card.waitFor()
    await app.evaluate(el => { el.scrollTop = el.scrollHeight })
    assert.ok(await app.evaluate(el => el.scrollTop > 0))
    await card.click()
    await page.locator('.hn-title').getByText(name, { exact: true }).waitFor()
    assert.equal(await app.evaluate(el => el.scrollTop), 0)
    await page.getByRole('button', { name: '节点主页', exact: true }).click()
  }
})

test('不同节点详情独立缓存，权限消息清空缓存', async t => {
  const { page, accounts, getSocket } = await openPage(t, 1280)
  await page.goto(baseURL + '/nodes')
  const openNode = async (name, id) => {
    await Promise.all([
      page.waitForResponse(response => new URL(response.url()).pathname === `/api/nodes/${id}/account`),
      page.getByText(name, { exact: true }).click(),
    ])
  }
  const activeTab = page.locator('.tabs .tab.active')
  await openNode('甲节点', 'n1')
  await page.getByRole('button', { name: '报价', exact: true }).click()
  await page.goBack()
  await openNode('乙节点', 'n2')
  assert.equal(await activeTab.innerText(), '持仓')
  await page.goBack()
  await openNode('甲节点', 'n1')
  assert.equal(await activeTab.innerText(), '报价')
  assert.deepEqual(accounts, ['n1', 'n2', 'n1'])

  await Promise.all([
    page.waitForResponse(response => new URL(response.url()).pathname === '/api/me'),
    getSocket().close({ code: 4001, reason: 'permissions changed' }),
  ])
  await activeTab.filter({ hasText: '持仓' }).waitFor()
})
