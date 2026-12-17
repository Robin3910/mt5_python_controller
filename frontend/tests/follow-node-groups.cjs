const { test } = require('node:test')
const assert = require('node:assert/strict')
const { chromium } = require('playwright')

test('按带单员展示子节点，分组及单节点操作只命中对应跟单关系', async t => {
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL })
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } })
  page.setDefaultTimeout(10000)
  await page.addInitScript(() => localStorage.setItem('token', 'test-fixture'))
  let socket
  await page.routeWebSocket('**/ws/admin*', ws => { socket = ws })
  const order = (magic, profit, symbol) => ({
    magic, ticket: magic + 100, profit, symbol, volume: 0.1, type: 'BUY', time: 1700000000,
  })
  const shared = { node_id: 'a', name: '共享节点', positions: [
    order(1, 12, 'BTCUSD'), order(2, 3, 'XAUUSD'), order(3, -8, 'EURUSD'), order(4, 100, 'AI'),
  ] }
  const solo = { node_id: 'b', name: '独立节点', positions: [order(1, 1, 'BTCUSD')] }
  const group = (id, symbol, nodes) => ({
    group_id: 'g' + id, symbol, market: 'follow', marketable: true, my_nodes: nodes,
    magics: Object.fromEntries(nodes.map(n => [n.node_id, [id]])),
  })
  const following = [
    { leader: { leader_user_id: 10, username: '带单甲' }, groups: [
      group(1, 'BTCUSD', [shared, solo]), group(2, 'XAUUSD', [shared]),
      { ...group(4, 'AI', [shared]), market: 'ai' },
    ] },
    { leader: { leader_user_id: 20, username: '带单乙' }, groups: [
      group(3, 'EURUSD', [{ ...shared, follow_state: 'paused' }]),
    ] },
  ]
  following[0].groups[0].magics.a.push(5)
  const posts = []
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    let json = {}
    if (path === '/api/me') json = { user_id: 1, menus: ['follow'], capabilities: [] }
    if (path === '/api/nodes') json = []
    if (path === '/api/follow/leaders') json = { leaders: [] }
    if (path === '/api/follow/me') json = { following, applications: [], summary: {} }
    if (req.method() === 'POST') {
      const body = req.postDataJSON()
      posts.push({ path, body })
      if (path.endsWith('/state')) json = { changed: body.relations.length }
      if (path.endsWith('/close')) json = { closed: 1 }
      if (path.endsWith('/leave')) json = { removed: [body], closing: [], forced: [] }
    }
    await route.fulfill({ json })
  })
  await page.goto((process.env.FOLLOW_TEST_URL || 'http://127.0.0.1:5173') + '/follow')
  const preview = page.locator('.mine-preview')
  await preview.locator('article').first().waitFor()
  assert.equal(await preview.locator('.overview dd.positive').innerText(), '2/2 个节点')
  assert.deepEqual(await preview.locator('.status').allTextContents(), ['2/2 个节点跟单中', '0/1 个节点跟单中'])
  await page.getByRole('button', { name: '全部跟单', exact: true }).click()
  await page.getByRole('button', { name: /子节点跟单统计/ }).click()
  const panel = page.locator('.fd-nodes')
  const groups = panel.locator('.fd-node-group')
  const a = groups.first(), b = groups.last()
  const card = a.locator('.fd-node-card').first()
  assert.equal(await groups.count(), 2)
  assert.deepEqual(await groups.locator('.fd-node-card header b').allTextContents(), ['共享节点', '独立节点', '共享节点'])
  assert.deepEqual(await panel.locator('.fd-sum4 b').allTextContents(), ['2 个', '0.40 手', '暂无数据', '+8.00'])
  assert.match(await a.locator('.fd-node-toggle').innerText(), /\+16.00/)
  assert.match(await card.innerText(), /\+15.00/)
  assert.doesNotMatch(await card.innerText(), /EURUSD/)
  assert.match(await b.innerText(), /已暂停/)
  const tasks = card.locator('.fd-magic-task')
  const taskNames = async () => (await tasks.locator('strong').allTextContents()).sort()
  assert.deepEqual(await taskNames(), ['魔术号 1', '魔术号 2'])
  assert.deepEqual(await b.locator('.fd-magic-task strong').allTextContents(), ['魔术号 3'])
  for (const [width, columns] of [[320, 1], [390, 1], [1440, 2]]) {
    await page.setViewportSize({ width, height: 844 })
    assert.equal(await a.locator('.fd-grid').evaluate(el => getComputedStyle(el).gridTemplateColumns.split(' ').length), columns)
    assert.ok(await panel.evaluate(el => el.scrollWidth <= el.clientWidth))
    assert.ok(await panel.locator('.fd-filters').evaluate(el => el.scrollWidth <= el.clientWidth))
    assert.ok(await tasks.evaluateAll(rows => rows.every(el => el.scrollWidth <= el.clientWidth)))
  }
  await a.locator('.fd-node-toggle').click()
  assert.ok(await card.isHidden())
  assert.ok(await b.locator('.fd-node-card').isVisible())
  await a.locator('.fd-node-toggle').click()
  assert.ok(posts.some(p => p.body.action === 'collapse_group'))
  await panel.locator('.fd-filters').getByText('浮亏').click()
  assert.deepEqual(await groups.locator('.fd-pnl b').allTextContents(), ['-8.00'])
  await panel.locator('.fd-filters button').first().click()
  const search = panel.getByRole('textbox')
  await search.fill('带单乙')
  assert.equal(await groups.count(), 1)
  const dialog = page.getByRole('dialog')
  await panel.locator(':scope > header').getByText('一键平仓').click()
  assert.match(await dialog.innerText(), /全部跟单.*4 笔持仓/)
  await dialog.getByText('取消').click()
  await dialog.waitFor({ state: 'hidden' })
  assert.ok(!posts.some(p => p.path.endsWith('/close')))
  await b.getByText('一键启动').click()
  await dialog.getByText('确认', { exact: true }).click()
  await dialog.waitFor({ state: 'hidden' })
  const bodies = suffix => posts.filter(p => p.path.endsWith(suffix)).map(p => p.body)
  assert.deepEqual(bodies('/state'), [{ paused: false, relations: [{ group_id: 'g3', node_id: 'a' }] }])
  await search.fill('共享节点')
  await a.getByText('一键暂停').click()
  assert.match(await dialog.innerText(), /2 个节点、3 条关系/)
  await dialog.getByText('确认', { exact: true }).click()
  await dialog.waitFor({ state: 'hidden' })
  const pairs = [{ group_id: 'g1', node_id: 'a' }, { group_id: 'g1', node_id: 'b' }, { group_id: 'g2', node_id: 'a' }]
  assert.deepEqual(bodies('/state').at(-1), { paused: true, relations: pairs })
  await Promise.all([page.waitForResponse('**/api/follow/me'), card.getByText('暂停', { exact: true }).click()])
  assert.deepEqual(bodies('/state').at(-1).relations, [pairs[0], pairs[2]])
  await a.getByText('一键平仓', { exact: true }).click()
  assert.match(await dialog.innerText(), /带单甲.*3 笔持仓/)
  await dialog.getByText('确认平仓').click()
  await dialog.waitFor({ state: 'hidden' })
  assert.deepEqual(posts.filter(p => p.path.endsWith('/close')).map(p => [p.path.split('/')[3], p.body.group_id, p.body.ticket]),
    [['a', 'g1', 101], ['b', 'g1', 101], ['a', 'g2', 102]])
  await card.getByText('平仓', { exact: true }).click()
  await dialog.getByText('确认平仓').click()
  await dialog.waitFor({ state: 'hidden' })
  assert.deepEqual(bodies('/close').map(p => p.ticket), [101, 101, 102, 101, 102])

  await t.test('任务平仓只提交确认时的票号，持仓清空后隐藏，再次开仓后显示', async () => {
    const push = positions => socket.send(JSON.stringify({ type: 'account', data: { node_id: 'a', positions } }))
    const extra = { ...order(1, -2, 'BTCUSD'), ticket: 110 }
    const sameGroup = order(5, 2, 'BTCUSD')
    const first = tasks.filter({ hasText: '魔术号 1' })
    push([...shared.positions, extra, sameGroup])
    await first.getByText('+10.00').waitFor()
    assert.match(await first.innerText(), /BTCUSD.*2 笔.*0\.20 手/)
    assert.deepEqual(await taskNames(), ['魔术号 1', '魔术号 2', '魔术号 5'])
    const start = posts.length
    await first.getByRole('button').click()
    assert.match(await dialog.innerText(), /带单甲.*共享节点.*魔术号 1.*2 笔持仓.*不终止任务/)
    await dialog.getByText('取消').click()
    await dialog.waitFor({ state: 'hidden' })
    assert.equal(bodies('/close').length, 5)
    await first.getByRole('button').click()
    const later = { ...order(1, 5, 'BTCUSD'), ticket: 111 }
    push([...shared.positions, extra, sameGroup, later])
    await first.getByText('+15.00').waitFor()
    await Promise.all([page.waitForResponse('**/api/nodes/a/account'), dialog.getByText('确认平仓').click()])
    await dialog.waitFor({ state: 'hidden' })
    assert.deepEqual(posts.slice(start).filter(p => !p.path.endsWith('/ui-events')), [101, 110].map(ticket => ({
      path: '/api/nodes/a/follow-channels/close',
      body: { market: 'follow', mode: 'ticket', ticket, group_id: 'g1' },
    })))
    const others = [...shared.positions.slice(1), sameGroup]
    push([...others, later])
    await first.getByText('+5.00').waitFor()
    push(others)
    await first.waitFor({ state: 'detached' })
    assert.deepEqual(await taskNames(), ['魔术号 2', '魔术号 5'])
    push(shared.positions)
    await first.getByText('+12.00').waitFor()
  })

  await card.getByText('删除').click()
  assert.equal(await dialog.locator('.fd-stop-list input').count(), 2)
  await dialog.getByText('取消').click()
  await dialog.waitFor({ state: 'hidden' })
  await a.getByText('一键停止').click()
  assert.match(await dialog.innerText(), /带单甲.*含筛选外节点/)
  assert.equal(await dialog.locator('.fd-stop-list input').count(), 3)
  await dialog.getByRole('button', { name: '确认停止' }).click()
  await dialog.waitFor({ state: 'hidden' })
  assert.deepEqual(bodies('/leave'), [
    { leader_user_id: 10, group_ids: ['g1'], node_ids: ['a', 'b'], close_tasks: false },
    { leader_user_id: 10, group_ids: ['g2'], node_ids: ['a'], close_tasks: false },
  ])
  socket.send(JSON.stringify({ type: 'account', data: { node_id: 'a', positions: [order(3, 2, 'EURUSD')] } }))
  await b.locator('.fd-pnl').getByText('+2.00').waitFor()
  assert.equal(await card.locator('.fd-pnl b').innerText(), '+0.00')
  assert.equal(await tasks.count(), 0)
  assert.ok(await card.getByText('平仓', { exact: true }).isDisabled())
})
