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
  let nodes = []
  let summary = { node_count: 6, active_node_count: 5, profitable_node_count: 3, position_count: 12, volume: 2.26, floating_profit: 58.5 }
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const path = new URL(route.request().url()).pathname
    let json = {}
    if (path === '/api/me') json = { user_id: 1, menus: ['ai_trade'], capabilities: [] }
    if (path === '/api/nodes') json = []
    if (path === '/api/ai-follow/robots') json = { robots: [] }
    if (path === '/api/ai-follow/me') json = { following: [], applications: [], summary: {} }
    if (path === '/api/ai-follow/nodes') { reads++; json = { nodes, summary } }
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

  await t.test('跨机器人展示共享节点，筛选后批量操作仍覆盖全部符合条件的节点', async () => {
    const first = { group_id: 'a', strategy_name: '机器人甲', symbol: 'XAUUSD', follow_state: 'running' }
    const second = { ...first, group_id: 'b', strategy_name: '机器人乙' }
    const base = { symbols: ['XAUUSD'], follow_state: 'running', position_count: 1, volume: 1, floating_profit: 0 }
    nodes = [
      { ...base, node_id: '1', name: '共享节点', groups: [first, second] },
      { ...base, node_id: '2', name: '独立节点', groups: [second] },
    ]
    summary = { ...summary, node_count: 2, active_node_count: 2, position_count: 2, volume: 2 }
    await refresh.click()
    const panel = page.locator('.an-panel')
    await panel.getByRole('heading', { name: '机器人乙' }).waitFor()
    const groups = panel.locator('.an-grid')
    assert.deepEqual(await groups.locator('h3').allTextContents(), ['机器人甲', '机器人乙'])
    assert.deepEqual(await groups.nth(0).locator('h4').allTextContents(), ['共享节点'])
    assert.deepEqual(await groups.nth(1).locator('h4').allTextContents(), ['共享节点', '独立节点'])
    for (const [width, columns] of [[375, 1], [1280, 2]]) {
      await page.setViewportSize({ width, height: 800 })
      assert.equal(await groups.nth(1).evaluate(el => getComputedStyle(el).gridTemplateColumns.split(' ').length), columns)
      assert.ok(await panel.evaluate(el => el.scrollWidth <= el.clientWidth))
    }
    await panel.getByRole('textbox').fill('独立节点')
    assert.deepEqual(await groups.locator('h3').allTextContents(), ['机器人乙'])
    assert.match(await panel.locator('h2').innerText(), /1\/2 个节点/)
    assert.equal(await panel.locator('.an-summary strong').first().innerText(), '2 个')
    for (const action of ['一键暂停', '一键平仓', '一键停止']) {
      await panel.getByRole('button', { name: action, exact: true }).click()
      const dialog = page.getByRole('dialog')
      await dialog.waitFor()
      assert.match(await dialog.innerText(), /2 个(子)?节点/)
      await dialog.getByRole('button', { name: '取消' }).click()
      await dialog.waitFor({ state: 'hidden' })
    }
  })
})
