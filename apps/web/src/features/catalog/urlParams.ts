export function sanitizePage(raw: string | null): number {
  return Math.max(1, Number.parseInt(raw || '1', 10) || 1);
}

export function safeRedirectTarget(state: unknown): string {
  if (typeof state === 'object' && state !== null && 'from' in state && typeof state.from === 'string') {
    const target = state.from.trim();
    if (target.startsWith('/') && !target.startsWith('//') && !target.startsWith('/\\')) {
      return target;
    }
  }
  return '/';
}
