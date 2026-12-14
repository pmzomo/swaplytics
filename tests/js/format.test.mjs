// Run with: node --test tests/js/
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { amount, cell, datesText, dollars, dollarsAtLeast, fixed, group, percent, placesFor, price, round, shares } from '../../src/swapcost/static/format.js';

test('round works on the text, half up, and keeps every whole digit', () => {
  assert.equal(round('1.005', 2), '1.01');
  assert.equal(round('1.004', 2), '1.00');
  assert.equal(round('9.999', 2), '10.00');
  assert.equal(round('999.5', 0), '1000');
  assert.equal(round('-0.004', 2), '0.00');
  assert.equal(round('-2.345', 2), '-2.35');
  assert.equal(round('123456789012345678.123', 1), '123456789012345678.1');
  assert.equal(round('0.000001234567', 9), '0.000001235');
  assert.equal(round('5', 3), '5.000');
  assert.throws(() => round('1e-7', 2));
  assert.throws(() => round('12abc', 2));
});

test('placesFor shows about six significant digits', () => {
  assert.equal(placesFor('1234.5678'), 2);
  assert.equal(placesFor('1234567.5'), 0);
  assert.equal(placesFor('0.0123456789'), 7);
  assert.equal(placesFor('0.000000000001'), 9);
  assert.equal(placesFor('0'), 0);
  assert.equal(placesFor('12.5', 8), 6);
});

test('amounts read well', () => {
  assert.equal(amount('1234567.891'), '1,234,568');
  assert.equal(amount('0.0123456789'), '0.0123457');
  assert.equal(amount('2.5'), '2.5');
  assert.equal(amount('100'), '100');
  assert.equal(fixed('99.4', 3), '99.400');
  assert.equal(group('-1234567.5'), '-1,234,567.5');
  assert.equal(dollars('1234.50'), '$1,234.50');
  assert.equal(dollars('-0.25'), '-$0.25');
});

test('a small dollar cost never looks like nothing', () => {
  assert.equal(dollarsAtLeast('0.0000', true), 'under $0.0001');
  assert.equal(dollarsAtLeast('0.00', true), 'under $0.01');
  assert.equal(dollarsAtLeast('0.0000', false), '$0');
  assert.equal(dollarsAtLeast('0.0011', true), '$0.0011');
  assert.equal(dollarsAtLeast('12.50', false), '$12.50');
});

test('a tiny price is turned over so it keeps its digits', () => {
  assert.equal(price('0.0000000270497', 'Leonida', 'SOL'), '36,968,987 Leonida for 1 SOL');
  assert.equal(price('210595.123', 'SOL', 'TOKEN'), '210,595 TOKEN for 1 SOL');
  assert.equal(price('0.5', 'A', 'B'), '0.5 B for 1 A');
});

test('percent never hides a small cost as zero', () => {
  assert.equal(percent('0.991234'), '0.99%');
  assert.equal(percent('0.004'), 'under 0.01%');
  assert.equal(percent('-0.004'), 'about 0%');
  assert.equal(percent('0'), '0%');
  assert.equal(percent('-1.5'), '-1.50%');
});

test('shares add up to 100', () => {
  assert.deepEqual(shares(['1', '1', '1']), [34, 33, 33]);
  assert.deepEqual(shares(['0.99', '0.005', '0']), [99, 1, 0]);
  assert.deepEqual(shares(['5', '-0.01', '0']), [100, 0, 0]);
  assert.deepEqual(shares(['0', '0', '0']), [0, 0, 0]);
  for (const values of [['0.333', '0.333', '0.334'], ['7', '2', '1'], ['0.1', '0.2', '0.7']]) {
    assert.equal(shares(values).reduce((a, b) => a + b, 0), 100);
  }
});

test('a spreadsheet never runs a cell as a formula', () => {
  assert.equal(cell('=HYPERLINK("http://x")'), `"'=HYPERLINK(""http://x"")"`);
  assert.equal(cell('+1+1'), `"'+1+1"`);
  assert.equal(cell('@SUM(A1)'), `"'@SUM(A1)"`);
  assert.equal(cell('-1+1'), `"'-1+1"`);
  assert.equal(cell('\tx'), `"'\tx"`);
  assert.equal(cell('-0.5'), '"-0.5"');
  assert.equal(cell('12.5'), '"12.5"');
  assert.equal(cell(null), '""');
  assert.equal(cell('Orca pool'), '"Orca pool"');
});

test('chosen dates are shown as UTC days, whatever the time zone of the computer', () => {
  assert.equal(datesText({ first: '2026-12-08', last: '2026-12-14' }), 'from 8 Dec 2026 to 14 Dec 2026 (UTC)');
  assert.equal(datesText({ first: '2026-12-10', last: '2026-12-10' }), 'on 10 Dec 2026 (UTC)');
});
