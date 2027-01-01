import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { api, ApiError, unwrap, type Schemas } from '../api/client';
import { unwrapBlob } from '../api/download';
import { useAuth } from '../auth/AuthProvider';
import { errorMessageKey } from '../lib/errors';
import { useFormatters } from '../lib/format';
import { DownloadButtons } from './DownloadButtons';

// Post-migration validation report (Req 13.5): matched, mismatched, missing, and re-queued
// items, with the scope totals on each side (Req 13.1).

type Run = Schemas['ValidationRunOut'];
const OPEN = new Set(['requested', 'running']);

export function ValidationPanel({ jobId }: { jobId: string }) {
  const { t, i18n } = useTranslation();
  const auth = useAuth();
  const format = useFormatters();
  const [run, setRun] = useState<Run | null>(null);
  const [missing, setMissing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const path = { job_id: jobId };

  const load = useCallback(async () => {
    try {
      setRun((await unwrap(api.GET('/api/v1/jobs/{job_id}/validation', { params: { path: { job_id: jobId } } }))) as Run);
      setMissing(false);
    } catch (caught) {
      if (caught instanceof ApiError && caught.code === 'VALIDATION_NOT_FOUND') {
        setMissing(true);
        return;
      }
      setError(errorMessageKey(caught, i18n));
    }
  }, [jobId, i18n]);

  useEffect(() => {
    void load();
  }, [load]);

  async function request() {
    setBusy(true);
    setError(null);
    try {
      setRun(await unwrap(api.POST('/api/v1/jobs/{job_id}/validation', { params: { path }, body: {} })));
      setMissing(false);
    } catch (caught) {
      setError(errorMessageKey(caught, i18n));
    } finally {
      setBusy(false);
    }
  }

  const download = (fileFormat: 'csv' | 'pdf') => () =>
    unwrapBlob(
      api.GET('/api/v1/jobs/{job_id}/validation', {
        params: { path, query: { format: fileFormat } },
        parseAs: 'blob',
      }),
      `validation-${jobId}.${fileFormat}`,
    );
  const summary = run?.summary ?? {};
  const canWrite = auth.can('jobs:write');
  const downloads = [
    { label: t('reports.csv'), fetch: download('csv') },
    { label: t('reports.pdf'), fetch: download('pdf') },
  ];

  return (
    <section aria-labelledby="validation-title">
      <h3 id="validation-title">{t('reports.validation.title')}</h3>
      <p>{t('reports.validation.intro')}</p>
      {error && (
        <p className="banner error" role="alert">
          {t(error)}
        </p>
      )}
      <div className="toolbar">
        {canWrite && (
          <button
            type="button"
            className="button"
            disabled={busy || (run !== null && OPEN.has(run.status))}
            onClick={() => void request()}
          >
            {t('reports.validation.run')}
          </button>
        )}
        <button type="button" className="button secondary" onClick={() => void load()}>
          {t('reports.refresh')}
        </button>
      </div>
      {missing && <p>{t('reports.validation.none')}</p>}
      {run && (
        <>
          <p role="status">{t(`reports.statuses.${run.status}`)}</p>
          <dl className="summary">
            <dt>{t('reports.validation.matched')}</dt>
            <dd>{format.number(run.matched)}</dd>
            <dt>{t('reports.validation.mismatched')}</dt>
            <dd>{format.number(run.mismatched)}</dd>
            <dt>{t('reports.validation.missing')}</dt>
            <dd>{format.number(run.missing)}</dd>
            <dt>{t('reports.validation.requeued')}</dt>
            <dd>{format.number(run.requeued)}</dd>
            {summary.source_items !== undefined && (
              <>
                <dt>{t('reports.validation.sourceScope')}</dt>
                <dd>
                  {t('reports.validation.scope', {
                    items: format.number(summary.source_items ?? 0),
                    size: format.bytes(summary.source_bytes ?? 0),
                    folders: format.number(summary.source_folders ?? 0),
                  })}
                </dd>
                <dt>{t('reports.validation.destScope')}</dt>
                <dd>
                  {t('reports.validation.scope', {
                    items: format.number(summary.dest_items ?? 0),
                    size: format.bytes(summary.dest_bytes ?? 0),
                    folders: format.number(summary.dest_folders ?? 0),
                  })}
                </dd>
              </>
            )}
          </dl>
          {run.items.some((item) => item.outcome !== 'matched') && (
            <table className="table">
              <caption>{t('reports.validation.differences')}</caption>
              <thead>
                <tr>
                  <th scope="col">{t('reports.path')}</th>
                  <th scope="col">{t('reports.validation.outcome')}</th>
                  <th scope="col">{t('reports.reason')}</th>
                  <th scope="col">{t('reports.validation.requeuedColumn')}</th>
                </tr>
              </thead>
              <tbody>
                {run.items
                  .filter((item) => item.outcome !== 'matched')
                  .map((item) => (
                    <tr key={item.item_id} data-outcome={item.outcome}>
                      <td>
                        <bdi>{item.source_path}</bdi>
                      </td>
                      <td>{t(`reports.validation.outcomes.${item.outcome}`)}</td>
                      <td>
                        {(item.reason ?? '')
                          .split(',')
                          .filter(Boolean)
                          .map((reason) => t(`reports.validation.reasons.${reason}`, { defaultValue: reason }))
                          .join(', ')}
                      </td>
                      <td>{item.requeued ? t('common.yes') : t('common.no')}</td>
                    </tr>
                  ))}
              </tbody>
            </table>
          )}
          <DownloadButtons label={t('reports.downloads')} options={downloads} />
        </>
      )}
    </section>
  );
}
