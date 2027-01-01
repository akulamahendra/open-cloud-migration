import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { Schemas } from '../api/client';
import { setSession } from '../api/session';
import { AuthProvider } from '../auth/AuthProvider';
import i18n from '../i18n';
import { BatchesPage } from './BatchesPage';
import { stepPoints } from './ConcurrencyChart';
import { RollbackPage } from './RollbackPage';
import { scheduleBody, SchedulePage } from './SchedulePage';

// Requirements 8.2-8.5 (rollback preview, confirmation, report), 9.1 and 9.3 (schedule
// editor in a time zone), and 10.5 (concurrency chart).

const t = (key: string, options?: Record<string, unknown>) => i18n.t(key, options);
const JOB = '00000000-0000-4000-8000-00000000000a';
const BATCH = '00000000-0000-4000-8000-00000000000b';
const ROLLBACK = `/api/v1/jobs/${JOB}/batches/${BATCH}/rollback`;

interface Call {
  method: string;
  path: string;
  body: unknown;
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

const me: Schemas['MeResponse'] = {
  id: '00000000-0000-4000-8000-000000000001',
  email: 'op@example.com',
  method: 'password',
  permissions: ['jobs:read', 'jobs:write', 'reports:read'],
  role: 'Operator',
  tenant_id: '00000000-0000-4000-8000-000000000002',
};

let calls: Call[];

function mockApi(routes: Record<string, (call: Call) => Response>) {
  calls = [];
  const handlers: Record<string, (call: Call) => Response> = { 'GET /auth/me': () => json(me), ...routes };
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: Request | string, init?: RequestInit) => {
      const request = typeof input === 'string' ? new Request(input, init) : input;
      const url = new URL(request.url);
      const text = request.method === 'GET' ? '' : await request.text();
      const call = { method: request.method, path: url.pathname, body: text ? JSON.parse(text) : undefined };
      calls.push(call);
      const handler = handlers[`${call.method} ${call.path}`];
      return handler ? handler(call) : json({ code: 'NOT_FOUND', message: '' }, 404);
    }),
  );
}

function renderAt(path: string, route: string, element: React.ReactNode) {
  return render(
    <AuthProvider>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path={route} element={element} />
        </Routes>
      </MemoryRouter>
    </AuthProvider>,
  );
}

beforeEach(async () => {
  await i18n.changeLanguage('en');
  setSession({ accessToken: 'token', expiresAt: new Date(Date.now() + 3_600_000).toISOString() });
});

afterEach(() => {
  vi.unstubAllGlobals();
  setSession(null);
});

const preview: Schemas['RollbackPreviewOut'] = {
  batch_id: BATCH,
  total: 3,
  reversible: 2,
  irreversible: 1,
  reasons: { NO_PRIOR_VERSION: 1 },
  items: [
    { item_id: 'i1', source_path: '/Docs/c.txt', reversible: false, reasons: ['NO_PRIOR_VERSION'] },
    { item_id: 'i2', source_path: '/Docs/a.txt', reversible: true, reasons: [] },
  ],
};

function rollbackRun(status: Schemas['RollbackStatus'], items: unknown[] = []): Schemas['RollbackRunOut'] {
  return {
    id: 'r1',
    job_id: JOB,
    batch_id: BATCH,
    status,
    requested_by: 'op@example.com',
    requested_at: null,
    finished_at: null,
    reversible: 2,
    irreversible: 1,
    reversed: status === 'completed' ? 2 : 0,
    failed: 0,
    items: items as Schemas['RollbackRunOut']['items'],
  };
}

describe('RollbackPage', () => {
  it('shows the preview and rolls back only after confirmation', async () => {
    mockApi({
      [`GET ${ROLLBACK}`]: () => json(preview),
      [`GET ${ROLLBACK}/report`]: () => json({ code: 'ROLLBACK_NOT_FOUND', message: 'errors.rollback.not_found' }, 404),
      [`POST ${ROLLBACK}`]: () => json(rollbackRun('requested'), 202),
    });
    renderAt(`/jobs/${JOB}/batches/${BATCH}/rollback`, '/jobs/:jobId/batches/:batchId/rollback', <RollbackPage />);

    const table = await screen.findByRole('table', { name: t('rollback.irreversibleItems') });
    expect(within(table).getByText('/Docs/c.txt')).toBeTruthy();
    expect(within(table).getByText(t('rollback.reasons.NO_PRIOR_VERSION'))).toBeTruthy();
    expect(screen.queryByText('/Docs/a.txt')).toBeNull();
    expect(screen.getByText(t('rollback.irreversible')).nextElementSibling?.textContent).toBe('1');

    fireEvent.click(screen.getByRole('button', { name: t('rollback.start') }));
    const dialog = await screen.findByRole('dialog');
    expect(dialog.textContent).toContain(t('rollback.confirmBody', { reversible: '2', irreversible: '1' }));
    expect(calls.some((c) => c.method === 'POST')).toBe(false);

    fireEvent.click(within(dialog).getByRole('button', { name: t('rollback.confirm') }));
    await screen.findByText(t('rollback.statuses.requested'), { exact: false });
    const post = calls.find((c) => c.method === 'POST');
    expect(post?.body).toEqual({ confirm: true });
    expect((screen.getByRole('button', { name: t('rollback.start') }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('lists irreversible and failed items in the finished report', async () => {
    mockApi({
      [`GET ${ROLLBACK}`]: () => json({ ...preview, total: 0, reversible: 0, irreversible: 0, items: [] }),
      [`GET ${ROLLBACK}/report`]: () =>
        json(
          rollbackRun('completed', [
            { item_id: 'i1', source_path: '/Docs/c.txt', outcome: 'irreversible', reasons: ['NO_PRIOR_VERSION'] },
            { item_id: 'i2', source_path: '/Docs/a.txt', outcome: 'reversed', reasons: [] },
            { item_id: 'i3', source_path: '/Docs', outcome: 'nothing', reasons: [] },
          ]),
        ),
    });
    renderAt(`/jobs/${JOB}/batches/${BATCH}/rollback`, '/jobs/:jobId/batches/:batchId/rollback', <RollbackPage />);
    const row = (await screen.findAllByText('/Docs/c.txt'))[0]?.closest('tr');
    expect(row?.getAttribute('data-outcome')).toBe('irreversible');
    expect(screen.getByText(t('rollback.outcomes.reversed'))).toBeTruthy();
    expect(screen.queryByText(t('rollback.outcomes.nothing'))).toBeNull();
    expect(screen.getByRole('status').textContent).toContain(
      t('rollback.summary', { reversed: '2', irreversible: '1', failed: '0' }),
    );
  });
});

describe('BatchesPage', () => {
  it('links every batch to its rollback screen', async () => {
    mockApi({
      [`GET /api/v1/jobs/${JOB}/batches`]: () =>
        json({
          items: [
            { id: BATCH, job_id: JOB, name: 'wave 1', status: 'completed', validated_at: null, created_at: null, item_count: 12 },
          ],
          total: 1,
          limit: 200,
          offset: 0,
        }),
    });
    renderAt(`/jobs/${JOB}/batches`, '/jobs/:jobId/batches', <BatchesPage />);
    const link = await screen.findByRole('link', { name: t('batches.rollbackOne', { name: 'wave 1' }) });
    expect(link.getAttribute('href')).toBe(`/jobs/${JOB}/batches/${BATCH}/rollback`);
    expect(screen.getByText(t('batches.statuses.completed'))).toBeTruthy();
  });
});

const throughput: Schemas['ThroughputOut'] = {
  job_id: JOB,
  adaptive: true,
  concurrency_min: 1,
  concurrency_max: 8,
  current_limit: 5,
  in_progress: 3,
  events: [
    { ts: '2026-03-01T12:00:00Z', connector_account: 'acct-a', old: 8, new: 4, trigger: 'rate_limit' },
    { ts: '2026-03-01T12:02:00Z', connector_account: 'acct-a', old: 4, new: 5, trigger: 'quiet' },
  ],
};

describe('SchedulePage', () => {
  it('adds a window schedule in the chosen time zone and draws the concurrency chart', async () => {
    let schedules: Schemas['ScheduleOut'][] = [];
    mockApi({
      [`GET /api/v1/jobs/${JOB}/schedules`]: () => json(schedules),
      [`GET /api/v1/jobs/${JOB}/throughput`]: () => json(throughput),
      [`POST /api/v1/jobs/${JOB}/schedules`]: (call) => {
        const body = call.body as Schemas['ScheduleCreate'];
        schedules = [
          {
            id: 's1',
            job_id: JOB,
            kind: body.kind,
            action: body.action ?? 'run',
            expr: body.expr,
            tz: body.tz ?? 'UTC',
            window_start: body.window_start ?? null,
            window_end: body.window_end ?? null,
            enabled: true,
            next_run_at: '2026-03-02T21:00:00Z',
            last_run_at: null,
            window_ends_at: null,
            last_outcome: null,
            created_at: null,
          },
        ];
        return json(schedules[0], 201);
      },
    });
    renderAt(`/jobs/${JOB}/schedule`, '/jobs/:jobId/schedule', <SchedulePage />);
    await screen.findByText(t('schedule.empty'));

    const chart = screen.getByRole('img', { name: t('throughput.chartLabel', { count: 2 }) });
    expect(chart.querySelectorAll('polyline')).toHaveLength(1);
    expect(screen.getByText(t('throughput.triggers.rate_limit'))).toBeTruthy();
    expect(screen.getByText(t('throughput.current', { limit: '5', inProgress: '3' }), { exact: false })).toBeTruthy();

    fireEvent.click(screen.getByLabelText(t('schedule.kinds.window')));
    fireEvent.click(screen.getByLabelText(t('schedule.actions.delta')));
    fireEvent.change(screen.getByLabelText(t('schedule.windowStart')), { target: { value: '20:00' } });
    fireEvent.change(screen.getByLabelText(t('schedule.tz')), { target: { value: 'Europe/Berlin' } });
    fireEvent.click(screen.getByRole('button', { name: t('schedule.add') }));

    await screen.findByText(t('schedule.added'));
    const post = calls.find((c) => c.method === 'POST');
    expect(post?.body).toEqual({
      kind: 'window',
      action: 'delta',
      expr: '1-5',
      tz: 'Europe/Berlin',
      enabled: true,
      window_start: '20:00',
      window_end: '06:00',
    });
    expect(await screen.findByText(t('schedule.windowDescription', { days: '1-5', start: '20:00', end: '06:00' }))).toBeTruthy();
  });

  it('marks the field the server rejected', async () => {
    mockApi({
      [`GET /api/v1/jobs/${JOB}/schedules`]: () => json([]),
      [`GET /api/v1/jobs/${JOB}/throughput`]: () => json({ ...throughput, events: [] }),
      [`POST /api/v1/jobs/${JOB}/schedules`]: () =>
        json({ code: 'SCHEDULE_INVALID', message: 'errors.schedule.invalid', details: { field: 'tz' } }, 422),
    });
    renderAt(`/jobs/${JOB}/schedule`, '/jobs/:jobId/schedule', <SchedulePage />);
    await screen.findByText(t('throughput.empty'));
    fireEvent.change(screen.getByLabelText(t('schedule.tz')), { target: { value: 'Mars/Base' } });
    fireEvent.click(screen.getByRole('button', { name: t('schedule.add') }));
    await screen.findByText(t('errors.schedule.invalid'));
    await waitFor(() =>
      expect(screen.getByLabelText(t('schedule.tz')).getAttribute('aria-invalid')).toBe('true'),
    );
  });
});

describe('scheduleBody', () => {
  it('sends window times only for windows', () => {
    const base = { action: 'run' as const, expr: ' 0 22 * * * ', tz: 'UTC', windowStart: '22:00', windowEnd: '06:00', enabled: true };
    expect(scheduleBody({ ...base, kind: 'cron' })).toEqual({ kind: 'cron', action: 'run', expr: '0 22 * * *', tz: 'UTC', enabled: true });
    expect(scheduleBody({ ...base, kind: 'window', expr: '*' })).toMatchObject({ window_start: '22:00', window_end: '06:00' });
  });
});

describe('stepPoints', () => {
  it('draws a step for every change inside the chart area', () => {
    const points = stepPoints(throughput.events, {
      start: Date.parse('2026-03-01T12:00:00Z'),
      end: Date.parse('2026-03-01T12:02:00Z'),
      max: 8,
    });
    // start at old value, step at each event, extend to the end
    expect(points).toHaveLength(1 + 2 * 2 + 1);
    expect(points[0]?.y).toBeLessThan(points[2]?.y ?? 0); // 8 -> 4 goes down the chart
    for (const p of points) {
      expect(p.x).toBeGreaterThanOrEqual(0);
      expect(p.x).toBeLessThanOrEqual(600);
      expect(p.y).toBeGreaterThanOrEqual(0);
      expect(p.y).toBeLessThanOrEqual(160);
    }
  });
});
