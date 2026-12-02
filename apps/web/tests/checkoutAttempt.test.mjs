import assert from 'node:assert/strict';
import test from 'node:test';
import { buildCheckoutSignature, resolveIdempotencyKey } from '../src/features/orders/checkoutAttempt.ts';

test('idempotency key stays identical on network retry when cart and payload are unchanged', () => {
  let seq = 0;
  const gen = () => `key-${++seq}`;
  const sig = buildCheckoutSignature({ carrier: 'FedEx', payment_method: 'card' }, '2026-12-02T00:00:00Z', [
    { product_id: 2, quantity: 1 },
  ]);
  const first = resolveIdempotencyKey(null, sig, gen);
  const retry = resolveIdempotencyKey(first, sig, gen);
  assert.equal(first.key, 'key-1');
  assert.equal(retry.key, 'key-1');
});

test('idempotency key rotates when cart items or updated_at change even if checkout fields match', () => {
  let seq = 0;
  const gen = () => `key-${++seq}`;
  const payload = { carrier: 'FedEx', payment_method: 'card' };
  const sig1 = buildCheckoutSignature(payload, '2026-12-02T00:00:00Z', [{ product_id: 2, quantity: 1 }]);
  const sig2 = buildCheckoutSignature(payload, '2026-12-02T00:01:00Z', [{ product_id: 2, quantity: 2 }]);
  const first = resolveIdempotencyKey(null, sig1, gen);
  const afterCartChange = resolveIdempotencyKey(first, sig2, gen);
  assert.notEqual(first.key, afterCartChange.key);
  assert.equal(afterCartChange.key, 'key-2');
});
