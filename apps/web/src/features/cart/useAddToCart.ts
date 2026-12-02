import { useEffect } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { addCartItem } from './api';

/** Adds `quantity` units (default 1); optionally clears confirmation after a brief delay. */
export function useAddToCart(productId: number, { autoReset = true }: { autoReset?: boolean } = {}) {
  const client = useQueryClient();
  const mutation = useMutation({
    mutationFn: (quantity: number | void) => addCartItem(productId, quantity || 1),
    onSuccess: cart => client.setQueryData(['cart'], cart),
  });
  const { isSuccess, reset } = mutation;
  useEffect(() => {
    if (!isSuccess || !autoReset) return;
    const timer = window.setTimeout(reset, 2200);
    return () => window.clearTimeout(timer);
  }, [isSuccess, autoReset, reset]);
  return mutation;
}
