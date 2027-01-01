import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Link, useParams } from 'react-router';
import { api, ApiError, unwrap, type Schemas } from '../api/client';
import { useAuth } from '../auth/AuthProvider';
import { ConfirmDialog } from '../components/ui/Dialog';
import { errorMessageKey } from '../lib/errors';
import { useFormatters } from '../lib/format';

// Batch rollback (Req 8.2-8.5): the preview with reversible and irreversible counts comes
// first, the rollback runs only after confirmation, and the report lists every item that
// could not be reversed.

type Preview = Schemas['RollbackPreviewOut'];
type Run = Schemas['RollbackRunOut'];

interface ReportItem {
  item_id: string;
  source_path: string;
  outcome: string;
  reasons: string[];
}

const FINISHED = new Set(['completed', 'failed']);

export function RollbackPage() {
  const { jobId = '', batchId = '' } = useParams();
  const { t, i18n } = useTranslation();
  const auth = useAuth();
  const format = useFormatters();
  const canWrite = auth.can('jobs:write');
  const [preview, setPreview] = useState<Preview | null>(null);
  const [run, setRun] = useState<Run | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);

  const path = { job_id: jobId, batch_id: batchId };

  const loadReport = useCallback(async () => {
    try {
      const report = await unwrap(
        api.GET('/api/v1/jobs/{job_id}/batches/{batch_id}/rollback/report', {
          params: { path: { job_id: jobId, batch_id: batchId } },
        }),
      );
      setRun(report);
    } catch (caught) {
      if (caught instanceof ApiError && caught.code === 'ROLLBACK_NOT_FOUND') {
        setRun(null);
        return;
      }
      throw caught;
    }
  }, [jobId, batchId]);

  const load = useCallback(async () => {
    const result = await unwrap(
      api.GET('/api/v1/jobs/{job_id}/batches/{batch_id}/rollback', {
        params: { path: { job_id: jobId, batch_id: batchId } },
      }),
    );
    setPreview(result);
    await loadReport();
  }, [jobId, batchId, loadReport]);

  useEffect(() => {
    load().catch((caught: unknown) => setError(errorMessageKey(caught, i18n)));
  }, [load, i18n]);

  async function rollBack() {
    setConfirming(false);
    setBusy(true);
    setError(null);
    try {
      const result = await unwrap(
        api.POST('/api/v1/jobs/{job_id}/batches/{batch_id}/rollback', {
          params: { path },
          body: { confirm: true },
        }),
      );
      setRun(result);
    } catch (caught) {
      setError(errorMessageKey(caught, i18n));
    } finally {
      setBusy(false);
    }
  }

  const refresh = () => {
    setError(null);
    load().catch((caught: unknown) => setError(errorMessageKey(caught, i18n)));
  };

  const irreversibleItems = preview?.items.filter((item) => !item.reversible) ?? [];
  const reportItems = ((run?.items ?? []) as unknown as ReportItem[]).filter(
    (item) => item.outcome !== 'nothing',
  );
  const open = run !== null && !FINISHED.has(run.status);

  return (
    <section aria-labelledby="rollback-title">
      <p>
        <Link to={`/jobs/${jobId}/batches`}>{t('common.back')}</Link>
      </p>
      <h2 id="rollback-title">{t('rollback.title')}</h2>
      <p>{t('rollback.intro')}</p>
      {error && (
        <p className="banner error" role="alert">
          {t(error)}
        </p>
      )}
      {preview === null && !error && <p>{t('common.loading')}</p>}
      {preview && (
        <>
          <h3>{t('rollback.previewTitle')}</h3>
          <dl className="summary">
            <dt>{t('rollback.total')}</dt>
            <dd>{format.number(preview.total)}</dd>
            <dt>{t('rollback.reversible')}</dt>
            <dd>{format.number(preview.reversible)}</dd>
            <dt>{t('rollback.irreversible')}</dt>
            <dd>{format.number(preview.irreversible)}</dd>
          </dl>
          {irreversibleItems.length > 0 && (
            <table className="table">
              <caption>{t('rollback.irreversibleItems')}</caption>
              <thead>
                <tr>
                  <th scope="col">{t('rollback.path')}</th>
                  <th scope="col">{t('rollback.reason')}</th>
                </tr>
              </thead>
              <tbody>
                {irreversibleItems.map((item) => (
                  <tr key={item.item_id}>
                    <td>
                      <bdi>{item.source_path}</bdi>
                    </td>
                    <td>
                      {item.reasons
                        .map((reason) => t(`rollback.reasons.${reason}`, { defaultValue: reason }))
                        .join(', ')}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {canWrite && (
            <div className="toolbar">
              <button
                type="button"
                className="button"
                onClick={() => setConfirming(true)}
                disabled={busy || open || preview.total === 0}
              >
                {t('rollback.start')}
              </button>
            </div>
          )}
        </>
      )}

      {run && (
        <section aria-labelledby="rollback-report-title">
          <h3 id="rollback-report-title">{t('rollback.reportTitle')}</h3>
          <p role="status">
            {t(`rollback.statuses.${run.status}`)}{' '}
            {FINISHED.has(run.status) &&
              t('rollback.summary', {
                reversed: format.number(run.reversed),
                irreversible: format.number(run.irreversible),
                failed: format.number(run.failed),
              })}
          </p>
          <button type="button" className="button secondary" onClick={refresh}>
            {t('rollback.refresh')}
          </button>
          {reportItems.length > 0 && (
            <table className="table">
              <caption className="visually-hidden">{t('rollback.reportTitle')}</caption>
              <thead>
                <tr>
                  <th scope="col">{t('rollback.path')}</th>
                  <th scope="col">{t('rollback.outcome')}</th>
                  <th scope="col">{t('rollback.reason')}</th>
                </tr>
              </thead>
              <tbody>
                {reportItems.map((item) => (
                  <tr key={item.item_id} data-outcome={item.outcome}>
                    <td>
                      <bdi>{item.source_path}</bdi>
                    </td>
                    <td>{t(`rollback.outcomes.${item.outcome}`, { defaultValue: item.outcome })}</td>
                    <td>
                      {item.reasons
                        .map((reason) => t(`rollback.reasons.${reason}`, { defaultValue: reason }))
                        .join(', ')}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </section>
      )}

      {preview && (
        <ConfirmDialog
          open={confirming}
          onOpenChange={setConfirming}
          title={t('rollback.confirmTitle')}
          description={t('rollback.confirmBody', {
            reversible: format.number(preview.reversible),
            irreversible: format.number(preview.irreversible),
          })}
          confirmLabel={t('rollback.confirm')}
          cancelLabel={t('common.cancel')}
          onConfirm={() => void rollBack()}
        />
      )}
    </section>
  );
}
