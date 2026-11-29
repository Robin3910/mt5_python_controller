const { test } = require('node:test')
const assert = require('node:assert/strict')
const { chromium } = require('playwright')

const baseURL = process.env.ROUTE_TEST_URL || 'http://127.0.0.1:5173'
const nodes = ['甲', '乙'].map((name, index) => ({
  node_id: `n${index + 1}`, name: `${name}节点`, mt5_login: index + 1, owner_user_id: 1,
  status: 'online', enabled: true, is_primary: index === 0,
}))

async function openPage(t, width) {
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
    if (path === '/api/me') json = { user_id: 1, username: 'test', menus: ['home', 'nodes'], capabilities: [] }
    if (path === '/api/nodes') json = nodes
    if (path.endsWith('/account')) {
      const nodeId = path.split('/')[3]
      accounts.push(nodeId)
      json = { node_id: nodeId, positions: [], orders: [], updated_at: 1, balance: 100,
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
