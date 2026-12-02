import assert from 'node:assert/strict';
import test from 'node:test';
import { safeRedirectTarget, sanitizePage } from '../src/features/catalog/urlParams.ts';

test('sanitizePage coerces non-numeric, zero, and negative values to 1', () => {
  assert.equal(sanitizePage(null), 1);
  assert.equal(sanitizePage(''), 1);
  assert.equal(sanitizePage('abc'), 1);
  assert.equal(sanitizePage('0'), 1);
  assert.equal(sanitizePage('-4'), 1);
  assert.equal(sanitizePage('3'), 3);
});

test('safeRedirectTarget allows internal paths and rejects open redirects', () => {
  assert.equal(safeRedirectTarget(null), '/');
  assert.equal(safeRedirectTarget({ from: '/checkout' }), '/checkout');
  assert.equal(safeRedirectTarget({ from: '/orders?placed=1' }), '/orders?placed=1');
  assert.equal(safeRedirectTarget({ from: '//evil.example' }), '/');
  assert.equal(safeRedirectTarget({ from: '/\\evil.example' }), '/');
  assert.equal(safeRedirectTarget({ from: 'https://evil.example' }), '/');
});
