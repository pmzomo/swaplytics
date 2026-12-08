// Run with: node --test tests/js/poll.test.mjs
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { AGAIN, EVERY, LOST, TRIES, followReport, lost } from '../../src/swapcost/static/poll.js';

// One poll's answer: a status and a body. A body given as text is a page that is not JSON, such as a proxy's.
const answer = (status, body) => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => {
    if (typeof body === 'string') throw new SyntaxError('Unexpected token <');
    return body;
  },
});
const working = (done) => answer(200, { state: 'working', step: 'swaps', done, total: 3 });
const finished = answer(200, { state: 'done', report: { summary: 'ok' } });
const offline = () => new TypeError('Failed to fetch');

// Follows a report through a scripted site: each poll takes the next answer, or throws the next error.
async function follow(script, isCurrent = () => true) {
  const seen = { asked: 0, progress: 0, waits: [], done: null, failed: null };
  const queue = [];
  const get = async () => {
    const next = script[seen.asked];
    seen.asked += 1;
    if (next instanceof Error) throw next;
    return next;
  };
  await followReport(get, {
    later: (ask, wait) => { seen.waits.push(wait); queue.push(ask); },
    isCurrent,
    progress: () => { seen.progress += 1; },
    done: (report) => { seen.done = report; },
    failed: (text) => { seen.failed = text; },
  });
  while (queue.length) await queue.shift()();
  return seen;
}

test('a report is asked about every second until it is done', async () => {
  const seen = await follow([working(1), working(2), finished]);
  assert.equal(seen.asked, 3);
  assert.equal(seen.progress, 2);
  assert.deepEqual(seen.waits, [EVERY, EVERY]);
  assert.deepEqual(seen.done, { summary: 'ok' });
  assert.equal(seen.failed, null);
});

test('a site or proxy that cannot answer just now (502, 503, 504) is asked again, whatever its page says', async () => {
  for (const status of [502, 503, 504]) {
    for (const body of [{ error: 'The site is busy right now.' }, {}, '<html>Bad Gateway</html>']) {
      const seen = await follow([working(1), answer(status, body), finished]);
      const which = `${status} ${JSON.stringify(body)}`;
      assert.deepEqual(seen.done, { summary: 'ok' }, which);
      assert.deepEqual(seen.waits, [EVERY, AGAIN], which);
      assert.equal(seen.failed, null, which);
    }
  }
});

test('a dropped connection, a late answer or a page that is not the site\'s own is asked again', async () => {
  const late = new DOMException('The operation timed out.', 'TimeoutError');
  const seen = await follow([offline(), late, answer(500, '<html>Internal Server Error</html>'), finished]);
  assert.equal(seen.asked, 4);
  assert.deepEqual(seen.done, { summary: 'ok' });
});

test('an answer that the report is gone, or another error from the site, ends it at once with the site\'s words',
  async () => {
    const gone = await follow([answer(404, { error: 'This report has expired. Please start a new one.' }), finished]);
    assert.equal(gone.asked, 1);
    assert.equal(gone.failed, 'This report has expired. Please start a new one.');
    assert.equal(gone.done, null);
    const broken = await follow([answer(500, { error: 'Something broke.' }), finished]);
    assert.equal(broken.asked, 1);
    assert.equal(broken.failed, 'Something broke.');
  });

test('it gives up after five failed polls in a row, but failures between answers do not add up', async () => {
  const busy = answer(503, { error: 'The site is busy right now.' });
  const stillBusy = await follow(Array(TRIES + 1).fill(busy));
  assert.equal(stillBusy.asked, TRIES);
  assert.equal(stillBusy.failed, 'The site is busy right now.');
  const quietBusy = await follow(Array(TRIES + 1).fill(answer(502, {})));
  assert.equal(quietBusy.failed, LOST);
  const gone = await follow(Array.from({ length: TRIES + 1 }, offline));
  assert.equal(gone.asked, TRIES);
  assert.equal(gone.failed, LOST);
  const patchy = await follow([...Array(TRIES - 1).fill(busy), working(1), ...Array(TRIES - 1).fill(busy), finished]);
  assert.deepEqual(patchy.done, { summary: 'ok' });
  assert.equal(patchy.failed, null);
});

test('a report that failed on the site says why', async () => {
  const seen = await follow([answer(200, { state: 'failed', error: 'This wallet made more than 200 swaps.' })]);
  assert.equal(seen.failed, 'This wallet made more than 200 swaps.');
  const silent = await follow([answer(200, { state: 'failed' })]);
  assert.equal(silent.failed, 'This report could not be made. Please try again.');
});

test('once a newer report or the form takes over, nothing more is asked or drawn', async () => {
  // The person moves on (Back, Cancel or a newer report) while the second poll is out: whatever it brings, an answer
  // or a failure, is dropped, and nothing is asked again.
  for (const second of [finished, working(2), offline(), answer(503, {}), answer(404, { error: 'gone' })]) {
    let current = true;
    let asked = 0;
    const calls = [];
    const queue = [];
    await followReport(async () => {
      asked += 1;
      if (asked === 1) return working(1);
      current = false;
      if (second instanceof Error) throw second;
      return second;
    }, {
      later: (ask) => queue.push(ask),
      isCurrent: () => current,
      progress: () => calls.push('progress'),
      done: () => calls.push('done'),
      failed: () => calls.push('failed'),
    });
    while (queue.length) await queue.shift()();
    assert.equal(asked, 2);
    assert.deepEqual(calls, ['progress']);
  }
});

test('lost() is a failed request, never an answer from the site', () => {
  assert.equal(lost(offline()), true);
  assert.equal(lost(new DOMException('late', 'TimeoutError')), true);
  assert.equal(lost(new DOMException('stopped', 'AbortError')), true);
  assert.equal(lost(new Error('This report has expired.')), false);
  assert.equal(lost(undefined), false);
});
