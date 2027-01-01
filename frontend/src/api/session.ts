// The bearer session token from /auth/login, kept in sessionStorage so it ends with the tab.

const STORAGE_KEY = 'ocm.session';

export interface StoredSession {
  accessToken: string;
  expiresAt: string;
}

type Listener = (session: StoredSession | null) => void;
const listeners = new Set<Listener>();

function read(): StoredSession | null {
  try {
    const raw = globalThis.sessionStorage?.getItem(STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<StoredSession>;
    if (typeof parsed.accessToken !== 'string' || typeof parsed.expiresAt !== 'string') return null;
    return { accessToken: parsed.accessToken, expiresAt: parsed.expiresAt };
  } catch {
    return null;
  }
}

let current: StoredSession | null = read();

export function getSession(): StoredSession | null {
  if (current && Date.parse(current.expiresAt) <= Date.now()) {
    setSession(null);
  }
  return current;
}

export function setSession(session: StoredSession | null): void {
  current = session;
  try {
    if (session) globalThis.sessionStorage?.setItem(STORAGE_KEY, JSON.stringify(session));
    else globalThis.sessionStorage?.removeItem(STORAGE_KEY);
  } catch {
    // Storage may be unavailable; the session still lives in memory.
  }
  for (const listener of listeners) listener(session);
}

export function subscribeSession(listener: Listener): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}
