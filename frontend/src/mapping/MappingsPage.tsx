import { useCallback, useEffect, useId, useState, type ChangeEvent, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { Link, useParams } from 'react-router';
import { api, ApiError, unwrap, type Schemas } from '../api/client';
import { getSession } from '../api/session';
import { useAuth } from '../auth/AuthProvider';
import { TextField } from '../components/Field';
import { errorMessageKey } from '../lib/errors';
import { useFormatters } from '../lib/format';

// Mapping review (Req 5.2, 5.3, 5.5): CSV upload and download, manual entry, exact email
// matching, confirmation, and the invalid flags that hold a job back (Req 5.4).

type MappingList = Schemas['MappingList'];
type Mapping = Schemas['UserMappingOut'];
/** One problem of a rejected CSV file, from the `MAPPING_CSV_INVALID` error details. */
interface CsvIssue {
  line: number;
  code: string;
  message: string;
  column: string | null;
}

/** The validity of a mapping: checked valid, flagged invalid, or not checked yet. */
export function validity(mapping: Pick<Mapping, 'valid'>): 'valid' | 'invalid' | 'unchecked' {
  if (mapping.valid === true) return 'valid';
  if (mapping.valid === false) return 'invalid';
  return 'unchecked';
}

/** The file's text; FileReader works in every browser and in jsdom. */
function readText(file: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result ?? ''));
    reader.onerror = () => reject(reader.error ?? new Error('read failed'));
    reader.readAsText(file);
  });
}

function csvIssues(error: unknown): CsvIssue[] {
  if (!(error instanceof ApiError) || error.code !== 'MAPPING_CSV_INVALID') return [];
  const details = error.details as { errors?: CsvIssue[] } | undefined;
  return details?.errors ?? [];
}

export function MappingsPage() {
  const { jobId = '' } = useParams();
  const { t, i18n } = useTranslation();
  const auth = useAuth();
  const format = useFormatters();
  const canWrite = auth.can('jobs:write');
  const fileId = useId();
  const [list, setList] = useState<MappingList | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [issues, setIssues] = useState<CsvIssue[]>([]);
  const [busy, setBusy] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [source, setSource] = useState('');
  const [dest, setDest] = useState('');

  const path = { job_id: jobId };

  const load = useCallback(async () => {
    const page = await unwrap(
      api.GET('/api/v1/jobs/{job_id}/mappings', { params: { path: { job_id: jobId } } }),
    );
    setList(page);
    setSelected(new Set());
  }, [jobId]);

  useEffect(() => {
    load().catch((caught: unknown) => setError(errorMessageKey(caught, i18n)));
  }, [load, i18n]);

  /** Runs one action, then reloads; failures become a translated banner. */
  async function run(action: () => Promise<string | null>) {
    setBusy(true);
    setError(null);
    setNotice(null);
    setIssues([]);
    try {
      const message = await action();
      await load();
      setNotice(message);
    } catch (caught) {
      setIssues(csvIssues(caught));
      setError(errorMessageKey(caught, i18n));
    } finally {
      setBusy(false);
    }
  }

  const autoMatch = () =>
    run(async () => {
      const result = await unwrap(
        api.POST('/api/v1/jobs/{job_id}/mappings/auto-match', { params: { path } }),
      );
      return t('mapping.autoMatched', { n: format.number(result.created + result.updated) });
    });

  const validate = () =>
    run(async () => {
      const result = await unwrap(
        api.POST('/api/v1/jobs/{job_id}/mappings/validate', { params: { path } }),
      );
      return result.directory_imported
        ? t('mapping.validated', { valid: result.valid, invalid: result.invalid })
        : t('mapping.directoryMissing');
    });

  const confirm = (all: boolean) =>
    run(async () => {
      await unwrap(
        api.POST('/api/v1/jobs/{job_id}/mappings/confirm', {
          params: { path },
          body: { all, source_identities: all ? [] : [...selected] },
        }),
      );
      return t('mapping.confirmedNotice');
    });

  const remove = (mapping: Mapping) =>
    run(async () => {
      await unwrap(
        api.DELETE('/api/v1/jobs/{job_id}/mappings/{mapping_id}', {
          params: { path: { job_id: jobId, mapping_id: mapping.id } },
        }),
      );
      return t('mapping.removed', { source: mapping.source_identity });
    });

  const add = (event: FormEvent) => {
    event.preventDefault();
    void run(async () => {
      await unwrap(
        api.PUT('/api/v1/jobs/{job_id}/mappings', {
          params: { path },
          body: { source_identity: source, dest_identity: dest },
        }),
      );
      setSource('');
      setDest('');
      return t('mapping.saved');
    });
  };

  const upload = (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    event.target.value = '';
    if (!file) return;
    void run(async () => {
      const csv = await readText(file);
      const result = await unwrap(
        api.POST('/api/v1/jobs/{job_id}/mappings/import', { params: { path }, body: { csv } }),
      );
      return t('mapping.imported', {
        created: result.created,
        updated: result.updated,
        unchanged: result.unchanged,
      });
    });
  };

  const download = async () => {
    setError(null);
    try {
      const session = getSession();
      const response = await globalThis.fetch(
        `${globalThis.location?.origin ?? ''}/api/v1/jobs/${encodeURIComponent(jobId)}/mappings/export`,
        { headers: session ? { Authorization: `Bearer ${session.accessToken}` } : {} },
      );
      if (!response.ok) throw new ApiError(response.status, {});
      const url = URL.createObjectURL(await response.blob());
      const link = document.createElement('a');
      link.href = url;
      link.download = `mappings-${jobId}.csv`;
      link.click();
      URL.revokeObjectURL(url);
    } catch (caught) {
      setError(errorMessageKey(caught, i18n));
    }
  };

  const toggle = (identity: string) =>
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(identity)) next.delete(identity);
      else next.add(identity);
      return next;
    });

  const gate = list?.gate;

  return (
    <section aria-labelledby="mapping-title">
      <p>
        <Link to="/">{t('common.back')}</Link>
      </p>
      <h2 id="mapping-title">{t('mapping.title')}</h2>
      <p>{t('mapping.intro')}</p>

      {gate?.required && (
        <p className={`banner ${gate.ready ? 'info' : 'warning'}`} role="status">
          {gate.ready
            ? t('mapping.gateReady')
            : t('mapping.gateBlocked', {
                unconfirmed: format.number(gate.unconfirmed),
                invalid: format.number(gate.invalid),
                unvalidated: format.number(gate.unvalidated),
                unmapped: format.number(gate.unmapped),
              })}
        </p>
      )}
      {error && (
        <div className="banner error" role="alert">
          <p>{t(error)}</p>
          {issues.length > 0 && (
            <ul aria-label={t('mapping.csvErrors')}>
              {issues.map((issue) => (
                <li key={`${issue.line}-${issue.code}-${issue.column ?? ''}`}>
                  {t('mapping.csvIssue', { line: issue.line, message: issue.message })}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
      {notice && (
        <p className="banner info" role="status">
          {notice}
        </p>
      )}

      <div className="toolbar">
        <button type="button" className="button secondary" onClick={() => void download()}>
          {t('mapping.download')}
        </button>
        {canWrite && (
          <>
            <label className="button secondary" htmlFor={fileId}>
              {t('mapping.upload')}
            </label>
            <input
              id={fileId}
              className="visually-hidden"
              type="file"
              accept=".csv,text/csv"
              onChange={upload}
              disabled={busy}
            />
            <button type="button" className="button secondary" onClick={autoMatch} disabled={busy}>
              {t('mapping.autoMatch')}
            </button>
            <button type="button" className="button secondary" onClick={validate} disabled={busy}>
              {t('mapping.validate')}
            </button>
            <button
              type="button"
              className="button"
              onClick={() => confirm(false)}
              disabled={busy || selected.size === 0}
            >
              {t('mapping.confirmSelected', { n: format.number(selected.size) })}
            </button>
            <button type="button" className="button" onClick={() => confirm(true)} disabled={busy}>
              {t('mapping.confirmAll')}
            </button>
          </>
        )}
      </div>

      {list === null && !error && <p>{t('common.loading')}</p>}
      {list && list.items.length === 0 && <p>{t('mapping.empty')}</p>}
      {list && list.items.length > 0 && (
        <table className="table">
          <caption className="visually-hidden">{t('mapping.title')}</caption>
          <thead>
            <tr>
              {canWrite && (
                <th scope="col">
                  <span className="visually-hidden">{t('mapping.select')}</span>
                </th>
              )}
              <th scope="col">{t('mapping.source')}</th>
              <th scope="col">{t('mapping.dest')}</th>
              <th scope="col">{t('mapping.method')}</th>
              <th scope="col">{t('mapping.confirmation')}</th>
              <th scope="col">{t('mapping.validity')}</th>
              {canWrite && (
                <th scope="col">
                  <span className="visually-hidden">{t('mapping.actions')}</span>
                </th>
              )}
            </tr>
          </thead>
          <tbody>
            {list.items.map((mapping) => {
              const state = validity(mapping);
              return (
                <tr key={mapping.id} data-invalid={state === 'invalid' || undefined}>
                  {canWrite && (
                    <td>
                      <input
                        type="checkbox"
                        aria-label={t('mapping.selectOne', { source: mapping.source_identity })}
                        checked={selected.has(mapping.source_identity)}
                        disabled={mapping.confirmed}
                        onChange={() => toggle(mapping.source_identity)}
                      />
                    </td>
                  )}
                  <td>
                    <bdi>{mapping.source_identity}</bdi>
                  </td>
                  <td>
                    <bdi>{mapping.dest_identity}</bdi>
                  </td>
                  <td>{t(`mapping.methods.${mapping.method}`)}</td>
                  <td>{mapping.confirmed ? t('mapping.confirmed') : t('mapping.unconfirmed')}</td>
                  <td>
                    <span className={`status ${state}`}>{t(`mapping.states.${state}`)}</span>
                    {state === 'invalid' && mapping.invalid_reason && (
                      <span className="hint">
                        {' '}
                        {t(`mapping.reasons.${mapping.invalid_reason}`, {
                          defaultValue: mapping.invalid_reason,
                        })}
                      </span>
                    )}
                  </td>
                  {canWrite && (
                    <td>
                      <button
                        type="button"
                        className="button secondary"
                        onClick={() => remove(mapping)}
                        disabled={busy}
                        aria-label={t('mapping.removeOne', { source: mapping.source_identity })}
                      >
                        {t('mapping.remove')}
                      </button>
                    </td>
                  )}
                </tr>
              );
            })}
          </tbody>
        </table>
      )}

      {canWrite && (
        <form onSubmit={add} aria-labelledby="mapping-add-title">
          <h3 id="mapping-add-title">{t('mapping.addTitle')}</h3>
          <TextField
            id="mapping-source"
            label={t('mapping.source')}
            type="text"
            required
            value={source}
            onChange={(e) => setSource(e.target.value)}
          />
          <TextField
            id="mapping-dest"
            label={t('mapping.dest')}
            type="text"
            required
            value={dest}
            onChange={(e) => setDest(e.target.value)}
          />
          <button type="submit" className="button" disabled={busy}>
            {t('mapping.add')}
          </button>
        </form>
      )}
    </section>
  );
}
