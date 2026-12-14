// Numbers as text. The report sends exact decimal strings, so amounts are rounded as text, never through floats,
// which lose digits on large token amounts.

function parts(text) {
  const value = String(text).trim();
  if (!/^-?\d+(\.\d+)?$/.test(value)) throw new Error(`not a plain decimal: ${value}`);
  const negative = value.startsWith('-');
  const [whole, part = ''] = (negative ? value.slice(1) : value).split('.');
  return { negative, whole: whole.replace(/^0+(?=\d)/, ''), part };
}

// Round half up to a number of decimal places, keeping every digit of the whole number.
export function round(text, places) {
  const { negative, whole, part } = parts(text);
  const digits = (whole + part.padEnd(places + 1, '0').slice(0, places)).split('').map(Number);
  if (Number(part.padEnd(places + 1, '0')[places]) >= 5) {
    let i = digits.length - 1;
    for (; i >= 0 && digits[i] === 9; i -= 1) digits[i] = 0;
    if (i < 0) digits.unshift(1);
    else digits[i] += 1;
  }
  const all = digits.join('');
  const head = all.slice(0, all.length - places).replace(/^0+(?=\d)/, '') || '0';
  const result = places ? `${head}.${all.slice(all.length - places)}` : head;
  return negative && /[1-9]/.test(result) ? `-${result}` : result;
}

// Decimal places that show about `digits` significant digits of this amount, at most `most`.
export function placesFor(text, digits = 6, most = 9) {
  const { whole, part } = parts(text);
  if (whole !== '0') return Math.min(Math.max(digits - whole.length, 0), most);
  const first = part.search(/[1-9]/);
  return first < 0 ? 0 : Math.min(first + digits, most);
}

export function group(text) {
  const negative = text.startsWith('-');
  const [whole, part] = (negative ? text.slice(1) : text).split('.');
  return `${negative ? '-' : ''}${whole.replace(/\B(?=(\d{3})+(?!\d))/g, ',')}${part === undefined ? '' : `.${part}`}`;
}

const trim = (text) => (text.includes('.') ? text.replace(/0+$/, '').replace(/\.$/, '') : text);

// A token amount on its own: about 6 significant digits, no trailing zeros.
export function amount(text) {
  return group(trim(round(text, placesFor(text))));
}

// Amounts that are read together, such as the lines of one swap's working: the same decimal places for all of them.
export function fixed(text, places) {
  return group(round(text, places));
}

export function dollars(text) {
  return text.startsWith('-') ? `-$${group(text.slice(1))}` : `$${group(text)}`;
}

// A dollar amount that rounds to zero but is not zero says so, instead of looking like nothing.
export function dollarsAtLeast(text, positive) {
  if (Number(text) !== 0) return dollars(text);
  if (!positive) return '$0';
  const places = (String(text).split('.')[1] || '').length;
  return places ? `under $0.${'0'.repeat(places - 1)}1` : 'under $1';
}

// A price as "X of one token for 1 of the other", turned over when it would need many zeros after the point.
export function price(text, paid, received) {
  const value = Number(text);
  if (value > 0 && value < 0.01) return `${amount((1 / value).toFixed(12))} ${paid} for 1 ${received}`;
  return `${amount(text)} ${received} for 1 ${paid}`;
}

export function percent(text) {
  const value = Number(text);
  if (value === 0) return '0%';
  if (Math.abs(value) < 0.01) return value > 0 ? 'under 0.01%' : 'about 0%';
  return `${round(String(text), 2)}%`;
}

// Whole-number shares of a total that add up to exactly 100 (largest remainder). Negative parts count as zero.
export function shares(values) {
  const clean = values.map((v) => Math.max(Number(v) || 0, 0));
  const total = clean.reduce((a, b) => a + b, 0);
  if (!total) return clean.map(() => 0);
  const raw = clean.map((v) => (v / total) * 100);
  const floors = raw.map(Math.floor);
  let left = 100 - floors.reduce((a, b) => a + b, 0);
  for (const i of raw.map((v, k) => [v - floors[k], k]).sort((a, b) => b[0] - a[0]).map(([, k]) => k)) {
    if (left <= 0) break;
    if (clean[i] > 0) { floors[i] += 1; left -= 1; }
  }
  return floors;
}

// Spreadsheets run cells that start with these characters as formulas, so those cells get an apostrophe first.
// A plain number, such as -0.5, is left as a number.
export function cell(value) {
  const text = value === null || value === undefined ? '' : String(value);
  const risky = /^[=+\-@\t\r]/.test(text) && !/^-?\d+(\.\d+)?$/.test(text);
  return `"${(risky ? `'${text}` : text).replaceAll('"', '""')}"`;
}

export const short = (address) => `${address.slice(0, 4)}…${address.slice(-4)}`;
// Chosen dates in words. The days are in UTC, as everywhere in a report.
const day = (text) => new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' })
  .format(new Date(`${text}T00:00:00Z`));
export const datesText = ({ first, last }) => (first === last ? `on ${day(first)} (UTC)`
  : `from ${day(first)} to ${day(last)} (UTC)`);
export const when = (iso) => (iso ? `${iso.slice(0, 10)} ${iso.slice(11, 16)} UTC` : 'time unknown');
