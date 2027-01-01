import { useEffect, useState, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { api, unwrap, type Schemas } from '../api/client';
import { CheckboxField, TextField } from '../components/Field';
import { errorMessageKey } from '../lib/errors';

// Residency_Policy (Req 14.1): the regions whose workers may run this workspace's jobs.
// A job with no live worker in a permitted region is blocked instead of running elsewhere.

type Residency = Schemas['ResidencyOut'];
const REGION = /^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$/;

/** Splits "eu-west, eu-central" into regions; invalid labels are returned separately. */
export function parseRegions(text: string): { regions: string[]; invalid: string[] } {
  const parts = text
    .split(/[\s,;]+/)
    .map((part) => part.trim().toLowerCase())
    .filter(Boolean);
  const regions = [...new Set(parts.filter((part) => REGION.test(part)))];
  return { regions, invalid: parts.filter((part) => !REGION.test(part)) };
}

export function ResidencyPage() {
  const { t, i18n } = useTranslation();
  const [current, setCurrent] = useState<Residency | null>(null);
  const [enabled, setEnabled] = useState(false);
  const [regions, setRegions] = useState('');
  const [fieldError, setFieldError] = useState<string | undefined>();
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);

  useEffect(() => {
    unwrap(api.GET('/api/v1/residency'))
      .then((result) => {
        setCurrent(result);
        setEnabled(result.enabled);
        setRegions(result.allowed_regions.join(', '));
      })
      .catch((caught: unknown) => setError(errorMessageKey(caught, i18n)));
  }, [i18n]);

  async function save(event: FormEvent) {
    event.preventDefault();
    setSaved(false);
    setError(null);
    const parsed = parseRegions(regions);
    if (enabled && (parsed.invalid.length > 0 || parsed.regions.length === 0)) {
      setFieldError(t('residency.invalidRegions'));
      return;
    }
    setFieldError(undefined);
    try {
      const result = await unwrap(
        api.PUT('/api/v1/residency', {
          body: { enabled, allowed_regions: enabled ? parsed.regions : [] },
        }),
      );
      setCurrent(result);
      setRegions(result.allowed_regions.join(', '));
      setSaved(true);
    } catch (caught) {
      setError(errorMessageKey(caught, i18n));
    }
  }

  return (
    <section aria-labelledby="residency-title">
      <h2 id="residency-title">{t('residency.title')}</h2>
      <p>{t('residency.intro')}</p>
      {error && (
        <p className="banner error" role="alert">
          {t(error)}
        </p>
      )}
      {saved && (
        <p className="banner info" role="status">
          {t('residency.saved')}
        </p>
      )}
      {current === null && !error && <p>{t('common.loading')}</p>}
      {current && (
        <form onSubmit={(event) => void save(event)} noValidate>
          <CheckboxField id="residency-enabled" label={t('residency.enabled')} checked={enabled} onChange={setEnabled} />
          {enabled && (
            <TextField
              id="residency-regions"
              label={t('residency.regions')}
              hint={t('residency.regionsHint')}
              required
              value={regions}
              error={fieldError}
              onChange={(event) => setRegions(event.target.value)}
            />
          )}
          <p>
            {current.worker_regions.length === 0
              ? t('residency.noWorkers')
              : t('residency.workers', { regions: current.worker_regions.join(', ') })}
          </p>
          <button type="submit" className="button">
            {t('residency.save')}
          </button>
        </form>
      )}
    </section>
  );
}
