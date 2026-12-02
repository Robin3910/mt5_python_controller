const { test } = require('node:test')
const assert = require('node:assert/strict')
const { chromium } = require('playwright')

const baseURL = process.env.FOLLOW_TEST_URL || 'http://127.0.0.1:5173'
const candidate = { leader_user_id: 3, username: 'leader', display_name: '候选带单员' }

for (const width of [390, 1440]) {
  test(`频道展示管理权限与广场同步 · ${width}px`, async t => {
    const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL })
    t.after(() => browser.close())
    let visible = false
    const changes = []

    async function openSquare(admin) {
      const page = await browser.newPage({ viewport: { width, height: 900 } })
      page.setDefaultTimeout(8000)
      await page.addInitScript(() => localStorage.setItem('token', 'test-fixture'))
      await page.routeWebSocket('**/ws/admin*', () => {})
      await page.route(url => url.pathname.startsWith('/api/'), async route => {
        const path = new URL(route.request().url()).pathname
        let json = {}
        if (path === '/api/me') json = { user_id: admin ? 1 : 2, menus: ['follow'], capabilities: ['follow_leader'], is_admin: admin }
        if (path === '/api/nodes') json = []
        if (path === '/api/follow/me') json = { following: [], applications: [], summary: {} }
        if (path === '/api/follow-channel/profile') json = { display_name: '频道', symbols: [], total_profit: null }
        if (path === '/api/follow-channel/requests') {
          assert.ok(['pending', 'reviewed'].includes(new URL(route.request().url()).searchParams.get('status')))
          json = { applicants: [], total: 0, all_pending_request_ids: [] }
        }
        if (path === '/api/follow/leaders') json = {
          leaders: visible ? [{ ...candidate, marketable: false, primary_node: null }] : [],
          my_leader: null, visibility_candidates: admin ? [{ ...candidate, visible }] : [],
        }
        if (path === '/api/follow/leaders/3/visibility') {
          assert.equal(admin, true)
          assert.equal(route.request().method(), 'PATCH')
          visible = route.request().postDataJSON().visible
          changes.push(visible)
          json = { ...candidate, visible }
        }
        await route.fulfill({ json })
      })
      await page.goto(baseURL + '/follow')
      await page.getByText('暂无开放的带单员', { exact: true }).waitFor()
      return page
    }

    const admin = await openSquare(true)
    const reader = await openSquare(false)
    async function openChannel(page) {
      await page.getByRole('link', { name: '我的', exact: true }).click()
      await page.getByText('我的带单', { exact: true }).click()
      await page.getByRole('button', { name: /待审核/ }).waitFor()
    }
    assert.equal(await admin.getByRole('region', { name: '广场展示管理' }).count(), 0)
    await openChannel(reader)
    assert.equal(await reader.getByRole('button', { name: '带单展示管理', exact: true }).count(), 0)
    await reader.getByRole('link', { name: '带单', exact: true }).click()
    await openChannel(admin)
    await admin.getByRole('button', { name: /已审核/ }).click()
    await admin.getByText('暂无已审核记录').waitFor()
    await admin.getByRole('button', { name: '带单展示管理', exact: true }).click()
    const toggle = admin.getByRole('switch', { name: '展示 候选带单员' })
    const switchControl = admin.locator('.fc-visibility-row').filter({ has: toggle }).locator('.el-switch__core')
    const adminCard = admin.locator('.fd-leader').filter({ hasText: candidate.display_name })
    const readerCard = reader.locator('.fd-leader').filter({ hasText: candidate.display_name })
    const refresh = reader.getByRole('button', { name: '刷新', exact: true })
    assert.equal(await toggle.getAttribute('aria-checked'), 'false')
    assert.equal(await admin.getByRole('textbox', { name: '搜索申请人或节点' }).count(), 0)
    assert.ok(await admin.evaluate(() => document.documentElement.scrollWidth) <= width)
    assert.equal(await reader.getByRole('switch').count(), 0)

    await switchControl.click()
    await admin.getByRole('switch', { name: '展示 候选带单员', checked: true }).waitFor({ state: 'attached' })
    await admin.getByRole('link', { name: '带单', exact: true }).click()
    await adminCard.waitFor()
    await refresh.click()
    await readerCard.waitFor()
    assert.equal(await readerCard.getByRole('button', { name: '跟单' }).isDisabled(), true)
    assert.ok(await readerCard.getByText('暂不可跟单').isVisible())

    await openChannel(admin)
    await switchControl.click()
    await admin.getByRole('switch', { name: '展示 候选带单员', checked: false }).waitFor({ state: 'attached' })
    await admin.getByRole('link', { name: '带单', exact: true }).click()
    await admin.getByText('暂无开放的带单员', { exact: true }).waitFor()
    await refresh.click()
    await reader.getByText('暂无开放的带单员', { exact: true }).waitFor()
    assert.deepEqual(changes, [true, false])
    assert.ok(await admin.evaluate(() => document.documentElement.scrollWidth) <= width)
  })
}
