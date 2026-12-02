// SwapReceipt. Everything from CoinGecko or Solana is shown with textContent, never as HTML.
import { amount, cell, dollars, dollarsAtLeast, fixed, percent, placesFor, price, shares, short, when } from './format.js';

const SOL = 'So11111111111111111111111111111111111111112';
const PARTS = [
  ['fees', 'Trading fees', 'What the pools charged'],
  ['impact', 'Price impact', 'How much your own swaps moved the price'],
  ['other', 'Other costs', 'Taken on the way to or from the pools, such as an app\'s fee'],
];
const EXTRAS = [ // name, title, explanation, and the words used inside a sentence
  ['network_fee', 'Network fees', 'Paid to Solana for each transaction', 'network fee'],
  ['tip', 'Tips', 'Paid so a transaction goes through faster', 'tip'],
  ['deposits', 'Deposits for accounts you do not own', 'Usually paid once, when an account is opened',
    'deposits for accounts you do not own'],
  ['sent_apart', 'SOL sent to other accounts', 'Often an app\'s fee, but it could be a payment',
    'SOL sent to other accounts'],
];
const STEPS = ['trades', 'transactions', 'dollars'];
const PERIODS = { 1: 'the last 24 hours', 7: 'the last 7 days', 30: 'the last 30 days' };
const $ = (selector) => document.querySelector(selector);
const plural = (count, one, many) => `${count} ${count === 1 ? one : many}`;
let report = null;
let polling = null;
let following = 0;

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null || value === false) continue;
    if (key === 'class') node.className = value;
    else node.setAttribute(key, value === true ? '' : value);
  }
  node.append(...children.flat().filter((c) => c !== null && c !== undefined && c !== '' && c !== false));
  return node;
}

function token(mint) {
  if (mint === SOL) return 'SOL';
  return report.tokens[mint]?.symbol || short(mint);
}

function link(tx, text) {
  return el('a', { href: `https://explorer.solana.com/tx/${encodeURIComponent(tx)}`, target: '_blank',
    rel: 'noopener noreferrer' }, text);
}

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

// ------------------------------------------------------------------------------------- starting a report
function show(section) {
  for (const id of ['start', 'working', 'result']) $(`#${id}`).hidden = id !== section;
}

function alertText(text) {
  $('#alert').textContent = text || '';
  $('#alert').hidden = !text;
}

async function start(event) {
  event.preventDefault();
  alertText('');
  const wallet = $('#wallet').value.trim();
  const days = Number(new FormData($('#ask')).get('days'));
  if (!wallet) {
    alertText('Please paste a Solana wallet address.');
    $('#wallet').focus();
    return;
  }
  const button = $('#ask button[type=submit]');
  button.disabled = true;
  try {
    const response = await fetch('/api/reports', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ wallet, days }) });
    const answer = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(answer.error || 'Something went wrong. Please try again.');
    show('working');
    progress({ step: 'trades', done: 0, total: 0 });
    $('#working-title').focus();
    follow(answer.id);
  } catch (error) {
    alertText(error instanceof TypeError ? 'We could not reach the site. Please check your connection.' : error.message);
  } finally {
    button.disabled = false;
  }
}

function progress({ step, done, total }) {
  const index = STEPS.indexOf(step);
  document.querySelectorAll('#steps li').forEach((item, i) => {
    item.toggleAttribute('aria-current', i === index);
    item.classList.toggle('done', i < index);
  });
  $('#count').textContent = step === 'transactions' && total ? `(${done} of ${total})` : '';
  if (step === 'transactions' && total) $('#bar').value = done / total;
  else $('#bar').removeAttribute('value');
}

function follow(id) {
  following += 1;
  const mine = following;
  let failures = 0;
  const ask = async () => {
    if (mine !== following) return;
    try {
      const response = await fetch(`/api/reports/${encodeURIComponent(id)}`);
      const answer = await response.json();
      if (mine !== following) return;
      if (!response.ok) throw new Error(answer.error || 'This report has expired. Please start a new one.');
      failures = 0;
      if (answer.state === 'working') {
        progress(answer);
        polling = setTimeout(ask, 1000);
        return;
      }
      polling = null;
      if (answer.state === 'done') render(answer.report);
      else { show('start'); alertText(answer.error); }
    } catch (error) {
      if (mine !== following) return;
      failures += 1;
      if (error instanceof TypeError && failures < 5) {
        polling = setTimeout(ask, 2000);
        return;
      }
      polling = null;
      show('start');
      alertText(error instanceof TypeError ? 'We lost the connection to the site. Please try again.' : error.message);
    }
  };
  ask();
}

// Stopping asking is enough: the server stops the report when nobody has asked about it for 30 seconds.
function stop() {
  following += 1;
  clearTimeout(polling);
  polling = null;
  show('start');
  $('#wallet').focus();
}

// ------------------------------------------------------------------------------------- the report
function render(data) {
  report = data;
  const { summary } = data;
  const usd = summary.usd || null;
  const valued = summary.measured - summary.not_valued;
  $('#period').textContent = `Hidden costs of this wallet's swaps in ${PERIODS[data.days]}`;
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
  $('#parts').replaceChildren(...parts);
  const extras = summary.extras_usd || {};
  $('#extras').replaceChildren(...EXTRAS
    .filter(([name]) => name === 'network_fee' || Number(extras[name] || 0) > 0)
    .map(([name, title, why]) => el('li', { class: 'plain' },
      el('span', {}, title, el('span', { class: 'why' }, why)),
      el('span', { class: 'num' }, usd ? dollars(extras[name]) : '-'))));
  const notes = [el('p', { class: 'note' }, `CoinGecko lists ${plural(summary.transactions, 'swap transaction', 'swap transactions')} `
    + `for this wallet in this period. We measured ${summary.measured}.`
    + (summary.skipped ? ' The rest are listed below, with the reason.' : ''))];
  if (summary.fast) {
    notes.push(el('p', { class: 'note warn' }, el('span', { class: 'mark', 'aria-hidden': 'true' }, '!'),
      `The price was moving fast just before ${plural(summary.fast, 'swap', 'swaps')}. `
      + 'A change before a swap is not part of its cost, so these swaps may have cost more than shown.'));
  }
  if (summary.not_valued) {
    notes.push(el('p', { class: 'note' }, `${plural(summary.not_valued, 'measured swap has', 'measured swaps have')} `
      + 'no dollar value, because no pool on the way used SOL or a dollar stablecoin. They are not in the dollar totals.'));
  }
  $('#notes').replaceChildren(...notes);
  renderSwaps();
  renderSkipped();
  show('result');
  $('#total').focus();
}

function renderSwaps() {
  const rows = [...report.swaps];
  if ($('#sort').value === 'cost') {
    rows.sort((a, b) => Number(b.usd?.total ?? -1) - Number(a.usd?.total ?? -1)
      || Number(b.share.total) - Number(a.share.total));
  }
  $('#swaps-title').textContent = `Measured swaps (${rows.length})`;
  $('#swaps').replaceChildren(...(rows.length ? rows.map(swapRow)
    : [el('li', { class: 'swap muted' }, 'No swaps could be measured in this period.')]));
}

function swapRow(row) {
  const services = [...new Set(row.pools.map((p) => p.service))].join(' and ');
  const title = `${amount(row.paid.amount)} ${token(row.paid.mint)} → ${amount(row.received.amount)} ${token(row.received.mint)}`;
  return el('li', { class: 'swap' },
    el('div', { class: 'swap-top' },
      el('div', {}, el('strong', {}, title), row.check.fast && el('span', { class: 'tag' }, 'Price moving fast'),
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
  const lines = row.pools.map((pool) => el('p', {}, `Just before your swap, the ${pool.service} pool's own record `
    + `gives its price as ${price(pool.price, token(pool.paid), token(pool.received))}.`));
  lines.push(el('p', {}, `At ${row.pools.length > 1 ? 'those prices' : 'that price'}, with no costs, the `
    + `${amount(row.paid.amount)} ${token(row.paid.mint)} you paid was worth ${fixed(row.expected, places)} ${got}. `
    + `You received ${fixed(row.received.amount, places)} ${got}. The difference is the cost:`));
  lines.push(el('ul', { class: 'lines' },
    ...PARTS.map(([name, title]) => el('li', {},
      el('span', { class: `key ${name}`, 'aria-hidden': 'true' }), el('span', {}, title),
      el('span', { class: 'num' }, `${fixed(row.cost[name], places)} ${got}`),
      el('span', { class: 'share num' }, row.usd ? dollarsAtLeast(row.usd[name], Number(row.cost[name]) > 0)
        : percent(row.share[name])))),
    el('li', { class: 'total' }, el('span'), el('span', {}, 'Cost'),
      el('span', { class: 'num' }, `${fixed(row.cost.total, places)} ${got}`),
      el('span', { class: 'share num' }, row.usd ? dollarsAtLeast(row.usd.total, Number(row.cost.total) > 0)
        : percent(row.share.total)))));
  const extras = EXTRAS.filter(([name]) => Number(row.extras[name]) > 0)
    .map(([name, , , words]) => `${words} ${amount(row.extras[name])} SOL`
      + (row.usd ? ` (${dollarsAtLeast(row.usd[name], true)})` : ''));
  if (extras.length) lines.push(el('p', {}, `Also paid in this transaction: ${extras.join('; ')}.`));
  if (row.check.gap !== null) {
    const gap = Number(row.check.gap);
    lines.push(el('p', {}, `CoinGecko check: its last price, from ${plural(row.check.age, 'second', 'seconds')} before, `
      + `was ${percent(String(Math.abs(gap)))} ${gap >= 0 ? 'better' : 'worse'} for you than the pool's exact price. `
      + (row.check.fast ? 'The price was moving fast. A change before your swap is not part of this cost.'
        : 'A gap about the size of the pool\'s fee is normal.')));
  } else {
    lines.push(el('p', {}, 'CoinGecko check: CoinGecko had no price from the minute before this swap to compare.'));
  }
  lines.push(el('p', {}, link(row.tx, 'See this transaction on Solana Explorer')));
  return el('div', { class: 'working' }, ...lines);
}

function renderSkipped() {
  const groups = new Map();
  for (const item of report.skipped) {
    if (!groups.has(item.reason)) groups.set(item.reason, []);
    groups.get(item.reason).push(item);
  }
  $('#skipped-card').hidden = !report.skipped.length;
  $('#skipped-title').textContent = `Not measured (${report.skipped.length})`;
  $('#reasons').replaceChildren(...[...groups.values()].sort((a, b) => b.length - a.length).map((items) => el('li', {},
    el('span', { class: 'count num' }, String(items.length)), el('span', {}, items[0].message),
    el('details', {}, el('summary', {}, items.length === 1 ? 'Show the transaction' : 'Show the transactions'),
      el('ul', {}, ...items.slice(0, 50).map((item) => el('li', {},
        link(item.tx, `${when(item.time)}, ${short(item.tx)}`), item.detail ? ` (${item.detail})` : ''))),
      items.length > 50 && el('p', { class: 'hint' }, `And ${items.length - 50} more, in the spreadsheet.`)))));
}

// ------------------------------------------------------------------------------------- the spreadsheet
function download() {
  const head = ['Time (UTC)', 'Transaction', 'Result', 'Reason', 'Paid', 'Paid token', 'Received', 'Received token',
    'Pools', 'Worth at the pool price', 'Cost %', 'Trading fees %', 'Price impact %', 'Other costs %', 'Value (USD)',
    'Cost (USD)', 'Trading fees (USD)', 'Price impact (USD)', 'Other costs (USD)', 'Network fee (SOL)', 'Tip (SOL)',
    'Deposits (SOL)', 'SOL sent to other accounts', 'CoinGecko gap %', 'Price moving fast'];
  const measured = report.swaps.map((r) => [r.time, r.tx, 'measured', '', r.paid.amount, r.paid.mint,
    r.received.amount, r.received.mint, r.pools.map((p) => `${p.service} ${p.address}`).join(' '), r.expected,
    r.share.total, r.share.fees, r.share.impact, r.share.other, r.usd?.value, r.usd?.total, r.usd?.fees, r.usd?.impact,
    r.usd?.other, r.extras.network_fee, r.extras.tip, r.extras.deposits, r.extras.sent_apart, r.check.gap,
    r.check.fast ? 'yes' : 'no']);
  const skipped = report.skipped.map((s) => [s.time, s.tx, 'not measured', s.message + (s.detail ? ` (${s.detail})` : '')]);
  const text = `﻿${[head, ...measured, ...skipped].map((r) => r.map(cell).join(',')).join('\r\n')}`;
  const url = URL.createObjectURL(new Blob([text], { type: 'text/csv;charset=utf-8' }));
  const a = el('a', { href: url, download: `swap-costs-${report.days}-days.csv` });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

$('#ask').addEventListener('submit', start);
$('#cancel').addEventListener('click', stop);
$('#sort').addEventListener('change', renderSwaps);
$('#csv').addEventListener('click', download);
$('#again').addEventListener('click', () => { show('start'); $('#wallet').focus(); });
