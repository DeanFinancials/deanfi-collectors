import { test } from 'node:test';
import assert from 'node:assert/strict';
import { handoffPlan, scheduleNext, isCollectionWindow } from './next-run.mjs';

const START = new Date('2026-09-09T18:00:00Z');
const current = { id: 100, created_at: START.toISOString() };
const env = { GH_TOKEN: 'test-token', GITHUB_RUN_ID: '100',
  GITHUB_REPOSITORY: 'DeanFinancials/deanfi-collectors', GITHUB_REF: 'refs/heads/main' };
const at = (minutes) => new Date(START.getTime() + minutes * 60000);

test('normal collector hands off 15 minutes after run creation', () => {
  assert.equal(handoffPlan(at(3), current, [current]).due.toISOString(), at(15).toISOString());
});

test('a quick skipped collection cannot exceed the slim runner timer budget', () => {
  assert.equal(handoffPlan(at(0), current, [current]).due.toISOString(), at(13).toISOString());
});

test('a slow or failed collection can recover immediately', () => {
  assert.equal(handoffPlan(at(20), current, [current]).due.toISOString(), at(20).toISOString());
});

test('a newer run takes ownership even when its collector is still queued', () => {
  const newer = { id: 101, created_at: at(1).toISOString(), status: 'queued' };
  assert.equal(handoffPlan(at(3), current, [newer, current]).status, 'newer-run-owns-handoff');
});

test('a higher run ID owns the handoff whatever its created_at', () => {
  assert.equal(handoffPlan(at(3), current, [{ ...current, id: 101 }]).status,
    'newer-run-owns-handoff');
  assert.equal(handoffPlan(at(3), current, [{ id: 101, created_at: at(-60).toISOString() }]).status,
    'newer-run-owns-handoff');
  assert.equal(handoffPlan(at(3), current, [{ ...current, id: 99 }]).status, 'schedule');
  assert.equal(handoffPlan(at(3), current, [{ id: 99, created_at: at(2).toISOString() }]).status,
    'schedule');
});

test('runs with timestamps shifted an hour ahead at the DST boundary do not own the handoff', () => {
  const run = { id: 41292133626, created_at: '2026-11-01T09:12:56Z' };
  const shifted = [[41287374475, '09:05:35'], [41288343512, '09:18:59'],
    [41289281067, '09:32:20'], [41290225519, '09:46:03'], [41291131641, '09:59:34']]
    .map(([id, time]) => ({ id, created_at: `2026-11-01T${time}Z` }));
  for (const now of ['2026-11-01T09:13:10Z', '2026-11-01T10:30:00Z']) {
    assert.equal(handoffPlan(new Date(now), run, [...shifted, run]).status, 'schedule', now);
  }
});

test('collection respects weekends, daylight saving, and 8 AM to 5 PM boundaries', () => {
  for (const date of ['2026-09-09T12:00Z', '2026-09-09T20:59Z',
    '2026-12-09T13:00Z', '2026-12-09T21:59Z']) {
    assert.equal(isCollectionWindow(new Date(date)), true, date);
  }
  for (const date of ['2026-09-09T11:59Z', '2026-09-09T21:00Z',
    '2026-12-09T12:59Z', '2026-12-09T22:00Z', '2026-09-12T18:00Z']) {
    assert.equal(isCollectionWindow(new Date(date)), false, date);
  }
});

test('handoffs continue after the close and across midnight and weekends', () => {
  assert.equal(handoffPlan(new Date('2026-09-10T18:00Z'), current, []).status, 'schedule');
  const late = { id: 100, created_at: '2026-09-09T20:52:00Z' };
  assert.equal(handoffPlan(new Date('2026-09-09T20:55Z'), late, []).status, 'schedule');
  for (const date of ['2026-09-10T03:58Z', '2026-09-12T18:00Z']) {
    const run = { id: 100, created_at: date };
    assert.equal(handoffPlan(new Date(date), run, []).status, 'schedule');
  }
});

function fakeApi({ newRun = false, dispatchStatus = 204, run = current } = {}) {
  let clock = new Date(Date.parse(run.created_at) + 3 * 60000);
  let reads = 0;
  const calls = [];
  return {
    calls, now: () => clock, sleep: async (ms) => { clock = new Date(+clock + ms); },
    log: () => {},
    fetchFn: async (url, options) => {
      calls.push({ url, options });
      if (url.endsWith('/runs/100')) return Response.json(run);
      if (options.method === 'POST') return new Response(null, { status: dispatchStatus });
      reads += 1;
      return Response.json({ workflow_runs: newRun && reads === 2
        ? [{ id: 101, created_at: at(10).toISOString() }, current] : [run] });
    },
  };
}

test('waits and dispatches once using native token and fixed main workflow', async () => {
  const api = fakeApi();
  const result = await scheduleNext(env, api);
  assert.equal(result.status, 'dispatched');
  const posts = api.calls.filter(({ options }) => options.method === 'POST');
  assert.equal(posts.length, 1);
  assert.match(posts[0].url, /market-data-intraday.yml\/dispatches$/);
  assert.deepEqual(JSON.parse(posts[0].options.body), {
    ref: 'main', inputs: { source: 'handoff', scheduled_at: at(15).toISOString(), collect_data: true },
  });
  assert.equal(posts[0].options.headers.Authorization, 'Bearer test-token');
  assert.equal(posts[0].options.redirect, 'error');
});

test('rechecks ownership after sleeping to avoid backup-trigger duplicates', async () => {
  const api = fakeApi({ newRun: true });
  assert.equal((await scheduleNext(env, api)).status, 'newer-run-owns-handoff');
  assert.equal(api.calls.filter(({ options }) => options.method === 'POST').length, 0);
});

test('surfaces dispatch rejection', async () => {
  await assert.rejects(scheduleNext(env, fakeApi({ dispatchStatus: 403 })), /HTTP 403/);
});

test('disabled chains and non-main branches never access GitHub', async () => {
  const fetchFn = () => assert.fail('unexpected API call');
  for (const change of [{ MARKET_INTRADAY_CHAIN_DISABLED: 'true' }, { GITHUB_REF: 'refs/heads/dev' }]) {
    assert.equal((await scheduleNext({ ...env, ...change }, { fetchFn })).status, 'disabled');
  }
});

test('missing permissions, malformed responses and invalid timestamps fail closed', async () => {
  await assert.rejects(scheduleNext({ ...env, GH_TOKEN: '' }, { now: () => at(3) }), /Missing/);
  await assert.rejects(scheduleNext(env, { now: () => at(3),
    fetchFn: async () => new Response(null, { status: 403 }) }), /read failed/);
  assert.throws(() => handoffPlan(at(3), { ...current, created_at: 'invalid' }, []), /Invalid/);
});

for (const [created, collect] of [
  ['2026-09-09T20:52:00Z', false],
  ['2026-09-10T03:52:00Z', false],
  ['2026-09-12T17:00:00Z', false],
  ['2026-09-10T11:52:00Z', true],
]) {
  test(`handoff at ${created} continues with collect_data=${collect}`, async () => {
    const api = fakeApi({ run: { id: 100, created_at: created } });
    assert.equal((await scheduleNext(env, api)).status, 'dispatched');
    const post = api.calls.find(({ options }) => options.method === 'POST');
    assert.equal(JSON.parse(post.options.body).inputs.collect_data, collect);
  });
}

const timeoutError = () => new DOMException('The operation was aborted due to timeout', 'TimeoutError');

function flakyApi({ failReads = 0, readFailure = timeoutError, postOutcomes = [204],
  landedOnFailure = false } = {}) {
  let clock = at(3);
  let readFailures = 0;
  let dispatched = false;
  const calls = [];
  const sleeps = [];
  return {
    calls, sleeps, now: () => clock,
    sleep: async (ms) => { sleeps.push(ms); clock = new Date(+clock + ms); },
    log: () => {},
    fetchFn: async (url, options) => {
      calls.push({ url, options });
      if (options.method === 'POST') {
        const outcome = postOutcomes.shift() ?? 204;
        if (outcome === 'timeout') {
          if (landedOnFailure) dispatched = true;
          throw timeoutError();
        }
        if (outcome === 'network') throw new TypeError('fetch failed');
        if (outcome < 300) dispatched = true;
        return new Response(null, { status: outcome });
      }
      if (readFailures < failReads) {
        readFailures += 1;
        const failure = readFailure();
        if (failure instanceof Response) return failure;
        throw failure;
      }
      if (url.endsWith('/runs/100')) return Response.json(current);
      return Response.json({ workflow_runs: dispatched
        ? [{ id: 101, created_at: clock.toISOString() }, current] : [current] });
    },
  };
}

const posts = (api) => api.calls.filter(({ options }) => options.method === 'POST');

test('scheduler reads retry with backoff after a timeout', async () => {
  const api = flakyApi({ failReads: 2 });
  assert.equal((await scheduleNext(env, api)).status, 'dispatched');
  assert.equal(posts(api).length, 1);
  assert.ok(api.sleeps.slice(0, 2).every((ms) => ms > 0));
});

test('scheduler reads retry on 5xx and network errors', async () => {
  const api5xx = flakyApi({ failReads: 1, readFailure: () => new Response(null, { status: 502 }) });
  assert.equal((await scheduleNext(env, api5xx)).status, 'dispatched');
  const apiNet = flakyApi({ failReads: 1, readFailure: () => new TypeError('fetch failed') });
  assert.equal((await scheduleNext(env, apiNet)).status, 'dispatched');
});

test('scheduler reads give up after bounded attempts', async () => {
  const api = flakyApi({ failReads: 10 });
  await assert.rejects(scheduleNext(env, api), /timeout/);
  assert.equal(api.calls.length, 3);
});

test('scheduler reads do not retry 4xx or malformed responses', async () => {
  const api = flakyApi({ failReads: 10, readFailure: () => new Response(null, { status: 404 }) });
  await assert.rejects(scheduleNext(env, api), /HTTP 404/);
  assert.equal(api.calls.length, 1);
  let calls = 0;
  await assert.rejects(scheduleNext(env, { now: () => at(3), sleep: async () => {}, log: () => {},
    fetchFn: async () => { calls += 1; return new Response('not json', { status: 200 }); } }));
  assert.equal(calls, 1);
});

test('dispatch retries after a timeout when the dispatch did not land', async () => {
  const api = flakyApi({ postOutcomes: ['timeout', 204] });
  assert.equal((await scheduleNext(env, api)).status, 'dispatched');
  assert.equal(posts(api).length, 2);
  assert.equal(posts(api)[0].options.body, posts(api)[1].options.body);
});

test('dispatch is not duplicated when a timed-out dispatch actually landed', async () => {
  const api = flakyApi({ postOutcomes: ['timeout'], landedOnFailure: true });
  assert.equal((await scheduleNext(env, api)).status, 'newer-run-owns-handoff');
  assert.equal(posts(api).length, 1);
});

test('dispatch retries 5xx and network errors but not 4xx', async () => {
  const api = flakyApi({ postOutcomes: [503, 'network', 204] });
  assert.equal((await scheduleNext(env, api)).status, 'dispatched');
  assert.equal(posts(api).length, 3);
  const rejected = flakyApi({ postOutcomes: [422] });
  await assert.rejects(scheduleNext(env, rejected), /HTTP 422/);
  assert.equal(posts(rejected).length, 1);
});

test('dispatch gives up after bounded attempts', async () => {
  const api = flakyApi({ postOutcomes: ['timeout', 'timeout', 'timeout', 204] });
  await assert.rejects(scheduleNext(env, api), /timeout/);
  assert.equal(posts(api).length, 3);
});
