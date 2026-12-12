import { atom, cn, Tip, useQuery, useQueryClient, useValue } from '@hermes/plugin-sdk'
import { useEffect, useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

// Read-only status-bar quotas, percent USED (session/week). A fallback is NEVER
// accepted as a live snapshot, by either polling or manual refresh.
const ID = 'usage-chip'
const KEY = [ID, 'usage', 'v3']
const STALE_MS = 15 * 60 * 1000
const TICK_MS = 30 * 1000
const DEFAULT_THRESHOLDS = { session: 70, week: 80, red: 90 }
// Fixed provider error texts the chip may show as sent; anything else is shown as a generic failure.
const PROVIDER_ERRORS = new Set(['no quota windows for this login', 'no API key configured', 'no login configured'])
const num = v => typeof v === 'number' && Number.isFinite(v) ? v : null
const pct = v => num(v) === null ? '–' : `${Math.round(v)}`
const hasReading = p => !!p && (num(p.session) !== null || num(p.week) !== null)
function providers(data) {
  return Array.isArray(data?.providers) ? data.providers.filter(p => p && typeof p === 'object') : []
}
function thresholds(data) {
  return Object.fromEntries(Object.entries(DEFAULT_THRESHOLDS).map(([k, def]) => {
    const n = num(data?.thresholds?.[k])
    return [k, n !== null && n >= 0 && n <= 100 ? n : def]
  }))
}
function level(slot, value, limits = DEFAULT_THRESHOLDS) {
  if (num(value) === null) return 0
  return value >= limits.red ? 2 : value >= limits[slot] ? 1 : 0
}
const providerLevel = (p, limits) => Math.max(level('session', p.session, limits), level('week', p.week, limits))
const TONE = ['text-(--ui-text-tertiary)', 'text-(--ui-yellow)', 'text-(--ui-red)']
const DIM = 'opacity-70'
const TIP_TONE = ['', 'text-(--ui-yellow)', 'text-(--ui-red)']
const LOCAL = {
  up: { dot: 'bg-(--ui-green)', text: 'text-(--ui-green)' },
  down: { dot: 'bg-(--ui-red)', text: 'text-(--ui-red)' },
  unknown: { dot: 'bg-(--ui-text-quaternary)', text: DIM }
}
function localInfo(data) {
  return data?.local && typeof data.local === 'object' ? data.local : null
}
function localState(local, failed) {
  return !failed && local?.up === true ? 'up' : !failed && local?.up === false ? 'down' : 'unknown'
}
function localLabel(local, state) {
  return `${local.label || 'Local server'} ${state === 'up' ? 'up' : state === 'down' ? 'DOWN' : 'status unknown'}`
}
function useNow() {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), TICK_MS)
    return () => clearInterval(id)
  }, [])
  return now
}

// An offset-less timestamp is UTC on BOTH server and client, never the viewer's zone.
function parseUtc(iso) {
  if (typeof iso !== 'string' || !iso.trim()) return NaN
  const s = iso.trim()
  return Date.parse(/(Z|[+-]\d{2}:?\d{2})$/i.test(s) ? s : `${s}Z`)
}
function timezone(data) {
  if (typeof data?.tz !== 'string' || !data.tz) return undefined
  try {
    new Intl.DateTimeFormat('en-US', { timeZone: data.tz }).format()
    return data.tz
  } catch { return undefined }
}
function zoneLabel(tz, now) {
  return new Intl.DateTimeFormat('en-US', { timeZone: tz, timeZoneName: 'short' })
    .formatToParts(new Date(now)).find(p => p.type === 'timeZoneName')?.value || ''
}
// Every unit rounds UP, including day/hour (24h59m -> 1d1h, not 1d0h).
function untilLabel(leftMs) {
  const mins = Math.ceil(leftMs / 60000)
  if (mins >= 24 * 60) {
    const hrs = Math.ceil(mins / 60)
    return `${Math.floor(hrs / 24)}d ${hrs % 24}h`
  }
  const h = Math.floor(mins / 60), m = mins % 60
  return h ? `${h}h ${m}m` : `${m}m`
}
function resetText(iso, tz, now) {
  const t = parseUtc(iso)
  if (!Number.isFinite(t)) return ''
  const left = t - now
  // Countdown and wall clock derive from ONE parsed instant; never trust a second
  // preformatted server label. Check the deadline BEFORE any rounding.
  const abs = new Date(t).toLocaleString('en-US', {
    timeZone: tz,
    weekday: left > 20 * 3600 * 1000 || left <= 0 ? 'short' : undefined,
    hour: 'numeric', minute: '2-digit'
  })
  return left <= 0 ? `due ${abs}, unconfirmed` : `${abs} (${untilLabel(left)})`
}
function ago(sec, now) {
  if (num(sec) === null) return ''
  const mins = Math.round((now - sec * 1000) / 60000)
  return mins < 1 ? 'just now' : `${mins} min ago`
}
function Cell({ slot, value, reset, tz, now, limits }) {
  return jsxs('span', {
    className: 'whitespace-nowrap tabular-nums',
    children: [
      jsx('span', { className: TIP_TONE[level(slot, value, limits)], children: num(value) === null ? 'n/a' : `${Math.round(value)}%` }),
      jsx('span', { className: DIM, children: `  ${resetText(reset, tz, now)}` })
    ]
  })
}
function TipBody({ data, failed }) {
  const now = useNow()
  const tz = timezone(data), limits = thresholds(data)
  const stale = now - data.fetched * 1000 > STALE_MS
  const head = t => jsx('span', { className: DIM, children: t })
  const cells = [head(''), head('session'), head('week')]
  const notes = [], errors = []
  for (const p of providers(data)) {
    const name = p.label || p.id || 'Provider'
    cells.push(jsx('span', { className: 'font-medium', children: name }, `${p.id}-n`))
    for (const slot of ['session', 'week']) {
      cells.push(jsx(Cell, { slot, value: p[slot], reset: p[`${slot}_resets`], tz, now, limits }, `${p.id}-${slot}`))
    }
    if (p.error) errors.push(`${name} unavailable: ${PROVIDER_ERRORS.has(p.error) ? p.error : 'quota check failed'}`)
    for (const note of Array.isArray(p.notes) ? p.notes : []) {
      if (typeof note === 'string') notes.push(`${name}: ${note}`)
    }
  }
  const local = localInfo(data), state = localState(local, failed)
  // Inherit the tooltip bubble's own foreground; secondary text uses opacity only.
  // Warnings/errors retain yellow/red. Grid styles do not depend on compiled Tailwind.
  return jsxs('div', {
    className: 'flex flex-col gap-1 py-0.5 text-[0.6875rem]',
    children: [
      jsx('div', { className: DIM, children: `Quota % USED · times ${zoneLabel(tz, now)}` }),
      jsx('div', { style: { display: 'grid', gridTemplateColumns: 'auto auto auto', columnGap: '0.75rem', rowGap: '0.125rem' }, children: cells }),
      errors.length ? jsx('div', { className: 'text-(--ui-red)', children: errors.join(' · ') }) : null,
      notes.length ? jsx('div', { className: DIM, children: notes.join(' · ') }) : null,
      local ? jsx('div', { className: LOCAL[state].text, children: localLabel(local, state) }) : null,
      failed ? jsx('div', { className: 'text-(--ui-red)', children: `Last refresh failed: ${failed} (showing previous quota reading)` }) : null,
      jsx('div', { className: stale ? 'text-(--ui-yellow)' : DIM,
        children: `Updated ${ago(data.fetched, now)}${stale ? ' (stale)' : ''} · click to refresh` })
    ]
  })
}
const hasData = d => !!d && typeof d === 'object' && !d.error && num(d.fetched) !== null && providers(d).some(hasReading)
const isGood = d => hasData(d) && d.fallback !== true
const ts = d => num(d?.fetched) ?? 0
const newer = (next, prev) => isGood(prev) && ts(prev) > ts(next) ? prev : next
const SUPERSEDED = 'usage-chip: superseded check (result discarded)'
const errorMessage = d => d?.fallback === true ? 'live quota check failed'
  : d?.error === 'no supported providers' || PROVIDER_ERRORS.has(d?.error) ? d.error : 'quota check failed'

function makeChip(ctx) {
  const fetchUsage = refresh => ctx.rest(refresh ? '/usage?refresh=true' : '/usage', { timeoutMs: 120000 })
  // Plugin-lifetime atoms, NOT component state: a remount must retain the failure,
  // ordering counters and busy flag alongside react-query's cached good snapshot.
  // ONE failure record for manual and background checks, with the shown reading's timestamp.
  const $failure = atom(null)
  const $busy = atom(false)
  let seq = 0, applied = 0
  // A number is taken at START, not completion: only the latest-started check wins.
  const mayRecord = n => n === seq && n >= applied
  const record = n => { applied = n }
  return function Chip() {
    const qc = useQueryClient()
    const busy = useValue($busy), failure = useValue($failure)
    const now = useNow()
    const fail = (n, msg) => {
      if (!mayRecord(n)) return
      record(n)
      $failure.set({ msg, at: ts(qc.getQueryData(KEY)) })
    }
    const { data, isFetching } = useQuery({
      queryKey: KEY,
      queryFn: async ({ signal }) => {
        if ($busy.get()) throw new Error(SUPERSEDED)
        const n = ++seq
        const superseded = () => signal?.aborted || $busy.get() || !mayRecord(n)
        let d
        try { d = await fetchUsage(false) } catch {
          if (superseded()) throw new Error(SUPERSEDED)
          fail(n, 'quota check failed')
          throw new Error('quota check failed')
        }
        if (superseded()) throw new Error(SUPERSEDED)
        if (!isGood(d)) {
          const msg = errorMessage(d)
          fail(n, msg)
          throw new Error(msg)
        }
        record(n)
        return newer(d, qc.getQueryData(KEY))
      },
      refetchInterval: busy ? false : 300000,
      staleTime: 240000
    })
    // Cached repeats cannot clear a failure: only a strictly newer poll or a
    // successful forced manual refresh can confirm the local status again.
    const shownAt = isGood(data) ? ts(data) : 0
    useEffect(() => {
      const f = $failure.get()
      if (f && shownAt > f.at) $failure.set(null)
    }, [shownAt])
    const failed = failure?.msg || ''
    const refresh = async () => {
      if ($busy.get()) return
      $busy.set(true)
      const n = ++seq
      try {
        await qc.cancelQueries({ queryKey: KEY })
        const d = await fetchUsage(true)
        if (!isGood(d)) {
          fail(n, errorMessage(d))
        } else if (mayRecord(n)) {
          const current = qc.getQueryData(KEY)
          if (!isGood(current) || ts(d) >= ts(current)) {
            record(n)
            qc.setQueryData(KEY, d)
            $failure.set(null)
          }
        }
      } catch { fail(n, 'quota check failed') } finally { $busy.set(false) }
    }
    const base = 'inline-flex h-full cursor-pointer items-center gap-2 px-1.5 text-[0.6875rem] tabular-nums'
    if (!isGood(data)) {
      const loading = busy || isFetching && !failed
      return jsx(Tip, {
        label: loading ? 'usage-chip: loading' : `usage-chip: ${failed || 'no reading yet'} · click to retry`,
        children: jsx('button', { type: 'button', onClick: refresh,
          className: cn(base, 'text-(--ui-text-tertiary)'), children: loading ? 'usage …' : 'usage n/a' })
      })
    }
    const stale = now - data.fetched * 1000 > STALE_MS
    const limits = thresholds(data), local = localInfo(data), state = localState(local, failed)
    return jsx(Tip, {
      label: jsx(TipBody, { data, failed }),
      children: jsxs('button', {
        type: 'button', onClick: refresh,
        'aria-label': 'Quota usage (session/week % used), click to refresh',
        className: cn(base, (busy || stale || failed) && 'opacity-60'),
        children: [
          ...providers(data).map(p => jsx('span', { className: TONE[providerLevel(p, limits)],
            children: `${p.label || p.id || 'Provider'} ${pct(p.session)}/${pct(p.week)}` }, p.id)),
          local ? jsx('span', { 'aria-label': localLabel(local, state), className: cn('size-1.5 rounded-full', LOCAL[state].dot) }) : null
        ]
      })
    })
  }
}

export const __test__ = { level, untilLabel, resetText, parseUtc, isGood, zoneLabel, timezone, thresholds, errorMessage }
export default {
  id: ID,
  name: 'Usage chip',
  register(ctx) {
    const Chip = makeChip(ctx)
    ctx.register({ id: 'chip', area: 'statusBar.right', order: 110, render: () => jsx(Chip, {}) })
  }
}
