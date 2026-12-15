// Swaplytics. Everything from CoinGecko or Solana is shown with textContent, never as HTML.
import { amount, cell, datesText, dollars, dollarsAtLeast, fixed, percent, placesFor, price, shares, short, when }
  from './format.js';
import { POLL_WAIT, followReport, lost } from './poll.js';

const SOL = 'So11111111111111111111111111111111111111112';
const PARTS = [
  ['fees', 'Trading fees', 'What the pools charged'],
  ['impact', 'Price impact', 'The slippage your own swaps caused: a bigger swap moves the price more'],
  ['other', 'App and other fees', 'Taken on the way to or from the pools, such as a trading app\'s fee'],
];
const EXTRAS = [ // name, title, explanation, and the words used inside a sentence
  ['network_fee', 'Network fees', 'Paid to Solana for each transaction', 'network fee'],
  ['tip', 'Tips', 'Paid so a transaction goes through faster', 'tip'],
  ['deposits', 'Deposits for accounts you do not own', 'Usually paid once, when an account is opened',
    'deposits for accounts you do not own'],
  ['sent_apart', 'SOL sent to other accounts', 'Often an app\'s fee, but it could be a payment',
    'SOL sent to other accounts'],
];
const STEPS = ['trades', 'transactions', 'dollars', 'movement', 'routes', 'pools'];
const PERIODS = { 1: 'the last 24 hours', 7: 'the last 7 days', 30: 'the last 30 days' };
const SOURCES = { // where a number comes from: shown as a small label, then a sentence
  exact: 'Exact', gecko: 'CoinGecko', guess: 'Assumption',
};
const $ = (selector) => document.querySelector(selector);
const plural = (count, one, many) => `${count} ${count === 1 ? one : many}`;
let report = null;
let polling = null;
let following = 0;
// How long starting a report may take. It is quick on the site's side, so a request that takes longer has hung and is
// given up. Asking how a report is going has its own, shorter wait (see poll.js).
const QUICK_WAIT = 30_000;
// A part after "#" that names an element on the page, such as "#main", is a jump within the page, never a report link.
const jumpsWithin = (hash) => hash.length > 1 && document.getElementById(hash.slice(1)) !== null;

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null || value === false) continue;
    if (key === 'class') node.className = value;
    else node.setAttribute(key, value === true ? '' : value);
  }
  node.append(...shown(children));
  return node;
}

// The browser writes "null" or "false" on the page for a part that is not there, so every change goes through these.
function shown(children) {
  return children.flat().filter((c) => c !== null && c !== undefined && c !== '' && c !== false);
}

function fill(node, ...children) {
  node.replaceChildren(...shown(children));
}

function token(mint) {
  if (mint === SOL) return 'SOL';
  return report.tokens[mint]?.symbol || short(mint);
}

function link(tx, text) {
  return el('a', { href: `https://explorer.solana.com/tx/${encodeURIComponent(tx)}`, target: '_blank',
    rel: 'noopener noreferrer' }, text);
}

// "about $1.20" when there is a dollar value, or nothing.
const about = (usd) => (usd !== null && usd !== undefined && Number(usd) !== 0 ? ` (about ${dollarsAtLeast(usd, true)})` : '');
const big = (share) => Number(share) >= 98;  // a limit this wide is almost no limit at all

// One whole split into parts: a thin bar, always beside the figures that name its parts.
function bar(values, label, id) {
  const numbers = PARTS.map(([name]) => Math.max(Number(values?.[name] || 0), 0));
  const total = numbers.reduce((a, b) => a + b, 0);
  const share = shares(numbers);
  const words = PARTS.map(([, title], i) => `${title} ${share[i]}%`).join(', ');
  const node = el('div', { class: total > 0 ? 'bar' : 'bar empty', role: 'img', id,
    'aria-label': total > 0 ? `${label}: ${words}` : `${label}: none` });
  PARTS.forEach(([name, title], i) => {
    if (!numbers[i]) return;
    const part = el('span', { class: name, title: `${title}: ${share[i]}% of the cost` });
    part.style.width = `${(numbers[i] / total) * 100}%`;
    node.append(part);
  });
  return node;
}

// ------------------------------------------------------------------------------------- what to do next
// Each kind of advice as words: a title, one sentence for one swap, one for the whole report, and where it comes from.
const ADVICE = {
  size: {
    title: 'Trade less at once in small pools',
    one: (a, row) => `Your swap moved the price ${percent(a.share)} on its own${about(a.usd)}. In that pool, swaps under `
      + `about ${a.keep_under_usd ? dollars(a.keep_under_usd) : `${amount(a.keep_under)} ${token(row.paid.mint)}`} `
      + 'would have moved it less than 1%.',
    all: (g) => `On ${plural(g.count, 'swap', 'swaps')}, your own trade moved the price 1% or more${about(g.usd)}. `
      + 'Trading less at once in a small pool, or using a deeper one, costs less.',
    source: ['exact', 'From the pool\'s own record: how much your swap moved its price. The amount assumes the pool '
      + 'was the same size.'],
  },
  pool: {
    title: 'Use a deeper pool',
    one: (a) => `This token also trades on ${a.pool.dex} in a pool with ${a.times ? `about ${amount(a.times)} times `
      + 'as much money' : 'more money'} (${dollars(a.pool.liquidity)} today). The same swap there would move its `
      + 'price less.',
    all: (g) => `For ${plural(g.count, 'swap', 'swaps')}, CoinGecko lists a deeper pool for the same two tokens today. `
      + 'Open the swap to see which.',
    source: ['gecko', 'CoinGecko\'s list of pools for this token, today. Pool sizes change, so check before you trade.'],
  },
  limit: {
    title: 'Set a tighter price limit (slippage)',
    one: (a, row) => (big(a.share) ? 'Your swap had almost no price limit: it would have gone through at nearly any '
      + 'price. ' : `Your swap would still have gone through at a price ${percent(a.share)} worse. `)
      + 'A wide limit lets other trades push the price against you before your swap runs. '
      + (enough(row) ? `Replaying this swap, a ${enough(row)}% limit would still have let it through.`
        : row?.replay?.results?.every((x) => x.result === 'refused') ? 'Replaying this swap, even a 3% limit would '
          + 'have refused it, because the price moved that much before it ran. The wide limit got it through, but it '
          + 'also let others push the price against you.'
          : 'A tighter limit caps how much worse the price can get, but if the price moves further first, the swap '
            + 'fails instead.'),
    all: (g) => `${plural(g.count, 'swap', 'swaps')} had a price limit of 10% or more`
      + `${big(g.share) ? ', and some had almost none' : `, up to ${percent(g.share)}`}. A wide limit lets other trades `
      + 'push the price against you before your swap runs. Open a swap to see what tighter limits would have done.',
    source: ['exact', 'Your swap\'s own limit, which the pool\'s program checked, because your wallet called the pool '
      + 'directly.'],
  },
  block: {
    title: 'Watch for trades just before yours',
    one: (a) => `${plural(a.others || 1, 'other trade', 'other trades')} landed just before yours, in the same block, `
      + `and pushed the price ${percent(a.share)} against you${about(a.usd)}. A tighter price limit caps how much this `
      + 'can cost.',
    all: (g) => `On ${plural(g.count, 'swap', 'swaps')}, other trades in the same block pushed the price against you `
      + `just before your swap${about(g.usd)}. A tighter price limit caps this.`,
    source: ['exact', 'The pool\'s own trade records in that block, in the order Solana ran them. Bots sometimes do this '
      + 'on purpose, but traders do it by chance too, so we say what happened, not why.'],
  },
  moving: {
    title: 'The price was moving fast',
    one: (a) => `The price moved ${percent(a.share)} against you in the ${a.seconds ? plural(a.seconds, 'second', 'seconds')
      : 'moments'} before your swap${about(a.usd)}, while ${plural(a.others, 'other transaction', 'other transactions')} `
      + 'used the pool. The price your trading app showed may have been out of date. A tighter price limit makes such a swap '
      + 'fail instead.',
    all: (g) => `On ${plural(g.count, 'swap', 'swaps')}, the price moved 2% or more against you in the seconds before `
      + `your swap landed${about(g.usd)}. The price an app shows can be seconds old.`,
    source: ['guess', 'The pool\'s own trade records (exact). We assume you saw the price about 10 seconds before your '
      + 'swap: most wallet apps refresh it every few seconds.'],
  },
  app: {
    title: 'Check your trading app\'s fee',
    one: (a) => `About ${percent(a.share)} of this swap${about(a.usd)} went to something other than the pool, most likely `
      + 'your trading app. Some apps charge less, or nothing.',
    all: (g) => `About ${percent(g.share)} of a swap went to something other than the pool on `
      + `${plural(g.count, 'swap', 'swaps')}${about(g.usd)}: usually a trading app's fee. Some apps charge less.`,
    source: ['exact', 'Solana\'s balances: what left your wallet but did not reach the pool.'],
  },
};

function sourceLine([kind, text]) {
  return el('p', { class: 'from' }, el('span', { class: `chip ${kind}` }, SOURCES[kind]), ' ', text);
}

// ------------------------------------------------------------------------------------- starting a report
function show(section) {
  for (const id of ['start', 'working', 'result']) $(`#${id}`).hidden = id !== section;
}

function alertText(text) {
  $('#alert').textContent = text || '';
  $('#alert').hidden = !text;
}

// {days} or {first, last}, as the server wants it, or null after saying what is missing.
function chosenPeriod() {
  const days = new FormData($('#ask')).get('days');
  if (days !== 'dates') return { days: Number(days) };
  const [first, last] = [$('#first').value, $('#last').value];
  const missing = !first ? $('#first') : !last ? $('#last') : null;
  if (!missing) return { first, last };
  alertText('Please choose a start date and an end date.');
  missing.focus();
  return null;
}

function showDates() {
  $('#dates').hidden = !$('#dates-choice').checked;
  $('#first').max = new Date().toISOString().slice(0, 10);  // today in UTC
  $('#last').max = $('#first').max;
}

async function start(event) {
  event.preventDefault();
  alertText('');
  const wallet = $('#wallet').value.trim();
  if (!wallet) {
    alertText('Please paste a Solana wallet address.');
    $('#wallet').focus();
    return;
  }
  const period = chosenPeriod();
  if (!period) return;
  const button = $('#ask button[type=submit]');
  button.disabled = true;
  // The newest request wins: a report being followed stops here, and this one is dropped if Back, Cancel or another
  // report link comes before the site answers.
  following += 1;
  const asked = following;
  try {
    const response = await fetch('/api/reports', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ wallet, ...period }), signal: AbortSignal.timeout(QUICK_WAIT) });
    const answer = await response.json().catch(() => ({}));
    if (asked !== following) return;
    if (!response.ok) throw new Error(answer.error || 'Something went wrong. Please try again.');
    history.replaceState(null, '', `#${new URLSearchParams({ wallet, ...period })}`);
    show('working');
    progress({ step: 'trades', done: 0, total: 0 });
    $('#working-title').focus();
    follow(answer.id);
  } catch (error) {
    if (asked !== following) return;
    show('start');
    alertText(lost(error) ? 'We could not reach the site in time. Please check your connection and try again.'
      : error.message);
  } finally {
    button.disabled = false;
  }
}

function progress({ step, done, total }) {
  const index = STEPS.indexOf(step);
  document.querySelectorAll('#steps li').forEach((item, i) => {
    item.toggleAttribute('aria-current', i === index);
    item.classList.toggle('done', i < index);
    const count = item.querySelector('.count');
    if (count) count.textContent = i === index && total ? `(${done} of ${total})` : '';
  });
  if (['transactions', 'movement', 'routes'].includes(step) && total) $('#bar').value = done / total;
  else $('#bar').removeAttribute('value');
}

function follow(id) {
  following += 1;
  const mine = following;
  followReport(() => fetch(`/api/reports/${encodeURIComponent(id)}`, { signal: AbortSignal.timeout(POLL_WAIT) }), {
    later: (ask, wait) => { polling = setTimeout(ask, wait); },
    isCurrent: () => mine === following,
    progress,
    done: (data) => { polling = null; render(data); },
    failed: (text) => { polling = null; show('start'); alertText(text); },
  });
}

// Stopping asking is enough: the server stops the report when nobody has asked about it for 30 seconds.
function stop() {
  following += 1;
  clearTimeout(polling);
  polling = null;
  history.replaceState(null, '', location.pathname);  // so reloading does not start it again
  show('start');
  $('#wallet').focus();
}

// ------------------------------------------------------------------------------------- the report
function render(data) {
  report = data;
  const { summary } = data;
  const usd = summary.usd || null;
  const valued = summary.measured - summary.not_valued;
  $('#period').textContent = `Hidden costs of this wallet's swaps ${data.dates ? datesText(data.dates)
    : `in ${PERIODS[data.days]}`}`;
  $('#total').textContent = usd ? dollars(usd.total) : 'No dollar total';
  $('#total-sub').textContent = usd
    ? `${percent(summary.share)} of the ${dollars(usd.value)} swapped, in ${plural(valued, 'swap', 'swaps')} with a dollar value`
    : (summary.measured ? 'We measured swaps, but none had a dollar value. Their costs are listed below.'
      : 'No swaps could be measured in this period.');
  $('#total-bar').replaceWith(bar(usd, 'How the hidden costs split', 'total-bar'));
  const split = usd ? shares(PARTS.map(([name]) => usd[name])) : [];
  const parts = PARTS.map(([name, title, why], i) => el('li', {},
    el('span', { class: `key ${name}`, 'aria-hidden': 'true' }), el('span', {}, title),
    el('span', { class: 'num' }, usd ? dollars(usd[name]) : '-'),
    el('span', { class: 'share num' }, usd && Number(usd.total) > 0 ? `${split[i]}%` : ''),
    el('span', { class: 'why' }, why)));
  parts.push(el('li', { class: 'total' }, el('span'), el('span', {}, 'Total hidden costs'),
    el('span', { class: 'num' }, usd ? dollars(usd.total) : '-'), el('span')));
  fill($('#parts'), ...parts);
  fill($('#moves'), ...moves(summary.movement));
  const extras = summary.extras_usd || {};
  fill($('#extras'), ...EXTRAS
    .filter(([name]) => name === 'network_fee' || Number(extras[name] || 0) > 0)
    .map(([name, title, why]) => el('li', { class: 'plain' },
      el('span', {}, title, el('span', { class: 'why' }, why)),
      el('span', { class: 'num' }, usd ? dollars(extras[name]) : '-'))));
  const notes = [el('p', { class: 'note' }, `CoinGecko lists ${plural(summary.transactions, 'swap transaction', 'swap transactions')} `
    + `for this wallet in this period. We measured ${summary.measured}.`
    + (summary.skipped ? ' The rest are listed below, with the reason.' : ''))];
  if (summary.fast) {
    notes.push(el('p', { class: 'note warn' }, el('span', { class: 'mark', 'aria-hidden': 'true' }, '!'),
      `CoinGecko's last price was more than 2% from the pool's price just before ${plural(summary.fast, 'swap', 'swaps')}. `
      + 'The price was moving fast, and a change before a swap is not part of its cost.'));
  }
  if (summary.not_valued) {
    notes.push(el('p', { class: 'note' }, `${plural(summary.not_valued, 'measured swap has', 'measured swaps have')} `
      + 'no dollar value, because no pool on the way used SOL or a dollar stablecoin. They are not in the dollar totals.'));
  }
  fill($('#notes'), ...notes);
  renderNext(summary.advice || []);
  renderExecution(summary.execution);
  renderSwaps();
  renderSkipped();
  show('result');
  $('#total').focus();
}

// The summary of market movement, in plain words. It is never added to the cost.
function moves(movement) {
  if (!movement || !movement.checked) {
    return [el('p', { class: 'muted small' }, 'We could not check the seconds before these swaps.')];
  }
  const lines = [`We checked the 10 seconds before your ${plural(movement.checked, 'largest swap', 'largest swaps')}.`];
  if (movement.big) {
    lines.push(`On ${movement.big}, the price moved 2% or more against you before your swap landed`
      + `${about(movement.against)}.`);
  } else {
    lines.push('None moved 2% or more against you.');
  }
  if (movement.pushed) {
    lines.push(`On ${movement.pushed}, other trades in the same block pushed the price against you just before your `
      + `swap${about(movement.pushed_usd)}.`);
  }
  return [el('p', { class: 'small' }, lines.join(' ')),
    el('p', { class: 'muted small' }, 'This is how much worse (or better) the price was than a few seconds earlier, '
      + 'because of other people\'s trades. It is not a fee, so it is not in the total above.')];
}

function renderNext(groups) {
  const { summary } = report;
  $('#next-card').hidden = !summary.measured && !summary.replay?.replayed;
  renderReplay(summary);
  const items = groups.map((g) => {
    const words = ADVICE[g.kind];
    return el('li', {}, el('strong', {}, words.title), el('p', {}, words.all(g)),
      el('a', { href: `#tx-${g.tx}`, class: 'small', 'data-open': g.tx }, 'See the swap'));
  });
  const calm = summary.measured ? [el('strong', {}, 'Nothing stands out'),
    el('p', {}, 'Your swaps cost about what these pools charge.')]
    : [el('strong', {}, 'No costs to advise on'), el('p', {}, 'We could not measure any swap\'s cost in this period.')];
  fill($('#next'), ...(items.length ? items : [el('li', { class: 'calm' }, ...calm)]));
}

function renderSwaps() {
  const rows = [...report.swaps];
  if ($('#sort').value === 'cost') {
    rows.sort((a, b) => Number(b.usd?.total ?? -1) - Number(a.usd?.total ?? -1)
      || Number(b.share.total) - Number(a.share.total));
  }
  $('#swaps-title').textContent = `Measured swaps (${rows.length})`;
  fill($('#swaps'), ...(rows.length ? rows.map(swapRow)
    : [el('li', { class: 'swap muted' }, 'No swaps could be measured in this period.')]));
}

function tags(row) {
  const kinds = new Set(row.advice.map((a) => a.kind));
  const found = [];
  if (kinds.has('block')) found.push(['Pushed in the same block', 'bad']);
  if (kinds.has('moving')) found.push(['Price moving fast', 'warn']);
  else if (row.check.fast) found.push(['Price moving fast', 'warn']);
  if (kinds.has('size')) found.push(['Big for this pool', 'warn']);
  if (kinds.has('limit')) {
    const room = row.advice.find((a) => a.kind === 'limit').share;
    found.push([big(room) ? 'No real price limit' : `Price limit ${row.limit?.by === 'jupiter'
      ? setting(row.limit.setting) : percent(room)}`, 'warn']);
  }
  if (kinds.has('app')) found.push(['App fee', 'plain']);
  return found.map(([text, kind]) => el('span', { class: `tag ${kind}` }, text));
}

function swapRow(row) {
  const services = [...new Set(row.pools.map((p) => p.service))].join(' and ');
  const title = `${amount(row.paid.amount)} ${token(row.paid.mint)} → ${amount(row.received.amount)} ${token(row.received.mint)}`;
  return el('li', { class: 'swap', id: `tx-${row.tx}` },
    el('div', { class: 'swap-top' },
      el('div', {}, el('strong', {}, title), tags(row),
        el('div', { class: 'hint' }, `${when(row.time)} · ${services}`)),
      el('div', { class: 'cost' },
        el('strong', { class: 'num' }, row.usd ? dollarsAtLeast(row.usd.total, Number(row.cost.total) > 0)
          : percent(row.share.total)),
        el('span', { class: 'muted small' }, row.usd ? `${percent(row.share.total)} of ${dollars(row.usd.value)}` : 'no dollar value'))),
    bar(row.share, 'How this swap\'s cost splits'),
    el('details', {}, el('summary', {}, 'How this was worked out'), working(row)));
}

function working(row) {
  const got = token(row.received.mint);
  const places = placesFor(row.expected, 8);
  const cost = [el('h4', {}, 'The cost')];
  cost.push(...row.pools.map((pool) => el('p', {}, `Just before your swap, the ${pool.service} pool's own record `
    + `gives its price as ${price(pool.price, token(pool.paid), token(pool.received))}.`
    + (pool.liquidity ? ` CoinGecko lists ${dollars(pool.liquidity)} in this pool today.` : ''))));
  cost.push(el('p', {}, `At ${row.pools.length > 1 ? 'those prices' : 'that price'}, with no costs, the `
    + `${amount(row.paid.amount)} ${token(row.paid.mint)} you paid was worth ${fixed(row.expected, places)} ${got}. `
    + `You received ${fixed(row.received.amount, places)} ${got}. The difference is the cost:`));
  cost.push(el('ul', { class: 'lines' },
    ...PARTS.map(([name, title]) => el('li', {},
      el('span', { class: `key ${name}`, 'aria-hidden': 'true' }), el('span', {}, title),
      el('span', { class: 'num' }, `${fixed(row.cost[name], places)} ${got}`),
      el('span', { class: 'share num' }, row.usd ? dollarsAtLeast(row.usd[name], Number(row.cost[name]) > 0)
        : percent(row.share[name])))),
    el('li', { class: 'total' }, el('span'), el('span', {}, 'Cost'),
      el('span', { class: 'num' }, `${fixed(row.cost.total, places)} ${got}`),
      el('span', { class: 'share num' }, row.usd ? dollarsAtLeast(row.usd.total, Number(row.cost.total) > 0)
        : percent(row.share.total)))));
  cost.push(sourceLine(['exact', 'The pool\'s own record of your trade, and your wallet\'s balances on Solana.']));
  const extras = EXTRAS.filter(([name]) => Number(row.extras[name]) > 0)
    .map(([name, , , words]) => `${words} ${amount(row.extras[name])} SOL`
      + (row.usd ? ` (${dollarsAtLeast(row.usd[name], true)})` : ''));
  if (extras.length) cost.push(el('p', {}, `Also paid in this transaction: ${extras.join('; ')}.`));
  if (row.usd) {
    cost.push(sourceLine(['gecko', 'Dollar values use CoinGecko\'s hourly SOL or stablecoin price nearest your swap, so '
      + 'they can be off by as much as SOL moved within that hour.']));
  }
  return el('div', { class: 'working' }, el('section', {}, ...cost), before(row), protection(row), next(row),
    el('p', {}, link(row.tx, 'See this transaction on Solana Explorer')));
}

// The seconds before the swap: market movement, and trades in the same block.
function before(row) {
  const m = row.movement || {};
  const lines = [el('h4', {}, 'Before your swap')];
  if (m.reason) {
    lines.push(el('p', { class: 'muted' }, m.message));
  } else {
    const share = Number(m.share);
    const direction = share > 0 ? 'worse' : 'better';
    lines.push(el('p', {}, share === 0
      ? `The price was the same as ${m.seconds ? plural(m.seconds, 'second', 'seconds') : 'a few seconds'} before your `
        + `swap: nobody traded in the pool in between.`
      : `The price was ${percent(String(Math.abs(share)))} ${direction} for you than ${m.seconds
        ? plural(m.seconds, 'second', 'seconds') : 'a few seconds'} earlier${about(share > 0 ? m.usd : null)}, after `
        + `${plural(m.others, 'other transaction', 'other transactions')} in the pool.`));
    if (m.pushed === null) {
      lines.push(el('p', { class: 'muted' }, `${plural(m.same_block, 'transaction', 'transactions')} came just before `
        + 'yours in the same block. There were too many to read them all.'));
    } else if (Number(m.pushed) > 0) {
      lines.push(el('p', {}, `In the same block, just before yours, ${m.traders
        ? plural(m.traders, 'other trader', 'other traders') : 'other trades'} pushed the price `
        + `${percent(m.pushed)} against you${about(m.pushed_usd)}. `,
      ...m.pushers.flatMap((who, i) => [i ? ', ' : '', el('a', { href: `https://explorer.solana.com/address/${encodeURIComponent(who)}`,
        target: '_blank', rel: 'noopener noreferrer' }, short(who))]), m.traders > m.pushers.length
        ? ` and ${m.traders - m.pushers.length} more` : ''));
    } else if (m.same_block) {
      lines.push(el('p', {}, `${plural(m.same_block, 'transaction', 'transactions')} came just before yours in the same `
        + 'block, but none pushed the price against you.'));
    }
    lines.push(sourceLine(['guess', 'From the pool\'s own trade records, in the order Solana ran them. We assume you saw '
      + 'the price about 10 seconds before your swap. This is not part of the cost above.']),
    el('p', {}, link(m.reference, 'See the earlier trade')));
  }
  if (row.check.gap !== null) {
    const gap = Number(row.check.gap);
    lines.push(sourceLine(['gecko', `CoinGecko's last price, from ${plural(row.check.age, 'second', 'seconds')} before, `
      + `was ${percent(String(Math.abs(gap)))} ${gap >= 0 ? 'better' : 'worse'} for you than the pool's exact price. `
      + (row.check.fast ? 'The price was moving fast.' : 'A gap about the size of the pool\'s fee is normal.')]));
  }
  return el('section', {}, ...lines);
}

function protection(row) {
  const lines = [el('h4', {}, 'Your price limit (slippage)')];
  if (!row.limit) {
    lines.push(el('p', { class: 'muted' }, 'Not shown: your trading app checked the limit itself, through another program, or '
      + 'the pool does not record it.'));
  } else {
    const room = row.limit.room;
    lines.push(el('p', {}, (row.limit.by === 'jupiter' ? `Your trading app set a limit of ${setting(row.limit.setting)} from `
      + "Jupiter's quote, and Jupiter checked it once for the whole route. " : '')
      + (big(room) ? 'Your swap had almost no price limit: it would have gone through at nearly any price.'
        : `Your swap would have gone through even at a price ${percent(room)} worse than it got.`)),
    sourceLine(row.limit.by === 'jupiter' ? JUPITER_SOURCE : ADVICE.limit.source));
  }
  return el('section', {}, ...lines, ...replayed(row));
}

// ------------------------------------------------------------------------------------- where execution was better
const usd = (text) => `$${Number(text).toLocaleString('en-US')}`;
const day = (iso) => iso.slice(0, 10);

function band(g) {
  return g.low === '0' ? `under ${usd(g.high)}` : `${usd(g.low)} to ${usd(g.high)}`;
}

function placeName(place) {
  const pools = place.pools.map((address, i) => `${place.services[i]} ${place.names[i] || short(address)}`);
  return place.pools.length === 1 ? pools[0] : `Route: ${pools.join(' → ')}`;
}

function executionGroup(g) {
  const lowest = g.places.find((p) => p.key === g.lowest);
  const rest = g.places.filter((p) => p !== lowest);
  return el('section', { class: 'execution-group' },
    el('h3', {}, `${token(g.paid)} → ${token(g.received)}, swaps of ${band(g)}`),
    el('div', { class: 'table-scroll' }, el('table', { class: 'execution-table' },
      el('thead', {}, el('tr', {}, el('th', { scope: 'col' }, 'Pool or route'),
        el('th', { scope: 'col', class: 'num' }, 'Swaps'), el('th', { scope: 'col' }, 'Dates'),
        el('th', { scope: 'col', class: 'num' }, 'Fees'), el('th', { scope: 'col', class: 'num' }, 'Price impact'),
        el('th', { scope: 'col', class: 'num' }, 'Other'), el('th', { scope: 'col', class: 'num' }, 'Total cost'),
        el('th', { scope: 'col', class: 'num' }, 'Market movement'),
        el('th', { scope: 'col', class: 'num' }, 'Liquidity on CoinGecko'))),
      el('tbody', {}, ...g.places.map((p) => el('tr', { class: p.key === g.lowest ? 'lowest' : null },
        el('th', { scope: 'row' }, placeName(p)),
        el('td', { class: 'num' }, String(p.swaps)),
        el('td', {}, day(p.from) === day(p.to) ? day(p.from) : `${day(p.from)} to ${day(p.to)}`),
        ...['fees', 'impact', 'other', 'total'].map((k) => el('td', { class: 'num' }, percent(p.median[k]))),
        el('td', { class: 'num' }, p.moved ? `${percent(p.moved.median)} (${plural(p.moved.swaps, 'swap', 'swaps')})`
          : 'Not measured'),
        el('td', { class: 'num' }, p.liquidity ? `${dollars(p.liquidity.usd)}${p.liquidity.at
          ? ` on ${day(p.liquidity.at)} at ${p.liquidity.at.slice(11, 16)} UTC` : ''}` : '-')))))),
    el('p', { class: 'small' }, lowest
      ? `In these swaps, ${placeName(lowest)} had the lowest median cost: ${percent(lowest.median.total)}, against `
        + `${rest.map((p) => percent(p.median.total)).join(' and ')}.`
      : 'The places had the same median cost in these swaps.'),
    g.left_out ? el('p', { class: 'small muted' }, `${plural(g.left_out, 'more swap', 'more swaps')} of this kind went `
      + `through places with fewer than ${report.summary.execution.min_swaps} swaps, so they are not compared.`) : null);
}

function renderExecution(x) {
  const card = $('#execution-card');
  card.hidden = !x || !x.measured;
  if (card.hidden) return;
  const rule = 'We compare your swaps of the same tokens, in the same direction and of a similar size (in steps of ten '
    + `times: $10 to $100, $100 to $1,000), by the pool or route that gave you the price. A pool or route needs at `
    + `least ${x.min_swaps} swaps, and a comparison needs two of them.`;
  const notes = [];
  if (x.one_place) notes.push(`${plural(x.one_place, 'kind of swap', 'kinds of swaps')} always went through the same place`);
  if (x.too_few) notes.push(`${plural(x.too_few, 'kind of swap', 'kinds of swaps')} went through several places, but not `
    + `${x.min_swaps} times through two of them`);
  if (x.unvalued) notes.push(`${plural(x.unvalued, 'swap has', 'swaps have')} no dollar value, so no size`);
  const sources = [
    sourceLine(['exact', "Fees, price impact and other costs come from the pools' own records, as a share of what each "
      + "swap should have given. Each figure is the median of that pool or route's swaps, so one odd swap does not "
      + 'decide it.']),
    sourceLine(['guess', "Market movement is shown apart, because other people's trades caused it, not the pool. It is "
      + 'only measured for your largest swaps, and assumes you saw the price about 10 seconds before.']),
    sourceLine(['gecko', "Sizes in dollars use CoinGecko's prices. Liquidity is CoinGecko's figure for the pool now, at "
      + 'the time shown. It does not tell you how deep the pool was when you swapped.'])];
  if (!x.groups.length) {
    fill(card.querySelector('#execution'), el('p', {}, rule),
      el('p', { class: 'calm-note' }, 'Not enough swaps to compare yet.'
        + (notes.length ? ` ${notes.join('; ')}.` : '')), ...sources);
    return;
  }
  fill(card.querySelector('#execution'), el('p', { class: 'small' }, rule), ...x.groups.map(executionGroup),
    notes.length ? el('p', { class: 'small muted' }, `Not compared: ${notes.join('; ')}.`) : null,
    el('p', { class: 'small muted' }, 'This is what happened to these swaps, not a promise about the next one.'),
    ...sources);
}

// ------------------------------------------------------------------------------------- the limit replay
const RESULTS = {
  through: ['Went through', 'good'],
  refused: ['Refused: a missed trade', 'bad'],
  depends: ['Depends on how old your trading app\'s price was', 'warn'],
  unknown: ['Not known', 'warn'],
};
const SEEN = { through: 'would have gone through', refused: 'would have been refused', depends: 'depends' };
const JUPITER_SOURCE = ['exact', "Jupiter's own instruction in your transaction: its quote for the whole route, "
  + 'and your limit.'];
const NOT_REPLAYED = { // short words for the summary
  router: 'through a router or app other than Jupiter', route: 'through more than one pool', orca: 'on Orca',
  jupiter_several: 'calling Jupiter more than once', jupiter_not_yours: 'run by another wallet or program',
  jupiter_exact_out: 'asking Jupiter for an exact amount out', jupiter_unknown: 'with a Jupiter instruction we cannot '
    + 'read yet', jupiter_no_events: "without Jupiter's trade records", jupiter_mismatch: 'that did not add up',
  unknown: 'with an instruction we cannot read yet', not_checked: 'not checked (we replay the largest first)',
  before: 'where we could not look back', too_big: 'too big for the pool then',
};

function momentWords(r, name) {
  if (name === 'block') return 'just before your swap\'s block';
  return r.seconds ? `${plural(r.seconds, 'second', 'seconds')} before your swap` : 'about 10 seconds before your swap';
}

// What happened between a moment and the swap, for this trade.
function since(m) {
  if (Number(m.needed) > 0) return `other trades made this trade ${percent(m.needed)} worse by the time it ran`;
  if (m.better) return `the trade was ${percent(m.better)} better by the time it ran`;
  return 'nothing changed for this trade before it ran';
}

function replayed(row) {
  const r = row.replay;
  if (!r) return [];
  const parts = [el('h5', {}, 'What tighter limits would have done')];
  if (r.reason) return [...parts, el('p', { class: 'muted' }, r.message)];
  const used = r.moments.find((m) => m.name === r.used);
  if (r.route) {
    const x = r.route;
    parts.push(el('p', {}, `Jupiter quoted this route before it ran, and the route delivered ${versus(x)}`
      + (x.fee ? `, after Jupiter's platform fee of ${percent(x.fee)}` : '') + '. '
      + `The route made ${plural(x.trades, 'trade', 'trades')}${x.split ? ', splitting the amount between pools' : ''}. `
      + 'Jupiter checks the whole route against its quote only at the end, so a tighter limit would have changed that '
      + 'check, not the trades: a limit at least as big as the shortfall lets the swap through.'),
    sourceLine(['exact', "Jupiter's quote and your limit from its instruction, and what each trade delivered from "
      + "Jupiter's own records, in your transaction. This replays the route you took: with another limit, Jupiter "
      + 'might have picked another route.']));
  } else if (used) {
    parts.push(el('p', {}, `Your limit is exactly ${percent(used.setting)} from the pool's price `
      + `${momentWords(r, used.name)}, so that is the price your trading app showed you. Since then, ${since(used)}`
      + (Number(used.needed) > 0 ? `: it needed a limit of at least ${percent(used.needed)}.` : '.')),
    sourceLine(['exact', 'Your swap\'s own limit and the pool\'s own records. Apps use settings like 1% or 5%, so a '
      + 'limit that is exactly one of them shows which price the trading app worked from.']));
  } else if (r.moments.length === 1) {
    const [only] = r.moments;
    parts.push(el('p', {}, `We could replay only one moment, ${momentWords(r, only.name)}, because `
      + (only.name === 'earlier' ? 'the trades in your swap\'s block could not be read. '
        : 'the pool was too small for this trade at the earlier moment. ')
      + `Since then, ${since(only)}. Your trading app may have used another price, so we do not know what these limits would `
      + 'have done. Each box says what would have happened if your trading app had used this one.'),
    sourceLine(['guess', 'The pool\'s own records give its price at that moment exactly. Whether your trading app used it is '
      + 'not known.']));
  } else {
    parts.push(el('p', {}, 'We do not know exactly when your trading app checked the price, so we replay two moments. ',
      ...r.moments.map((m, i) => `${i ? ' ' : ''}From ${momentWords(r, m.name)}, ${since(m)}.`)),
    sourceLine(['guess', 'The pool\'s own records give its price at each moment exactly. Which moment your trading app used '
      + 'is the assumption: most apps that we can tell used the price just before the block.']));
  }
  parts.push(el('ul', { class: 'replay', 'aria-label': 'Each price limit, and what it would have done' },
    ...r.results.map((x) => el('li', { class: RESULTS[x.result][1] }, el('strong', {}, `${x.limit}%`),
      el('span', {}, RESULTS[x.result][0]),
      x.result === 'unknown' && el('span', { class: 'small' }, `With that price, it ${SEEN[x.seen]}.`)))));
  parts.push(el('p', { class: 'small muted' }, 'A refused swap trades nothing: you keep what you paid with, and Solana '
    + `usually still charges the network fee (${amount(row.extras.network_fee)} SOL here). It is not money saved: `
    + 'nobody knows what the price did next. We replay the trades that really happened. With another limit, other '
    + 'traders might have acted differently.'));
  return parts;
}

// How a Jupiter route's delivery compares with Jupiter's quote.
function versus(x) {
  if (Number(x.needed) > 0) return `${percent(x.needed)} less than Jupiter's quote`;
  if (x.above) return "at least Jupiter's quote";  // Jupiter may keep part of anything above it
  return x.better ? `${percent(x.better)} more than Jupiter's quote` : "exactly Jupiter's quote";
}

// "a", "a and b", "a, b and c"
const list = (items) => (items.length < 2 ? items.join('') : `${items.slice(0, -1).join(', ')} and ${items.at(-1)}`);

// A limit setting as people type it: 20%, not 20.00%.
const setting = (text) => `${Number(text)}%`;

// A replay's results in a few words, for a list.
function resultWords(results) {
  const by = (kind) => results.filter((x) => x.result === kind).map((x) => `${x.limit}%`);
  const [through, refused] = [by('through'), by('refused')];
  if (through.length === results.length) return `went through at every limit from ${results[0].limit}%`;
  if (refused.length === results.length) return `refused at every limit up to ${results.at(-1).limit}%`;
  return `refused at ${list(refused)}, went through at ${list(through)}`;
}

// The smallest of the settings that would have let a swap through, whichever moment the trading app used.
function enough(row) {
  return row?.replay?.results?.find((x) => x.result === 'through')?.limit;
}

function renderReplay(summary) {
  const r = summary.replay;
  const box = $('#replay-summary');
  box.hidden = !r || (!summary.measured && !r.replayed);
  if (box.hidden) return;
  const skipped = Object.entries(r.not || {}).map(([reason, count]) => `${count} ${NOT_REPLAYED[reason] || reason}`);
  const missing = skipped.length ? `Not replayed: ${skipped.join(', ')}. Open a swap to see why.` : '';
  if (!r.replayed) {
    fill(box, el('h3', {}, 'Your price limits, replayed'),
      el('p', { class: 'small muted' }, 'We could not replay any of these swaps. We replay swaps that called PumpSwap '
        + `or pump.fun directly, after looking back at the pool, and swaps routed by Jupiter. ${missing}`));
    return;
  }
  const depends = r.settings.some((s) => s.depends);
  const unknown = r.settings.some((s) => s.unknown);
  fill(box, el('h3', {}, 'Your price limits, replayed'),
    el('p', { class: 'small' }, `With a tighter limit, would your swaps have gone through? We replayed `
      + `${plural(r.replayed, 'swap', 'swaps')}${r.unmeasured ? `, including ${plural(r.unmeasured, 'swap', 'swaps')} `
      + 'whose cost we could not measure (listed under "Not measured")' : ''}.`),
    el('div', { class: 'table-scroll' }, el('table', { class: 'replay-table' },
      el('thead', {}, el('tr', {}, el('th', { scope: 'col' }, 'Limit'),
        el('th', { scope: 'col', class: 'num' }, 'Went through'),
        el('th', { scope: 'col', class: 'num' }, 'Refused (missed trades)'),
        depends && el('th', { scope: 'col', class: 'num' }, 'Depends'),
        unknown && el('th', { scope: 'col', class: 'num' }, 'Not known'))),
      el('tbody', {}, ...r.settings.map((s) => el('tr', {}, el('th', { scope: 'row' }, `${s.limit}%`),
        el('td', { class: 'num' }, String(s.through)), el('td', { class: 'num' }, String(s.refused)),
        depends && el('td', { class: 'num' }, String(s.depends)),
        unknown && el('td', { class: 'num' }, String(s.unknown))))))),
    r.jupiter ? el('p', { class: 'small' }, `${plural(r.jupiter, 'swap was', 'swaps were')} routed by Jupiter: `
      + "replayed exactly from Jupiter's own quote and check, whatever pools the route used."
      + (r.jupiter < r.replayed ? " The rest were replayed on the pool's own records." : '')) : null,
    sourceLine(r.identified === r.replayed ? ['exact', 'Each swap\'s own limit, or Jupiter\'s quote, showed which price '
      + 'it was checked against.']
      : ['guess', 'We do not always know when your trading app checked the price'
        + (depends ? ', so "depends" means it turns on how old that price was.' : '.') + (r.identified ? ` For ${plural(r.identified, 'swap', 'swaps')}, the swap's own limit `
        + 'showed which price the trading app used.' : '')
        + (unknown ? ' "Not known" means we could replay only one moment, and nothing shows that your trading app used it.'
          : '')]),
    missing && el('p', { class: 'small muted' }, missing));
}

function next(row) {
  if (!row.advice.length) return null;
  return el('section', {}, el('h4', {}, 'Next time'), el('ul', { class: 'advice' },
    ...row.advice.filter((a) => a.kind !== 'limit').map((a) => el('li', {}, el('strong', {}, ADVICE[a.kind].title),
      el('p', {}, ADVICE[a.kind].one(a, row)), sourceLine(ADVICE[a.kind].source))),
    ...row.advice.filter((a) => a.kind === 'limit').map((a) => el('li', {}, el('strong', {}, ADVICE.limit.title),
      el('p', {}, ADVICE.limit.one(a, row))))));
}

function renderSkipped() {
  const groups = new Map();
  for (const item of report.skipped) {
    if (!groups.has(item.reason)) groups.set(item.reason, []);
    groups.get(item.reason).push(item);
  }
  $('#skipped-card').hidden = !report.skipped.length;
  $('#skipped-title').textContent = `Not measured (${report.skipped.length})`;
  fill($('#reasons'), ...[...groups.values()].sort((a, b) => b.length - a.length).map((items) => el('li', {},
    el('span', { class: 'count num' }, String(items.length)), el('span', {}, items[0].message),
    el('details', {}, el('summary', {}, items.length === 1 ? 'Show the transaction' : 'Show the transactions'),
      el('ul', {}, ...items.slice(0, 50).map((item) => el('li', {},
        link(item.tx, `${when(item.time)}, ${short(item.tx)}`), item.detail ? ` (${item.detail})` : '',
        item.replay ? el('span', { class: 'small block' }, `Its Jupiter route delivered ${versus(item.replay.route)}: `
          + `with a tighter limit, it ${resultWords(item.replay.results)}.`) : null))),
      items.length > 50 && el('p', { class: 'hint' }, `And ${items.length - 50} more, in the spreadsheet.`)))));
}

// ------------------------------------------------------------------------------------- the spreadsheet
function download() {
  const head = ['Time (UTC)', 'Transaction', 'Result', 'Reason', 'Paid', 'Paid token', 'Received', 'Received token',
    'Pools', 'Worth at the pool price', 'Cost %', 'Trading fees %', 'Price impact %', 'App and other fees %',
    'Value (USD)', 'Cost (USD)', 'Trading fees (USD)', 'Price impact (USD)', 'App and other fees (USD)',
    'Network fee (SOL)', 'Tip (SOL)', 'Deposits (SOL)', 'SOL sent to other accounts', 'CoinGecko gap %',
    'Price moving fast', 'Market movement %', 'Market movement seconds', 'Pushed in the same block %',
    'Price limit %', 'Price limit setting %', 'Advice', 'Replay: price the trading app used',
    'Replay: limit needed % (just before the block)', 'Replay: limit needed % (earlier)',
    "Replay: limit needed % (Jupiter's quote)", 'Replay 0.5%', 'Replay 1%', 'Replay 2%', 'Replay 3%', 'Replay note'];
  const results = (r) => [0, 1, 2, 3].map((i) => r.replay?.results?.[i]).map((x) => (!x ? ''
    : x.result === 'unknown' ? `not known (with that price: ${x.seen})` : x.result));
  const needed = (r, name) => r.replay?.moments?.find((m) => m.name === name)?.needed ?? '';
  const measured = report.swaps.map((r) => [r.time, r.tx, 'measured', '', r.paid.amount, r.paid.mint,
    r.received.amount, r.received.mint, r.pools.map((p) => `${p.service} ${p.address}`).join(' '), r.expected,
    r.share.total, r.share.fees, r.share.impact, r.share.other, r.usd?.value, r.usd?.total, r.usd?.fees, r.usd?.impact,
    r.usd?.other, r.extras.network_fee, r.extras.tip, r.extras.deposits, r.extras.sent_apart, r.check.gap,
    r.check.fast ? 'yes' : 'no', r.movement?.share ?? '', r.movement?.seconds ?? '', r.movement?.pushed ?? '',
    r.limit?.room ?? '', r.limit?.setting ?? '', r.advice.map((a) => a.kind).join(' '),
    r.replay?.results ? { block: 'just before the block', earlier: 'earlier', jupiter: "Jupiter's quote" }[r.replay.used]
      ?? 'not known' : '',
    needed(r, 'block'), needed(r, 'earlier'), r.replay?.route?.needed ?? '', ...results(r), r.replay?.message ?? '']);
  const skipped = report.skipped.map((s) => {
    const row = Array(head.length).fill('');
    [row[0], row[1], row[2], row[3]] = [s.time, s.tx, 'not measured', s.message + (s.detail ? ` (${s.detail})` : '')];
    if (s.replay) {
      row[head.indexOf('Replay: price the trading app used')] = "Jupiter's quote";
      row[head.indexOf("Replay: limit needed % (Jupiter's quote)")] = s.replay.route.needed;
      results(s).forEach((value, i) => { row[head.indexOf('Replay 0.5%') + i] = value; });
    }
    return row;
  });
  const text = `﻿${[head, ...measured, ...skipped].map((r) => r.map(cell).join(',')).join('\r\n')}`;
  const url = URL.createObjectURL(new Blob([text], { type: 'text/csv;charset=utf-8' }));
  const a = el('a', { href: url, download: `swap-costs-${report.dates
    ? `${report.dates.first}-to-${report.dates.last}` : `${report.days}-days`}.csv` });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

// "See the swap" opens that swap's working, so the numbers behind the advice are right there.
$('#next').addEventListener('click', (event) => {
  const target = event.target.closest('[data-open]');
  if (!target) return;
  event.preventDefault();  // never by changing the address, which holds the report link
  const row = document.getElementById(`tx-${target.dataset.open}`);
  if (!row) return;
  row.querySelector('details').open = true;
  row.scrollIntoView({ block: 'start' });
});
$('#ask').addEventListener('submit', start);
$('#ask').addEventListener('change', showDates);
showDates();  // the browser may have kept the choice from before a reload
$('#ask button[type=submit]').disabled = false;  // a click before this script ran would have reloaded the page
$('#cancel').addEventListener('click', stop);
$('#sort').addEventListener('change', renderSwaps);
$('#csv').addEventListener('click', download);
$('#again').addEventListener('click', () => {
  history.replaceState(null, '', location.pathname);
  show('start');
  $('#wallet').focus();
});

// "Skip to content" moves to the main part without changing the address, which holds the report link.
document.querySelector('a.skip')?.addEventListener('click', (event) => {
  event.preventDefault();
  $('#main').tabIndex = -1;
  $('#main').focus();
});

// A link can start a report: /#wallet=<address>&days=7, or &first=2026-12-08&last=2026-12-14 for chosen dates. Browsers do not send the part after "#" when they open a page,
// and the report is asked for with the address in the body of the request, so the address is never in an address that
// a web server logs.
function fromLink() {
  const options = new URLSearchParams(location.hash.slice(1));
  const wallet = options.get('wallet');
  if (!wallet) return;
  $('#wallet').value = wallet;
  if (['1', '7', '30'].includes(options.get('days'))) $(`#d${options.get('days')}`).checked = true;
  else if (options.get('first') || options.get('last')) {
    $('#dates-choice').checked = true;
    $('#first').value = options.get('first') || '';  // the browser keeps a box empty if this is not a date
    $('#last').value = options.get('last') || '';
  }
  showDates();
  $('#ask').requestSubmit();
}
// The address leads: a report link starts that report, and an address without one (Back, or the address edited) goes
// back to the form, as Cancel does. A jump within the page changes nothing.
window.addEventListener('hashchange', () => {
  if (jumpsWithin(location.hash)) return;
  if (new URLSearchParams(location.hash.slice(1)).get('wallet')) fromLink();
  else stop();
});
fromLink();
