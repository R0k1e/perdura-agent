import { DashboardPairingPending } from "@/generated/ui/schemas";

/**
 * The pairing this browser tab is waiting on. The sign-in link's fragment is
 * removed as soon as it is used, so a reload or a restored tab would otherwise
 * forget a request the computer may already have approved. Only the request's
 * handle and deadline are kept; the session itself arrives as a cookie.
 */
const STORAGE_KEY = "perdura.pending-pairing";

type StoredPairing = Readonly<{ origin: string; pairingId: string; displayCode: string; deadline: number }>;

export function rememberPairing(origin: string, pending: DashboardPairingPending): void {
  const stored: StoredPairing = {
    origin,
    pairingId: pending.pairing_id,
    displayCode: pending.display_code,
    deadline: Date.now() + pending.expires_in_seconds * 1000,
  };
  try { window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify(stored)); } catch { /* A refused write only loses the resume point. */ }
}

export function forgetPairing(): void {
  try { window.sessionStorage.removeItem(STORAGE_KEY); } catch { /* Nothing was kept. */ }
}

/** The unexpired pairing this tab began against `origin`, with its remaining lifetime. */
export function rememberedPairing(origin: string): DashboardPairingPending | null {
  try {
    const value: unknown = JSON.parse(window.sessionStorage.getItem(STORAGE_KEY) ?? "null");
    if (typeof value !== "object" || value === null) return null;
    const record = value as Record<string, unknown>;
    if (record.origin !== origin || typeof record.pairingId !== "string" || typeof record.displayCode !== "string" || typeof record.deadline !== "number") return null;
    const remaining = (record.deadline - Date.now()) / 1000;
    if (remaining <= 0) return null;
    return DashboardPairingPending.parse({ pairing_id: record.pairingId, display_code: record.displayCode, status: "pending", expires_in_seconds: remaining });
  } catch { return null; }
}
