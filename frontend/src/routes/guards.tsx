import { useTranslation } from 'react-i18next';
import { Navigate, Outlet, useLocation } from 'react-router';
import { useAuth, type Permission } from '../auth/AuthProvider';

export interface FromState {
  from?: string;
}

export function Loading() {
  const { t } = useTranslation();
  return (
    <p className="loading" role="status">
      {t('common.loading')}
    </p>
  );
}

/** Renders child routes for a signed-in user, else redirects to the login page. */
export function RequireAuth({ permission }: { permission?: Permission }) {
  const { t } = useTranslation();
  const auth = useAuth();
  const location = useLocation();
  if (auth.status === 'loading') return <Loading />;
  if (auth.status === 'anonymous') {
    const state: FromState = { from: location.pathname + location.search };
    return <Navigate to="/login" replace state={state} />;
  }
  if (permission && !auth.can(permission)) {
    return (
      <section aria-labelledby="forbidden-title">
        <h2 id="forbidden-title">{t('errors.forbiddenTitle')}</h2>
        <p>{t('errors.codes.FORBIDDEN')}</p>
      </section>
    );
  }
  return <Outlet />;
}
