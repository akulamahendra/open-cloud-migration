import { useTranslation } from 'react-i18next';
import { Navigate, NavLink, Outlet, useLocation } from 'react-router';
import { useAuth } from '../auth/AuthProvider';
import { useSetupStatus } from '../setup/SetupStatusProvider';
import { TenantSwitcher } from './TenantSwitcher';
import { LanguagePicker } from './LanguagePicker';

export const SETUP_PATH = '/setup';

/** Page frame: skip link, header with the language picker, navigation, and <main>. */
export function AppShell() {
  const { t } = useTranslation();
  const auth = useAuth();
  const setup = useSetupStatus();
  const location = useLocation();
  const canManageSettings = auth.can('settings:manage');
  const canManageTenants = auth.can('tenants:manage');
  const canReadAudit = auth.can('audit:read');
  const canReadPlans = auth.can('plans:read');
  const canWritePlans = auth.can('plans:write');

  // A fresh install has no users: every page leads to the setup wizard (Req 27.6).
  if (setup.status?.needs_admin && location.pathname !== SETUP_PATH) {
    return <Navigate to={SETUP_PATH} replace />;
  }

  return (
    <div className="shell">
      <a className="skip-link" href="#main">
        {t('shell.skipToContent')}
      </a>
      <header className="shell-header">
        <h1 className="brand">{auth.user?.branding_name || t('app.title')}</h1>
        {auth.user?.msp_enabled && canManageTenants && <TenantSwitcher />}
        {auth.status === 'authenticated' && (
          <nav aria-label={t('shell.navigation')}>
            <ul className="nav-list">
              <li>
                <NavLink to="/" end>
                  {t('nav.home')}
                </NavLink>
              </li>
              {canManageSettings && (
                <li>
                  <NavLink to={SETUP_PATH}>{t('nav.setup')}</NavLink>
                </li>
              )}
              {canManageSettings && (
                <li>
                  <NavLink to="/settings/residency">{t('nav.residency')}</NavLink>
                </li>
              )}
              {canManageSettings && (
                <li>
                  <NavLink to="/saas">{t('nav.saas')}</NavLink>
                </li>
              )}
              {canManageSettings && (
                <li>
                  <NavLink to="/settings/registry">{t('registry.title')}</NavLink>
                </li>
              )}
              {canManageSettings && (
                <li>
                  <NavLink to="/settings/ai">{t('nav.ai')}</NavLink>
                </li>
              )}
              {canWritePlans && (
                <li>
                  <NavLink to="/wizard">{t('nav.wizard')}</NavLink>
                </li>
              )}
              {canReadPlans && (
                <li>
                  <NavLink to="/plans">{t('nav.plans')}</NavLink>
                </li>
              )}
              {canWritePlans && (
                <li>
                  <NavLink to="/assistant">{t('nav.assistant')}</NavLink>
                </li>
              )}
              {canReadAudit && (
                <li>
                  <NavLink to="/audit">{t('nav.audit')}</NavLink>
                </li>
              )}
            </ul>
          </nav>
        )}
        <div className="header-tools">
          <LanguagePicker />
          {auth.status === 'authenticated' && auth.user && (
            <div className="user-menu">
              <span className="user-email">{auth.user.email}</span>
              <button type="button" className="button secondary" onClick={auth.logout}>
                {t('auth.signOut')}
              </button>
            </div>
          )}
        </div>
      </header>
      {setup.state === 'error' && (
        <p className="banner warning" role="status">
          {t('errors.apiUnreachable')}
        </p>
      )}
      <main id="main" tabIndex={-1}>
        <Outlet />
      </main>
    </div>
  );
}
