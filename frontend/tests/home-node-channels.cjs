const { test } = require('node:test')
const assert = require('node:assert/strict')
const { chromium } = require('playwright')

const baseURL = process.env.HOME_NODE_TEST_URL || 'http://127.0.0.1:5173'
const nodeId = 'channel-node'
const nodeApi = `/api/nodes/${nodeId}`

for (const width of [390, 678, 1440]) {
  test(`节点频道按子任务展示持仓和挂单 · ${width}px`, async t => {
    const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL })
    t.after(() => browser.close())
    const page = await browser.newPage({ viewport: { width, height: 900 }, locale: 'en-US', timezoneId: width === 1440 ? 'Asia/Shanghai' : 'UTC' })
    page.setDefaultTimeout(8000)
    await page.addInitScript(() => localStorage.setItem('token', 'test-fixture'))
    let socket
    await page.routeWebSocket('**/ws/admin*', ws => { socket = ws })
    const closedUtc = Date.parse('2026-12-06T11:31:00Z') / 1000
    const trade = { symbol: 'XAUUSD', type: 'BUY', volume: 0.16, price_open: 3650, tp: 3700, sl: 3600, time: closedUtc - 60 + 7200 }
    const positions = [
      { ...trade, magic: 201, ticket: 2101, profit: 7 },
      { ...trade, magic: 0, ticket: 9001, profit: -3 },
    ]
    const orders = [
      { ...trade, magic: 101, ticket: 1101, price_open: 3648 },
      { ...trade, magic: 201, ticket: 2101, price_open: 3645 },
      { ...trade, magic: 202, ticket: 2201, price_open: 3641 },
      { ...trade, magic: 0, ticket: 9002 },
    ]
    const magics = [
      { magic: 101, market: 'ai', dispatch_id: 11, group_id: 'ai', template_id: 'tpl_1', active: true },
      { magic: 201, market: 'follow', dispatch_id: 21, group_id: 'follow', template_id: 'tpl_2', active: true },
      { magic: 202, market: 'follow', dispatch_id: 22, group_id: 'follow', template_id: 'tpl_2', active: true },
    ]
    const writes = []
    await page.route(url => url.pathname.startsWith('/api/'), async route => {
      const request = route.request()
      const path = new URL(request.url()).pathname
      let json = {}
      if (path === '/api/me') json = { user_id: 1, username: 'test', menus: ['home'], capabilities: [] }
      if (path === '/api/nodes') json = [{ node_id: nodeId, name: '测试节点', owner_user_id: 1, status: 'online', enabled: true, is_primary: true }]
      if (path === `${nodeApi}/account`) json = { updated_at: 1, login: 1, balance: 1000, equity: 1004, positions, orders, server_time_offset: 7200 }
      if (path === `${nodeApi}/follow-channels`) json = {
        magics, ai_history: [], manual_history: [{
          position_id: 2, symbol: 'GBPUSD', direction: 'SELL', volume: 0.02, price_open: 1.3, price_close: 1.2,
          closed_at: closedUtc, status: 'tp', status_label: '已止盈', profit: 8,
        }], follow_history: [{
          position_id: 1, symbol: 'EURUSD', direction: 'BUY', volume: 0.01, price_open: 1.1, price_close: 1.2,
          closed_at: closedUtc, status: 'closed', status_label: '已平仓', profit: 4,
        }],
      }
      if (request.method() === 'POST') {
        writes.push({ path, body: request.postDataJSON() })
        if (path.endsWith('/cancel-pending') || path.endsWith('/pending-orders/cancel')) json = { status: 'ok', cancelled: 1, failed: [], remaining: 0 }
      }
      await route.fulfill({ json })
    })

    await page.goto(`${baseURL}/home/nodes/${nodeId}`)
    const panel = page.locator('.hn-channel').filter({ has: page.getByText('频道跟单', { exact: true }) })
    const task = id => panel.locator('.hn-live-group').filter({ has: page.getByText(`子任务 #${id}`, { exact: true }) })
    const rowLayout = width < 640 ? '.hn-mobile' : '.hn-desk'
    const states = group => group.locator(`${rowLayout} .hn-state`).allTextContents()
    const aiTab = panel.getByRole('tab', { name: /^AI交易/ })
    const followTab = panel.getByRole('tab', { name: /^跟单/ })
    await task(11).waitFor()
    assert.equal(await aiTab.locator('em').innerText(), '1')
    assert.equal(await followTab.locator('em').innerText(), '3')
    assert.deepEqual(await states(task(11)), ['待成交'])
    assert.match(await task(11).locator(rowLayout).innerText(), /12-06 19:30/)
    assert.equal(await panel.getByRole('button', { name: '平仓', exact: true }).count(), 0)
    assert.match(await page.locator('.hn-stats').innerText(), /持仓笔数\s*2 笔.*合计盈亏\s*\+4\.00/s)

    async function confirm(button, label) {
      const dialog = page.getByRole('dialog')
      await button.click()
      await Promise.all([
        page.waitForRequest(r => r.method() === 'POST' && new URL(r.url()).pathname.startsWith(nodeApi)),
        dialog.getByRole('button', { name: label, exact: true }).click(),
      ])
      await dialog.waitFor({ state: 'hidden' })
    }
    const cancel = panel.getByRole('button', { name: '删挂单', exact: true })
    await confirm(cancel, '确认删除 1 张挂单')
    await followTab.click()
    await task(22).waitFor()
    assert.equal(await panel.locator('.hn-live-group').count(), 2)
    assert.deepEqual(await states(task(21)), ['持仓', '待成交'])
    assert.deepEqual(await states(task(22)), ['待成交'])
    assert.match(await panel.locator('.hn-live-foot').innerText(), /待成交 2 张.*合计 \+7\.00/s)
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth) <= width)

    const taskClose = task(21).getByRole('button', { name: '任务平仓' })
    assert.equal(await task(22).getByRole('button', { name: '任务平仓' }).count(), 0)
    const headerBox = await task(21).locator('.hn-task-head').boundingBox()
    const buttonBox = await taskClose.boundingBox()
    assert.ok(Math.abs(headerBox.x + headerBox.width - buttonBox.x - buttonBox.width - 10) < 2)
    await taskClose.click()
    const dialog = page.getByRole('dialog')
    assert.match(await dialog.innerText(), /子任务 #21 的 1 笔当前持仓/)
    await dialog.getByRole('button', { name: '取消' }).click()
    await dialog.waitFor({ state: 'hidden' })
    assert.equal(writes.length, 1)
    await confirm(taskClose, '确认')
    await confirm(task(21).locator(rowLayout).getByRole('button', { name: '平仓', exact: true }), '确认')
    await confirm(cancel, '确认删除 2 张挂单')
    assert.deepEqual(writes, [
      { path: `${nodeApi}/cancel-pending`, body: { scope: 'strategy', magics: [101] } },
      { path: `${nodeApi}/follow-channels/close`, body: { market: 'follow', mode: 'task', dispatch_id: 21, tickets: [2101] } },
      { path: `${nodeApi}/follow-channels/close`, body: { market: 'follow', mode: 'ticket', ticket: 2101 } },
      { path: `${nodeApi}/cancel-pending`, body: { scope: 'strategy', magics: [201, 202] } },
    ])

    await panel.getByRole('button', { name: /^历史持仓/ }).click()
    await panel.locator(rowLayout).getByText('EURUSD', { exact: true }).waitFor()
    assert.match(await panel.locator(rowLayout).innerText(), /12-06 19:31/)
    assert.equal(await panel.locator('.hn-live-group').count(), 0)

    const manualTab = panel.getByRole('tab', { name: /^手工单/ })
    assert.equal(await manualTab.locator('em').innerText(), '2')
    await manualTab.click()
    await panel.locator(rowLayout).getByText('GBPUSD', { exact: true }).waitFor()
    assert.equal(await panel.locator(rowLayout).getByText('EURUSD').count(), 0)
    await panel.getByRole('button', { name: /^当前明细/ }).click()
    assert.deepEqual(await states(panel), ['持仓', '待成交'])
    assert.equal(await panel.getByText(/子任务|任务平仓/).count(), 0)
    assert.ok(await panel.getByText('平盈', { exact: true }).isDisabled())
    assert.match(await panel.locator('.hn-live-foot').innerText(), /合计 -3\.00/)
    const actions = panel.locator('.hn-foot-actions')
    await actions.getByText('平仓', { exact: true }).click()
    assert.match(await dialog.innerText(), /1 笔手工持仓/)
    await dialog.getByText('取消').click()
    await dialog.waitFor({ state: 'hidden' })
    assert.equal(writes.length, 4)
    await confirm(panel.locator(rowLayout).getByText('平仓', { exact: true }), '确认')
    await confirm(actions.getByText('平仓', { exact: true }), '确认')
    await confirm(actions.getByText('删挂单'), '确认删除 1 张挂单')
    socket.send(JSON.stringify({ type: 'account', data: {
      node_id: nodeId, orders, positions: [...positions, { ...trade, magic: 0, ticket: 9003, profit: 5 }],
    } }))
    await manualTab.locator('em').getByText('3', { exact: true }).waitFor()
    await confirm(actions.getByText('平盈', { exact: true }), '确认')
    assert.deepEqual(writes.slice(4), [
      { path: `${nodeApi}/follow-channels/close`, body: { market: 'manual', mode: 'ticket', ticket: 9001 } },
      { path: `${nodeApi}/follow-channels/close`, body: { market: 'manual', mode: 'all', ticket: null, tickets: [9001] } },
      { path: `${nodeApi}/pending-orders/cancel`, body: { tickets: [9002], manual_only: true } },
      { path: `${nodeApi}/follow-channels/close`, body: { market: 'manual', mode: 'profit', ticket: null, tickets: [9003] } },
    ])
  })
}
