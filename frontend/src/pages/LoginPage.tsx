import { useEffect, useRef, useState, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { Navigate, useLocation, useNavigate } from 'react-router';
import { api, unwrap } from '../api/client';
import { useAuth } from '../auth/AuthProvider';
import { TextField } from '../components/Field';
import { errorMessageKey } from '../lib/errors';
import type { FromState } from '../routes/guards';

export const OIDC_STATE_KEY = 'ocm.oidc.state';

function target(state: unknown): string {
  const from = (state as FromState | null)?.from;
  // Only same-app paths: never redirect to another origin after login.
  return typeof from === 'string' && from.startsWith('/') && !from.startsWith('//') ? from : '/';
}

export function LoginPage() {
  const { t, i18n } = useTranslation();
  const auth = useAuth();
  const navigate = useNavigate();
  const location = useLocation();
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const errorRef = useRef<HTMLParagraphElement>(null);

  useEffect(() => {
    if (error) errorRef.current?.focus();
  }, [error]);

  if (auth.status === 'authenticated') return <Navigate to={target(location.state)} replace />;

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await auth.login(email, password);
      void navigate(target(location.state), { replace: true });
    } catch (caught) {
      setError(errorMessageKey(caught, i18n));
    } finally {
      setBusy(false);
    }
  }

  async function onSso() {
    setBusy(true);
    setError(null);
    try {
      const start = await unwrap(api.POST('/auth/oidc/start'));
      sessionStorage.setItem(OIDC_STATE_KEY, start.state_token);
      window.location.assign(start.authorization_url);
    } catch (caught) {
      setError(errorMessageKey(caught, i18n));
      setBusy(false);
    }
  }

  return (
    <section className="card narrow" aria-labelledby="login-title">
      <h2 id="login-title">{t('auth.title')}</h2>
      {error && (
        <p ref={errorRef} tabIndex={-1} className="banner error" role="alert">
          {t(error)}
        </p>
      )}
      <form onSubmit={(event) => void onSubmit(event)}>
        <TextField
          id="login-email"
          label={t('auth.email')}
          type="email"
          autoComplete="username"
          required
          value={email}
          onChange={(event) => setEmail(event.target.value)}
        />
        <TextField
          id="login-password"
          label={t('auth.password')}
          type="password"
          autoComplete="current-password"
          required
          value={password}
          onChange={(event) => setPassword(event.target.value)}
        />
        <div className="actions">
          <button type="submit" className="button primary" disabled={busy}>
            {t('auth.signIn')}
          </button>
        </div>
      </form>
      <div className="divider" role="separator" />
      <button type="button" className="button secondary wide" onClick={() => void onSso()} disabled={busy}>
        {t('auth.signInSso')}
      </button>
    </section>
  );
}
