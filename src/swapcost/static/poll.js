// Following a report until it is done: asking the site every second how it is going, and asking again when the
// connection drops, the answer is late or is not the site's own (a proxy's error page while the site restarts), or the
// site or its proxy says it cannot answer just now. Nothing here touches the page, so it can be tested on its own.

// A poll waits less than the 30 seconds after which the site stops a report nobody has asked about, so a hung poll is
// asked again well before that.
export const POLL_WAIT = 10_000;
export const EVERY = 1000;  // milliseconds between polls while the report is being made
export const AGAIN = 2000;  // and before asking again after a failed poll
export const TRIES = 5;     // failed polls in a row before giving up
export const LOST = 'We lost the connection to the site. Please try again.';
const BRIEFLY = new Set([502, 503, 504]);  // the site, or the proxy in front of it, cannot answer just now

// The request never reached the site, was not answered in time, or the answer was not the site's own.
export const lost = (error) => error instanceof TypeError || error?.name === 'TimeoutError'
  || error?.name === 'AbortError';

// Asks with `get()` until the report is done or has failed, then calls `done(report)` or `failed(text)`, and
// `progress(answer)` after each answer while it is being made. `later(ask, ms)` asks again after a wait. Once
// `isCurrent()` is false (a newer report, or the person went back to the form), nothing more is asked or drawn.
export function followReport(get, { later, isCurrent, progress, done, failed }) {
  let failures = 0;
  const ask = async () => {
    if (!isCurrent()) return;
    try {
      const response = await get();
      const answer = await response.json().catch(() => { throw new TypeError('not an answer from the site'); });
      if (!isCurrent()) return;
      if (!response.ok) {
        const again = BRIEFLY.has(response.status);
        const text = answer.error || (again ? LOST : 'This report has expired. Please start a new one.');
        throw Object.assign(new Error(text), { again });
      }
      failures = 0;
      if (answer.state === 'working') {
        progress(answer);
        later(ask, EVERY);
      } else if (answer.state === 'done') {
        done(answer.report);
      } else {
        failed(answer.error || 'This report could not be made. Please try again.');
      }
    } catch (error) {
      if (!isCurrent()) return;
      failures += 1;
      if ((lost(error) || error.again) && failures < TRIES) {
        later(ask, AGAIN);
        return;
      }
      failed(lost(error) ? LOST : error.message);
    }
  };
  return ask();
}
