const { test } = require('node:test')
const assert = require('node:assert/strict')
const { chromium } = require('playwright')

test('子节点跟单汇总与明细共用统计，刷新区分空值和零', async t => {
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL })
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 503, height: 604 } })
  await page.addInitScript(() => localStorage.setItem('token', 'test-fixture'))
  await page.routeWebSocket('**/ws/admin*', () => {})
  let reads = 0
  let summary = { node_count: 6, active_node_count: 5, profitable_node_count: 3, position_count: 12, volume: 2.26, floating_profit: 58.5 }
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const path = new URL(route.request().url()).pathname
    let json = {}
    if (path === '/api/me') json = { user_id: 1, menus: ['ai_trade'], capabilities: [] }
    if (path === '/api/nodes') json = []
    if (path === '/api/ai-follow/robots') json = { robots: [] }
    if (path === '/api/ai-follow/me') json = { following: [], applications: [], summary: {} }
    if (path === '/api/ai-follow/nodes') { reads++; json = { nodes: [], summary } }
    await route.fulfill({ json })
  })
  await page.goto((process.env.AI_TEST_URL || 'http://127.0.0.1:5173') + '/ai-trade')
  const overview = page.locator('.node-overview')
  await overview.getByText('6 个节点', { exact: true }).waitFor()
  const values = overview.locator('dd')
  assert.deepEqual(await values.allTextContents(), ['12 笔', '2.26 手', '3/5', '+58.50 U'])
  for (const [width, columns] of [[320, 2], [503, 2], [649, 4], [1280, 4]]) {
    await page.setViewportSize({ width, height: 604 })
    assert.equal(await overview.locator('dl').evaluate(el => getComputedStyle(el).gridTemplateColumns.split(' ').length), columns)
    assert.ok(await overview.evaluate(el => el.scrollWidth <= el.clientWidth))
  }
  await overview.getByRole('button', { name: '查看明细' }).click()
  await page.locator('.an-panel').getByText('+58.50').waitFor()
  assert.ok(await page.locator('.node-tab').evaluate(el => el === document.activeElement && el.classList.contains('on')))
  assert.equal(reads, 1)
  const refresh = page.getByRole('button', { name: '刷新', exact: true })
  summary = { ...summary, profitable_node_count: 0, floating_profit: -7.25 }
  await refresh.click()
  await overview.getByText('-7.25 U').waitFor()
  assert.equal(await overview.locator('.loss dd').count(), 1)
  summary = { ...summary, position_count: null, volume: null, floating_profit: null, profitable_node_count: null }
  await refresh.click()
  await overview.getByText('—/5').waitFor()
  assert.deepEqual(await values.allTextContents(), ['—', '—', '—/5', '—'])
  summary = { node_count: 0, active_node_count: 0, profitable_node_count: 0, position_count: 0, volume: 0, floating_profit: 0 }
  await refresh.click()
  await overview.getByText('0 个节点').waitFor()
  assert.deepEqual(await values.allTextContents(), ['0 笔', '0.00 手', '0/0', '+0.00 U'])
})
