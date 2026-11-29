// Item 8: online-payment fee. Keep in sync with
// broast_pos/core/policies/online_fee.py (the backend is authoritative).
export const ONLINE_FEE_THRESHOLD = 500;
export const ONLINE_FEE_LOW = 5;
export const ONLINE_FEE_HIGH = 10;

/** Fee for a bill of `baseTotal` EGP (before the fee): +5 up to 500, +10 above. */
export function onlineFee(baseTotal: number): number {
  return Math.round(baseTotal * 100) / 100 <= ONLINE_FEE_THRESHOLD ? ONLINE_FEE_LOW : ONLINE_FEE_HIGH;
}
