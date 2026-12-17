const { test } = require('node:test')
const assert = require('node:assert/strict')
const { chromium } = require('playwright')

test('子节点跟单汇总与明细共用统计，刷新区分空值和零', async t => {
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL })
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 503, height: 604 } })
  await page.addInitScript(() => localStorage.setItem('token', 'test-fixture'))
  let socket
  await page.routeWebSocket('**/ws/admin*', ws => { socket = ws })
  const posts = []
  let positions = []
  let peerPositions = []
  const magics = [
    { group_id: 'a', market: 'ai', magic: 1578428001 },
    { group_id: 'a', market: 'ai', magic: 1578428002 },
    { group_id: 'b', market: 'ai', magic: 1578428003 },
    { group_id: 'a', market: 'follow', magic: 500 },
  ]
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
    if (path.endsWith('/account')) json = { positions: path.includes('/1/') ? positions : peerPositions }
    if (path.endsWith('/follow-channels')) json = { magics }
    if (route.request().method() === 'POST') {
      posts.push({ path, body: route.request().postDataJSON() })
      if (path.endsWith('/close')) json = { closed: 1, failed: [] }
    }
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
      await panel.locator('.an-header').getByRole('button', { name: action, exact: true }).click()
      const dialog = page.getByRole('dialog')
      await dialog.waitFor()
      assert.match(await dialog.innerText(), /2 个(子)?节点/)
      await dialog.getByRole('button', { name: '取消' }).click()
      await dialog.waitFor({ state: 'hidden' })
    }
  })

  await t.test('AI 魔术号任务隔离机器人和节点，平仓保留新持仓及跟单关系', async () => {
    const panel = page.locator('.an-panel')
    await panel.getByRole('textbox').fill('')
    const order = (ticket, magic, profit) => ({ ticket, magic, profit, volume: 0.1, symbol: 'XAUUSD' })
    const first = order(51, 1578428001, 12)
    const others = [order(53, 1578428002, -3), order(54, 1578428003, 4), order(55, 500, 99), order(56, 0, 100)]
    positions = [first, order(52, 1578428001, -2), ...others]
    Object.assign(nodes[0], { position_count: 4, volume: 0.4, floating_profit: 11, balance: 10005 })
    Object.assign(nodes[1], { position_count: 0, volume: 0, floating_profit: 0, balance: 3000 })
    summary = { ...summary, position_count: 4, volume: 0.4, floating_profit: 11, profitable_node_count: 1 }
    await refresh.click()
    const groups = panel.locator('.an-grid')
    const tasks = groups.first().locator('.fd-magic-task')
    const task = tasks.filter({ hasText: '魔术号 1578428001' })
    await task.getByText('+10.00').waitFor({ timeout: 6000 })
    assert.match(await task.innerText(), /XAUUSD.*2 笔.*0\.20 手/)
    assert.deepEqual(await tasks.locator('strong').allTextContents(), ['魔术号 1578428001', '魔术号 1578428002'])
    assert.deepEqual(await groups.last().locator('.fd-magic-task strong').allTextContents(), ['魔术号 1578428003'])
    for (const width of [320, 390, 498, 1440]) {
      await page.setViewportSize({ width, height: 844 })
      assert.ok(await panel.evaluate(el => el.scrollWidth <= el.clientWidth))
      assert.ok(await tasks.evaluateAll(rows => rows.every(el => el.scrollWidth <= el.clientWidth)))
    }
    const dialog = page.getByRole('dialog')
    const start = posts.length
    await task.getByRole('button').click()
    assert.match(await dialog.innerText(), /机器人甲.*共享节点.*1578428001.*2 笔持仓.*不终止任务/)
    await dialog.getByText('取消').click()
    await dialog.waitFor({ state: 'hidden' })
    assert.ok(!posts.some(p => p.path.endsWith('/close')))
    await task.getByRole('button').click()
    const push = rows => {
      positions = rows
      socket.send(JSON.stringify({ type: 'account', data: { node_id: '1', positions } }))
    }
    const later = order(57, 1578428001, 5)
    push([...positions, later])
    await task.getByText('+15.00').waitFor()
    await Promise.all([page.waitForResponse('**/api/nodes/1/account'), dialog.getByText('确认平仓').click()])
    await dialog.waitFor({ state: 'hidden' })
    assert.deepEqual(posts.slice(start).filter(p => !p.path.endsWith('/ui-events')), [51, 52].map(ticket => ({
      path: '/api/nodes/1/follow-channels/close', body: { market: 'ai', mode: 'ticket', ticket },
    })))
    push([later, ...others])
    await task.getByText('+5.00').waitFor()
    push(others)
    await task.waitFor({ state: 'detached' })
    assert.equal(await tasks.count(), 1)
    push([])
    await panel.locator('.fd-magic-tasks').waitFor({ state: 'detached' })
    push([first])
    await task.getByText('+12.00').waitFor()
    nodes[0].follow_state = 'stopped'
    await refresh.click()
    await groups.first().getByText('已停止跟单').waitFor()
    assert.ok(await task.getByRole('button').isEnabled())
    assert.ok(posts.some(p => p.body.action === 'cancel_dialog' && p.body.group_id === 'a' && p.body.value === 'close-task:1578428001'))
  })

  await t.test('机器人操作跨筛选但不跨组，已停止节点仅允许平仓，确认后新仓不受影响', async () => {
    const a = { group_id: 'a', strategy_name: '机器人甲', follow_state: 'running' }
    const b = { group_id: 'b', strategy_name: 'BTC智能加仓策略', follow_state: 'running' }
    const base = { symbols: ['BTCUSD'], follow_state: 'running', position_count: 1 }
    nodes = [
      { ...base, node_id: '1', name: '共享节点', groups: [a, b] },
      { ...base, node_id: '2', name: '独立节点', groups: [{ ...b }] },
      { ...base, node_id: '3', name: '待审核', groups: [a, { ...b, review_status: 'pending' }] },
    ]
    const order = { ticket: 80, magic: 1578428003, symbol: 'BTCUSD', volume: 0.1, profit: 3 }
    positions = [order, { ...order, ticket: 81, magic: 1578428001 }]
    peerPositions = [order]
    await refresh.click()
    const panel = page.locator('.an-panel')
    const actions = panel.getByRole('group', { name: 'BTC智能加仓策略 跟单操作' })
    await actions.waitFor()
    for (const width of [320, 449, 1440]) {
      await page.setViewportSize({ width, height: 733 })
      assert.ok(await actions.evaluate(el => el.scrollWidth <= el.clientWidth && el.getBoundingClientRect().right <= innerWidth))
    }
    await panel.getByRole('textbox').fill('独立节点')
    const dialog = page.getByRole('dialog')
    const states = () => posts.filter(p => p.path.endsWith('/nodes/state')).map(p => p.body)
    await actions.getByText('一键停止').click()
    await dialog.getByText('取消').click()
    await dialog.waitFor({ state: 'hidden' })
    assert.deepEqual(states(), [])
    for (const [label, state] of [['一键暂停', 'paused'], ['一键恢复', 'running'], ['一键停止', 'stopped']]) {
      await actions.getByText(label).click()
      assert.match(await dialog.innerText(), /BTC智能加仓策略.*2 个节点.*筛选外/s)
      nodes[0].groups[1].follow_state = nodes[1].groups[0].follow_state = state
      await Promise.all([page.waitForResponse('**/api/ai-follow/nodes'), dialog.getByText('确认', { exact: true }).click()])
      await dialog.waitFor({ state: 'hidden' })
      assert.deepEqual(states().at(-1), { node_ids: ['1', '2'], state, group_id: 'b' })
    }
    assert.ok(await actions.getByText('一键暂停').isDisabled())
    assert.ok(await actions.getByText('一键停止').isDisabled())
    await panel.getByRole('textbox').fill('')
    const shared = panel.locator('.an-card').filter({ hasText: '共享节点' })
    assert.deepEqual(await shared.locator('.an-state').allTextContents(), ['跟单中', '已停止'])
    await panel.getByRole('textbox').fill('独立节点')
    const start = posts.length
    await actions.getByText('一键平仓').click()
    assert.match(await dialog.innerText(), /BTC智能加仓策略.*2 个跟单节点.*2 笔持仓/)
    socket.send(JSON.stringify({ type: 'account', data: { node_id: '1', positions: [...positions, { ...order, ticket: 82 }] } }))
    await Promise.all([page.waitForResponse('**/api/nodes/2/account'), dialog.getByText('确认平仓').click()])
    await dialog.waitFor({ state: 'hidden' })
    assert.deepEqual(posts.slice(start).filter(p => !p.path.endsWith('/ui-events')), ['1', '2'].map(id => ({
      path: `/api/nodes/${id}/follow-channels/close`, body: { market: 'ai', mode: 'ticket', group_id: 'b', ticket: 80 },
    })))
  })
})
