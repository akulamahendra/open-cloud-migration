import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react';
import { api, unwrap, type Schemas } from '../api/client';

export type SetupStatus = Schemas['SetupStatus'];

interface SetupStatusValue {
  /** `error` means the API could not be reached; the shell still renders. */
  state: 'loading' | 'ready' | 'error';
  status: SetupStatus | null;
  refresh(): Promise<void>;
}

const SetupStatusContext = createContext<SetupStatusValue | null>(null);

/** Loads the first-run flag that routes a fresh install to the setup wizard (Req 27.6). */
export function SetupStatusProvider({ children }: { children: ReactNode }) {
  const [state, setState] = useState<SetupStatusValue['state']>('loading');
  const [status, setStatus] = useState<SetupStatus | null>(null);

  const refresh = useCallback(async () => {
    try {
      setStatus(await unwrap(api.GET('/api/v1/setup/status')));
      setState('ready');
    } catch {
      setState('error');
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const value = useMemo(() => ({ state, status, refresh }), [state, status, refresh]);
  return <SetupStatusContext.Provider value={value}>{children}</SetupStatusContext.Provider>;
}

export function useSetupStatus(): SetupStatusValue {
  const value = useContext(SetupStatusContext);
  if (!value) throw new Error('useSetupStatus must be used inside <SetupStatusProvider>');
  return value;
}
