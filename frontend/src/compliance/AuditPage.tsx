import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { api, unwrap, type Schemas } from '../api/client';
import { saveFile, unwrapBlob } from '../api/download';
import { TextField } from '../components/Field';
import { errorMessageKey } from '../lib/errors';
import { useFormatters } from '../lib/format';

// Audit_Log viewer and export (Req 12.4, 14.6). Entries are read-only; the export reports
// the SHA-256 the server computed and the one computed here from the downloaded bytes.

type Page = Schemas['Page_AuditEntryOut_'];
const PAGE_SIZE = 50;

export interface AuditFilter {
  since: string; // datetime-local value, in the browser's time zone
  until: string;
  action: string;
}

/** A `datetime-local` value as an ISO instant with offset, or undefined when blank. */
export function toInstant(local: string): string | undefined {
  if (!local) return undefined;
  const date = new Date(local);
  return Number.isNaN(date.getTime()) ? undefined : date.toISOString();
}

export async function sha256Hex(blob: Blob): Promise<string> {
  const digest = await crypto.subtle.digest('SHA-256', await blob.arrayBuffer());
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, '0')).join('');
}

export function AuditPage() {
  const { t, i18n } = useTranslation();
  const format = useFormatters();
  const [filter, setFilter] = useState<AuditFilter>({ since: '', until: '', action: '' });
  const [applied, setApplied] = useState<AuditFilter>(filter);
  const [offset, setOffset] = useState(0);
  const [page, setPage] = useState<Page | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [exported, setExported] = useState<{ digest: string; verified: boolean; count: string } | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(
    () =>
      unwrap(
        api.GET('/api/v1/audit', {
          params: {
            query: {
              limit: PAGE_SIZE,
              offset,
              since: toInstant(applied.since),
              until: toInstant(applied.until),
              action: applied.action.trim() || undefined,
            },
          },
        }),
      ),
    [applied, offset],
  );

  useEffect(() => {
    let active = true;
    load()
      .then((result) => active && setPage(result))
      .catch((caught: unknown) => active && setError(errorMessageKey(caught, i18n)));
    return () => {
      active = false;
    };
  }, [load, i18n]);

  function search(event: FormEvent) {
    event.preventDefault();
    setError(null);
    setOffset(0);
    setApplied(filter);
  }

  async function exportLog(fileFormat: 'jsonl' | 'csv') {
    setBusy(true);
    setError(null);
    setExported(null);
    try {
      const file = await unwrapBlob(
        api.GET('/api/v1/audit/export', {
          params: {
            query: { format: fileFormat, since: toInstant(applied.since), until: toInstant(applied.until) },
          },
          parseAs: 'blob',
        }),
        `audit-log.${fileFormat}`,
      );
      const reported = file.response.headers.get('X-Content-SHA256') ?? '';
      const local = await sha256Hex(file.blob);
      setExported({
        digest: reported,
        verified: reported === local,
        count: file.response.headers.get('X-Audit-Entries') ?? '0',
      });
      saveFile(file);
    } catch (caught) {
      setError(errorMessageKey(caught, i18n));
    } finally {
      setBusy(false);
    }
  }

  return (
    <section aria-labelledby="audit-title">
      <h2 id="audit-title">{t('audit.title')}</h2>
      <p>{t('audit.intro')}</p>
      <form onSubmit={search} className="filters">
        <TextField
          id="audit-since"
          label={t('audit.since')}
          type="datetime-local"
          value={filter.since}
          onChange={(event) => setFilter({ ...filter, since: event.target.value })}
        />
        <TextField
          id="audit-until"
          label={t('audit.until')}
          type="datetime-local"
          value={filter.until}
          onChange={(event) => setFilter({ ...filter, until: event.target.value })}
        />
        <TextField
          id="audit-action"
          label={t('audit.action')}
          value={filter.action}
          onChange={(event) => setFilter({ ...filter, action: event.target.value })}
        />
        <button type="submit" className="button">
          {t('audit.search')}
        </button>
      </form>
      <div className="toolbar" role="group" aria-label={t('audit.export')}>
        <button type="button" className="button secondary" disabled={busy} onClick={() => void exportLog('jsonl')}>
          {t('audit.exportJsonl')}
        </button>
        <button type="button" className="button secondary" disabled={busy} onClick={() => void exportLog('csv')}>
          {t('audit.exportCsv')}
        </button>
      </div>
      {exported && (
        <p className={`banner ${exported.verified ? 'info' : 'error'}`} role="status">
          {t(exported.verified ? 'audit.exportVerified' : 'audit.exportMismatch', {
            count: Number(exported.count),
            digest: exported.digest,
          })}
        </p>
      )}
      {error && (
        <p className="banner error" role="alert">
          {t(error)}
        </p>
      )}
      {page === null && !error && <p>{t('common.loading')}</p>}
      {page && page.items.length === 0 && <p>{t('audit.empty')}</p>}
      {page && page.items.length > 0 && (
        <>
          <table className="table">
            <caption>{t('audit.caption', { total: format.number(page.total) })}</caption>
            <thead>
              <tr>
                <th scope="col">{t('audit.time')}</th>
                <th scope="col">{t('audit.actor')}</th>
                <th scope="col">{t('audit.action')}</th>
                <th scope="col">{t('audit.details')}</th>
              </tr>
            </thead>
            <tbody>
              {page.items.map((entry) => (
                <tr key={entry.id}>
                  <td>{format.dateTime(entry.ts)}</td>
                  <td>
                    <bdi>{entry.actor}</bdi>
                  </td>
                  <td>
                    <code>{entry.action}</code>
                  </td>
                  <td>
                    <code className="details">{JSON.stringify(entry.details)}</code>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          <div className="toolbar">
            <button
              type="button"
              className="button secondary"
              disabled={offset === 0}
              onClick={() => setOffset(Math.max(offset - PAGE_SIZE, 0))}
            >
              {t('audit.newer')}
            </button>
            <button
              type="button"
              className="button secondary"
              disabled={offset + PAGE_SIZE >= page.total}
              onClick={() => setOffset(offset + PAGE_SIZE)}
            >
              {t('audit.older')}
            </button>
          </div>
        </>
      )}
    </section>
  );
}
