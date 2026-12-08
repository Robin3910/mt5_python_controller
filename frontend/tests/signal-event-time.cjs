const { test } = require('node:test')
const assert = require('node:assert/strict')
const { chromium } = require('playwright')

test('信号明细与看板更新时间均按北京时间跨日', async t => {
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL })
  t.after(() => browser.close())
  const received = Date.parse('2026-12-06T16:01:00Z') / 1000
  for (const timezoneId of ['UTC', 'America/New_York', 'Asia/Shanghai']) {
    const page = await browser.newPage({ timezoneId })
    await page.addInitScript(() => localStorage.setItem('token', 'test-fixture'))
    await page.routeWebSocket('**/ws/admin*', () => {})
    const responses = {
      '/api/me': { user_id: 1, menus: ['events'], capabilities: [] },
      '/api/signal-center/ai/overview': { updated_at: received + 5 },
      '/api/signal-center/ai/signals': { total: 1, items: [
        { signal_id: 'tz', symbol: 'EURUSD', score: null, received_at: received },
      ] },
    }
    await page.route(url => url.pathname.startsWith('/api/'), route => route.fulfill({
      json: responses[new URL(route.request().url()).pathname] ?? [],
    }))
    await page.goto((process.env.SIGNAL_TEST_URL || 'http://127.0.0.1:5173') + '/signal-center')
    const row = page.getByRole('row').filter({ hasText: 'EURUSD' })
    assert.match(await row.innerText(), /12-07 00:01/)
    assert.match(await page.locator('.pf-card-sub').first().innerText(), /2026-12-07 00:01:05/)
    await page.close()
  }
})
