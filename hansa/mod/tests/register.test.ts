import { test, expect, mock } from 'claude-code/testing'
import { register } from '../hooks/register.js'

const SETTINGS = '/desk/settings.json'
const MIN = 60_000
const THRESHOLDS = { idle_at: 400_000, working_at: 550_000 }

test('hansa helpers run as subagents even when Claude Code offers to spawn teammates', async () => {
  const handlers: Record<string, Function> = {}
  register((name: string, fn: Function) => {
    handlers[name] = fn
    return { catch: () => undefined }
  })
  const dispatch = handlers['agent.spawn']
  const coordinator = { env: { get: async () => undefined } }
  const lineOnly = { env: { get: async () => '1' } }
  const spawned = { agentId: 'agent-1' }
  for (const subagentType of ['scout', 'reviewer', 'operator']) {
    const rejectDispatch = async () => { throw new Error('teammate was dispatched') }
    const teammate = { subagentType, isTeammate: true }
    const result = await dispatch(coordinator, teammate, rejectDispatch)
    expect(result.deny).toContain(subagentType)
    expect(result.deny).toContain('subagent')
    expect(await dispatch(coordinator, { subagentType }, async () => spawned)).toBe(spawned)
    expect(await dispatch(coordinator, { subagentType, model: 'sonnet' }, async (event: unknown) => {
      expect(event).toEqual({ subagentType, model: 'sonnet' })
      return spawned
    })).toBe(spawned)
    expect(await dispatch(lineOnly, teammate, async () => spawned)).toBe(spawned)
  }
  expect(await dispatch(coordinator, { subagentType: 'another-helper', isTeammate: true },
    async () => spawned)).toBe(spawned)
})
// The desk's settings file, as hansa's page saves it: the thresholds among the desk's other settings
const desk = (thresholds: Record<string, unknown>) => JSON.stringify({
  version: 1, concurrency: 2, coordinator: { provider: 'claude', model: 'opus' },
  coordinator_compact: { ...THRESHOLDS, ...thresholds },
})

// The Stops a test raised that have not returned: Claude Code refuses a compact or a command under the turn one holds
let holding = 0
const HELD = 'called from a classic.Stop hook, it would wait on the turn this hook is holding (host check)'

// Claude Code beneath the mod: a context whose size the test sets, the desk's settings file in memory, and what the
// mod asked of it and logged. now: when the test starts; clear: the window hansa hands over, if any
function setup(on, tokens: { value: number }, thresholds: Record<string, unknown> = {},
  { now = 1_760_000_000_000, clear = undefined as string | undefined, env = {} as Record<string, string> } = {}) {
  const clock = mock.clock(on, { now })
  const variables: Record<string, string> = { HANSA_MOD_SETTINGS: SETTINGS,
    ...(clear === undefined ? {} : { HANSA_MOD_CLEAR_DAILY: clear }), ...env }
  const files: Record<string, string> = { [SETTINGS]: desk(thresholds) }
  const calls = { compact: 0, refuse: '', skip: '', shrinks: true, reads: 0, envReads: 0, writes: 0, logs: [] as string[],
    clears: [] as { command: string, args?: string, at: number }[], clearFails: 0,
    during: null as null | (($) => Promise<unknown>), usage: null as null | (() => Promise<unknown>),
    env: null as null | ((name: string) => Promise<unknown>),
    lines: [] as (string | undefined)[], model: 'Opus 5.5', steps: [] as Record<string, unknown>[],
    unanswered: new Set<string>() } // the models a request on comes back with no response
  on('env.get', async ($, e) => { // as mock.env answers, with a moment for what comes while the mod waits for a variable
    calls.envReads += 1 // any variable: what the mod asks of its environment
    if (calls.env) await calls.env(e.name)
    return { value: typeof variables[e.name] === 'string' ? variables[e.name] : undefined }
  })
  on('fs.read', async ($, e) => {
    calls.reads += 1 // one each decision
    if (!(e.path in files)) throw new Error(`ENOENT: ${e.path}`)
    return { value: files[e.path] }
  })
  on('fs.write', async () => {
    calls.writes += 1
    return { value: undefined }
  })
  on('session.usage', async () => {
    if (calls.usage) await calls.usage() // what comes while the mod waits for the context's size
    return { value: { context: { tokens: tokens.value, window: 1_000_000 }, rateLimits: [] } }
  })
  on('session.compact', async () => {
    if (holding) throw new Error(`session.compact: ${HELD}`)
    calls.compact += 1
    if (calls.refuse) throw new Error(calls.refuse)
    if (calls.skip) return { skip: calls.skip }
    const before = tokens.value
    if (calls.shrinks) tokens.value = 60_000
    return { messages: [{ role: 'user', text: '(summary)', toolUses: [] }], tokensBefore: before, tokensAfter: tokens.value }
  })
  on('command.run', async ($, e) => {
    if (holding) throw new Error(`command.run: ${HELD}`)
    calls.clears.push({ command: e.command, args: e.args, at: clock.now() })
    if (calls.during) await calls.during($) // what comes while the clear has not returned
    if (calls.clearFails > 0) { // the next ones fail: the engine's command.run rejects
      calls.clearFails -= 1
      throw new Error('not now')
    }
    return { text: '' }
  })
  on('session.start', async ($, e) => ({ cwd: e.cwd }))
  on('turn.start', async ($, e) => ({ turnId: e.turnId }))
  on('classic.Stop', async () => ({}))
  on('turn.complete', async ($, e) => ({ text: e.answer }))
  on('ui.status', async ($, e) => {
    calls.lines.push(e.text)
    return { value: undefined }
  })
  on('session.model', async () => ({ value: calls.model }))
  on('turn.step', async function* ($, e) { // the request as it went out
    calls.steps.push(e)
    if (calls.unanswered.has(e.model)) {
      return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: null, usage: null }
    }
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: 'end_turn', usage: null }
  })
  on('ui.log', async ($, e) => {
    calls.logs.push(JSON.stringify(e))
    return { value: undefined }
  })
  const set = (x: Record<string, unknown>) => { files[SETTINGS] = desk(x) }
  return { clock, calls, files, set }
}

const done = (turnId: string, extra: Record<string, unknown> = {}) => ({
  answer: 'ok', durationMs: 1000, isAborted: false, turnId, reason: 'answer' as const, ...extra,
})
const stopped = (extra: Record<string, unknown> = {}) => ({
  stop_hook_active: false, background_tasks: [], session_crons: [], ...extra,
})

// A Stop, held until the mod's hook returns
async function held($, e: Record<string, unknown>) {
  holding += 1
  try {
    return await $.classic.Stop(e)
  } finally {
    holding -= 1
  }
}

// One turn of the main conversation that ends with an answer, its Stop listing what the test gives
async function turn($, id: string, stop: Record<string, unknown> = {}) {
  await $.turn.start({ text: 'work', turnId: id })
  await held($, stopped(stop))
  await $.turn.complete(done(id))
}

// -- idle: at or above idle_at, a minute with no new turn ----------------------------------------------------------

test('idle above the threshold: it compacts once, after a minute', async ($, on) => {
  const tokens = { value: 450_000 }
  const { clock, calls } = setup(on, tokens)
  await turn($, 't1')
  await clock.advance(59_000)
  expect(calls.compact).toBe(0)
  await clock.advance(2_000)
  expect(calls.compact).toBe(1)
  await clock.advance(5 * MIN)
  expect(calls.compact).toBe(1)
})

// The exact edges: at the threshold itself, and at 60 seconds to the millisecond

test('idle: at exactly 400,000 it compacts at exactly 60 seconds, not a millisecond before', async ($, on) => {
  const tokens = { value: 400_000 }
  const { clock, calls } = setup(on, tokens)
  await turn($, 't1')
  await clock.advance(59_999)
  expect(calls.compact).toBe(0)
  await clock.advance(1)
  expect(calls.compact).toBe(1)
})

test('idle: at 399,999 it does not compact at 60 seconds', async ($, on) => {
  const tokens = { value: 399_999 }
  const { clock, calls } = setup(on, tokens)
  await turn($, 't1')
  await clock.advance(120 * MIN)
  expect(calls.compact).toBe(0)
})

for (const shrinks of [true, false]) { // also when the compact leaves the context above the threshold
  test(`at 400,000 or more: it compacts at 60 seconds, and not again however long it stays idle${shrinks ? '' :
    ' (the compact left it above the threshold)'}`, async ($, on) => {
    const tokens = { value: 450_000 }
    const { clock, calls } = setup(on, tokens)
    calls.shrinks = shrinks
    await turn($, 't1')
    await clock.advance(61_000)
    expect(calls.compact).toBe(1)
    await clock.advance(120 * MIN)
    expect(calls.compact).toBe(1)
  })
}

test('the Stop may come after the turn ends: it compacts all the same', async ($, on) => {
  const tokens = { value: 450_000 }
  const { clock, calls } = setup(on, tokens)
  await $.turn.start({ text: 'work', turnId: 't1' })
  await $.turn.complete(done('t1'))
  await clock.advance(120_000)
  expect(calls.compact).toBe(0) // no Stop yet: whether background work waits is not known
  await held($, stopped())
  await clock.advance(59_000)
  expect(calls.compact).toBe(0) // idle from the Stop, the later of the two
  await clock.advance(2_000)
  expect(calls.compact).toBe(1)
})

test('below the threshold: no compact, however long', async ($, on) => {
  const tokens = { value: 150_000 }
  const { clock, calls } = setup(on, tokens)
  await turn($, 't1')
  await clock.advance(120 * MIN)
  expect(calls.compact).toBe(0)
})

test('a new turn cancels the idle\'s wait', async ($, on) => {
  const tokens = { value: 450_000 }
  const { clock, calls } = setup(on, tokens)
  await turn($, 't1')
  await clock.advance(MIN - 10_000)
  await $.turn.start({ text: 'hansa posted', turnId: 't2' })
  await clock.advance(5_000)
  await held($, stopped())
  await $.turn.complete(done('t2'))
  const reads = calls.reads
  await clock.advance(10_000) // when the first wait would have ended: no decision, no compact
  expect(calls.reads).toBe(reads)
  expect(calls.compact).toBe(0)
  await clock.advance(MIN - 20_000)
  expect(calls.compact).toBe(0) // counted afresh from that turn's end
  await clock.advance(11_000)
  expect(calls.compact).toBe(1)
})

// Every way back to idle decides afresh and cancels the wait first, so only the wait itself shows that a new turn
// cancelled it at once: the mod's handlers, given a $ whose waits say when they are cancelled
test('a new turn cancels the wait at once, as it starts', async () => {
  const handlers: Record<string, Function> = {}
  register((name: string, fn: Function) => {
    handlers[name] = fn
    return { catch: () => undefined }
  })
  const waits = { set: 0, cancelled: 0 } // not the Stop's own, to decide once its hook has returned (0 ms)
  const after = (ms: number) => ms ? ((waits.set += 1), { cancel: () => { waits.cancelled += 1 } }) : { cancel() {} }
  const $ = {
    clock: { now: async () => 1_000, after },
    env: { get: async () => SETTINGS },
    fs: { read: async () => desk({}) },
    session: { usage: async () => ({ context: { tokens: 450_000 } }), compact: async () => ({}) },
    ui: { log: async () => undefined },
  }
  const next = async (e: unknown) => e
  await handlers['turn.start']($, { text: 'work', turnId: 't1' }, next)
  await handlers['classic.Stop']($, stopped(), next)
  await handlers['turn.complete']($, done('t1'), next)
  expect(waits).toEqual({ set: 1, cancelled: 0 }) // waiting for the minute
  await handlers['turn.start']($, { text: 'hansa posted', turnId: 't2' }, next)
  expect(waits).toEqual({ set: 1, cancelled: 1 })
})

// -- thresholds: read at each decision -----------------------------------------------------------------------------

test('the idle threshold raised while it waits: decided again when the wait ends, no compact', async ($, on) => {
  const tokens = { value: 450_000 }
  const { clock, calls, set } = setup(on, tokens)
  await turn($, 't1')
  await clock.advance(30_000)
  set({ idle_at: 500_000 })
  await clock.advance(60 * MIN)
  expect(calls.compact).toBe(0)
})

test('changed between turns: the next turn decides by the new threshold', async ($, on) => {
  const tokens = { value: 300_000 }
  const { clock, calls, set } = setup(on, tokens)
  await turn($, 't1')
  await clock.advance(120 * MIN)
  expect(calls.compact).toBe(0)
  set({ idle_at: 250_000 })
  await turn($, 't2')
  await clock.advance(61_000)
  expect(calls.compact).toBe(1)
})

// The default, and a value out of the page's range or not a number, which is taken as the default: a wrong default
// either compacts where it must not or does not where it must
for (const [what, cc, tokens, notBefore, at] of [
  ['idle_at absent: 400,000', {}, 400_000, MIN - 1, MIN],
  ['idle_at absent: not 399,999', {}, 399_999, 120 * MIN, null],
  ['idle_at out of range (5)', { idle_at: 5 }, 300_000, 120 * MIN, null],
  ['idle_at not a number (\'250000\')', { idle_at: '250000' }, 300_000, 120 * MIN, null],
] as const) {
  test(`a threshold absent from the file, or out of the page's range, is its default: ${what}`, async ($, on) => {
    const value = { value: tokens }
    const { clock, calls, files } = setup(on, value)
    files[SETTINGS] = JSON.stringify({ version: 1, coordinator_compact: cc }) // nothing else in it
    await turn($, 't1')
    await clock.advance(notBefore)
    expect(calls.compact).toBe(0)
    if (at !== null) {
      await clock.advance(at - notBefore)
      expect(calls.compact).toBe(1)
    }
  })
}

test('a desk saved before these settings: the default', async ($, on) => {
  const tokens = { value: 400_000 } // at the idle default: it compacts at a minute
  const { clock, calls, files } = setup(on, tokens)
  files[SETTINGS] = JSON.stringify({ version: 1 })
  await turn($, 't1')
  await clock.advance(MIN - 1)
  expect(calls.compact).toBe(0)
  await clock.advance(1)
  expect(calls.compact).toBe(1)
})

test('a desk saved with the long idle\'s values, which hansa no longer has: they change nothing', async ($, on) => {
  const tokens = { value: 300_000 } // under idle_at, above what long_idle_at said
  const { clock, calls } = setup(on, tokens, { long_idle_at: 100_000, long_idle_min: 1 })
  await turn($, 't1')
  await clock.advance(120 * MIN)
  expect(calls.compact).toBe(0)
  tokens.value = 400_000
  await turn($, 't2')
  await clock.advance(MIN - 1)
  expect(calls.compact).toBe(0)
  await clock.advance(1)
  expect(calls.compact).toBe(1)
})

test('a settings file that cannot be read or parsed: no compact while idle, and nothing of it said', async ($, on) => {
  const tokens = { value: 450_000 }
  const { clock, calls, files } = setup(on, tokens)
  for (const text of ['root:x:0:0:root:/root:/bin/sh', '["sk-secret-1234"]', 'null', '"sk-secret-1234"']) {
    files[SETTINGS] = text
    await turn($, `t-${text}`)
    await clock.advance(60 * MIN)
  }
  delete files[SETTINGS]
  await turn($, 't2')
  await clock.advance(60 * MIN)
  expect(calls.compact).toBe(0)
  expect(calls.logs).toEqual([]) // nothing said of a file it could not read or parse: what is wrong may quote it
  // the desk's other settings are never repeated: only idle_at is used
  files[SETTINGS] = JSON.stringify({ providers: { x: { key: 'sk-secret-1234' } }, coordinator_compact: THRESHOLDS })
  await turn($, 't3')
  await clock.advance(61_000)
  expect(calls.compact).toBe(1)
  expect(calls.logs.join('\n')).not.toContain('sk-secret')
  expect(calls.logs.join('\n')).not.toContain('root:x')
  expect(calls.writes).toBe(0) // it writes no file of its own
})

// -- what idle means -----------------------------------------------------------------------------------------------

test('lowered while a turn runs, or with background work waiting: no compact', async ($, on) => {
  const tokens = { value: 300_000 }
  const { clock, calls, set } = setup(on, tokens)
  await $.turn.start({ text: 'work', turnId: 't1' })
  set({ idle_at: 250_000 })
  await clock.advance(3 * MIN)
  expect(calls.compact).toBe(0)
  await held($, stopped({ background_tasks: [{ id: 'b1', type: 'local_bash', status: 'running', description: 'x' }] }))
  await $.turn.complete(done('t1'))
  await clock.advance(60 * MIN)
  expect(calls.compact).toBe(0)
})

test('not while a turn runs: a subagent ending inside it counts for nothing', async ($, on) => {
  const tokens = { value: 450_000 }
  const { clock, calls } = setup(on, tokens)
  await $.turn.start({ text: 'work', turnId: 't1' })
  await $.turn.complete(done('sub1', { agentId: 'agent-1' }))
  await held($, stopped({ agent_id: 'agent-1' }))
  await clock.advance(2 * MIN)
  expect(calls.compact).toBe(0)
  await held($, stopped()) // the main conversation's Stop, then a subagent ends while its turn still runs
  await $.turn.complete(done('sub2', { agentId: 'agent-2' }))
  await clock.advance(60 * MIN)
  expect(calls.compact).toBe(0)
})

test('a subagent ending while the main conversation waits counts for nothing, even with work of its own', async ($, on) => {
  const tokens = { value: 450_000 }
  const { clock, calls } = setup(on, tokens)
  await turn($, 't1')
  await clock.advance(30_000) // idle, waiting for the minute
  await held($, stopped({ agent_id: 'agent-1',
    background_tasks: [{ id: 'b1', type: 'local_bash', status: 'running', description: 'x' }] }))
  await clock.advance(31_000)
  expect(calls.compact).toBe(1)
})

test('an interrupted or failed turn: no compact', async ($, on) => {
  const tokens = { value: 450_000 }
  const { clock, calls } = setup(on, tokens)
  await $.turn.start({ text: 'work', turnId: 't1' })
  await held($, stopped())
  await $.turn.complete(done('t1', { reason: 'aborted', isAborted: true }))
  await clock.advance(60 * MIN)
  await $.turn.start({ text: 'work', turnId: 't2' })
  await held($, stopped())
  await $.turn.complete(done('t2', { reason: 'error' }))
  await clock.advance(60 * MIN)
  expect(calls.compact).toBe(0)
})

test('background tasks or session crons waiting: no compact', async ($, on) => {
  const tokens = { value: 450_000 }
  const { clock, calls } = setup(on, tokens)
  await turn($, 't1', { background_tasks: [{ id: 'b1', type: 'local_bash', status: 'running', description: 'hansa wait' }] })
  await clock.advance(60 * MIN)
  expect(calls.compact).toBe(0)
  await turn($, 't2', { session_crons: [{ id: 'c1', schedule: '*/5 * * * *', recurring: true, prompt: 'look' }] })
  await clock.advance(60 * MIN)
  expect(calls.compact).toBe(0)
  await turn($, 't3')
  await clock.advance(61_000)
  expect(calls.compact).toBe(1)
})

// -- a compact skipped or refused ----------------------------------------------------------------------------------

for (const how of ['skipped', 'refused']) {
  test(`a compact ${how}: not asked for again until a new turn starts, whatever Stop comes between`, async ($, on) => {
    const tokens = { value: 450_000 }
    const { clock, calls } = setup(on, tokens)
    if (how === 'skipped') calls.skip = 'not now'
    else calls.refuse = 'a turn is running'
    await turn($, 't1')
    await clock.advance(61_000)
    expect(calls.compact).toBe(1)
    await held($, stopped()) // two Stops with no turn between them
    await clock.advance(61_000)
    await held($, stopped())
    await $.turn.complete(done('t1')) // and the turn's end again, with no new turn
    await clock.advance(60 * MIN) // however long it stays idle
    expect(calls.compact).toBe(1)
    calls.skip = ''
    calls.refuse = ''
    await turn($, 't2')
    await clock.advance(61_000)
    expect(calls.compact).toBe(2)
  })
}

// -- the daily clear: once in each window hansa hands over, idle for 5 minutes ------------------------------------

// A local time (the window is in local time): the day after 2026-09-27 (0 for that day) at hour h, minute m
const local = (day: number, h: number, m = 0) => new Date(2026, 8, 27 + day, h, m).getTime()
const STARTED = { cwd: '/desk', surface: 'terminal' as const, isInteractive: true }

// The session starts at `day h:m`, with window `clear`: the mod's state is made then
async function started($, on, clear: string | undefined, day: number, h: number, m = 0,
  tokens = { value: 150_000 }, thresholds: Record<string, unknown> = {}) {
  const s = setup(on, tokens, thresholds, { now: local(day, h, m), clear })
  await $.session.start(STARTED)
  return s
}

// Move the clock to `day h:m`
const until = (clock, day: number, h: number, m = 0) => clock.advance(local(day, h, m) - clock.now())

test('inside the window, idle for 5 minutes: it clears, as /clear with no argument', async ($, on) => {
  const { clock, calls } = await started($, on, '04-09', 0, 3)
  await until(clock, 0, 4, 10)
  await turn($, 't1')
  await clock.advance(5 * MIN - 1)
  expect(calls.clears).toEqual([])
  await clock.advance(1)
  expect(calls.clears.length).toBe(1)
  expect(calls.clears[0].command).toBe('clear')
  expect(calls.clears[0].args || '').toBe('') // nothing after the name
  expect(calls.clears[0].at).toBe(local(0, 4, 15))
})

test('once per window: no other clear in it, however long it stays idle or however many turns end', async ($, on) => {
  const { clock, calls } = await started($, on, '04-09', 0, 3)
  await until(clock, 0, 4, 10)
  await turn($, 't1')
  await until(clock, 0, 5)
  expect(calls.clears.length).toBe(1)
  await turn($, 't2')
  await until(clock, 0, 8, 59)
  expect(calls.clears.length).toBe(1)
  // the next day's window: still idle, so it clears as that window opens
  await until(clock, 1, 3, 59)
  expect(calls.clears.length).toBe(1)
  await until(clock, 1, 4)
  expect(calls.clears.length).toBe(2)
  expect(calls.clears[1].at).toBe(local(1, 4))
})

test('outside the window: no clear, whatever the idle; it waits for the window to open', async ($, on) => {
  const { clock, calls } = await started($, on, '04-09', 0, 9)
  await until(clock, 0, 10)
  await turn($, 't1')
  await until(clock, 1, 3, 59)
  expect(calls.clears).toEqual([])
  await until(clock, 1, 4)
  expect(calls.clears.map(c => c.at)).toEqual([local(1, 4)])
})

test('a window that ends before 5 minutes of idle: no clear in it', async ($, on) => {
  const { clock, calls } = await started($, on, '04-09', 0, 3)
  await until(clock, 0, 8, 57)
  await turn($, 't1')
  await until(clock, 0, 23)
  expect(calls.clears).toEqual([])
})

test('a window past midnight (22-03): opened the day before, it is the same window after midnight', async ($, on) => {
  const { clock, calls } = await started($, on, '22-03', 0, 21)
  await until(clock, 0, 21, 59)
  await $.turn.start({ text: 'a long turn', turnId: 't1' }) // runs over the window's opening and past midnight
  await until(clock, 1, 0, 10)
  await held($, stopped())
  await $.turn.complete(done('t1'))
  await until(clock, 1, 0, 15)
  expect(calls.clears.map(c => c.at)).toEqual([local(1, 0, 15)])
  await turn($, 't2')
  await until(clock, 1, 2, 59)
  expect(calls.clears.length).toBe(1) // the same window: cleared already
  await turn($, 't3')
  await until(clock, 1, 21, 59)
  expect(calls.clears.length).toBe(1) // outside, between 03:00 and 22:00
  await until(clock, 1, 22)
  expect(calls.clears.map(c => c.at)).toEqual([local(1, 0, 15), local(1, 22)])
  await turn($, 't4')
  await until(clock, 2, 1)
  expect(calls.clears.length).toBe(2)
})

test('a turn started within the 5 minutes: counted afresh from its end (hansa posted)', async ($, on) => {
  const { clock, calls } = await started($, on, '04-09', 0, 3)
  await until(clock, 0, 4, 10)
  await turn($, 't1')
  await clock.advance(4 * MIN)
  await $.turn.start({ text: 'hansa posted', turnId: 't2' })
  await clock.advance(30_000)
  await held($, stopped())
  await $.turn.complete(done('t2'))
  await clock.advance(5 * MIN - 1)
  expect(calls.clears).toEqual([])
  await clock.advance(1)
  expect(calls.clears.map(c => c.at)).toEqual([local(0, 4, 19) + 30_000])
})

test('not while a turn runs, nor after an interrupted one', async ($, on) => {
  const { clock, calls } = await started($, on, '04-09', 0, 3)
  await until(clock, 0, 4, 10)
  await $.turn.start({ text: 'work', turnId: 't1' })
  await until(clock, 0, 5)
  expect(calls.clears).toEqual([])
  await held($, stopped())
  await $.turn.complete(done('t1', { reason: 'aborted', isAborted: true }))
  await until(clock, 0, 6)
  expect(calls.clears).toEqual([])
})

for (const [what, stop] of [
  ['background tasks', { background_tasks: [{ id: 'b1', type: 'local_bash', status: 'running', description: 'hansa wait' }] }],
  ['session crons', { session_crons: [{ id: 'c1', schedule: '*/5 * * * *', recurring: true, prompt: 'look' }] }],
] as const) {
  test(`${what} in the last Stop: no clear until a Stop lists none`, async ($, on) => {
    const { clock, calls } = await started($, on, '04-09', 0, 3)
    await until(clock, 0, 4, 10)
    await turn($, 't1', stop)
    await until(clock, 0, 5, 10)
    expect(calls.clears).toEqual([])
    await turn($, 't2')
    await clock.advance(5 * MIN)
    expect(calls.clears.map(c => c.at)).toEqual([local(0, 5, 15)])
  })
}

test('a state made inside the window: no clear in that window; the next window clears', async ($, on) => {
  const { clock, calls } = await started($, on, '04-09', 0, 4, 30) // started, or the mod reloaded, at 04:30
  await turn($, 't1')
  await until(clock, 0, 8, 59)
  expect(calls.clears).toEqual([])
  await until(clock, 1, 4)
  expect(calls.clears.map(c => c.at)).toEqual([local(1, 4)])
})

test('a state made with no session.start (a reload): made at the first turn', async ($, on) => {
  const { clock, calls } = setup(on, { value: 150_000 }, {}, { now: local(0, 4, 30), clear: '04-09' })
  await turn($, 't1')
  await until(clock, 0, 8, 59)
  expect(calls.clears).toEqual([])
})

test('a state made mid-turn (a reload with no session.start nor turn.start): no clear in that window', async ($, on) => {
  const { clock, calls } = setup(on, { value: 150_000 }, {}, { now: local(0, 4, 30), clear: '04-09' })
  await held($, stopped()) // the first it hears of the session: the end of a turn it did not see start
  await $.turn.complete(done('t1'))
  await until(clock, 0, 8, 59)
  expect(calls.clears).toEqual([])
  await until(clock, 1, 4)
  expect(calls.clears.map(c => c.at)).toEqual([local(1, 4)])
})

test('a state made mid-turn after this window\'s clear: not a second clear in it', async ($, on) => {
  const { clock, calls } = setup(on, { value: 150_000 }, {}, { now: local(0, 6), clear: '04-09' })
  await held($, stopped())
  await $.turn.complete(done('t1'))
  await until(clock, 0, 8, 59)
  expect(calls.clears).toEqual([])
})

test('a state made at the very hour the window opens: made inside it, no clear in it', async ($, on) => {
  const { clock, calls } = await started($, on, '04-09', 0, 4)
  await turn($, 't1')
  await until(clock, 0, 8, 59)
  expect(calls.clears).toEqual([])
})

test('a state made mid-turn at the very hour the window opens: made inside it, no clear in it', async ($, on) => {
  const { clock, calls } = setup(on, { value: 150_000 }, {}, { now: local(0, 4), clear: '04-09' })
  await held($, stopped()) // the first it hears of the session, at 04:00 to the millisecond
  await $.turn.complete(done('t1'))
  await until(clock, 0, 8, 59)
  expect(calls.clears).toEqual([])
  await until(clock, 1, 4)
  expect(calls.clears.map(c => c.at)).toEqual([local(1, 4)])
})

// The clear held until the test lets it return. What the test does between `asked` and `release` comes while the
// clear has not returned, and the test looks at it from its own body, never from inside a hook of its own: the clock's
// advance and settle cannot wait for a hook of the test's that is waiting itself (the kit stops waiting for one once
// nothing moves for a moment), so what such a hook did may not have happened yet when the test looks
function holdClear(calls) {
  let ask = () => {}, release = () => {}
  const asked = new Promise<void>(r => { ask = r })
  const released = new Promise<void>(r => { release = r })
  calls.during = async () => {
    calls.during = null
    ask()
    await released
  }
  return { asked, release }
}

// Settle until what the test waits for is so: the thing itself, not a number of turns of the event loop
async function settled(clock, isSo: () => boolean) {
  for (let i = 0; i < 200 && !isSo(); i++) await clock.settle()
  expect(isSo()).toBe(true)
}

test('a Stop while the clear has not returned: nothing else is decided meanwhile', async ($, on) => {
  const tokens = { value: 450_000 }
  const { clock, calls } = await started($, on, '04-09', 0, 3, 0, tokens)
  await until(clock, 0, 4, 10)
  await turn($, 't1')
  const clear = holdClear(calls)
  await clock.advance(5 * MIN) // the clear's wait ends; the clear waits on Claude Code
  await clear.asked
  await held($, stopped()) // a Stop with nothing waiting, while the clear has not returned
  await clock.advance(10 * MIN) // the Stop's decision, and any wait it could set, all come due
  expect(calls.clears.length).toBe(1)
  expect(calls.compact).toBe(0) // the context is large and idle past the minute, but the clear has not returned
  clear.release()
  await settled(clock, () => calls.logs.some(l => l.includes('cleared the session')))
  await clock.advance(MIN - 1) // the context is still large: compaction counts from the clear's return
  expect(calls.compact).toBe(0)
  await clock.advance(1)
  expect(calls.compact).toBe(1)
})

test('a Stop while the clear has not returned: no decision starts, not even a read of the settings', async ($, on) => {
  const { clock, calls } = await started($, on, '04-09', 0, 3)
  await until(clock, 0, 4, 10)
  await turn($, 't1')
  const clear = holdClear(calls)
  await clock.advance(5 * MIN)
  await clear.asked
  const reads = calls.reads
  await held($, stopped())
  await clock.advance(10 * MIN) // the Stop's decision, once its hook has returned, and any wait it could set
  expect(calls.reads).toBe(reads)
  clear.release()
  await settled(clock, () => calls.reads > reads) // the decision once the clear has returned: it reads them
  expect(calls.reads).toBe(reads + 1)
})

test('a Stop while the clear has not returned: no decision starts, not even a read of the environment', async ($, on) => {
  const { clock, calls } = await started($, on, '04-09', 0, 3)
  await until(clock, 0, 4, 10)
  await turn($, 't1')
  const clear = holdClear(calls)
  await clock.advance(5 * MIN)
  await clear.asked
  const envReads = calls.envReads
  await held($, stopped())
  await clock.advance(10 * MIN) // the Stop's decision, once its hook has returned, and any wait it could set
  expect(calls.envReads).toBe(envReads)
  clear.release()
  await settled(clock, () => calls.envReads > envReads) // the decision once the clear has returned: it reads them
})

test('a decision under way when the clear starts: it decides nothing once it sees the clear', async ($, on) => {
  const tokens = { value: 450_000 }
  const { clock, calls } = await started($, on, '04-09', 0, 3, 0, tokens)
  await until(clock, 0, 4, 10)
  await turn($, 't1')
  const clear = holdClear(calls)
  let again: Promise<unknown> = Promise.resolve()
  calls.usage = async () => { // the decision at 5 minutes asks the context's size; meanwhile another decides and clears
    calls.usage = null
    again = $.turn.complete(done('t1')) // the turn's end again (a Stop's decision may not run a command)
    await clear.asked
  }
  await clock.advance(5 * MIN)
  await clear.asked // the clear has not returned when the first decision goes on
  await clock.settle()
  expect(calls.clears.length).toBe(1)
  expect(calls.compact).toBe(0) // the context is large and idle past the minute, but a clear is under way
  clear.release()
  await again
  expect(calls.compact).toBe(0)
  await clock.advance(MIN) // compaction counts from the clear
  expect(calls.compact).toBe(1)
})

test('a decision under way, not yet at the settings, when another starts the clear: it reads them no more', async ($, on) => {
  const tokens = { value: 450_000 }
  const { clock, calls } = await started($, on, '04-09', 0, 3, 0, tokens)
  await until(clock, 0, 4, 10)
  await turn($, 't1')
  const clear = holdClear(calls)
  let again: Promise<unknown> = Promise.resolve()
  let readsAtClear = -1, goOn = () => {}
  const wentOn = new Promise<void>(r => { goOn = r })
  calls.env = async (name) => { // the decision at 5 minutes asks for the window; meanwhile another decides and clears
    if (name !== 'HANSA_MOD_CLEAR_DAILY') return
    calls.env = null
    again = $.turn.complete(done('t1'))
    await clear.asked
    readsAtClear = calls.reads // the other's read, before its clear
    goOn()
  }
  await clock.advance(5 * MIN)
  await clear.asked
  await wentOn
  await clock.settle() // the first decision goes on, the clear still not returned
  expect(calls.clears.length).toBe(1)
  expect(calls.reads).toBe(readsAtClear)
  clear.release()
  await again
  await clock.advance(MIN) // compaction counts from the clear
  expect(calls.compact).toBe(1)
})

for (const clear of [undefined, '', '9am', '04-04', '25-03']) {
  test(`no window handed over, or one that is not a window (${clear}): never a clear`, async ($, on) => {
    const { clock, calls } = await started($, on, clear, 0, 0)
    await turn($, 't1')
    await until(clock, 1, 23)
    expect(calls.clears).toEqual([])
  })
}

test('a clear that fails: not tried again until another turn starts; then it is', async ($, on) => {
  const { clock, calls } = await started($, on, '04-09', 0, 3)
  calls.clearFails = 1 // only the first: one tried again at once would clear
  await until(clock, 0, 4, 10)
  await turn($, 't1')
  await until(clock, 0, 5)
  expect(calls.clears.length).toBe(1)
  await turn($, 't2')
  await clock.advance(5 * MIN)
  expect(calls.clears.length).toBe(2)
  expect(calls.logs[0]).toContain('hansa: daily clear not run:')
})

// -- idle compaction and the daily clear ----------------------------------------------------------------------------

test('inside the window, idle compaction waits for the clear; after it, compaction is as before', async ($, on) => {
  const tokens = { value: 450_000 }
  const { clock, calls } = await started($, on, '04-09', 0, 3, 0, tokens)
  await until(clock, 0, 4, 10)
  await turn($, 't1')
  await clock.advance(5 * MIN - 1)
  expect(calls.compact).toBe(0) // past the idle minute: it waits for the clear
  await clock.advance(1)
  expect(calls.clears.length).toBe(1)
  expect(calls.compact).toBe(0)
  await clock.advance(MIN - 1) // the context is still large: the idle rule counts from the clear
  expect(calls.compact).toBe(0)
  await clock.advance(1)
  expect(calls.compact).toBe(1)
})

test('outside the window, idle compaction is as before', async ($, on) => {
  const tokens = { value: 450_000 }
  const { clock, calls } = await started($, on, '04-09', 0, 9, 0, tokens)
  await until(clock, 0, 10)
  await turn($, 't1')
  await clock.advance(MIN)
  expect(calls.compact).toBe(1)
  expect(calls.clears).toEqual([])
})

test('a compact before the window does not keep it from clearing when the window opens', async ($, on) => {
  const tokens = { value: 450_000 }
  const { clock, calls } = await started($, on, '04-09', 0, 2, 0, tokens)
  await until(clock, 0, 3, 30)
  await turn($, 't1')
  await until(clock, 0, 3, 31)
  expect(calls.compact).toBe(1)
  await until(clock, 0, 4)
  expect(calls.clears.map(c => c.at)).toEqual([local(0, 4)])
})

test('a window it does not clear in (its state made there): compaction is as before', async ($, on) => {
  const tokens = { value: 450_000 }
  const { clock, calls } = await started($, on, '04-09', 0, 4, 30, tokens)
  await turn($, 't1')
  await clock.advance(MIN)
  expect(calls.compact).toBe(1)
  expect(calls.clears).toEqual([])
})

test('the window ends before the clear: compaction is as before from its end', async ($, on) => {
  const tokens = { value: 450_000 }
  const { clock, calls } = await started($, on, '04-09', 0, 3, 0, tokens)
  await until(clock, 0, 8, 57)
  await turn($, 't1')
  await until(clock, 0, 8, 59)
  expect(calls.compact).toBe(0)
  await until(clock, 0, 9)
  expect(calls.compact).toBe(1)
  expect(calls.clears).toEqual([])
})

// -- after a Stop: decided once its hook has returned ---------------------------------------------------------------

// A decision that fails leaves no wait: a second Stop with no new turn is then the first to decide again
const failsOnce = (calls) => {
  calls.usage = async () => {
    calls.usage = null
    throw new Error('not now')
  }
}

test('a second Stop with no new turn, 5 idle minutes on inside the window: the clear runs once it has returned', async ($, on) => {
  const { clock, calls } = await started($, on, '04-09', 0, 3)
  await until(clock, 0, 4, 10)
  failsOnce(calls)
  await turn($, 't1')
  await until(clock, 0, 4, 16)
  expect(calls.clears).toEqual([])
  await held($, stopped())
  expect(calls.clears).toEqual([]) // not under the hook
  await clock.settle()
  expect(calls.clears.map(c => c.at)).toEqual([local(0, 4, 16)])
})

test('a second Stop with no new turn, a minute on above idle_at: the compact runs once it has returned', async ($, on) => {
  const tokens = { value: 450_000 }
  const { clock, calls } = setup(on, tokens)
  failsOnce(calls)
  await turn($, 't1')
  await clock.advance(61_000)
  expect(calls.compact).toBe(0)
  await held($, stopped())
  expect(calls.compact).toBe(0) // not under the hook
  await clock.settle()
  expect(calls.compact).toBe(1)
})

// -- the status line: one line from the summary hansa serve writes, every 15 seconds and when a turn ends ------------

const SUMMARY = '/desk/statusline.json'
const NOW = 1_760_000_000_000
// What hansa hands over for the line (plugin.py: line_env): the start's effort, the desk's name, the alert language
const LINE_ENV = { HANSA_MOD_SUMMARY: SUMMARY, HANSA_MOD_DESK: 'shop/desk', HANSA_MOD_LANGUAGE: 'en',
  HANSA_MOD_EFFORT: 'max' }
// A quiet desk, as hansa serve writes it (plugin.py: summary)
const QUIET = { desk: 'shop/desk', language: 'en', page: 'http://127.0.0.1:8765/', paused: false, disk_low: false,
  memory_low: false, api_errors_since: null, push_failed: [], no_channel: false, releases: 0, todos: 0, running: 0,
  queued: 0, review: 0, failed_24h: 0, usd_24h: 3.4 }

// A session with the line: the summary written at `written` (ms; null: none), as the test gives it. The line is read
// again every 15 seconds of the test's clock, and each time costs real milliseconds, more on a busy machine: 2 hours
// are 480 of them, which can pass the kit's limit of 5 real seconds for a test. So a test with the line moves the
// clock by minutes; one that needs hours uses setup, with no line
async function lined($, on, summary: Record<string, unknown> | null, { env = {} as Record<string, string>,
  written = undefined as number | undefined, tokens = { value: 150_000 }, clear = undefined as string | undefined,
  now = NOW } = {}) {
  const s = setup(on, tokens, {}, { now, clear, env: { ...LINE_ENV, ...env } })
  const write = (x: Record<string, unknown> | null, at = s.clock.now()) => {
    if (x === null) delete s.files[SUMMARY]
    else s.files[SUMMARY] = JSON.stringify({ at: at / 1000, ...QUIET, ...x })
  }
  write(summary, written ?? now)
  await $.session.start(STARTED)
  const last = () => s.calls.lines[s.calls.lines.length - 1]
  return { ...s, write, last }
}

test('a quiet desk: its name, the model and effort, idle, the 24 hours\' cost and the page\'s address', async ($, on) => {
  const { last } = await lined($, on, {})
  expect(last()).toBe('hansa shop/desk · Opus 5.5 max · idle · 24 h $3 · page http://127.0.0.1:8765/')
})

test('in Chinese: what waits for the principal, then the work, the cost and the page', async ($, on) => {
  const { last } = await lined($, on, { desk: '网店台子', language: 'zh', releases: 1, todos: 2, running: 2, queued: 1,
    review: 1, usd_24h: 38.2 })
  expect(last()).toBe('hansa 网店台子 · Opus 5.5 max · 等你：发布 1、待办 2 · 进行 2 · 排队 1 · 待审 1 · 24 小时 $38 · '
    + '网页 http://127.0.0.1:8765/')
})

test('the order: what is wrong, what waits for the principal, the work, the cost, the page', async ($, on) => {
  const since = new Date(2026, 10, 7, 14, 5).getTime()
  const { last } = await lined($, on, { paused: true, disk_low: true, memory_low: true, api_errors_since: since / 1000,
    push_failed: ['bark'], no_channel: true, releases: 2, todos: 1, running: 1, queued: 3, review: 2, failed_24h: 1 })
  expect(last()).toBe('hansa shop/desk · Opus 5.5 max · dispatch paused · disk under its floor · '
    + 'memory under its floor · API errors since 14:05 · push failed: bark · no alert channel · '
    + 'waiting for you: releases 2, to-dos 1 · running 1 · queued 3 · review 2 · failed 1 in 24 h · 24 h $3 · '
    + 'page http://127.0.0.1:8765/')
})

test('each item only when it is not zero; idle only with nothing running or queued', async ($, on) => {
  const { last, write, clock } = await lined($, on, { todos: 1, review: 1 })
  expect(last()).toBe('hansa shop/desk · Opus 5.5 max · waiting for you: to-dos 1 · idle · review 1 · 24 h $3 · '
    + 'page http://127.0.0.1:8765/')
  write({ queued: 1 })
  await clock.advance(15_000)
  expect(last()).toBe('hansa shop/desk · Opus 5.5 max · queued 1 · 24 h $3 · page http://127.0.0.1:8765/')
})

test('a release, its check after the push or a lane try at work with no task: not idle, and what runs', async ($, on) => {
  const { last, write, clock } = await lined($, on, { at_work: [{ kind: 'release', id: 1, lane: 'a' }] })
  expect(last()).not.toContain('idle')
  expect(last()).toContain('release #1 running')
  write({ at_work: [{ kind: 'watch', id: 1, lane: 'a' }] })
  await clock.advance(15_000)
  expect(last()).not.toContain('idle')
  expect(last()).toContain('release #1: check running')
  write({ at_work: [{ kind: 'try', id: null, lane: 'a' }] })
  await clock.advance(15_000)
  expect(last()).not.toContain('idle')
  expect(last()).toContain('lane a: try running')
  write({ at_work: [] }) // none of these and no task: idle, as before
  await clock.advance(15_000)
  expect(last()).toContain('idle')
})

test('tasks running too: their part as before, and what else runs beside it', async ($, on) => {
  const { last, write, clock } = await lined($, on, { running: 2, at_work: [{ kind: 'release', id: 4, lane: 'a' }] })
  expect(last()).toContain('running 2')
  expect(last()).toContain('release #4 running')
  expect(last()).not.toContain('idle')
  write({ running: 1, at_work: [{ kind: 'release', id: 4, lane: 'a' }, { kind: 'watch', id: 3, lane: 'a' },
    { kind: 'try', id: null, lane: 'b' }] })
  await clock.advance(15_000)
  expect(last()).toContain('running 1')
  expect(last()).toContain('+1 more')
})

test('at work, in Chinese; what is not one of its kinds is left out', async ($, on) => {
  const { last } = await lined($, on, { language: 'zh', at_work: [{ kind: 'watch', id: 2, lane: 'a' },
    { kind: 'release', id: 'x' }, { kind: 'shell', id: 3 }, { kind: 'try', lane: '\u001b[2J' }, 'release'] })
  expect(last()).not.toContain('空闲')
  expect(last()).toContain('#2')
  expect(last()).toContain('发布监测')
  expect(last()).toContain('进行中')
  expect(last()).not.toContain('\u001b')
  expect(last()).not.toContain('shell')
})

test('the page\'s address never carries its key, whatever the summary holds', async ($, on) => {
  const { last, write, clock } = await lined($, on, { page: 'http://127.0.0.1:8765/?t=secret-token' })
  expect(last()).not.toContain('secret-token')
  expect(last()).not.toContain('?t=')
  write({ page: 'http://127.0.0.1:8765/#t=secret-token' })
  await clock.advance(15_000)
  expect(last()).not.toContain('secret-token')
  expect(last()).toBe('hansa shop/desk · Opus 5.5 max · idle · 24 h $3')
})

test('read again every 15 seconds, and when a turn ends', async ($, on) => {
  const { last, write, clock, calls } = await lined($, on, {})
  write({ running: 1 })
  await clock.advance(14_000)
  expect(last()).toContain('idle')
  await clock.advance(1_000)
  expect(last()).toContain('running 1')
  write({ running: 2 })
  const shown = calls.lines.length
  await turn($, 't1')
  expect(calls.lines.length).toBeGreaterThan(shown)
  expect(last()).toContain('running 2')
})

test('/model changed during the session: the new model after the next refresh', async ($, on) => {
  const { last, clock, calls } = await lined($, on, {})
  expect(last()).toContain('· Opus 5.5 max ·')
  calls.model = 'Sonnet 5.5'
  await clock.advance(15_000)
  expect(last()).toContain('· Sonnet 5.5 max ·')
})

test('the effort: the start\'s before the first request, then the latest request\'s, passed on unchanged', async ($, on) => {
  const { last, clock, calls } = await lined($, on, {})
  expect(last()).toContain('Opus 5.5 max ·')
  const step = $.turn.step({ turnId: 't1', index: 0, model: 'claude-opus-5-5', effort: 'high', messageCount: 1 })
  for await (const _ of step) { /* the response */ }
  await step.result
  expect(calls.steps.map(e => e.effort)).toEqual(['high']) // unchanged on its way down
  await clock.advance(15_000)
  expect(last()).toContain('Opus 5.5 high ·')
  const sub = $.turn.step({ turnId: 't1', index: 1, model: 'haiku', effort: 'low', messageCount: 1, agentId: 'a1' })
  for await (const _ of sub) { /* a subagent's request: not the session's */ }
  await clock.advance(15_000)
  expect(last()).toContain('Opus 5.5 high ·')
})

test('the effort a Stop carries is the turn\'s', async ($, on) => {
  const { last } = await lined($, on, {})
  await $.turn.start({ text: 'work', turnId: 't1' })
  await held($, stopped({ effort: { level: 'xhigh' } }))
  await $.turn.complete(done('t1'))
  expect(last()).toContain('Opus 5.5 xhigh ·')
})

test('no effort from the start and no request yet: none', async ($, on) => {
  const { last } = await lined($, on, {}, { env: { HANSA_MOD_EFFORT: '' } })
  expect(last()).toBe('hansa shop/desk · Opus 5.5 · idle · 24 h $3 · page http://127.0.0.1:8765/')
})

test('hansa serve stopped: once the summary is older than two minutes, not running, with the minutes', async ($, on) => {
  const { last, clock } = await lined($, on, {})
  await clock.advance(2 * MIN)
  expect(last()).toContain('idle') // two minutes old, not older
  await clock.advance(15_000)
  expect(last()).toBe('hansa shop/desk · Opus 5.5 max · hansa serve not running (no update for 2 min)')
  await clock.advance(3 * MIN)
  expect(last()).toBe('hansa shop/desk · Opus 5.5 max · hansa serve not running (no update for 5 min)')
})

test('stopped, in Chinese', async ($, on) => {
  const { last } = await lined($, on, { desk: '网店台子', language: 'zh' }, { written: NOW - 5 * MIN - 1 })
  expect(last()).toBe('hansa 网店台子 · Opus 5.5 max · 后台没在跑（5 分钟没更新）')
})

test('no summary, or one that is not one: not running, in the language hansa handed over', async ($, on) => {
  const { last, files, clock } = await lined($, on, null, { env: { HANSA_MOD_LANGUAGE: 'zh' } })
  expect(last()).toBe('hansa shop/desk · Opus 5.5 max · 后台没在跑（还没有记录）')
  for (const text of ['not json', '[]', '{"desk": "x"}']) {
    files[SUMMARY] = text
    await clock.advance(15_000)
    expect(last()).toBe('hansa shop/desk · Opus 5.5 max · 后台没在跑（还没有记录）')
  }
})

test('the language follows the alert language the summary gives', async ($, on) => {
  const { last, write, clock } = await lined($, on, { language: 'zh' })
  expect(last()).toBe('hansa shop/desk · Opus 5.5 max · 空闲 · 24 小时 $3 · 网页 http://127.0.0.1:8765/')
  write({ language: 'en' })
  await clock.advance(15_000)
  expect(last()).toBe('hansa shop/desk · Opus 5.5 max · idle · 24 h $3 · page http://127.0.0.1:8765/')
})

test('what the summary may hold beyond its fields is never shown', async ($, on) => {
  const { calls } = await lined($, on, { code: '123456', key: 'sk-secret-1234', title: 'fix the login',
    desk: 'shop/desk\u001b[2J', push_failed: ['bark\nhttps://api.day.app/KEY'] })
  const shown = calls.lines.join('\n')
  for (const x of ['123456', 'sk-secret', 'fix the login', 'api.day.app', '\u001b', '\n']) expect(shown).not.toContain(x)
})

test('a session hansa coordinator started: the line, and idle compaction and the daily clear as before', async ($, on) => {
  const tokens = { value: 450_000 }
  const { clock, calls, last } = await lined($, on, {}, { tokens, clear: '04-09', now: local(0, 3, 59) })
  expect(last()).toContain('idle')
  await until(clock, 0, 4, 1) // in the window, which opened after the session started
  await turn($, 't1')
  await clock.advance(5 * MIN)
  expect(calls.clears.length).toBe(1)
  await clock.advance(MIN)
  expect(calls.compact).toBe(1)
})

// What hansa notify-launch hands the mod (cli.py: cmd_notify_launch): the line's, the settings file, and the switch
const LAUNCHED = { HANSA_MOD_LINE_ONLY: '1' }

test('a session the launcher started: the line, and idle compaction at idle_at, but no daily clear', async ($, on) => {
  const tokens = { value: 400_000 } // idle_at itself
  // a window in its environment all the same, and what the page held at the start (which the launcher hands over
  // for the page's model and effort): the launcher's session never clears
  const { clock, calls, last } = await lined($, on, {}, { tokens, clear: '04-09', now: local(0, 3, 59),
    env: { ...LAUNCHED, ...BEGAN } })
  expect(last()).toContain('idle')
  await until(clock, 0, 4, 1) // in the window, which opened after the session started
  await turn($, 't1')
  // The coordinator's session waits for its clear here, inside the window (the test above): this one compacts at a
  // minute idle, as one with no window does
  await clock.advance(MIN - 1)
  expect(calls.compact).toBe(0)
  await clock.advance(1)
  expect(calls.compact).toBe(1)
  expect(calls.logs.join('\n')).toContain('compacted while idle')
  await clock.advance(10 * MIN) // past the 5 minutes a clear would take; an hour and more: the next test
  expect(calls.clears).toEqual([])
  expect(calls.compact).toBe(1)
  expect(last()).toContain('hansa shop/desk') // still shown (the summary, from 03:59, is stale by now)
})

test('a session the launcher started: below idle_at it does not compact, nor clear, however long idle', async ($, on) => {
  const tokens = { value: 399_999 }
  // hours on the clock, so no line (see lined); the tests before and after this one have it
  const { clock, calls } = setup(on, tokens, {}, { now: local(0, 3), clear: '04-09', env: { ...LAUNCHED, ...BEGAN } })
  await $.session.start(STARTED)
  await until(clock, 0, 4, 10)
  await turn($, 't1')
  await clock.advance(120 * MIN)
  expect(calls.compact).toBe(0)
  expect(calls.clears).toEqual([])
  tokens.value = 400_000 // the next turn brings it to idle_at: then it does
  await turn($, 't2')
  await clock.advance(MIN)
  expect(calls.compact).toBe(1)
  await clock.advance(60 * MIN) // and after the compact: once, and no clear
  expect(calls.compact).toBe(1)
  expect(calls.clears).toEqual([])
})

test('a session the launcher started, with the line: at 399,999 a minute idle does not compact, nor clear', async ($, on) => {
  const tokens = { value: 399_999 }
  // all that hansa up's launcher hands over: the summary's path too, and no window
  const { clock, calls, last } = await lined($, on, {}, { tokens,
    env: { ...LAUNCHED, ...BEGAN, HANSA_MOD_HOME: '/Users/x' } })
  expect(last()).toContain('idle') // the line is on
  await turn($, 't1')
  await clock.advance(MIN + 5_000)
  expect(calls.compact).toBe(0)
  expect(calls.clears).toEqual([])
})

// Old already when the session starts, so the clock need not run for hours with the line on (see lined)
for (const hours of [1, 5]) {
  test(`a session the launcher started, the summary ${hours} h old: the line still shows the desk, and that it is old`, async ($, on) => {
    const { last } = await lined($, on, {}, { written: NOW - hours * 60 * MIN - 1, env: { ...LAUNCHED, ...BEGAN } })
    expect(last()).toBe(`hansa shop/desk · Opus 5.5 max · hansa serve not running (no update for ${hours * 60} min)`)
  })
}

test('a session the launcher started reads idle_at from the desk\'s settings file at each decision', async ($, on) => {
  const tokens = { value: 450_000 }
  const { clock, calls, set } = await lined($, on, {}, { tokens, env: LAUNCHED })
  set({ idle_at: 500_000 }) // the principal raised it on the page
  await turn($, 't1')
  await clock.advance(10 * MIN)
  expect(calls.compact).toBe(0)
  set({ idle_at: 450_000 })
  await turn($, 't2')
  await clock.advance(MIN)
  expect(calls.compact).toBe(1)
})

test('no summary handed over (hansa serve has written none yet): no line, and nothing else changes', async ($, on) => {
  const tokens = { value: 450_000 }
  const { clock, calls } = setup(on, tokens)
  await $.session.start(STARTED)
  await turn($, 't1')
  await clock.advance(61_000)
  expect(calls.lines).toEqual([])
  expect(calls.compact).toBe(1)
})

// -- the coordinator's model and effort: the page's, sent on the main loop's requests from the next turn ------------

// What hansa coordinator hands the mod of what the session started with, and of what the page held then (plugin.py:
// started_env, line_env): here a start with no words of the person's, so both are the same
const PAGE_AT_START = { HANSA_MOD_PAGE_PROVIDER: 'claude', HANSA_MOD_PAGE_MODEL: 'opus', HANSA_MOD_PAGE_EFFORT: 'max' }
const BEGAN = { HANSA_MOD_PROVIDER: 'claude', HANSA_MOD_MODEL: 'opus', HANSA_MOD_EFFORT: 'max', ...PAGE_AT_START }
// Not handed over: an older hansa's start
const NONE = undefined as unknown as string
// The providers as the page saves them: the subscription the session started on, another on the same login, one on
// another login, and an API endpoint
const PROVIDERS = {
  claude: { kind: 'subscription', model: 'opus', effort: '', config_dir: '' },
  'claude-sonnet': { kind: 'subscription', model: 'sonnet', effort: '', config_dir: '' },
  work: { kind: 'subscription', model: 'opus', effort: '', config_dir: '/Users/x/.claude-work' },
  zhipu: { kind: 'compatible', model: 'glm-5', effort: '', base_url: 'https://open.example.com/api/anthropic' },
  sonnet2: { connection: 'claude', model: 'sonnet' }, // the same login, through its connection
}

// The desk's settings file as the page saves it, with the coordinator's section as given
const page = (coordinator: Record<string, unknown>, extra: Record<string, unknown> = {}) => JSON.stringify({
  version: 1, concurrency: 2, coordinator, coordinator_compact: THRESHOLDS, providers: PROVIDERS, ...extra })

// A session started on claude, opus, max, with the page's coordinator section as given
function began(on, coordinator: Record<string, unknown> | null, env: Record<string, string> = {}) {
  const s = setup(on, { value: 150_000 }, {}, { env: { ...BEGAN, ...env } })
  const write = (co: Record<string, unknown> | null, extra: Record<string, unknown> = {}) => {
    if (co === null) delete s.files[SETTINGS]
    else s.files[SETTINGS] = page(co, extra)
  }
  write(coordinator)
  return { ...s, write }
}

// One model request of the main loop (a subagent's with agentId), as the engine makes it: the model it resolved and
// the effort in force; read to its end
async function request($, turnId: string, index: number, extra: Record<string, unknown> = {}) {
  const s = $.turn.step({ turnId, index, model: 'claude-opus-5-5', effort: 'max', messageCount: 1 + index, ...extra })
  for (;;) { // the response, then what it returns
    const x = await s.next()
    if (x.done) return x.value
  }
}

// What went out: the model and effort of each request, as the engine beneath received it
const out = calls => calls.steps.map(e => [e.model, e.effort])

const AS_MADE = ['claude-opus-5-5', 'max']

test('the page as the session started: each request goes out as the engine made it', async ($, on) => {
  const { calls } = began(on, { provider: 'claude', model: 'opus', effort: 'max' })
  await $.turn.start({ text: 'work', turnId: 't1' })
  await request($, 't1', 0)
  await request($, 't1', 1, { model: 'claude-sonnet-5-5', effort: 'low' }) // the person's /model and /effort
  await request($, 't1', 2, { model: 'claude-sonnet-4-5', effort: undefined }) // the engine's fallback, no effort
  expect(out(calls)).toEqual([AS_MADE, ['claude-sonnet-5-5', 'low'], ['claude-sonnet-4-5', undefined]])
  expect(calls.steps[0]).toEqual({ turnId: 't1', index: 0, model: 'claude-opus-5-5', effort: 'max', messageCount: 1 })
  expect(calls.logs).toEqual([])
})

test('a blank model on the page: the provider\'s, which the session started with: nothing sent', async ($, on) => {
  const { calls } = began(on, { provider: 'claude', model: '', effort: 'max' })
  await $.turn.start({ text: 'work', turnId: 't1' })
  await request($, 't1', 0)
  expect(out(calls)).toEqual([AS_MADE])
})

test('another effort on the page: it goes out on every request of the main loop, the model as made', async ($, on) => {
  const { calls } = began(on, { provider: 'claude', model: 'opus', effort: 'high' })
  await $.turn.start({ text: 'work', turnId: 't1' })
  await request($, 't1', 0)
  await request($, 't1', 1, { effort: 'low' })
  await request($, 't1', 2, { effort: undefined }) // none in force: the page's all the same
  expect(out(calls)).toEqual([['claude-opus-5-5', 'high'], ['claude-opus-5-5', 'high'], ['claude-opus-5-5', 'high']])
})

test('the effort blank on the page, set at the start: nothing sent, it waits for the next start', async ($, on) => {
  const { calls } = began(on, { provider: 'claude', model: 'opus', effort: '' })
  await $.turn.start({ text: 'work', turnId: 't1' })
  await request($, 't1', 0)
  await request($, 't1', 1, { effort: 'low' })
  expect(out(calls)).toEqual([AS_MADE, ['claude-opus-5-5', 'low']])
})

test('started with no effort, one set on the page since: it goes out', async ($, on) => {
  const { calls } = began(on, { provider: 'claude', model: 'opus', effort: 'xhigh' },
    { HANSA_MOD_EFFORT: '', HANSA_MOD_PAGE_EFFORT: '' })
  await $.turn.start({ text: 'work', turnId: 't1' })
  await request($, 't1', 0, { effort: undefined })
  expect(out(calls)).toEqual([['claude-opus-5-5', 'xhigh']])
})

test('another model on the page, the provider the same: it goes out, the effort as made', async ($, on) => {
  const { calls } = began(on, { provider: 'claude', model: 'sonnet', effort: 'max' })
  await $.turn.start({ text: 'work', turnId: 't1' })
  await request($, 't1', 0)
  await request($, 't1', 1, { effort: 'low' })
  expect(out(calls)).toEqual([['sonnet', 'max'], ['sonnet', 'low']])
})

test('another model and effort on the page: both go out', async ($, on) => {
  const { calls } = began(on, { provider: 'claude', model: 'claude-sonnet-5-5[1m]', effort: 'medium' })
  await $.turn.start({ text: 'work', turnId: 't1' })
  await request($, 't1', 0)
  expect(out(calls)).toEqual([['claude-sonnet-5-5[1m]', 'medium']])
})

test('another provider on the page: no model goes out, whatever its model; the effort does', async ($, on) => {
  const { calls, write } = began(on, { provider: 'zhipu', model: '', effort: 'max' })
  await $.turn.start({ text: 'work', turnId: 't1' })
  await request($, 't1', 0)
  write({ provider: 'work', model: 'sonnet', effort: 'high' }) // a subscription on another login
  await $.turn.start({ text: 'work', turnId: 't2' })
  await request($, 't2', 0)
  expect(out(calls)).toEqual([AS_MADE, ['claude-opus-5-5', 'high']])
})

test('another subscription on the same login: only the model differs, so it goes out', async ($, on) => {
  const { calls, write } = began(on, { provider: 'claude-sonnet', model: '', effort: 'max' })
  await $.turn.start({ text: 'work', turnId: 't1' })
  await request($, 't1', 0)
  write({ provider: 'sonnet2', model: 'haiku', effort: 'max' }) // the same login through its connection, its own model
  await $.turn.start({ text: 'work', turnId: 't2' })
  await request($, 't2', 0)
  write({ provider: 'claude-sonnet', model: 'opus', effort: 'max' }) // another provider than at the start: its model
  await $.turn.start({ text: 'work', turnId: 't3' })
  await request($, 't3', 0)
  write({ provider: 'claude', model: '', effort: 'max' }) // back to what the page held at the start
  await $.turn.start({ text: 'work', turnId: 't4' })
  await request($, 't4', 0)
  expect(out(calls)).toEqual([['sonnet', 'max'], ['haiku', 'max'], ['opus', 'max'], AS_MADE])
})

test('the session\'s login written in other words is the same login, by hansa\'s rule; another folder is not', async ($, on) => {
  // the session started on claude (config_dir '', the default login: ~/.claude, in the home hansa hands over)
  const { calls, write } = began(on, { provider: 'claude', model: '', effort: 'max' }, { HANSA_MOD_HOME: '/Users/x' })
  const providers = {
    ...PROVIDERS, // as hand-written: the page saves only a full path
    tilde: { kind: 'subscription', model: 'opus', config_dir: '~/.claude' },
    full: { kind: 'subscription', model: 'opus', config_dir: '/Users/x/.claude' },
    slash: { kind: 'subscription', model: 'opus', config_dir: '/Users/x/.claude/' },
    dots: { kind: 'subscription', model: 'opus', config_dir: '/Users/x//work/../.claude/.' },
    beside: { kind: 'subscription', model: 'opus', config_dir: '/Users/x/.claude-b' },
    above: { kind: 'subscription', model: 'opus', config_dir: '/Users/.claude' },
  }
  const sent: Record<string, unknown> = {}
  for (const [i, name] of ['tilde', 'full', 'slash', 'dots', 'beside', 'above'].entries()) {
    write({ provider: name, model: `m${i}`, effort: 'high' }, { providers })
    await $.turn.start({ text: 'work', turnId: `t${i}` })
    await request($, `t${i}`, 0)
    sent[name] = out(calls)[i]
  }
  expect(sent).toEqual({ tilde: ['m0', 'high'], full: ['m1', 'high'], slash: ['m2', 'high'], dots: ['m3', 'high'],
    beside: ['claude-opus-5-5', 'high'], above: ['claude-opus-5-5', 'high'] })
})

test('no home handed over (an older start): a login\'s ~ is left as written, so only a ~ matches the default', async ($, on) => {
  const { calls, write } = began(on, { provider: 'claude', model: '', effort: 'max' })
  const providers = {
    ...PROVIDERS,
    tilde: { kind: 'subscription', model: 'opus', config_dir: '~/.claude/' },
    full: { kind: 'subscription', model: 'opus', config_dir: '/Users/x/.claude' },
  }
  for (const [i, name] of ['tilde', 'full'].entries()) {
    write({ provider: name, model: `m${i}`, effort: 'max' }, { providers })
    await $.turn.start({ text: 'work', turnId: `t${i}` })
    await request($, `t${i}`, 0)
  }
  expect(out(calls)).toEqual([['m0', 'max'], AS_MADE])
})

test('the settings file absent, unreadable or not JSON: nothing sent, and nothing it said repeated', async ($, on) => {
  const { calls, files, write } = began(on, null)
  await $.turn.start({ text: 'work', turnId: 't1' }) // absent
  await request($, 't1', 0)
  for (const text of ['not json {"coordinator": {"model": "sonnet"}}', '[]', 'null', '{"coordinator": "sonnet"}']) {
    files[SETTINGS] = text
    await $.turn.start({ text: 'work', turnId: 't2' })
    await request($, 't2', 0)
  }
  write({ provider: 'claude', model: 'sonnet', effort: 'high' })
  await $.turn.start({ text: 'work', turnId: 't3' })
  await request($, 't3', 0)
  write(null) // then a read that fails: nothing of the last turn's read is kept
  await $.turn.start({ text: 'work', turnId: 't4' })
  await request($, 't4', 0)
  expect(out(calls)).toEqual([AS_MADE, AS_MADE, AS_MADE, AS_MADE, AS_MADE, ['sonnet', 'high'], AS_MADE])
  expect(calls.logs).toEqual([])
})

test('a value hansa would refuse: that one is not sent, a good one beside it is', async ($, on) => {
  const { calls, write } = began(on, { provider: 'claude', model: '-sonnet', effort: 'high' })
  const bad: Record<string, unknown>[] = [
    { provider: 'claude', model: '-sonnet', effort: 'max' }, // not a model's name
    { provider: 'claude', model: 'sonnet x', effort: 'max' },
    { provider: 'claude', model: 'x'.repeat(201), effort: 'max' },
    { provider: 'claude', model: 7, effort: 'max' },
    { provider: 'claude', model: 'opus', effort: 'extreme' }, // not a level
    { provider: 'claude', model: 'opus', effort: 3 },
    { provider: 'claude', model: 'opus', effort: null },
    { provider: 'Claude', model: 'sonnet', effort: 'max' }, // not a provider's name
    { provider: 'nowhere', model: '', effort: 'max' }, // no such provider
    { provider: 'claude', model: '', effort: 'max', providers: { claude: { kind: 'codex', model: 'gpt' } } },
  ]
  await $.turn.start({ text: 'work', turnId: 't0' })
  await request($, 't0', 0)
  for (const [i, co] of bad.entries()) {
    const { providers, ...rest } = co
    write(rest, providers ? { providers } : {})
    await $.turn.start({ text: 'work', turnId: `t${i + 1}` })
    await request($, `t${i + 1}`, 0)
  }
  expect(out(calls)).toEqual([['claude-opus-5-5', 'high'], ...bad.map(() => AS_MADE)])
  expect(calls.logs).toEqual([])
})

test('a session the launcher started with what the page held then: the page\'s changes go out from the next turn',
  async ($, on) => {
    // hansa up's launcher hands over what hansa coordinator does (plugin.py: launch_plan, started_env)
    const { calls, write } = began(on, { provider: 'claude', model: 'opus', effort: 'max' }, LAUNCHED)
    await $.turn.start({ text: 'work', turnId: 't1' })
    await request($, 't1', 0) // the page as at the start: nothing sent
    await request($, 't1', 1, { model: 'claude-sonnet-5-5', effort: 'low' }) // the person's /model and /effort hold
    write({ provider: 'claude', model: 'sonnet', effort: 'high' })
    await $.turn.start({ text: 'work', turnId: 't2' })
    await request($, 't2', 0)
    write({ provider: 'claude-sonnet', model: '', effort: 'high' }) // another subscription on the same login
    await $.turn.start({ text: 'work', turnId: 't3' })
    await request($, 't3', 0)
    expect(out(calls)).toEqual([AS_MADE, ['claude-sonnet-5-5', 'low'], ['sonnet', 'high'], ['sonnet', 'high']])
  })

test('a session the launcher started on no provider of the page\'s login: the effort goes out, never the model',
  async ($, on) => {
    // no subscription on the page is the session's login: the launcher hands over no provider
    const { calls, write } = began(on, { provider: 'zhipu', model: '', effort: 'max' },
      { ...LAUNCHED, HANSA_MOD_PROVIDER: NONE, HANSA_MOD_PAGE_PROVIDER: 'zhipu', HANSA_MOD_PAGE_MODEL: 'glm-5' })
    write({ provider: 'zhipu', model: 'glm-5.1', effort: 'low' })
    await $.turn.start({ text: 'work', turnId: 't1' })
    await request($, 't1', 0)
    write({ provider: 'claude', model: 'sonnet', effort: 'low' })
    await $.turn.start({ text: 'work', turnId: 't2' })
    await request($, 't2', 0)
    expect(out(calls)).toEqual([['claude-opus-5-5', 'low'], ['claude-opus-5-5', 'low']])
  })

test('a session the launcher started while the page held a refused effort: no page values, nothing sent', async ($, on) => {
  // what plugin.py's launch_plan and started_env hand over then: the provider and model, no effort, none of the page's
  const { calls, write } = began(on, { provider: 'claude', model: 'opus', effort: 'extreme' },
    { ...LAUNCHED, HANSA_MOD_EFFORT: '', HANSA_MOD_PAGE_PROVIDER: NONE, HANSA_MOD_PAGE_MODEL: NONE,
      HANSA_MOD_PAGE_EFFORT: NONE })
  await $.turn.start({ text: 'work', turnId: 't1' })
  await request($, 't1', 0)
  write({ provider: 'claude', model: 'sonnet', effort: 'high' }) // the page saved with accepted values
  await $.turn.start({ text: 'work', turnId: 't2' })
  await request($, 't2', 0)
  expect(out(calls)).toEqual([AS_MADE, AS_MADE])
})

test('a session an older launcher started (no "page at the start" handed over): nothing sent', async ($, on) => {
  const { calls, write } = began(on, { provider: 'claude', model: 'opus', effort: 'max' },
    { ...LAUNCHED, HANSA_MOD_PROVIDER: NONE, HANSA_MOD_MODEL: NONE, HANSA_MOD_PAGE_PROVIDER: NONE,
      HANSA_MOD_PAGE_MODEL: NONE, HANSA_MOD_PAGE_EFFORT: NONE })
  write({ provider: 'claude', model: 'sonnet', effort: 'high' })
  await $.turn.start({ text: 'work', turnId: 't1' })
  await request($, 't1', 0)
  expect(out(calls)).toEqual([AS_MADE])
})

test('an older start that handed over no "page at the start": nothing sent, for the model or the effort', async ($, on) => {
  const older = { HANSA_MOD_PROVIDER: NONE, HANSA_MOD_MODEL: NONE, HANSA_MOD_PAGE_PROVIDER: NONE,
    HANSA_MOD_PAGE_MODEL: NONE, HANSA_MOD_PAGE_EFFORT: NONE }
  const { calls, write } = began(on, { provider: 'claude', model: 'sonnet', effort: 'high' }, older)
  await $.turn.start({ text: 'work', turnId: 't1' })
  await request($, 't1', 0)
  write({ provider: 'claude', model: 'opus', effort: 'low' })
  await $.turn.start({ text: 'work', turnId: 't2' })
  await request($, 't2', 0)
  expect(out(calls)).toEqual([AS_MADE, AS_MADE])
})

test('part of what the page held at the start not handed over, or not of its kind: nothing sent', async ($, on) => {
  for (const [i, given] of [{ HANSA_MOD_PAGE_EFFORT: NONE }, { HANSA_MOD_PAGE_MODEL: NONE },
    { HANSA_MOD_PAGE_PROVIDER: NONE }, { HANSA_MOD_PAGE_MODEL: '-opus' }, { HANSA_MOD_PAGE_EFFORT: 'extreme' },
    { HANSA_MOD_PAGE_PROVIDER: 'Claude' }].entries()) {
    const env: Record<string, string> = { ...BEGAN, ...given }
    const sent = await stepped(env, page({ provider: 'claude', model: 'sonnet', effort: 'high' }))
    expect([i, sent]).toEqual([i, [ENGINE]])
  }
})

test('a start that handed over no provider of its own: no model sent, the effort is', async ($, on) => {
  const { calls } = began(on, { provider: 'claude', model: 'sonnet', effort: 'high' },
    { HANSA_MOD_PROVIDER: NONE, HANSA_MOD_MODEL: NONE })
  await $.turn.start({ text: 'work', turnId: 't1' })
  await request($, 't1', 0)
  expect(out(calls)).toEqual([['claude-opus-5-5', 'high']])
})

test('a subagent\'s request: as it is', async ($, on) => {
  const { calls } = began(on, { provider: 'claude', model: 'sonnet', effort: 'high' })
  await $.turn.start({ text: 'work', turnId: 't1' })
  await $.turn.start({ text: 'look', turnId: 's1', agentId: 'a1' })
  await request($, 's1', 0, { model: 'haiku', effort: 'low', agentId: 'a1' })
  await request($, 't1', 0)
  expect(out(calls)).toEqual([['haiku', 'low'], ['sonnet', 'high']])
})

test('a change saved in the middle of a turn: from the next turn, read once when it starts', async ($, on) => {
  const { calls, write } = began(on, { provider: 'claude', model: 'opus', effort: 'max' })
  await $.turn.start({ text: 'work', turnId: 't1' })
  await request($, 't1', 0)
  write({ provider: 'claude', model: 'sonnet', effort: 'low' })
  const reads = calls.reads
  await request($, 't1', 1)
  await request($, 't1', 2)
  expect(calls.reads).toBe(reads) // no read in the turn
  await $.turn.complete(done('t1'))
  await $.turn.start({ text: 'work', turnId: 't2' })
  expect(calls.reads).toBe(reads + 1)
  await request($, 't2', 0)
  await request($, 't2', 1)
  write({ provider: 'claude', model: 'opus', effort: 'max' }) // back as started, in the middle of t2
  await request($, 't2', 2)
  await $.turn.start({ text: 'work', turnId: 't3' })
  await request($, 't3', 0)
  expect(out(calls)).toEqual([AS_MADE, AS_MADE, AS_MADE, ['sonnet', 'low'], ['sonnet', 'low'], ['sonnet', 'low'],
    AS_MADE])
})

test('a model the endpoint refuses: the request goes again as made, it says so once, and sends it no more until the page changes', async ($, on) => {
  const { calls, write } = began(on, { provider: 'claude', model: 'opus-typo', effort: 'high' })
  calls.unanswered.add('opus-typo')
  await $.turn.start({ text: 'work', turnId: 't1' })
  const r = await request($, 't1', 0)
  expect(r.stopReason).toBe('end_turn') // the answer of the request sent again
  await request($, 't1', 1)
  // the second request of the turn: the session's own model; the effort the page's all along
  expect(out(calls)).toEqual([['opus-typo', 'high'], ['claude-opus-5-5', 'high'], ['claude-opus-5-5', 'high']])
  expect(calls.logs.length).toBe(1)
  expect(calls.logs[0]).toContain('hansa: ')
  expect(calls.logs[0]).toContain('opus-typo')
  expect(calls.logs[0]).toContain('claude-opus-5-5')
  calls.steps.length = 0
  await $.turn.start({ text: 'work', turnId: 't2' }) // the page unchanged: not sent
  await request($, 't2', 0)
  write(null) // a turn the file cannot be read in changes nothing
  await $.turn.start({ text: 'work', turnId: 't3' })
  await request($, 't3', 0)
  write({ provider: 'claude', model: 'opus-typo', effort: 'high' })
  await $.turn.start({ text: 'work', turnId: 't4' })
  await request($, 't4', 0)
  expect(out(calls)).toEqual([['claude-opus-5-5', 'high'], AS_MADE, ['claude-opus-5-5', 'high']])
  write({ provider: 'claude', model: 'sonnet', effort: 'high' }) // changed on the page: sent
  await $.turn.start({ text: 'work', turnId: 't5' })
  await request($, 't5', 0)
  write({ provider: 'claude', model: 'opus-typo', effort: 'high' }) // and back: tried again
  await $.turn.start({ text: 'work', turnId: 't6' })
  await request($, 't6', 0)
  expect(out(calls).slice(3)).toEqual([['sonnet', 'high'], ['opus-typo', 'high'], ['claude-opus-5-5', 'high']])
  expect(calls.logs.length).toBe(2)
})

test('a model that has answered and then gets no response: not taken as refused, nothing sent again', async ($, on) => {
  const { calls } = began(on, { provider: 'claude', model: 'sonnet', effort: 'max' })
  await $.turn.start({ text: 'work', turnId: 't1' })
  await request($, 't1', 0)
  calls.unanswered.add('sonnet') // the network, say: the engine's own retries are spent
  const r = await request($, 't1', 1)
  expect(r.stopReason).toBe(null)
  calls.unanswered.clear()
  await request($, 't1', 2)
  expect(out(calls)).toEqual([['sonnet', 'max'], ['sonnet', 'max'], ['sonnet', 'max']])
  expect(calls.logs).toEqual([])
})

test('the line: the session\'s own model as /model shows it, the one the mod sent only when it sent another', async ($, on) => {
  const { last, clock, files } = await lined($, on, {}, { env: BEGAN })
  files[SETTINGS] = page({ provider: 'claude', model: 'opus', effort: 'max' }) // the page as at the start
  expect(last()).toContain('· Opus 5.5 max ·') // before the first request: the session's model, the start's effort
  await $.turn.start({ text: 'work', turnId: 't0' })
  await request($, 't0', 0)
  await clock.advance(15_000)
  expect(last()).toContain('· Opus 5.5 max ·') // nothing sent: as before the first request, the same form
  files[SETTINGS] = page({ provider: 'claude', model: 'sonnet', effort: 'high' })
  await $.turn.start({ text: 'work', turnId: 't1' })
  await request($, 't1', 0)
  await clock.advance(15_000)
  expect(last()).toContain('· sonnet high ·') // the model the mod sent
  await request($, 't1', 1, { agentId: 'a1', model: 'haiku', effort: 'low' }) // a subagent's: not the session's
  await clock.advance(15_000)
  expect(last()).toContain('· sonnet high ·')
  files[SETTINGS] = page({ provider: 'claude', model: 'opus', effort: 'high' }) // the model back: only the effort sent
  await $.turn.start({ text: 'work', turnId: 't2' })
  await request($, 't2', 0)
  await clock.advance(15_000)
  expect(last()).toContain('· Opus 5.5 high ·')
  files[SETTINGS] = page({ provider: 'claude', model: 'opus', effort: 'max' }) // as at the start
  await $.turn.start({ text: 'work', turnId: 't3' })
  await request($, 't3', 0)
  await clock.advance(15_000)
  expect(last()).toContain('· Opus 5.5 max ·')
})

test('the line after a refused model: the session\'s own, as /model shows it', async ($, on) => {
  const { last, clock, files, calls } = await lined($, on, {}, { env: BEGAN })
  files[SETTINGS] = page({ provider: 'claude', model: 'opus-typo', effort: 'max' })
  calls.unanswered.add('opus-typo')
  await $.turn.start({ text: 'work', turnId: 't1' })
  await request($, 't1', 0)
  await clock.advance(15_000)
  expect(last()).toContain('· Opus 5.5 max ·')
})

// -- a --model or --effort the person gave hansa coordinator holds until the page changes ----------------------------

// A start with `--model haiku --effort low`, the page at opus, max: the session runs on haiku, low
const WORDS_GIVEN = { ...BEGAN, HANSA_MOD_MODEL: 'haiku', HANSA_MOD_EFFORT: 'low' }
const HAIKU = { model: 'claude-haiku-4-5', effort: 'low' } // the engine's request in such a session

test('--model haiku --effort low, the page as at the start (opus, max): nothing sent, the session stays on haiku, low', async ($, on) => {
  const { calls } = began(on, { provider: 'claude', model: 'opus', effort: 'max' }, WORDS_GIVEN)
  await $.turn.start({ text: 'work', turnId: 't1' })
  await request($, 't1', 0, HAIKU)
  await $.turn.start({ text: 'work', turnId: 't2' })
  await request($, 't2', 0, HAIKU)
  expect(out(calls)).toEqual([['claude-haiku-4-5', 'low'], ['claude-haiku-4-5', 'low']])
})

test('--model haiku --effort low, the page changed to sonnet, max: sonnet goes out, the effort stays the session\'s low', async ($, on) => {
  const { calls } = began(on, { provider: 'claude', model: 'sonnet', effort: 'max' }, WORDS_GIVEN)
  await $.turn.start({ text: 'work', turnId: 't1' })
  await request($, 't1', 0, HAIKU)
  expect(out(calls)).toEqual([['sonnet', 'low']])
})

test('--model haiku --effort low, the page changed to opus, high: high goes out, the model stays the session\'s haiku', async ($, on) => {
  const { calls } = began(on, { provider: 'claude', model: 'opus', effort: 'high' }, WORDS_GIVEN)
  await $.turn.start({ text: 'work', turnId: 't1' })
  await request($, 't1', 0, HAIKU)
  expect(out(calls)).toEqual([['claude-haiku-4-5', 'high']])
})

test('--model haiku, the page to sonnet and back to opus: sonnet while the page says it, then nothing', async ($, on) => {
  const { calls, write } = began(on, { provider: 'claude', model: 'opus', effort: 'max' },
    { ...BEGAN, HANSA_MOD_MODEL: 'haiku' })
  const haiku = { model: 'claude-haiku-4-5' }
  await $.turn.start({ text: 'work', turnId: 't1' })
  await request($, 't1', 0, haiku)
  write({ provider: 'claude', model: 'sonnet', effort: 'max' })
  await $.turn.start({ text: 'work', turnId: 't2' })
  await request($, 't2', 0, haiku)
  await request($, 't2', 1, haiku)
  write({ provider: 'claude', model: 'opus', effort: 'max' })
  await $.turn.start({ text: 'work', turnId: 't3' })
  await request($, 't3', 0, haiku)
  expect(out(calls)).toEqual([['claude-haiku-4-5', 'max'], ['sonnet', 'max'], ['sonnet', 'max'],
    ['claude-haiku-4-5', 'max']])
})

// -- what the mod passes to next(...): its own rewrite, not what the kit's engine makes of it --------------------------

// The engine's request in each of these: the model it resolved and the effort in force
const ENGINE = { turnId: 't1', index: 0, model: 'claude-opus-5-5', effort: 'medium', messageCount: 1 }

// The mod's hooks alone, with a $ of the test's own: one main-loop turn starts with the settings file as given (null:
// none), and one request of it goes out. What the mod passed to next(...), each call
async function stepped(env: Record<string, string>, settings: string | null, e: Record<string, unknown> = ENGINE) {
  const hooks: Record<string, Function> = {}
  register((name: string, fn: Function) => {
    hooks[name] = fn
    return { catch: () => undefined }
  })
  const $ = {
    env: { get: async (name: string) => ({ HANSA_MOD_SETTINGS: SETTINGS, ...env })[name] },
    fs: { read: async (path: string) => {
      if (path !== SETTINGS || settings === null) throw new Error(`ENOENT: ${path}`)
      return settings
    } },
    clock: { now: async () => NOW, every: () => undefined, after: () => ({ cancel: () => undefined }) },
    ui: { log: () => undefined, status: () => undefined },
    session: { model: async () => 'Opus 5.5' },
  }
  await hooks['turn.start']($, { text: 'work', turnId: 't1' }, async (x: { turnId: string }) => ({ turnId: x.turnId }))
  const seen: unknown[] = []
  const next = (x: Record<string, unknown>) => {
    seen.push(x)
    return (async function* () {
      return { turnId: x.turnId, index: x.index, answer: '', toolUses: [], stopReason: 'end_turn', usage: null }
    })()
  }
  const g = hooks['turn.step']($, e, next)
  while (!(await g.next()).done) { /* the response */ }
  return seen
}

test('the direct harness: a page changed since the start is passed to next', async () => {
  expect(await stepped(BEGAN, page({ provider: 'claude', model: 'sonnet', effort: 'low' })))
    .toEqual([{ ...ENGINE, model: 'sonnet', effort: 'low' }])
})

test('an effort on the page that is not a level: the request is passed to next as the engine made it', async () => {
  for (const effort of ['extreme', 'MAX', ' high', 3, true, null, [], {}]) {
    const sent = await stepped(BEGAN, page({ provider: 'claude', model: 'opus', effort }))
    expect([effort, sent]).toEqual([effort, [ENGINE]])
  }
})

test('the effort blank on the page, a level at the start: the request is passed to next as the engine made it', async () => {
  for (const co of [{ provider: 'claude', model: 'opus', effort: '' }, { provider: 'claude', model: 'opus' }]) {
    expect(await stepped(BEGAN, page(co))).toEqual([ENGINE])
  }
})

test('a level on the page that differs from the start\'s: passed to next, and nothing else changed', async () => {
  expect(await stepped(BEGAN, page({ provider: 'claude', model: 'opus', effort: 'high' })))
    .toEqual([{ ...ENGINE, effort: 'high' }])
  // the person's --effort low: the page as at the start, so the request as made
  expect(await stepped({ ...WORDS_GIVEN }, page({ provider: 'claude', model: 'opus', effort: 'max' }), HAIKU_STEP))
    .toEqual([HAIKU_STEP])
})

const HAIKU_STEP = { ...ENGINE, ...HAIKU }

// -- the helpers' model and effort: the page's, on every subagent of the session -------------------------------------

// The coordinator's section as the session started: the main loop's requests go out as the engine made them
const AS_STARTED = { provider: 'claude', model: 'opus', effort: 'max' }

// Claude Code beneath the mod for a spawn: what reached it, each spawn; it starts the subagent on the model it got
function spawner(on) {
  const spawns: Record<string, unknown>[] = []
  on('agent.spawn', async ($, e) => {
    spawns.push(e)
    return { agentId: `a${spawns.length}`, model: e.model ?? 'claude-opus-5-5' }
  })
  return spawns
}

// An Agent call as Claude Code hands it to agent.spawn: no model of its own unless extra names one
const call = (subagentType: string, extra: Record<string, unknown> = {}) => ({ tool_use_id: 'toolu_1', prompt: 'look',
  description: 'look', subagentType, provider: 'built-in', parentModel: 'claude-opus-5-5', permissionMode: 'default',
  background: false, fork: false, ...extra })

// One model request of a subagent, as the engine makes it
const sub = ($, agentId: string, index: number, extra: Record<string, unknown> = {}) =>
  request($, `s-${agentId}`, index, { agentId, ...extra })

test('the helpers\' effort on the page: every subagent\'s request goes out at it, from the next request, whatever the call named',
  async ($, on) => {
    const { calls, write } = began(on, AS_STARTED)
    await $.turn.start({ text: 'work', turnId: 't1' })
    await $.turn.start({ text: 'look', turnId: 's-a1', agentId: 'a1' })
    await sub($, 'a1', 0) // no helpers' effort on the page yet: as made
    write(AS_STARTED, { helpers_effort: 'low' }) // saved while the subagent's turn runs
    await sub($, 'a1', 1) // the scout's next request
    await sub($, 'a2', 0, { effort: 'xhigh' }) // a general-purpose one whose Agent call named xhigh
    await sub($, 'a3', 0, { model: 'claude-haiku-4-5', effort: undefined }) // Explore, none in force
    await sub($, 'a4', 0, { effort: 'low' }) // a fork, already at it
    write(AS_STARTED, { helpers_effort: 'high' })
    await sub($, 'a1', 2)
    expect(out(calls)).toEqual([AS_MADE, ['claude-opus-5-5', 'low'], ['claude-opus-5-5', 'low'],
      ['claude-haiku-4-5', 'low'], ['claude-opus-5-5', 'low'], ['claude-opus-5-5', 'high']])
    expect(calls.steps.map(e => e.agentId)).toEqual(['a1', 'a1', 'a2', 'a3', 'a4', 'a1'])
    expect(calls.logs).toEqual([])
  })

test('the helpers\' effort and model hold in the session the launcher started too', async ($, on) => {
  const { calls, write } = began(on, AS_STARTED, LAUNCHED)
  const spawns = spawner(on)
  write(AS_STARTED, { helpers_effort: 'medium', helpers_model: 'sonnet' })
  await $.turn.start({ text: 'work', turnId: 't1' })
  await $.agent.spawn(call('general-purpose'))
  await sub($, 'a1', 0)
  expect(spawns.map(e => e.model)).toEqual(['sonnet'])
  expect(out(calls)).toEqual([['claude-opus-5-5', 'medium']])
})

test('the helpers\' model on the page and no model in the Agent call: the subagent starts on the page\'s', async ($, on) => {
  const { write } = began(on, AS_STARTED)
  const spawns = spawner(on)
  write(AS_STARTED, { helpers_model: 'sonnet' })
  await $.turn.start({ text: 'work', turnId: 't1' })
  for (const [type, extra] of [['scout', {}], ['general-purpose', {}], ['Explore', {}],
    ['general-purpose', { fork: true }], ['general-purpose', { isTeammate: true, name: 'mate' }]] as const) {
    const started = await $.agent.spawn(call(type, extra))
    expect(started.model).toBe('sonnet')
  }
  write(AS_STARTED, { helpers_model: 'claude-haiku-4-5' }) // read again at each spawn
  await $.agent.spawn(call('reviewer'))
  expect(spawns.map(e => [e.subagentType, e.model])).toEqual([['scout', 'sonnet'], ['general-purpose', 'sonnet'],
    ['Explore', 'sonnet'], ['general-purpose', 'sonnet'], ['general-purpose', 'sonnet'],
    ['reviewer', 'claude-haiku-4-5']])
  expect(spawns[0]).toEqual({ ...call('scout'), model: 'sonnet' }) // nothing else of the call changed
})

test('the Agent call names a model: that model stands, the page\'s goes to a call that names none', async ($, on) => {
  const { write } = began(on, AS_STARTED)
  const spawns = spawner(on)
  write(AS_STARTED, { helpers_model: 'sonnet', helpers_effort: 'low' })
  await $.turn.start({ text: 'work', turnId: 't1' })
  await $.agent.spawn(call('scout', { model: 'opus' }))
  await $.agent.spawn(call('general-purpose', { model: 'haiku' }))
  await $.agent.spawn(call('scout'))
  // a resumed agent keeps the model it ran on: Claude Code ignores one a hook gives it
  await $.agent.spawn(call('scout', { resume: { agentId: 'a1' } }))
  expect(spawns.map(e => e.model)).toEqual(['opus', 'haiku', 'sonnet', undefined])
})

test('the helpers\' effort blank on the page: subagents\' requests go out as Claude Code makes them', async ($, on) => {
  const { calls, write } = began(on, AS_STARTED)
  write(AS_STARTED, { helpers_effort: 'low' })
  await $.turn.start({ text: 'work', turnId: 't1' })
  await sub($, 'a1', 0)
  for (const [i, helpers] of [{ helpers_effort: '' }, {}, { helpers_effort: null }, { helpers_effort: 'extreme' },
    { helpers_effort: 'MAX' }, { helpers_effort: 3 }].entries()) {
    write(AS_STARTED, helpers) // blank, absent, or a value hansa would refuse: nothing sent
    await sub($, 'a1', i + 1, { effort: i % 2 ? undefined : 'high' })
  }
  write(null) // a file it cannot read
  await sub($, 'a1', 7, { effort: 'xhigh' })
  expect(out(calls)).toEqual([['claude-opus-5-5', 'low'], ['claude-opus-5-5', 'high'], ['claude-opus-5-5', undefined],
    ['claude-opus-5-5', 'high'], ['claude-opus-5-5', undefined], ['claude-opus-5-5', 'high'],
    ['claude-opus-5-5', undefined], ['claude-opus-5-5', 'xhigh']])
  expect(calls.logs).toEqual([])
})

test('a level the model does not take, or a model that takes no effort: as the coordinator\'s effort, the same request and no message',
  async ($, on) => {
    // the coordinator's effort on the page changed since the start, and the helpers' the same level
    const { calls, write } = began(on, { ...AS_STARTED, effort: 'xhigh' })
    write({ ...AS_STARTED, effort: 'xhigh' }, { helpers_effort: 'xhigh' })
    await $.turn.start({ text: 'work', turnId: 't1' })
    const cases = [
      { model: 'claude-haiku-4-5', effort: undefined }, // a model that takes no effort: the engine carries none
      { model: 'claude-sonnet-4-6', effort: 'high' }, // one that does not take xhigh
    ]
    for (const [i, made] of cases.entries()) {
      await request($, 't1', i, made) // the main loop's
      await sub($, 'a1', i, made) // a subagent's
    }
    const [main, subagents] = [0, 1].map(k => calls.steps.filter((_, i) => i % 2 === k).map(e => [e.model, e.effort]))
    expect(subagents).toEqual(main) // what the mod passes on is the same; the engine does the same with it
    expect(subagents).toEqual([['claude-haiku-4-5', 'xhigh'], ['claude-sonnet-4-6', 'xhigh']])
    expect(calls.logs).toEqual([])
  })

test('the main conversation: the helpers\' settings change none of its requests, nor the line', async ($, on) => {
  const spawns = spawner(on) // beneath the mod, before the test first calls $
  const { last, clock, files, calls } = await lined($, on, {}, { env: BEGAN })
  files[SETTINGS] = page(AS_STARTED, { helpers_effort: 'low', helpers_model: 'haiku' })
  await $.turn.start({ text: 'work', turnId: 't1' })
  await request($, 't1', 0)
  await $.agent.spawn(call('scout'))
  await sub($, 'a1', 0)
  await request($, 't1', 1, { effort: 'high' }) // the person's /effort
  await clock.advance(15_000)
  expect(out(calls)).toEqual([AS_MADE, ['claude-opus-5-5', 'low'], ['claude-opus-5-5', 'high']])
  expect(spawns.map(e => e.model)).toEqual(['haiku'])
  expect(last()).toContain('· Opus 5.5 high ·') // the main loop's latest request, not the subagent's
})
