import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react';
import { ApiError, api, unwrap, type Schemas } from '../api/client';
import { getSession, setSession, subscribeSession, type StoredSession } from '../api/session';

export type Me = Schemas['MeResponse'];
export type Permission = Schemas['Permission'];
type SessionResponse = Schemas['SessionResponse'];

export type AuthStatus = 'loading' | 'anonymous' | 'authenticated';

interface AuthContextValue {
  status: AuthStatus;
  user: Me | null;
  login(email: string, password: string): Promise<void>;
  acceptSession(session: SessionResponse): void;
  logout(): void;
  can(permission: Permission): boolean;
}

const AuthContext = createContext<AuthContextValue | null>(null);

function toStored(session: SessionResponse): StoredSession {
  return { accessToken: session.access_token, expiresAt: session.expires_at };
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const [token, setToken] = useState(() => getSession()?.accessToken ?? null);
  const [user, setUser] = useState<Me | null>(null);
  const [status, setStatus] = useState<AuthStatus>(token ? 'loading' : 'anonymous');

  useEffect(() => subscribeSession((session) => setToken(session?.accessToken ?? null)), []);

  useEffect(() => {
    if (!token) {
      setUser(null);
      setStatus('anonymous');
      return;
    }
    let active = true;
    setStatus('loading');
    unwrap(api.GET('/auth/me'))
      .then((me) => {
        if (!active) return;
        setUser(me);
        setStatus('authenticated');
      })
      .catch((error: unknown) => {
        if (!active) return;
        if (error instanceof ApiError && error.status === 401) setSession(null);
        setUser(null);
        setStatus('anonymous');
      });
    return () => {
      active = false;
    };
  }, [token]);

  const acceptSession = useCallback((session: SessionResponse) => setSession(toStored(session)), []);

  const login = useCallback(
    async (email: string, password: string) => {
      const session = await unwrap(api.POST('/auth/login', { body: { email, password } }));
      acceptSession(session);
    },
    [acceptSession],
  );

  const logout = useCallback(() => {
    // Revoke every session of this user on the server; sign out locally either way.
    if (token) void api.POST('/auth/logout').catch(() => undefined);
    setSession(null);
  }, [token]);

  const value = useMemo<AuthContextValue>(
    () => ({
      status,
      user,
      login,
      acceptSession,
      logout,
      can: (permission) => user?.permissions.includes(permission) ?? false,
    }),
    [status, user, login, acceptSession, logout],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const value = useContext(AuthContext);
  if (!value) throw new Error('useAuth must be used inside <AuthProvider>');
  return value;
}
