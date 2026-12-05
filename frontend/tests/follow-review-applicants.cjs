const { test } = require('node:test')
const assert = require('node:assert/strict')
const { chromium } = require('playwright')

const baseURL = process.env.FOLLOW_TEST_URL || 'http://127.0.0.1:5173'

for (const width of [390, 1440]) {
  test(`按申请人审核并合并同一节点 · ${width}px`, async t => {
    const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL })
    t.after(() => browser.close())
    const page = await browser.newPage({ viewport: { width, height: 900 } })
    page.setDefaultTimeout(8000)
    await page.addInitScript(() => localStorage.setItem('token', 'test-fixture'))
    await page.routeWebSocket('**/ws/admin*', () => {})

    const row = (id, node) => ({
      request_id: id, node_id: node, name: node, mt5_login: 823801,
      group_name: '内部组' + id, strategy_name: '内部策略' + id, symbol: 'XAUUSD',
      status: 'pending', available: true, marketable: true, follow_state: null,
    })
    const applicants = [
      { follower_user_id: 1, applicant_name: '甲', nodes: [row(1, '节点A'), row(2, '节点A'), row(3, '节点B')] },
      { follower_user_id: 2, applicant_name: '乙', nodes: [row(4, '节点C'), row(5, '节点C')] },
    ]
    const approvals = []
    const rejections = []
    await page.route(url => url.pathname.startsWith('/api/'), async route => {
      const url = new URL(route.request().url())
      const path = url.pathname
      let json = {}
      if (path === '/api/me') json = { menus: ['follow'], capabilities: ['follow_leader'] }
      if (path === '/api/nodes') json = []
      if (path === '/api/follow-channel/profile') json = { display_name: '频道', symbols: [] }
      if (path === '/api/follow-channel/requests') {
        const pending = url.searchParams.get('status') === 'pending'
        const visible = applicants.map(a => ({ ...a, nodes: a.nodes.filter(n => (n.status === 'pending') === pending) })).filter(a => a.nodes.length)
        json = { applicants: visible, page: 1, page_size: 25, total: visible.length,
          all_pending_request_ids: pending ? visible.flatMap(a => a.nodes.map(n => n.request_id)) : [] }
      }
      if (path.endsWith('/approve-batch')) {
        const ids = route.request().postDataJSON().request_ids
        approvals.push(ids)
        for (const n of applicants.flatMap(a => a.nodes)) {
          if (ids.includes(n.request_id)) Object.assign(n, { status: 'approved', follow_state: 'running' })
        }
        json = { approved: ids, failed: [] }
      }
      if (path.endsWith('/reject')) {
        const id = Number(path.split('/').at(-2))
        rejections.push(id)
        applicants.flatMap(a => a.nodes).find(n => n.request_id === id).status = 'rejected'
      }
      await route.fulfill({ json })
    })

    await page.goto(baseURL + '/my-follow-channel')
    const card = name => page.locator('.fc-applicant').filter({ has: page.getByRole('heading', { name, exact: true }) })
    const a = card('甲')
    const b = card('乙')
    await a.getByText('2 个待审核节点').waitFor()
    assert.equal(await a.locator('.fc-node').count(), 2)
    assert.equal(await b.locator('.fc-node').count(), 1)
    assert.doesNotMatch(await page.locator('.fc-page').innerText(), /内部组|内部策略|本组通过/)
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth) <= width)
    const dialog = page.getByRole('dialog')
    await b.getByRole('button', { name: '拒绝', exact: true }).click()
    await dialog.getByRole('button', { name: '取消' }).click()
    await dialog.waitFor({ state: 'hidden' })
    assert.deepEqual(rejections, [])
    await b.getByRole('button', { name: '拒绝', exact: true }).click()
    await dialog.getByRole('button', { name: '确认' }).click()
    await b.waitFor({ state: 'detached' })
    assert.deepEqual(rejections, [4, 5])
    await a.locator('header').getByRole('button', { name: '通过', exact: true }).click()
    assert.match(await dialog.innerText(), /甲.*2 个节点/)
    await dialog.getByRole('button', { name: '确认' }).click()
    await a.waitFor({ state: 'detached' })
    assert.deepEqual(approvals, [[1, 2, 3]])
    await page.getByRole('button', { name: /已审核/ }).click()
    await a.getByText('2 个已审核节点').waitFor()
    assert.equal(await a.getByText('跟单中', { exact: true }).count(), 2)
    assert.equal(await b.getByText('已拒绝', { exact: true }).count(), 1)
  })
}
