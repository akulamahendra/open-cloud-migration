import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { api, ApiError, unwrap, type Schemas } from '../api/client';
import { unwrapBlob } from '../api/download';
import { useAuth } from '../auth/AuthProvider';
import { errorMessageKey } from '../lib/errors';
import { useFormatters } from '../lib/format';
import { DownloadButtons } from './DownloadButtons';

// Pre-migration Assessment_Report (Req 11.1-11.7): built by a worker from source metadata
// only; shown here with its risks, path problems, unsupported items, and shares.

type Report = Schemas['ReportOut'];

interface Row {
  [key: string]: string | number | boolean | null | undefined;
}

export interface AssessmentData {
  total_items: number;
  total_bytes: number;
  total_versions: number;
  items_with_versions: number;
  dest_quota_free: number | null;
  counts_by_type: Record<string, number>;
  largest: Row[];
  unsupported: Row[];
  path_violations: Row[];
  shares: Row[];
  risks: Row[];
}

const SHOWN = 100;
const OPEN = new Set(['requested', 'running']);

interface TableProps {
  caption: string;
  columns: [string, string][];
  rows: Row[];
}

function Table({ caption, columns, rows }: TableProps) {
  const { t } = useTranslation();
  if (rows.length === 0) return null;
  return (
    <table className="table">
      <caption>
        {caption}
        {rows.length > SHOWN && ` ${t('reports.firstRows', { count: SHOWN })}`}
      </caption>
      <thead>
        <tr>
          {columns.map(([key, label]) => (
            <th key={key} scope="col">
              {label}
            </th>
          ))}
        </tr>
      </thead>
      <tbody>
        {rows.slice(0, SHOWN).map((row, index) => (
          <tr key={index}>
            {columns.map(([key]) => (
              <td key={key}>
                <bdi>{row[key] == null ? '' : String(row[key])}</bdi>
              </td>
            ))}
          </tr>
        ))}
      </tbody>
    </table>
  );
}

export function AssessmentPanel({ jobId }: { jobId: string }) {
  const { t, i18n } = useTranslation();
  const auth = useAuth();
  const format = useFormatters();
  const [report, setReport] = useState<Report | null>(null);
  const [missing, setMissing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const path = { job_id: jobId };

  const load = useCallback(async () => {
    try {
      setReport(
        (await unwrap(api.GET('/api/v1/jobs/{job_id}/assessment', { params: { path: { job_id: jobId } } }))) as Report,
      );
      setMissing(false);
    } catch (caught) {
      if (caught instanceof ApiError && caught.code === 'ASSESSMENT_NOT_FOUND') {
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
      setReport(await unwrap(api.POST('/api/v1/jobs/{job_id}/assessment', { params: { path } })));
      setMissing(false);
    } catch (caught) {
      setError(errorMessageKey(caught, i18n));
    } finally {
      setBusy(false);
    }
  }

  const data = report?.status === 'completed' ? (report.data as unknown as AssessmentData) : null;
  const download = (fileFormat: 'csv' | 'pdf') => () =>
    unwrapBlob(
      api.GET('/api/v1/jobs/{job_id}/assessment', {
        params: { path, query: { format: fileFormat } },
        parseAs: 'blob',
      }),
      `assessment-${jobId}.${fileFormat}`,
    );

  const canWrite = auth.can('jobs:write');
  const downloads = [
    { label: t('reports.csv'), fetch: download('csv') },
    { label: t('reports.pdf'), fetch: download('pdf') },
  ];
  const label = (group: string, value: unknown) =>
    t(`reports.assessment.${group}.${String(value)}`, { defaultValue: String(value) });
  const tables: TableProps[] = data
    ? [
        {
          caption: t('reports.assessment.risks'),
          columns: [
            ['kind', t('reports.assessment.kind')],
            ['path', t('reports.path')],
            ['principal', t('reports.assessment.principal')],
            ['reason', t('reports.reason')],
          ],
          rows: data.risks.map((risk) => ({ ...risk, kind: label('riskKinds', risk.kind) })),
        },
        {
          caption: t('reports.assessment.pathViolations'),
          columns: [
            ['path', t('reports.path')],
            ['projected_path', t('reports.assessment.projectedPath')],
            ['reason', t('reports.reason')],
          ],
          rows: data.path_violations.map((row) => ({ ...row, reason: label('violations', row.reason) })),
        },
        {
          caption: t('reports.assessment.unsupported'),
          columns: [
            ['path', t('reports.path')],
            ['feature', t('reports.assessment.feature')],
            ['fallback', t('reports.assessment.fallback')],
          ],
          rows: data.unsupported,
        },
        {
          caption: t('reports.assessment.shares'),
          columns: [
            ['path', t('reports.path')],
            ['principal', t('reports.assessment.principal')],
            ['principal_type', t('reports.assessment.principalType')],
            ['role', t('reports.assessment.role')],
          ],
          rows: data.shares,
        },
        {
          caption: t('reports.assessment.largest'),
          columns: [
            ['path', t('reports.path')],
            ['size', t('reports.assessment.size')],
          ],
          rows: data.largest.map((row) => ({ ...row, size: format.bytes(Number(row.size)) })),
        },
      ]
    : [];

  return (
    <section aria-labelledby="assessment-title">
      <h3 id="assessment-title">{t('reports.assessment.title')}</h3>
      <p>{t('reports.assessment.intro')}</p>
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
            disabled={busy || (report !== null && OPEN.has(report.status))}
            onClick={() => void request()}
          >
            {t('reports.assessment.run')}
          </button>
        )}
        <button type="button" className="button secondary" onClick={() => void load()}>
          {t('reports.refresh')}
        </button>
      </div>
      {missing && <p>{t('reports.assessment.none')}</p>}
      {report && (
        <p role="status">
          {t(`reports.statuses.${report.status}`)}
          {report.finished_at && ` ${format.dateTime(report.finished_at)}`}
        </p>
      )}
      {data && (
        <>
          <dl className="summary">
            <dt>{t('reports.assessment.items')}</dt>
            <dd>{format.number(data.total_items)}</dd>
            <dt>{t('reports.assessment.size')}</dt>
            <dd>{format.bytes(data.total_bytes)}</dd>
            <dt>{t('reports.assessment.versions')}</dt>
            <dd>{format.number(data.total_versions)}</dd>
            <dt>{t('reports.assessment.quota')}</dt>
            <dd>{data.dest_quota_free == null ? t('reports.none') : format.bytes(data.dest_quota_free)}</dd>
            {Object.entries(data.counts_by_type).map(([type, count]) => (
              <div key={type} className="summary-row">
                <dt>{t('reports.assessment.ofType', { type })}</dt>
                <dd>{format.number(count)}</dd>
              </div>
            ))}
          </dl>
          {tables.map((table) => (
            <Table key={table.caption} {...table} />
          ))}
          <DownloadButtons label={t('reports.downloads')} options={downloads} />
        </>
      )}
    </section>
  );
}
