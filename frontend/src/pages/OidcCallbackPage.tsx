import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Link, useNavigate, useSearchParams } from 'react-router';
import { api, unwrap } from '../api/client';
import { useAuth } from '../auth/AuthProvider';
import { errorMessageKey } from '../lib/errors';
import { Loading } from '../routes/guards';
import { OIDC_STATE_KEY } from './LoginPage';

/** Completes the OIDC login: the IdP redirects here with `code` and `state`. */
export function OidcCallbackPage() {
  const { t, i18n } = useTranslation();
  const auth = useAuth();
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const [error, setError] = useState<string | null>(null);
  const started = useRef(false);

  useEffect(() => {
    if (started.current) return; // StrictMode runs effects twice; the code is single-use
    started.current = true;
    const code = params.get('code');
    const state = params.get('state');
    const stateToken = sessionStorage.getItem(OIDC_STATE_KEY);
    sessionStorage.removeItem(OIDC_STATE_KEY);
    if (!code || !state || !stateToken) {
      setError('errors.auth.oidc_state_invalid');
      return;
    }
    unwrap(api.POST('/auth/oidc/callback', { body: { code, state, state_token: stateToken } }))
      .then((session) => {
        auth.acceptSession(session);
        void navigate('/', { replace: true });
      })
      .catch((caught: unknown) => setError(errorMessageKey(caught, i18n)));
  }, [auth, i18n, navigate, params]);

  if (!error) return <Loading />;
  return (
    <section className="card narrow" aria-labelledby="sso-title">
      <h2 id="sso-title">{t('auth.ssoFailed')}</h2>
      <p role="alert">{t(error)}</p>
      <Link to="/login">{t('auth.backToLogin')}</Link>
    </section>
  );
}
