import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { api, unwrap, type Schemas } from '../api/client';
import { useAuth } from '../auth/AuthProvider';

export function TenantSwitcher() {
  const { t } = useTranslation();
  const auth = useAuth();
  const [tenants, setTenants] = useState<Schemas['TenantUsage'][]>([]);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let active = true;
    unwrap(api.GET('/auth/tenants')).then(
      items => { if (active) setTenants(items); },
      () => { if (active) setFailed(true); },
    );
    return () => { active = false; };
  }, []);

  async function change(tenant: string) {
    if (tenant === auth.user?.tenant_id) return;
    setBusy(true);
    try {
      const session = await unwrap(api.POST('/auth/tenants/{tenant_id}/switch', {
        params: { path: { tenant_id: tenant } },
      }));
      auth.acceptSession(session);
      window.location.replace('/');
    } catch {
      setFailed(true);
      setBusy(false);
    }
  }

  return (
    <form onSubmit={event => {
      event.preventDefault();
      const chosen = new FormData(event.currentTarget).get('tenant');
      if (typeof chosen === 'string') void change(chosen);
    }}>
      {failed && <p role="alert">{t('tenant.error')}</p>}
      {tenants.length > 0 && (
        <>
          <label>
            {t('tenant.workspace')}
            <select name="tenant" defaultValue={auth.user?.tenant_id} disabled={busy}>
              {tenants.map(item => (
                <option key={item.id} value={item.id}>
                  {t('tenant.jobs', { name: item.name, slug: item.slug, total: item.jobs })}
                </option>
              ))}
            </select>
          </label>
          <button type="submit" className="button secondary" disabled={busy}>{t('tenant.switch')}</button>
        </>
      )}
    </form>
  );
}
