// 删除节点后首页 / 跟单列表即时隐藏（纯前端过滤，不依赖后端再推列表）
//
// 场景：节点删除是异步的（要等账户清空核验才真正落库），期间 /api/nodes 与
// /api/follow/me 仍会返回这个节点。页面必须依据 WS 的 node_deletion 立即隐藏它，
// 而不是等下一轮 REST 拉取或 45 秒轮询。
const { test } = require('node:test')
const assert = require('node:assert/strict')
const { chromium } = require('playwright')

const baseURL = process.env.NODES_TEST_URL || 'http://127.0.0.1:5173'

const node = {
  node_id: 'node1', name: '待删节点', mt5_login: 735001, owner_user_id: 1,
  enabled: true, status: 'online', is_primary: true, deletion_pending: false,
}
const survivor = { ...node, node_id: 'node2', name: '存活节点', mt5_login: 735002, is_primary: false }

function followMe() {
  return {
    applications: [],
    summary: { following_count: 1, follow_node_count: 2 },
    following: [{
      leader: { leader_user_id: 9, username: 'leader', display_name: '带单员', followable_group_count: 1, follower_node_count: 0 },
      net_profit: 0,
      groups: [{
        mode: 'trend_market', group_id: 'g1', group_name: '分组一', symbol: 'XAUUSD',
        strategy_template: 'tpl_2', market: 'follow', paused: false, marketable: true,
        active_task_count: 0, my_nodes: [
          { node_id: 'node1', name: '待删节点', mt5_login: 735001, status: 'online', joined_at: 1, follow_state: 'running', leader_paused: false },
          { node_id: 'node2', name: '存活节点', mt5_login: 735002, status: 'online', joined_at: 2, follow_state: 'running', leader_paused: false },
        ],
      }],
    }],
  }
}

async function boot(browser, width) {
  const page = await browser.newPage({ viewport: { width, height: 900 } })
  await page.addInitScript(() => localStorage.setItem('token', 'test-fixture'))
  let socket
  await page.routeWebSocket('**/ws/admin*', (ws) => { socket = ws })
  await page.route((url) => url.pathname.startsWith('/api/'), async (route) => {
    const path = new URL(route.request().url()).pathname
    let json = {}
    if (path === '/api/me') json = { user_id: 1, username: 'test', menus: ['home', 'follow'], capabilities: [] }
    if (path === '/api/nodes') json = [node, survivor]
    if (path === '/api/follow/me') json = followMe()
    if (path === '/api/follow/leaders') json = { leaders: [], visibility_candidates: [] }
    await route.fulfill({ json })
  })
  return { page, ws: () => socket }
}

for (const width of [390, 1440]) {
  test(`删除后首页与跟单列表即时隐藏 · ${width}px`, async (t) => {
    const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL })
    t.after(() => browser.close())
    const { page, ws } = await boot(browser, width)

    // 首页：两个节点都在
    await page.goto(baseURL + '/home')
    await page.getByText('待删节点', { exact: true }).waitFor()
    await page.getByText('存活节点', { exact: true }).waitFor()

    // 删除提交（pending）：REST 列表没变，但首页必须立刻隐藏它
    await page.waitForFunction(() => true)
    ws().send(JSON.stringify({ type: 'node_deletion', data: { node_id: 'node1', status: 'pending' } }))
    await page.getByText('待删节点', { exact: true }).waitFor({ state: 'hidden' })
    await page.getByText('存活节点', { exact: true }).waitFor()

    // 跟单列表：同一会话内切到「带单」页（SPA 跳转，不重载页面），
    // 同一节点也必须立刻消失（不等 45 秒轮询）。
    await page.getByRole('link', { name: '带单' }).click()
    await page.getByRole('button', { name: /全部跟单/ }).click()
    await page.getByText('待删节点', { exact: true }).waitFor({ state: 'hidden' })
    // 「跟单列表」Tab 只显示带单员卡片；节点卡片在「子节点跟单统计」Tab
    await page.getByRole('button', { name: /子节点跟单统计/ }).click()
    await page.getByText('待删节点', { exact: true }).waitFor({ state: 'hidden' })
    await page.getByText('存活节点', { exact: true }).waitFor()

    // 删除被取消：恢复显示
    ws().send(JSON.stringify({ type: 'node_deletion', data: { node_id: 'node1', status: 'cancelled' } }))
    await page.getByText('待删节点', { exact: true }).waitFor()
  })
}
