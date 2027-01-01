import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { api, ApiError, unwrap, type Schemas } from '../api/client';
import { useAuth } from '../auth/AuthProvider';
import { TextField } from '../components/Field';
import { errorMessageKey } from '../lib/errors';
import { useFormatters } from '../lib/format';

// Cost_Estimator (Req 25.2-25.4): estimated duration, worker hours, egress, and cost with
// optional unit prices; once the job finishes, the actuals appear next to the estimate.

type Estimate = Schemas['CostEstimateOut'];
type EstimateBody = Schemas['EstimateRequest'];

export interface PriceDraft {
  computePrice: string;
  egressPrice: string;
  currency: string;
  workers: string;
}

/** The request body for a price draft; blank fields are left to the server defaults. */
export function estimateBody(draft: PriceDraft): EstimateBody {
  const body: EstimateBody = { egress_billed: true };
  const compute = Number.parseFloat(draft.computePrice);
  const egress = Number.parseFloat(draft.egressPrice);
  const workers = Number.parseInt(draft.workers, 10);
  if (draft.computePrice.trim() && Number.isFinite(compute)) body.compute_price = compute;
  if (draft.egressPrice.trim() && Number.isFinite(egress)) body.egress_price = egress;
  if (draft.currency.trim()) body.currency = draft.currency.trim().toUpperCase();
  if (draft.workers.trim() && Number.isFinite(workers)) body.workers = workers;
  return body;
}

export function EstimatePanel({ jobId }: { jobId: string }) {
  const { t, i18n } = useTranslation();
  const auth = useAuth();
  const format = useFormatters();
  const [estimate, setEstimate] = useState<Estimate | null>(null);
  const [draft, setDraft] = useState<PriceDraft>({ computePrice: '', egressPrice: '', currency: '', workers: '' });
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      setEstimate(await unwrap(api.GET('/api/v1/jobs/{job_id}/estimate', { params: { path: { job_id: jobId } } })));
    } catch (caught) {
      if (caught instanceof ApiError && caught.code === 'ESTIMATE_NOT_FOUND') return;
      setError(errorMessageKey(caught, i18n));
    }
  }, [jobId, i18n]);

  useEffect(() => {
    void load();
  }, [load]);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      setEstimate(
        await unwrap(
          api.POST('/api/v1/jobs/{job_id}/estimate', {
            params: { path: { job_id: jobId } },
            body: estimateBody(draft),
          }),
        ),
      );
    } catch (caught) {
      setError(errorMessageKey(caught, i18n));
    } finally {
      setBusy(false);
    }
  }

  const hours = (seconds: number | null | undefined) =>
    seconds == null ? t('reports.none') : t('reports.hours', { value: format.number(seconds / 3600, { maximumFractionDigits: 2 }) });
  const money = (value: number | null | undefined) =>
    value == null
      ? t('reports.none')
      : estimate?.currency
        ? format.number(value, { style: 'currency', currency: estimate.currency })
        : format.number(value, { maximumFractionDigits: 2 });
  const canWrite = auth.can('jobs:write');
  const decimal = (value: number | null | undefined) =>
    value == null ? t('reports.none') : format.number(value, { maximumFractionDigits: 2 });

  return (
    <section aria-labelledby="estimate-title">
      <h3 id="estimate-title">{t('reports.estimate.title')}</h3>
      <p>{t('reports.estimate.intro')}</p>
      {error && (
        <p className="banner error" role="alert">
          {t(error)}
        </p>
      )}
      {canWrite && (
        <form onSubmit={(event) => void submit(event)} noValidate>
          <TextField
            id="estimate-compute-price"
            label={t('reports.estimate.computePrice')}
            inputMode="decimal"
            value={draft.computePrice}
            onChange={(event) => setDraft({ ...draft, computePrice: event.target.value })}
          />
          <TextField
            id="estimate-egress-price"
            label={t('reports.estimate.egressPrice')}
            inputMode="decimal"
            value={draft.egressPrice}
            onChange={(event) => setDraft({ ...draft, egressPrice: event.target.value })}
          />
          <TextField
            id="estimate-currency"
            label={t('reports.estimate.currency')}
            hint={t('reports.estimate.currencyHint')}
            maxLength={3}
            value={draft.currency}
            onChange={(event) => setDraft({ ...draft, currency: event.target.value })}
          />
          <TextField
            id="estimate-workers"
            label={t('reports.estimate.workers')}
            hint={t('reports.estimate.workersHint')}
            inputMode="numeric"
            value={draft.workers}
            onChange={(event) => setDraft({ ...draft, workers: event.target.value })}
          />
          <button type="submit" className="button" disabled={busy}>
            {t('reports.estimate.run')}
          </button>
        </form>
      )}
      {estimate === null && !error && <p>{t('reports.estimate.none')}</p>}
      {estimate && (
        <table className="table">
          <caption>{t('reports.estimate.resultCaption')}</caption>
          <thead>
            <tr>
              <th scope="col">{t('reports.estimate.metric')}</th>
              <th scope="col">{t('reports.estimate.estimated')}</th>
              <th scope="col">{t('reports.estimate.actual')}</th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <th scope="row">{t('reports.estimate.duration')}</th>
              <td>{hours(estimate.duration_s)}</td>
              <td>{hours(estimate.actual_duration_s)}</td>
            </tr>
            <tr>
              <th scope="row">{t('reports.estimate.computeHours')}</th>
              <td>{decimal(estimate.compute_hours)}</td>
              <td>{decimal(estimate.actual_compute_hours)}</td>
            </tr>
            <tr>
              <th scope="row">{t('reports.estimate.egress')}</th>
              <td>{format.bytes(estimate.egress_bytes)}</td>
              <td>{estimate.actual_egress_bytes == null ? t('reports.none') : format.bytes(estimate.actual_egress_bytes)}</td>
            </tr>
            <tr>
              <th scope="row">{t('reports.estimate.cost')}</th>
              <td>{money(estimate.cost)}</td>
              <td>{money(estimate.actual_cost)}</td>
            </tr>
          </tbody>
        </table>
      )}
    </section>
  );
}
