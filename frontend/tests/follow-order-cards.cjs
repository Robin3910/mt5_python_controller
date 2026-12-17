const { test } = require('node:test')
const assert = require('node:assert/strict')
const { chromium } = require('playwright')

test('我的跟单仅展示有持仓或出场成交的分组，随账户快照更新', async t => {
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL })
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 390, height: 844 }, timezoneId: 'UTC' })
  await page.addInitScript(() => localStorage.setItem('token', 'test-fixture'))
  let socket
  await page.routeWebSocket('**/ws/admin*', ws => { socket = ws })
  const leader = { leader_user_id: 2, username: '测试带单员' }
  const utc = Date.parse('2026-12-06T11:31:00Z') / 1000
  const position = { ticket: 7, magic: 20, type: 'BUY', symbol: 'BTCUSD', volume: 0.02, price_open: 100, profit: 0, time: utc - 7200 }
  const group = { market: 'follow', marketable: true, symbol: 'BTCUSD', my_nodes: [{ node_id: 'test-node', positions: [position], server_time_offset: -7200 }] }
  const groups = [
    { ...group, group_id: 'empty', group_name: '空组', magics: { 'test-node': [10] } },
    { ...group, group_id: 'live', group_name: '持仓组', magics: { 'test-node': [20] } },
    { ...group, group_id: 'closed', group_name: '历史组', history: [{ node_id: 'test-node', deal_id: 3, direction: 'BUY', symbol: 'BTCUSD', volume: 0.02, price: 101, status: '已平仓', profit: 1, closed_at: 1700000000 }] },
  ]
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const path = new URL(route.request().url()).pathname
    let json = {}
    if (path === '/api/me') json = { user_id: 1, menus: ['follow'], capabilities: [] }
    if (path === '/api/nodes') json = []
    if (path === '/api/follow/leaders') json = { leaders: [] }
    if (path === '/api/follow/me') json = { following: [{ leader, groups, net_profit: -8.75 }], applications: [], summary: { net_profit: -8.75 } }
    await route.fulfill({ json })
  })
  await page.goto((process.env.FOLLOW_TEST_URL || 'http://127.0.0.1:5173') + '/follow')
  const preview = page.getByRole('region', { name: /^我的跟单/ })
  await preview.locator('article').waitFor()
  assert.equal(await preview.locator('.overview dd.positive').innerText(), '1/1 个节点')
  assert.equal(await preview.locator('.status').innerText(), '1/1 个节点跟单中')
  assert.equal(await preview.getByText('-8.75 U', { exact: true }).count(), 2)
  await preview.getByRole('button', { name: '管理', exact: true }).click()
  await page.waitForFunction(() => document.activeElement?.id === 'my-follow-leader-2')
  await page.getByRole('button', { name: '返回带单广场', exact: true }).click()
  await page.getByRole('button', { name: '全部跟单', exact: true }).click()
  await page.getByLabel('历史组订单列表').waitFor()
  const cards = page.locator('.fd-item').filter({ has: page.locator('.fd-book') })
  for (const width of [390, 1440]) {
    await page.setViewportSize({ width, height: 844 })
    assert.equal(await cards.count(), 2)
    assert.ok(await page.getByLabel('持仓组订单列表').isVisible())
    assert.match(await page.getByLabel('持仓组订单列表').innerText(), /开仓 12-06 19:31/)
    assert.ok(await page.getByLabel('历史组订单列表').getByText('已平仓').isVisible())
  }
  socket.send(JSON.stringify({ type: 'account', data: { node_id: 'test-node', positions: [{ ...position, magic: 10, time: utc + 10800 }], server_time_offset: 10800 } }))
  await page.getByLabel('空组订单列表').waitFor()
  assert.match(await page.getByLabel('空组订单列表').innerText(), /开仓 12-06 19:31/)
  assert.equal(await page.getByLabel('持仓组订单列表').count(), 0)
  assert.equal(await cards.count(), 2)
})
