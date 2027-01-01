import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { api, unwrap, type Schemas } from '../api/client';
import { CheckboxField, TextField } from '../components/Field';
import { Select } from '../components/ui/Select';
import { errorMessageKey } from '../lib/errors';
import { useFormatters } from '../lib/format';
import { OffboardingPanel } from './OffboardingPanel';
import { PROVIDERS, type Provider } from './providers';

// SaaS management (Req 17): apps found through OAuth grants and SSO (17.1), license
// assignments per user (17.2) flagged inactive after N days without a sign-in (17.3), the
// monthly cost of inactive licenses from the prices entered here (17.5), and offboarding
// plans that run only after confirmation (17.4).

type Summary = Schemas['SaaSSummaryOut'];
type Apps = Schemas['Page_SaaSAppOut_'];
type Licenses = Schemas['Page_LicenseOut_'];
type Connector = Schemas['ConnectorOut'];
export const DEFAULT_INACTIVE_DAYS = 90;
const PAGE_SIZE = 50;

/** Parses the threshold field; null when it is not a whole number from 1 to 3650. */
export function parseDays(text: string): number | null {
  if (!/^\d+$/.test(text.trim())) return null;
  const days = Number(text.trim());
  return days >= 1 && days <= 3650 ? days : null;
}

/** The PUT /saas/prices body for a price field; a blank field clears the price. */
export function priceBody(
  provider: Provider,
  sku: string,
  text: string,
): Schemas['LicensePricePut'] | null {
  const value = text.trim().replace(',', '.');
  if (value === '') return { provider, sku, unit_price: null };
  if (!/^\d{1,7}(\.\d{1,2})?$/.test(value)) return null;
  return { provider, sku, unit_price: value };
}

export function SaaSPage() {
  const { t, i18n } = useTranslation();
  const format = useFormatters();
  const [daysText, setDaysText] = useState(String(DEFAULT_INACTIVE_DAYS));
  const [days, setDays] = useState(DEFAULT_INACTIVE_DAYS);
  const [inactiveOnly, setInactiveOnly] = useState(true);
  const [summary, setSummary] = useState<Summary | null>(null);
  const [apps, setApps] = useState<Apps | null>(null);
  const [licenses, setLicenses] = useState<Licenses | null>(null);
  const [connectors, setConnectors] = useState<Connector[]>([]);
  const [syncConnector, setSyncConnector] = useState('');
  const [syncProvider, setSyncProvider] = useState<Provider>('microsoft');
  const [prices, setPrices] = useState<Record<string, string>>({});
  const [priceErrors, setPriceErrors] = useState<Record<string, string>>({});
  const [daysError, setDaysError] = useState<string | undefined>();
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const load = useCallback(async () => {
    const [nextSummary, nextApps, nextLicenses, nextConnectors] = await Promise.all([
      unwrap(api.GET('/api/v1/saas/summary', { params: { query: { inactive_days: days } } })),
      unwrap(api.GET('/api/v1/saas/apps', { params: { query: { limit: PAGE_SIZE } } })),
      unwrap(
        api.GET('/api/v1/saas/licenses', {
          params: {
            query: { limit: PAGE_SIZE, inactive_days: days, inactive: inactiveOnly ? true : undefined },
          },
        }),
      ),
      unwrap(api.GET('/api/v1/connectors', { params: { query: { limit: 200 } } })),
    ]);
    setSummary(nextSummary);
    setApps(nextApps);
    setLicenses(nextLicenses);
    setConnectors(nextConnectors.items);
    setPrices(
      Object.fromEntries(
        nextSummary.skus.map((s) => [`${s.provider}/${s.sku}`, s.unit_price === null ? '' : s.unit_price.toFixed(2)]),
      ),
    );
    setSyncConnector((current) => current || nextConnectors.items[0]?.id || '');
  }, [days, inactiveOnly]);

  useEffect(() => {
    load().catch((caught: unknown) => setError(errorMessageKey(caught, i18n)));
  }, [load, i18n]);

  function applyDays(event: FormEvent) {
    event.preventDefault();
    const parsed = parseDays(daysText);
    if (parsed === null) {
      setDaysError(t('saas.daysInvalid'));
      return;
    }
    setDaysError(undefined);
    setDays(parsed);
  }

  async function sync(event: FormEvent) {
    event.preventDefault();
    setError(null);
    setNotice(null);
    if (!syncConnector) return;
    try {
      await unwrap(
        api.POST('/api/v1/saas/sync', { body: { connector_id: syncConnector, provider: syncProvider } }),
      );
      setNotice(t('saas.syncQueued'));
    } catch (caught) {
      setError(errorMessageKey(caught, i18n));
    }
  }

  async function savePrice(provider: Provider, sku: string) {
    const key = `${provider}/${sku}`;
    const body = priceBody(provider, sku, prices[key] ?? '');
    if (body === null) {
      setPriceErrors({ ...priceErrors, [key]: t('saas.priceInvalid') });
      return;
    }
    setPriceErrors({ ...priceErrors, [key]: '' });
    setError(null);
    try {
      await unwrap(api.PUT('/api/v1/saas/prices', { body }));
      setNotice(t('saas.priceSaved'));
      await load();
    } catch (caught) {
      setError(errorMessageKey(caught, i18n));
    }
  }

  const money = (value: number) => format.number(value, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const connectorOptions = connectors.map((c) => ({ value: c.id, label: c.name }));
  const providerOptions = PROVIDERS.map((p) => ({ value: p, label: t(`saas.providers.${p}`) }));

  return (
    <section aria-labelledby="saas-title">
      <h2 id="saas-title">{t('saas.title')}</h2>
      <p>{t('saas.intro')}</p>
      {error && (
        <p className="banner error" role="alert">
          {t(error)}
        </p>
      )}
      {notice && (
        <p className="banner info" role="status">
          {notice}
        </p>
      )}

      <h3>{t('saas.syncTitle')}</h3>
      {connectorOptions.length === 0 ? (
        <p>{t('saas.noConnectors')}</p>
      ) : (
        <form onSubmit={(event) => void sync(event)} className="filters">
          <Select
            id="saas-sync-connector"
            label={t('saas.connector')}
            value={syncConnector}
            options={connectorOptions}
            onValueChange={setSyncConnector}
          />
          <Select
            id="saas-sync-provider"
            label={t('saas.provider')}
            value={syncProvider}
            options={providerOptions}
            onValueChange={(value) => setSyncProvider(value as Provider)}
          />
          <button type="submit" className="button">
            {t('saas.sync')}
          </button>
        </form>
      )}

      <h3>{t('saas.summaryTitle')}</h3>
      <form onSubmit={applyDays} className="filters" noValidate>
        <TextField
          id="saas-days"
          label={t('saas.inactiveDays')}
          hint={t('saas.inactiveDaysHint')}
          inputMode="numeric"
          value={daysText}
          error={daysError}
          onChange={(event) => setDaysText(event.target.value)}
        />
        <button type="submit" className="button secondary">
          {t('saas.apply')}
        </button>
      </form>
      {summary === null && !error && <p>{t('common.loading')}</p>}
      {summary && (
        <>
          <dl className="summary">
            <dt>{t('saas.apps')}</dt>
            <dd>{format.number(summary.apps)}</dd>
            <dt>{t('saas.licenses')}</dt>
            <dd>{format.number(summary.licenses)}</dd>
            <dt>{t('saas.inactiveLicenses', { days: summary.inactive_days })}</dt>
            <dd>{format.number(summary.inactive)}</dd>
            <dt>{t('saas.monthlyCost')}</dt>
            <dd>{money(summary.monthly_inactive_cost)}</dd>
          </dl>
          {summary.unpriced_inactive > 0 && (
            <p className="banner warning" role="status">
              {t('saas.unpriced', { count: summary.unpriced_inactive })}
            </p>
          )}
          {summary.skus.length > 0 && (
            <table className="table">
              <caption>{t('saas.skuCaption')}</caption>
              <thead>
                <tr>
                  <th scope="col">{t('saas.sku')}</th>
                  <th scope="col">{t('saas.licenses')}</th>
                  <th scope="col">{t('saas.inactive')}</th>
                  <th scope="col">{t('saas.price')}</th>
                  <th scope="col">{t('saas.cost')}</th>
                </tr>
              </thead>
              <tbody>
                {summary.skus.map((sku) => {
                  const key = `${sku.provider}/${sku.sku}`;
                  const fieldId = `saas-price-${sku.provider}-${sku.sku}`.replace(/[^A-Za-z0-9_-]/g, '_');
                  return (
                    <tr key={key}>
                      <th scope="row">
                        <bdi>{sku.sku_name ?? sku.sku}</bdi>
                        <span className="hint"> {t(`saas.providers.${sku.provider}`)}</span>
                      </th>
                      <td>{format.number(sku.licenses)}</td>
                      <td>{format.number(sku.inactive)}</td>
                      <td>
                        <form
                          className="inline-form"
                          onSubmit={(event) => {
                            event.preventDefault();
                            void savePrice(sku.provider, sku.sku);
                          }}
                        >
                          <TextField
                            id={fieldId}
                            label={t('saas.priceFor', { sku: sku.sku_name ?? sku.sku })}
                            inputMode="decimal"
                            value={prices[key] ?? ''}
                            error={priceErrors[key] || undefined}
                            onChange={(event) => setPrices({ ...prices, [key]: event.target.value })}
                          />
                          <button type="submit" className="button secondary">
                            {t('saas.savePrice')}
                          </button>
                        </form>
                      </td>
                      <td>{money(sku.monthly_cost)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
        </>
      )}

      <h3>{t('saas.licensesTitle')}</h3>
      <CheckboxField
        id="saas-inactive-only"
        label={t('saas.inactiveOnly')}
        checked={inactiveOnly}
        onChange={setInactiveOnly}
      />
      {licenses && licenses.items.length === 0 && <p>{t('saas.noLicenses')}</p>}
      {licenses && licenses.items.length > 0 && (
        <table className="table">
          <caption>{t('saas.licenseCaption', { shown: licenses.items.length, total: licenses.total })}</caption>
          <thead>
            <tr>
              <th scope="col">{t('saas.user')}</th>
              <th scope="col">{t('saas.sku')}</th>
              <th scope="col">{t('saas.lastSignIn')}</th>
              <th scope="col">{t('saas.status')}</th>
            </tr>
          </thead>
          <tbody>
            {licenses.items.map((lic) => (
              <tr key={lic.id}>
                <td>
                  <bdi>{lic.user}</bdi>
                </td>
                <td>
                  <bdi>{lic.sku_name ?? lic.sku}</bdi>
                </td>
                <td>{lic.last_sign_in ? format.dateTime(lic.last_sign_in) : t('saas.never')}</td>
                <td>{lic.inactive ? t('saas.inactive') : t('saas.active')}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      <h3>{t('saas.appsTitle')}</h3>
      {apps && apps.items.length === 0 && <p>{t('saas.noApps')}</p>}
      {apps && apps.items.length > 0 && (
        <table className="table">
          <caption>{t('saas.appCaption', { shown: apps.items.length, total: apps.total })}</caption>
          <thead>
            <tr>
              <th scope="col">{t('saas.app')}</th>
              <th scope="col">{t('saas.provider')}</th>
              <th scope="col">{t('saas.source')}</th>
              <th scope="col">{t('saas.users')}</th>
              <th scope="col">{t('saas.scopes')}</th>
            </tr>
          </thead>
          <tbody>
            {apps.items.map((app) => (
              <tr key={app.id}>
                <td>
                  <bdi>{app.name}</bdi>
                </td>
                <td>{t(`saas.providers.${app.provider}`)}</td>
                <td>{t(`saas.sources.${app.source}`)}</td>
                <td>{format.number(app.users)}</td>
                <td>
                  <code className="details">{app.scopes.join(' ')}</code>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      <OffboardingPanel connectors={connectors} />
    </section>
  );
}
