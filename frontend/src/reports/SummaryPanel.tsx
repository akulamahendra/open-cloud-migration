import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { api, unwrap, type Schemas } from '../api/client';
import { unwrapBlob } from '../api/download';
import { errorMessageKey } from '../lib/errors';
import { useFormatters } from '../lib/format';
import { DownloadButtons } from './DownloadButtons';
import { followProgress, type ProgressEvent } from './progress';

// Job summary (Req 12.1) with live progress (Req 12.6) and CSV/PDF exports (Req 12.3).

type Report = Schemas['JobReport'];
const TERMINAL = new Set(['completed', 'failed', 'cancelled']);

export function SummaryPanel({ jobId }: { jobId: string }) {
  const { t, i18n } = useTranslation();
  const format = useFormatters();
  const [report, setReport] = useState<Report | null>(null);
  const [live, setLive] = useState<ProgressEvent | null>(null);
  const [error, setError] = useState<string | null>(null);

  const loadReport = useCallback(
    () =>
      unwrap(api.GET('/api/v1/jobs/{job_id}/report', { params: { path: { job_id: jobId } } }))
        .then(setReport)
        .catch((caught: unknown) => setError(errorMessageKey(caught, i18n))),
    [jobId, i18n],
  );

  useEffect(() => {
    void loadReport();
  }, [loadReport]);

  useEffect(() => {
    if (!report || TERMINAL.has(report.status)) return;
    const controller = new AbortController();
    followProgress(jobId, setLive, controller.signal)
      .then(() => {
        if (!controller.signal.aborted) void loadReport();
      })
      .catch(() => {
        // The stream is best effort; the summary above stays valid.
      });
    return () => controller.abort();
    // Follow once per job; the report refresh at the end must not restart the stream.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [jobId, report === null]);

  const counts = live?.counts ?? report?.counts ?? {};
  const status = live?.status ?? report?.status;
  const path = { job_id: jobId };
  const exportFile = (kind: 'summary' | 'items', fileFormat: 'csv' | 'pdf') => () =>
    unwrapBlob(
      api.GET('/api/v1/jobs/{job_id}/report/export', {
        params: { path, query: { kind, format: fileFormat } },
        parseAs: 'blob',
      }),
      `job-${jobId}-${kind}.${fileFormat}`,
    );

  const downloads = [
    { label: t('reports.summary.summaryCsv'), fetch: exportFile('summary', 'csv') },
    { label: t('reports.summary.summaryPdf'), fetch: exportFile('summary', 'pdf') },
    { label: t('reports.summary.itemsCsv'), fetch: exportFile('items', 'csv') },
    { label: t('reports.summary.itemsPdf'), fetch: exportFile('items', 'pdf') },
  ];

  return (
    <section aria-labelledby="summary-title">
      <h3 id="summary-title">{t('reports.summary.title')}</h3>
      {error && (
        <p className="banner error" role="alert">
          {t(error)}
        </p>
      )}
      {!report && !error && <p>{t('common.loading')}</p>}
      {report && (
        <>
          <p role="status" aria-live="polite">
            {t('reports.summary.status', { status: t(`jobs.statuses.${status}`) })}
            {live && !TERMINAL.has(live.status) && ` ${t('reports.summary.live')}`}
          </p>
          <dl className="summary">
            <dt>{t('reports.summary.items')}</dt>
            <dd>{format.number(live?.total_items ?? report.total_items)}</dd>
            <dt>{t('reports.summary.bytes')}</dt>
            <dd>
              {t('reports.summary.bytesOf', {
                done: format.bytes(live?.bytes_done ?? report.bytes_done),
                total: format.bytes(live?.bytes_total ?? report.bytes_total),
              })}
            </dd>
            <dt>{t('reports.summary.duration')}</dt>
            <dd>
              {report.duration_s == null
                ? t('reports.none')
                : t('reports.seconds', { value: format.number(Math.round(report.duration_s)) })}
            </dd>
            <dt>{t('reports.summary.throughput')}</dt>
            <dd>
              {report.throughput_bytes_per_s == null
                ? t('reports.none')
                : t('reports.perSecond', { value: format.bytes(report.throughput_bytes_per_s) })}
            </dd>
          </dl>
          <table className="table">
            <caption>{t('reports.summary.byStatus')}</caption>
            <thead>
              <tr>
                <th scope="col">{t('reports.summary.itemStatus')}</th>
                <th scope="col">{t('reports.summary.count')}</th>
              </tr>
            </thead>
            <tbody>
              {Object.entries(counts).map(([name, count]) => (
                <tr key={name}>
                  <td>{t(`reports.itemStatuses.${name}`, { defaultValue: name })}</td>
                  <td>{format.number(count ?? 0)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {Object.keys(report.errors_by_code).length > 0 && (
            <table className="table">
              <caption>{t('reports.summary.errors')}</caption>
              <thead>
                <tr>
                  <th scope="col">{t('reports.summary.errorCode')}</th>
                  <th scope="col">{t('reports.summary.count')}</th>
                </tr>
              </thead>
              <tbody>
                {Object.entries(report.errors_by_code).map(([code, count]) => (
                  <tr key={code}>
                    <td>
                      <code>{code}</code>
                    </td>
                    <td>{format.number(count)}</td>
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
