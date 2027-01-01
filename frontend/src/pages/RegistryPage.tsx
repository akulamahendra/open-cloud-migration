import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { api, unwrap, type Schemas } from '../api/client';

export function RegistryPage() {
  const { t } = useTranslation();
  const [entries, setEntries] = useState<Schemas['Entry'][] | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  const [installed, setInstalled] = useState<string[]>([]);

  useEffect(() => {
    let active = true;
    unwrap(api.GET('/api/v1/plugins/registry')).then(
      result => { if (active) setEntries(result.entries); },
      () => { if (active) setError(true); },
    );
    return () => { active = false; };
  }, []);

  async function install(entry: Schemas['Entry']) {
    if (!window.confirm(t('registry.confirm', { name: entry.name, version: entry.version }))) return;
    setBusy(true);
    setError(false);
    try {
      await unwrap(api.POST('/api/v1/plugins', { params: { query: { registry_sha256: entry.sha256 } } }));
      setInstalled(current => [...current, entry.sha256]);
    } catch {
      setError(true);
    } finally {
      setBusy(false);
    }
  }

  return (
    <section>
      <h2>{t('registry.title')}</h2>
      {error && <p role="alert">{t('registry.error')}</p>}
      {!entries && !error && <p>{t('common.loading')}</p>}
      {entries?.length === 0 && <p>{t('registry.empty')}</p>}
      {entries?.map(entry => (
        <article key={entry.sha256}>
          <h3>{entry.name} {entry.version}</h3>
          <p>{entry.author} · {entry.license}</p>
          <p>{t('registry.compat', { versions: entry.platform_compat })}</p>
          <p>{entry.operations.join(', ')}</p>
          {installed.includes(entry.sha256)
            ? <p role="status">{t('registry.installed')}</p>
            : <button className="button primary" type="button" disabled={busy} onClick={() => void install(entry)}>
                {t('registry.install')}
              </button>}
        </article>
      ))}
    </section>
  );
}
