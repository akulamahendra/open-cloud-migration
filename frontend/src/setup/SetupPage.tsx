import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Navigate } from 'react-router';
import { useAuth } from '../auth/AuthProvider';
import { Loading, type FromState } from '../routes/guards';
import { useSetupStatus } from './SetupStatusProvider';
import { SetupWizard } from './SetupWizard';

/**
 * A fresh install (no users) gets the full wizard without signing in. Afterwards the page
 * lets an Administrator edit TLS, notification, and LLM_Provider settings.
 */
export function SetupPage() {
  const { t } = useTranslation();
  const setup = useSetupStatus();
  const auth = useAuth();
  // Decided once: creating the Administrator mid-wizard must not restart the wizard.
  const [firstRun, setFirstRun] = useState<boolean | null>(null);
  if (firstRun === null && setup.state !== 'loading') {
    setFirstRun(setup.status?.needs_admin ?? false);
  }

  if (firstRun === null) return <Loading />;
  if (firstRun) return <SetupWizard includeAdmin />;
  if (auth.status === 'loading') return <Loading />;
  if (auth.status === 'anonymous') {
    const state: FromState = { from: '/setup' };
    return <Navigate to="/login" replace state={state} />;
  }
  if (!auth.can('settings:manage')) {
    return (
      <section aria-labelledby="forbidden-title">
        <h2 id="forbidden-title">{t('errors.forbiddenTitle')}</h2>
        <p>{t('errors.codes.FORBIDDEN')}</p>
      </section>
    );
  }
  return <SetupWizard includeAdmin={false} />;
}
