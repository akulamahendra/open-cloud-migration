import { useCallback, useEffect, useId, useState, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { Link, useParams } from 'react-router';
import { api, ApiError, unwrap, type Schemas } from '../api/client';
import { useAuth } from '../auth/AuthProvider';
import { CheckboxField, TextField } from '../components/Field';
import { errorMessageKey } from '../lib/errors';
import { useFormatters } from '../lib/format';
import { ConcurrencyChart } from './ConcurrencyChart';

// Schedule editor (Req 9.1, 9.3) and concurrency chart (Req 10.5) of one job.

type Schedule = Schemas['ScheduleOut'];
type Kind = Schemas['ScheduleKind'];
type Action = Schemas['ScheduleAction'];
type Throughput = Schemas['ThroughputOut'];

const KINDS: readonly Kind[] = ['at', 'cron', 'window'];
// Field names in SCHEDULE_INVALID error details.
const FIELD = { expr: 'expr', tz: 'tz', windowStart: 'window_start', windowEnd: 'window_end' };
// Cron expressions and zone names read left to right in every locale.
const LTR = 'ltr';
const ACTIONS: readonly Action[] = ['run', 'delta'];
const COMMON_ZONES = [
  'UTC',
  'Europe/London',
  'Europe/Berlin',
  'America/New_York',
  'America/Los_Angeles',
  'Asia/Dubai',
  'Asia/Kolkata',
  'Asia/Tokyo',
  'Australia/Sydney',
];

/** The browser's IANA time zone, the default for new schedules. */
export function browserTimeZone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  } catch {
    return 'UTC';
  }
}

/** The request body for the editor's values; window times only for windows. */
export function scheduleBody(values: {
  kind: Kind;
  action: Action;
  expr: string;
  tz: string;
  windowStart: string;
  windowEnd: string;
  enabled: boolean;
}): Schemas['ScheduleCreate'] {
  const body: Schemas['ScheduleCreate'] = {
    kind: values.kind,
    action: values.action,
    expr: values.expr.trim(),
    tz: values.tz.trim(),
    enabled: values.enabled,
  };
  if (values.kind === 'window') {
    body.window_start = values.windowStart;
    body.window_end = values.windowEnd;
  }
  return body;
}

function fieldOf(error: unknown): string | null {
  if (!(error instanceof ApiError) || error.code !== 'SCHEDULE_INVALID') return null;
  const details = error.details as { field?: string } | undefined;
  return details?.field ?? null;
}

export function SchedulePage() {
  const { jobId = '' } = useParams();
  const { t, i18n } = useTranslation();
  const auth = useAuth();
  const format = useFormatters();
  const canWrite = auth.can('jobs:write');
  const zonesId = useId();
  const [schedules, setSchedules] = useState<Schedule[] | null>(null);
  const [throughput, setThroughput] = useState<Throughput | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [invalidField, setInvalidField] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [kind, setKind] = useState<Kind>('cron');
  const [action, setAction] = useState<Action>('run');
  const [expr, setExpr] = useState('0 22 * * *');
  const [tz, setTz] = useState(browserTimeZone);
  const [windowStart, setWindowStart] = useState('22:00');
  const [windowEnd, setWindowEnd] = useState('06:00');
  const [enabled, setEnabled] = useState(true);

  const load = useCallback(async () => {
    const path = { job_id: jobId };
    const [list, rate] = await Promise.all([
      unwrap(api.GET('/api/v1/jobs/{job_id}/schedules', { params: { path } })),
      unwrap(api.GET('/api/v1/jobs/{job_id}/throughput', { params: { path } })),
    ]);
    setSchedules(list);
    setThroughput(rate);
  }, [jobId]);

  useEffect(() => {
    load().catch((caught: unknown) => setError(errorMessageKey(caught, i18n)));
  }, [load, i18n]);

  function chooseKind(next: Kind) {
    setKind(next);
    if (next === 'cron') setExpr('0 22 * * *');
    if (next === 'window') setExpr('1-5');
    if (next === 'at') setExpr('');
  }

  async function run(work: () => Promise<string>) {
    setBusy(true);
    setError(null);
    setNotice(null);
    setInvalidField(null);
    try {
      const message = await work();
      await load();
      setNotice(message);
    } catch (caught) {
      setInvalidField(fieldOf(caught));
      setError(errorMessageKey(caught, i18n));
    } finally {
      setBusy(false);
    }
  }

  const add = (event: FormEvent) => {
    event.preventDefault();
    void run(async () => {
      await unwrap(
        api.POST('/api/v1/jobs/{job_id}/schedules', {
          params: { path: { job_id: jobId } },
          body: scheduleBody({ kind, action, expr, tz, windowStart, windowEnd, enabled }),
        }),
      );
      return t('schedule.added');
    });
  };

  const remove = (schedule: Schedule) =>
    run(async () => {
      await unwrap(
        api.DELETE('/api/v1/jobs/{job_id}/schedules/{schedule_id}', {
          params: { path: { job_id: jobId, schedule_id: schedule.id } },
        }),
      );
      return t('schedule.deleted');
    });

  const invalid = (field: string) => (invalidField === field ? t('schedule.invalidField') : undefined);
  const describe = (schedule: Schedule) =>
    schedule.kind === 'window'
      ? t('schedule.windowDescription', {
          days: schedule.expr,
          start: schedule.window_start,
          end: schedule.window_end,
        })
      : schedule.expr;

  return (
    <section aria-labelledby="schedule-title">
      <p>
        <Link to="/">{t('common.back')}</Link>
      </p>
      <h2 id="schedule-title">{t('schedule.title')}</h2>
      <p>{t('schedule.intro')}</p>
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
      {schedules === null && !error && <p>{t('common.loading')}</p>}
      {schedules && schedules.length === 0 && <p>{t('schedule.empty')}</p>}
      {schedules && schedules.length > 0 && (
        <table className="table">
          <caption className="visually-hidden">{t('schedule.title')}</caption>
          <thead>
            <tr>
              <th scope="col">{t('schedule.kind')}</th>
              <th scope="col">{t('schedule.action')}</th>
              <th scope="col">{t('schedule.when')}</th>
              <th scope="col">{t('schedule.tz')}</th>
              <th scope="col">{t('schedule.nextRun')}</th>
              <th scope="col">{t('schedule.lastOutcome')}</th>
              {canWrite && (
                <th scope="col">
                  <span className="visually-hidden">{t('schedule.actionsColumn')}</span>
                </th>
              )}
            </tr>
          </thead>
          <tbody>
            {schedules.map((schedule) => (
              <tr key={schedule.id} data-enabled={schedule.enabled || undefined}>
                <td>{t(`schedule.kinds.${schedule.kind}`)}</td>
                <td>{t(`schedule.actions.${schedule.action}`)}</td>
                <td>
                  <bdi>{describe(schedule)}</bdi>
                </td>
                <td>
                  <bdi>{schedule.tz}</bdi>
                </td>
                <td>
                  {schedule.next_run_at ? format.dateTime(schedule.next_run_at) : t('schedule.never')}
                </td>
                <td>
                  {schedule.last_outcome
                    ? t(`schedule.outcomes.${schedule.last_outcome}`, {
                        defaultValue: schedule.last_outcome,
                      })
                    : ''}
                </td>
                {canWrite && (
                  <td>
                    <button
                      type="button"
                      className="button secondary"
                      onClick={() => void remove(schedule)}
                      disabled={busy}
                      aria-label={t('schedule.deleteOne', { when: describe(schedule) })}
                    >
                      {t('schedule.delete')}
                    </button>
                  </td>
                )}
              </tr>
            ))}
          </tbody>
        </table>
      )}

      {canWrite && (
        <form onSubmit={add} aria-labelledby="schedule-add-title">
          <h3 id="schedule-add-title">{t('schedule.addTitle')}</h3>
          <fieldset className="field">
            <legend>{t('schedule.kind')}</legend>
            {KINDS.map((value) => (
              <label key={value} className="radio">
                <input
                  type="radio"
                  name="schedule-kind"
                  value={value}
                  checked={kind === value}
                  onChange={() => chooseKind(value)}
                />{' '}
                {t(`schedule.kinds.${value}`)}
              </label>
            ))}
          </fieldset>
          <fieldset className="field">
            <legend>{t('schedule.action')}</legend>
            {ACTIONS.map((value) => (
              <label key={value} className="radio">
                <input
                  type="radio"
                  name="schedule-action"
                  value={value}
                  checked={action === value}
                  onChange={() => setAction(value)}
                />{' '}
                {t(`schedule.actions.${value}`)}
              </label>
            ))}
          </fieldset>
          {kind === 'at' && (
            <TextField
              id="schedule-at"
              label={t('schedule.exprAt')}
              type="datetime-local"
              required
              value={expr}
              onChange={(e) => setExpr(e.target.value)}
              error={invalid(FIELD.expr)}
            />
          )}
          {kind === 'cron' && (
            <TextField
              id="schedule-cron"
              label={t('schedule.exprCron')}
              hint={t('schedule.exprCronHint')}
              type="text"
              required
              dir={LTR}
              value={expr}
              onChange={(e) => setExpr(e.target.value)}
              error={invalid(FIELD.expr)}
            />
          )}
          {kind === 'window' && (
            <>
              <TextField
                id="schedule-days"
                label={t('schedule.exprWindow')}
                hint={t('schedule.exprWindowHint')}
                type="text"
                required
                dir={LTR}
                value={expr}
                onChange={(e) => setExpr(e.target.value)}
                error={invalid(FIELD.expr)}
              />
              <TextField
                id="schedule-window-start"
                label={t('schedule.windowStart')}
                type="time"
                required
                value={windowStart}
                onChange={(e) => setWindowStart(e.target.value)}
                error={invalid(FIELD.windowStart)}
              />
              <TextField
                id="schedule-window-end"
                label={t('schedule.windowEnd')}
                hint={t('schedule.windowEndHint')}
                type="time"
                required
                value={windowEnd}
                onChange={(e) => setWindowEnd(e.target.value)}
                error={invalid(FIELD.windowEnd)}
              />
            </>
          )}
          <TextField
            id="schedule-tz"
            label={t('schedule.tz')}
            type="text"
            required
            dir={LTR}
            list={zonesId}
            value={tz}
            onChange={(e) => setTz(e.target.value)}
            error={invalid(FIELD.tz)}
          />
          <datalist id={zonesId}>
            {COMMON_ZONES.map((zone) => (
              <option key={zone} value={zone} />
            ))}
          </datalist>
          <CheckboxField
            id="schedule-enabled"
            label={t('schedule.enabled')}
            checked={enabled}
            onChange={setEnabled}
          />
          <button type="submit" className="button" disabled={busy}>
            {t('schedule.add')}
          </button>
        </form>
      )}

      <section aria-labelledby="throughput-title">
        <h3 id="throughput-title">{t('throughput.title')}</h3>
        {throughput && (
          <>
            <p>
              {t('throughput.current', {
                limit: format.number(throughput.current_limit),
                inProgress: format.number(throughput.in_progress),
              })}{' '}
              {throughput.adaptive
                ? t('throughput.bounds', {
                    min: format.number(throughput.concurrency_min),
                    max: format.number(throughput.concurrency_max),
                  })
                : t('throughput.adaptiveOff')}
            </p>
            <ConcurrencyChart events={throughput.events} max={throughput.concurrency_max} />
          </>
        )}
      </section>
    </section>
  );
}
