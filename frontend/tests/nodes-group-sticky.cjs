const { test } = require('node:test')
const assert = require('node:assert/strict')
const { chromium } = require('playwright')

const baseURL = process.env.NODES_TEST_URL || 'http://127.0.0.1:5173'

/** 造三个账号分组：张三 / 李四 / 王五，各带 6 个节点。
 *  三个是必要的：移动端节点卡高、分组更大，只造两个分组时页面滚不到底，
 *  第二个分组的分组头压根进不了吸附区，测不出东西。 */
function buildNodes() {
  const mk = (id, ownerId, ownerName, realName) => ({
    node_id: id,
    name: `${realName}-节点-${id}`,
    mt5_login: 735000 + Number(id.replace(/\D/g, '') || 0),
    owner_user_id: ownerId,
    owner_username: ownerName,
    owner_real_name: realName,
    enabled: true,
    status: 'online',
  })
  const list = []
  for (let i = 1; i <= 6; i++) list.push(mk(`a${i}`, 101, 'zhangsan', '张三'))
  for (let i = 1; i <= 6; i++) list.push(mk(`b${i}`, 102, 'lisi', '李四'))
  for (let i = 1; i <= 6; i++) list.push(mk(`c${i}`, 103, 'wangwu', '王五'))
  return list
}

/**
 * 把第 n 个分组滚到「分组顶边正好落在顶栏底部」的位置。
 *
 * 滚动容器是 #app（html/body 被锁高 100dvh），不是 window。
 * 用 getBoundingClientRect 相对容器换算，比 scrollIntoView / 比例推算都准。
 *
 * 为什么滚到「组顶边」而不是「组中部」：sticky 元素被限制在包含块内，
 * 组快滚完时会被自己组的底边顶走；组顶边在阈值处时，头刚好吸附，
 * 且组还有大段内容在下方，不会被顶走。
 */
async function scrollGroupToTop(page, index) {
  await page.evaluate((i) => {
    const app = document.getElementById('app')
    const group = document.querySelectorAll('.nodes-group')[i]
    const appRect = app.getBoundingClientRect()
    const groupRect = group.getBoundingClientRect()
    app.scrollTop += groupRect.top - appRect.top
  }, index)
  await page.waitForTimeout(300)
}

async function openNodes(page, { isAdmin }) {
  await page.addInitScript(() => localStorage.setItem('token', 'test-fixture'))
  await page.routeWebSocket('**/ws/admin*', () => {})
  await page.route((url) => url.pathname.startsWith('/api/'), async (route) => {
    const path = new URL(route.request().url()).pathname
    let json = {}
    if (path === '/api/me') {
      json = { user_id: 1, username: 'admin', is_admin: isAdmin, menus: ['nodes'], capabilities: [] }
    }
    if (path === '/api/nodes') json = buildNodes()
    await route.fulfill({ json })
  })
  await page.goto(baseURL + '/nodes')
  await page.locator('.nodes-group').first().waitFor()
}

test('管理员：分组头显示 KYC 真实姓名', async (t) => {
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL })
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 1440, height: 850 } })
  await openNodes(page, { isAdmin: true })

  const titles = await page.locator('.pf-owner-title').allTextContents()
  assert.deepEqual(titles, ['张三', '李四', '王五'], '分组头应显示真实姓名，而不是登录名')
  assert.deepEqual(await page.locator('.pf-owner-avatar').allTextContents(), ['张', '李', '王'])
})

test('管理员：滚动时分组头吸附在全局顶栏下方', async (t) => {
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL })
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 1440, height: 850 } })
  await openNodes(page, { isAdmin: true })

  const headerHeight = await page.evaluate(() => {
    const bar = document.querySelector('.topbar')
    return bar ? bar.getBoundingClientRect().height : 48
  })

  await scrollGroupToTop(page, 1)

  const tops = await page.locator('.nodes-group-head').evaluateAll((els) =>
    els.map((el) => Math.round(el.getBoundingClientRect().top)),
  )
  assert.ok(
    tops.some((top) => Math.abs(top - headerHeight) <= 2),
    `应有分组头吸附在顶栏底部 ${headerHeight}px，实际 top=${JSON.stringify(tops)}`,
  )

  const bg = await page.evaluate(() => {
    const heads = [...document.querySelectorAll('.nodes-group-head')]
    const bar = document.querySelector('.topbar')
    const h0 = bar ? bar.getBoundingClientRect().height : 48
    const stickied = heads.find((h) => Math.abs(h.getBoundingClientRect().top - h0) <= 2)
    if (!stickied) return null
    const c = getComputedStyle(stickied)
    return { color: c.backgroundColor, position: c.position }
  })
  assert.ok(bg, '应存在处于吸附状态的分组头')
  assert.equal(bg.position, 'sticky')
  const alpha = bg.color.startsWith('rgba') ? Number(bg.color.split(',')[3] ?? 1) : 1
  assert.ok(alpha >= 0.99, `吸附时背景必须不透明，实际 ${bg.color}`)
})

test('分组头之间不会重叠（分组交界处）', async (t) => {
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL })
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 1440, height: 850 } })
  await openNodes(page, { isAdmin: true })

  for (const frac of [0.3, 0.6, 0.9, 1.05]) {
    await page.evaluate((f) => {
      const app = document.getElementById('app')
      const group = document.querySelectorAll('.nodes-group')[1]
      app.scrollTop = group.offsetTop + group.offsetHeight * f - 300
    }, frac)
    await page.waitForTimeout(200)
    const clash = await page.evaluate(() => {
      const hs = [...document.querySelectorAll('.nodes-group-head')].map((h) => {
        const r = h.getBoundingClientRect()
        return { o: h.querySelector('.pf-owner-title').textContent, top: r.top, bottom: r.bottom }
      })
      for (let i = 0; i < hs.length; i++) {
        for (let j = i + 1; j < hs.length; j++) {
          if (hs[i].top < hs[j].bottom && hs[j].top < hs[i].bottom) return [hs[i].o, hs[j].o]
        }
      }
      return null
    })
    assert.equal(clash, null, `滚动到 ${frac} 处时分组头不应重叠`)
  }
})

test('移动端：分组头同样吸附', async (t) => {
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL })
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } })
  await openNodes(page, { isAdmin: true })

  const headerHeight = await page.evaluate(() => {
    const bar = document.querySelector('.topbar')
    return bar ? bar.getBoundingClientRect().height : 48
  })
  await scrollGroupToTop(page, 1)

  const tops = await page.locator('.nodes-group-head').evaluateAll((els) =>
    els.map((el) => Math.round(el.getBoundingClientRect().top)),
  )
  assert.ok(
    tops.some((top) => Math.abs(top - headerHeight) <= 2),
    `移动端应有分组头吸附在 ${headerHeight}px，实际 top=${JSON.stringify(tops)}`,
  )
})

test('普通用户：分组头不吸附（仅管理员生效）', async (t) => {
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL })
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 1440, height: 850 } })
  await openNodes(page, { isAdmin: false })

  const positions = await page.locator('.nodes-group-head').evaluateAll((els) =>
    els.map((el) => getComputedStyle(el).position),
  )
  assert.ok(
    positions.every((p) => p === 'static'),
    `普通用户的分组头不应为 sticky，实际 ${JSON.stringify(positions)}`,
  )
})

test('同一账号的节点归到同一分组（分组键用 owner_user_id）', async (t) => {
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL })
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 1440, height: 850 } })
  await openNodes(page, { isAdmin: true })

  assert.equal(await page.locator('.nodes-group').count(), 3)
  assert.equal(await page.locator('.nodes-item').count(), 18)
  const counts = await page.locator('.nodes-group-count').allTextContents()
  assert.deepEqual(counts, ['6 个节点', '6 个节点', '6 个节点'])
})
