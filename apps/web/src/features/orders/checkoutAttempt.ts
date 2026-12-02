export interface CheckoutAttempt {
  signature: string;
  key: string;
}

export function buildCheckoutSignature(payload: unknown, cartUpdatedAt: string | undefined, items: { product_id: number; quantity: number }[]): string {
  return JSON.stringify({
    payload,
    cartUpdatedAt: cartUpdatedAt ?? null,
    items: items.map(item => [item.product_id, item.quantity]),
  });
}

export function resolveIdempotencyKey(
  current: CheckoutAttempt | null,
  signature: string,
  createKey: () => string = () => crypto.randomUUID(),
): CheckoutAttempt {
  if (current && current.signature === signature) return current;
  return { signature, key: createKey() };
}
