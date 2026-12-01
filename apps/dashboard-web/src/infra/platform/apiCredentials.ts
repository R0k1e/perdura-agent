const credentials = new Map<string, string>();
const browserSessions = new Set<string>();
const listeners = new Set<() => void>();
let revision = 0;

function publish(): void { revision += 1; listeners.forEach((listener) => listener()); }

export function subscribeApiCredentials(listener: () => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}
export function apiCredentialRevision(): number { return revision; }
export function readApiCredential(origin: string): string | null { return credentials.get(origin) ?? null; }
export function setApiCredential(origin: string, token: string | null): void {
  if (token === null) credentials.delete(origin); else credentials.set(origin, token);
  publish();
}
export function hasApiAuthentication(origin: string): boolean {
  return credentials.has(origin) || browserSessions.has(origin);
}
export function setBrowserSession(origin: string, authenticated: boolean): void {
  if (authenticated) browserSessions.add(origin); else browserSessions.delete(origin);
  publish();
}
