const { test } = require('node:test')
const assert = require('node:assert/strict')
const { chromium } = require('playwright')

const baseURL = process.env.FOLLOW_TEST_URL || 'http://127.0.0.1:5173'
const candidate = { leader_user_id: 3, username: 'leader', display_name: '候选带单员' }

for (const width of [390, 1440]) {
  test(`带单广场管理员展示开关 · ${width}px`, async t => {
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
        if (path === '/api/me') json = { user_id: admin ? 1 : 2, menus: ['follow'], capabilities: [], is_admin: admin }
        if (path === '/api/nodes') json = []
        if (path === '/api/follow/me') json = { following: [], applications: [], summary: {} }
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
    const toggle = admin.getByRole('switch', { name: '展示 候选带单员' })
    const switchControl = admin.locator('.fd-visibility-row').filter({ has: toggle }).locator('.el-switch__core')
    const adminCard = admin.locator('.fd-leader').filter({ hasText: candidate.display_name })
    const readerCard = reader.locator('.fd-leader').filter({ hasText: candidate.display_name })
    const refresh = reader.getByRole('button', { name: '刷新', exact: true })
    assert.equal(await toggle.getAttribute('aria-checked'), 'false')
    assert.equal(await reader.getByRole('switch').count(), 0)

    await switchControl.click()
    await adminCard.waitFor()
    assert.equal(await toggle.getAttribute('aria-checked'), 'true')
    await refresh.click()
    await readerCard.waitFor()
    assert.equal(await readerCard.getByRole('button', { name: '跟单' }).isDisabled(), true)
    assert.ok(await readerCard.getByText('暂不可跟单').isVisible())

    await switchControl.click()
    await admin.getByText('暂无开放的带单员', { exact: true }).waitFor()
    await refresh.click()
    await reader.getByText('暂无开放的带单员', { exact: true }).waitFor()
    assert.deepEqual(changes, [true, false])
    assert.ok(await admin.evaluate(() => document.documentElement.scrollWidth) <= width)
  })
}
