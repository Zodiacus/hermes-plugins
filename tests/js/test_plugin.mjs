// No dependencies or renderer required: exercise the real ESM with SDK/React stubs.
import assert from 'node:assert/strict'
import { mkdtemp, readFile, writeFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'
import { test, after } from 'node:test'

const dir = await mkdtemp(join(tmpdir(), 'usage-chip-test-'))
after(() => rm(dir, { recursive: true, force: true }))
const source = await readFile(new URL('../../usage-chip/desktop/plugin.js', import.meta.url), 'utf8')
await writeFile(join(dir, 'sdk.mjs'), `
export const state = { data: undefined, options: null, effects: [] }
export const atom = initial => { let v = initial; return { get: () => v, set: n => { v = n } } }
export const cn = (...xs) => xs.filter(Boolean).join(' ')
export const Tip = 'tooltip'
export const useValue = a => a.get()
export const useQuery = opts => { state.options = opts; return { data: state.data, isFetching: false } }
export const qc = { getQueryData: () => state.data, setQueryData: (k, v) => { state.data = v }, cancelQueries: async () => {} }
export const useQueryClient = () => qc
`)
await writeFile(join(dir, 'react.mjs'), `
import { state } from './sdk.mjs'
export const useState = init => [typeof init === 'function' ? init() : init, () => {}]
export const useEffect = fn => { state.effects.push(fn) }
`)
await writeFile(join(dir, 'jsx.mjs'), `export const jsx = (type, props, key) => ({ type, props, key }); export const jsxs = jsx;`)
await writeFile(join(dir, 'plugin.mjs'), source
  .replaceAll("'@hermes/plugin-sdk'", "'./sdk.mjs'")
  .replaceAll("'react'", "'./react.mjs'")
  .replaceAll("'react/jsx-runtime'", "'./jsx.mjs'"))
const { default: plugin, __test__: h } = await import(pathToFileURL(join(dir, 'plugin.mjs')))
const { state } = await import(pathToFileURL(join(dir, 'sdk.mjs')))
const now = Date.now()
const v3 = (extra = {}) => ({ v: 3, providers: [
  { id: 'openai-codex', label: 'Coding', session: 62, week: 81, notes: [] },
  { id: 'anthropic', label: 'Claude', session: 92, week: 30, notes: [] }
], local: { label: 'gpu-box', up: true }, tz: 'UTC', fetched: now / 1000, ...extra })
function mount(data, rest = async () => data) {
  state.data = data
  state.effects = []
  let contribution
  plugin.register({ rest, register: c => { contribution = c } })
  assert.equal(contribution.area, 'statusBar.right')
  const Chip = contribution.render().type
  return { Chip, render: () => expand(Chip()) }
}
function expand(node) {
  if (node == null || typeof node !== 'object') return node
  if (Array.isArray(node)) return node.map(expand)
  if (typeof node.type === 'function') return expand(node.type(node.props))
  return { ...node, props: { ...node.props, label: expand(node.props.label), children: expand(node.props.children) } }
}
function text(node) {
  if (node == null) return ''
  if (Array.isArray(node)) return node.map(text).join(' ')
  if (typeof node !== 'object') return String(node)
  return `${text(node.props.label)} ${text(node.props.children)}`
}
function nodes(node) {
  if (!node || typeof node !== 'object') return []
  if (Array.isArray(node)) return node.flatMap(nodes)
  return [node, ...nodes(node.props.label), ...nodes(node.props.children)]
}
const deferred = () => { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b }); return { promise, resolve, reject } }

test('v3 providers render in order with zone, percentages and local label', () => {
  const tree = mount(v3()).render()
  const t = text(tree)
  assert.match(t, /Quota % USED · times UTC/)
  assert.match(t, /Coding 62\/81/)
  assert.match(t, /Claude 92\/30/)
  assert.ok(t.indexOf('Coding 62/81') < t.indexOf('Claude 92/30'))
  assert.match(t, /gpu-box up/)
  assert.ok(nodes(tree).some(n => n.props.className?.includes('bg-(--ui-green)')))
})

test('local server DOWN renders red; no local entry renders no dot', () => {
  const down = mount({ v: 3, providers: [{ id: 'openai-codex', label: 'Codex', session: 4, week: 5 }],
    local: { label: 'Local server', up: false }, fetched: now / 1000 }).render()
  assert.match(text(down), /Codex 4\/5/)
  assert.match(text(down), /Local server DOWN/)
  assert.ok(nodes(down).some(n => n.props.className?.includes('bg-(--ui-red)')))
  const none = mount({ v: 3, providers: [{ id: 'openai-codex', label: 'Codex', session: 4, week: 5 }],
    local: null, fetched: now / 1000 }).render()
  assert.doesNotMatch(text(none), /Local server/)
  assert.ok(!nodes(none).some(n => n.props.className?.includes('rounded-full')))
})

test('provider errors: two fixed causes shown as sent, anything else generic', () => {
  const tree = mount({ v: 3, fetched: now / 1000, local: null, providers: [
    { id: 'openai-codex', label: 'Codex', session: 4, week: 5 },
    { id: 'anthropic', label: 'Claude', session: null, week: null, error: 'no quota windows for this login' },
    { id: 'ollama-cloud', label: 'Ollama', session: null, week: null, error: 'no API key configured' },
    { id: 'x', label: 'Other', session: null, week: null, error: 'token sk-secret leaked' }] }).render()
  const t = text(tree)
  assert.match(t, /Claude unavailable: no quota windows for this login/)
  assert.match(t, /Ollama unavailable: no API key configured/)
  assert.match(t, /Other unavailable: quota check failed/)
  assert.doesNotMatch(t, /sk-secret/)
})

test('top-level error: allowlisted causes shown, anything else generic', () => {
  assert.equal(h.errorMessage({ error: 'no quota windows for this login' }), 'no quota windows for this login')
  assert.equal(h.errorMessage({ error: 'no login configured' }), 'no login configured')
  assert.equal(h.errorMessage({ error: 'no supported providers' }), 'no supported providers')
  assert.equal(h.errorMessage({ error: 'Traceback: sk-secret' }), 'quota check failed')
  assert.equal(h.errorMessage({ fallback: true, error: 'no login configured' }), 'live quota check failed')
})

test('payload without a providers list is not accepted as a reading', () => {
  assert.equal(h.isGood({ v: 2, claude: { session: 2, week: 3 }, fetched: now / 1000 }), false)
})

test('threshold overrides color each quota window and provider', () => {
  assert.equal(h.level('session', 62, { session: 60, week: 85, red: 95 }), 1)
  assert.equal(h.level('week', 81, { session: 60, week: 85, red: 95 }), 0)
  assert.equal(h.level('session', 95, { session: 60, week: 85, red: 95 }), 2)
  const tree = mount(v3({ thresholds: { session: 60, week: 85, red: 95 } })).render()
  const coding = nodes(tree).find(n => n.props.children === 'Coding 62/81')
  assert.match(coding.props.className, /--ui-yellow/)
})

test('countdown rounds every unit up and detects the deadline before rounding', () => {
  assert.equal(h.untilLabel(1), '1m')
  assert.equal(h.untilLabel(60 * 60000 + 1), '1h 1m')
  assert.equal(h.untilLabel((24 * 60 + 59) * 60000), '1d 1h')
  const t = Date.parse('2030-01-02T03:04:00Z')
  assert.match(h.resetText('2030-01-02T03:04:00', 'UTC', t - 1), /3:04 AM \(1m\)/)
  assert.match(h.resetText('2030-01-02T03:04:00', 'UTC', t), /^due .*3:04 AM, unconfirmed$/)
  assert.equal(h.parseUtc('2030-01-02T03:04:00'), t)
  assert.equal(h.resetText('2030-01-02T05:04:00+02:00', 'UTC', t - 1), h.resetText('2030-01-02T03:04:00', 'UTC', t - 1))
})

test('fallback payloads and non-finite values are never live', () => {
  assert.equal(h.isGood(v3()), true)
  assert.equal(h.isGood(v3({ fallback: true })), false)
  assert.equal(h.isGood(v3({ fetched: Infinity })), false)
  assert.equal(h.isGood(v3({ providers: [{ session: NaN, week: Infinity }] })), false)
})

const button = tree => nodes(tree).find(n => n.type === 'button')
function flushEffects() {
  const originalSet = globalThis.setInterval, originalClear = globalThis.clearInterval
  const delays = []
  globalThis.setInterval = (fn, ms) => { delays.push(ms); return 1 }
  globalThis.clearInterval = () => {}
  try {
    for (const fn of state.effects.splice(0)) {
      const cleanup = fn()
      if (typeof cleanup === 'function') cleanup()
    }
  } finally {
    globalThis.setInterval = originalSet
    globalThis.clearInterval = originalClear
  }
  return delays
}

test('optional local indicator is hidden, down, or unknown only on explicit data', () => {
  let tree = mount(v3({ local: null })).render()
  assert.equal(nodes(tree).some(n => n.props.className?.includes('rounded-full')), false)
  assert.doesNotMatch(text(tree), /Local server|gpu-box/)
  tree = mount(v3({ local: { label: 'gpu-box', up: false } })).render()
  assert.match(text(tree), /gpu-box DOWN/)
  assert.ok(nodes(tree).some(n => n.props.className?.includes('bg-(--ui-red)')))
  tree = mount(v3({ local: { label: 'gpu-box', up: 'true' } })).render()
  assert.match(text(tree), /gpu-box status unknown/)
  assert.ok(nodes(tree).some(n => n.props.className?.includes('bg-(--ui-text-quaternary)')))
})

test('null timezone uses the viewer zone; explicit zone uses Intl short label', () => {
  assert.equal(h.timezone({ tz: null }), undefined)
  assert.equal(h.timezone({ tz: 'invalid/zone' }), undefined)
  const expected = new Intl.DateTimeFormat('en-US', { timeZoneName: 'short' })
    .formatToParts(new Date(now)).find(p => p.type === 'timeZoneName').value
  assert.equal(h.zoneLabel(undefined, now), expected)
  assert.ok(text(mount(v3({ tz: null })).render()).includes(`times ${expected}`))
  const expectedTokyo = new Intl.DateTimeFormat('en-US', { timeZone: 'Asia/Tokyo', timeZoneName: 'short' })
    .formatToParts(new Date(now)).find(p => p.type === 'timeZoneName').value
  assert.ok(text(mount(v3({ tz: 'Asia/Tokyo' })).render()).includes(`times ${expectedTokyo}`))
})

test('countdowns tick every 30s and tooltip secondary text inherits foreground', () => {
  const tree = mount(v3()).render()
  const delays = flushEffects()
  assert.ok(delays.length >= 2)
  assert.ok(delays.every(ms => ms === 30000))
  const tooltipNodes = nodes(tree.props.label)
  assert.ok(tooltipNodes.some(n => n.props.className === 'opacity-70'))
  assert.equal(tooltipNodes.some(n => n.props.className?.includes('--ui-text-tertiary')), false)
  assert.ok(tooltipNodes.some(n => n.props.className?.includes('--ui-yellow')))
  assert.ok(tooltipNodes.some(n => n.props.className?.includes('--ui-red')))
})

test('manual fallback preserves live cache, failure survives remount, cached repeat cannot clear it', async () => {
  const good = v3()
  const app = mount(good, async () => ({ ...good, fallback: true, refresh_error: 'sk-private-untrusted' }))
  await button(app.render()).props.onClick()
  let tree = app.render()
  assert.equal(state.data, good)
  assert.match(text(tree), /Last refresh failed: live quota check failed/)
  assert.doesNotMatch(text(tree), /sk-private/)
  assert.match(text(tree), /gpu-box status unknown/)
  flushEffects()
  tree = app.render()
  assert.match(text(tree), /Last refresh failed/)
})

test('background fallback rejects rather than caching or accepting the readings', async () => {
  const good = v3()
  const app = mount(good, async () => ({ ...good, fallback: true }))
  app.render()
  await assert.rejects(state.options.queryFn({}), /live quota check failed/)
  assert.equal(state.data, good)
  assert.match(text(app.render()), /Last refresh failed/)
})

test('background and manual exceptions only show fixed strings', async () => {
  const app = mount(v3(), async () => { throw new Error('sk-private-exception') })
  app.render()
  await assert.rejects(state.options.queryFn({}), /^Error: quota check failed$/)
  await button(app.render()).props.onClick()
  assert.match(text(app.render()), /quota check failed/)
  assert.doesNotMatch(text(app.render()), /sk-private/)
})

test('latest-started background check wins, even before it completes', async () => {
  const first = deferred(), second = deferred()
  const pending = [first, second]
  const app = mount(v3(), () => pending.shift().promise)
  app.render()
  const query = state.options.queryFn
  const a = query({}), b = query({})
  first.resolve(v3({ fetched: now / 1000 + 1 }))
  await assert.rejects(a, /superseded/)
  second.resolve(v3({ fetched: now / 1000 + 2 }))
  state.data = await b
  assert.equal(state.data.fetched, now / 1000 + 2)
  assert.doesNotMatch(text(app.render()), /Last refresh failed/)
})

test('older in-flight success cannot overwrite a later-started failure', async () => {
  const first = deferred(), second = deferred()
  const pending = [first, second]
  const app = mount(v3(), () => pending.shift().promise)
  app.render()
  const query = state.options.queryFn
  const a = query({}), b = query({})
  second.reject(new Error('private transport failure'))
  await assert.rejects(b, /quota check failed/)
  first.resolve(v3({ fetched: now / 1000 + 10 }))
  await assert.rejects(a, /superseded/)
  assert.match(text(app.render()), /Last refresh failed/)
})

test('polling pauses during manual refresh and pre-existing poll is discarded', async () => {
  const background = deferred(), manual = deferred()
  const calls = []
  const app = mount(v3(), url => { calls.push(url); return url.includes('refresh=true') ? manual.promise : background.promise })
  const tree = app.render()
  const poll = state.options.queryFn({})
  const refresh = button(tree).props.onClick()
  await Promise.resolve()
  app.render()
  assert.deepEqual(state.options.queryKey, ['usage-chip', 'usage', 'v3'])
  assert.equal(state.options.refetchInterval, false)
  await assert.rejects(state.options.queryFn({}), /superseded/)
  background.resolve(v3())
  await assert.rejects(poll, /superseded/)
  manual.resolve(v3({ fetched: now / 1000 + 1 }))
  await refresh
  app.render()
  assert.equal(state.options.refetchInterval, 300000)
  assert.deepEqual(calls, ['/usage', '/usage?refresh=true'])
  assert.equal(state.data.fetched, now / 1000 + 1)
})

test('only newer background readings or a successful manual check clear failure', async () => {
  let result = { ...v3(), fallback: true }
  const app = mount(v3(), async () => result)
  app.render()
  await assert.rejects(state.options.queryFn({}), /live quota check failed/)
  result = v3()
  state.data = await state.options.queryFn({})
  app.render()
  flushEffects()
  assert.match(text(app.render()), /Last refresh failed/)
  result = v3({ fetched: now / 1000 + 1 })
  state.data = await state.options.queryFn({})
  app.render()
  flushEffects()
  assert.doesNotMatch(text(app.render()), /Last refresh failed/)
  result = { ...result, fallback: true }
  await button(app.render()).props.onClick()
  assert.match(text(app.render()), /Last refresh failed/)
  result = v3({ fetched: now / 1000 + 1 })
  await button(app.render()).props.onClick()
  assert.doesNotMatch(text(app.render()), /Last refresh failed/)
})

test('older live poll never replaces newer cached snapshot', async () => {
  const good = v3({ fetched: now / 1000 + 10 })
  const app = mount(good, async () => v3())
  app.render()
  assert.equal(await state.options.queryFn({}), good)
})
