import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { Schemas } from '../api/client';
import { setSession } from '../api/session';
import { AuthProvider } from '../auth/AuthProvider';
import { AuditPage, toInstant } from '../compliance/AuditPage';
import { parseRegions, ResidencyPage } from '../compliance/ResidencyPage';
import i18n from '../i18n';
import { AssessmentPanel } from './AssessmentPanel';
import { estimateBody, EstimatePanel } from './EstimatePanel';
import { JobReportsPage } from './JobReportsPage';
import { parseSseChunk } from './progress';
import { ValidationPanel } from './ValidationPanel';

// Requirements 11.7 (assessment UI and export), 12.1-12.3 and 12.6 (summary, exports, live
// progress), 13.5 (validation report), 14.1 (residency), 14.6 (audit export digest), 25.4.

const t = (key: string, options?: Record<string, unknown>) => i18n.t(key, options);
const JOB = '00000000-0000-4000-8000-00000000000a';

interface Call {
  method: string;
  path: string;
  search: string;
  body: unknown;
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

function me(permissions: string[]): Schemas['MeResponse'] {
  return {
    id: '00000000-0000-4000-8000-000000000001',
    email: 'admin@example.com',
    method: 'password',
    permissions: permissions as Schemas['MeResponse']['permissions'],
    role: 'Admin',
    tenant_id: '00000000-0000-4000-8000-000000000002',
  };
}

let calls: Call[];

function mockApi(
  routes: Record<string, (call: Call) => Response>,
  permissions = ['jobs:read', 'jobs:write', 'reports:read', 'audit:read', 'settings:manage'],
) {
  calls = [];
  const handlers: Record<string, (call: Call) => Response> = {
    'GET /auth/me': () => json(me(permissions)),
    ...routes,
  };
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: Request | string, init?: RequestInit) => {
      const request = typeof input === 'string' ? new Request(input, init) : input;
      const url = new URL(request.url);
      const text = request.method === 'GET' ? '' : await request.text();
      const call = {
        method: request.method,
        path: url.pathname.replace('/api/v1', ''),
        search: url.search,
        body: text ? JSON.parse(text) : undefined,
      };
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

const saved: string[] = [];

beforeEach(async () => {
  await i18n.changeLanguage('en');
  setSession({ accessToken: 'token', expiresAt: new Date(Date.now() + 3_600_000).toISOString() });
  saved.length = 0;
  vi.stubGlobal('URL', Object.assign(URL, { createObjectURL: () => 'blob:x', revokeObjectURL: () => undefined }));
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
    saved.push(this.download);
  });
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  setSession(null);
});

const report: Schemas['JobReport'] = {
  job_id: JOB,
  status: 'running',
  kind: 'summary',
  counts: { pending: 2, in_progress: 0, done: 1, failed: 1, skipped: 0, held: 0 },
  total_items: 4,
  bytes_total: 4000,
  bytes_done: 1000,
  errors_by_code: { PATH_TOO_LONG: 1 },
  generated_at: '2026-06-01T12:00:00Z',
  duration_s: 60,
  throughput_bytes_per_s: 16.6,
  throughput_items_per_s: 0.01,
  started_at: '2026-06-01T11:59:00Z',
  finished_at: null,
};

function sse(...events: object[]): Response {
  const body = events.map((e) => `event: progress\ndata: ${JSON.stringify(e)}\n\n`).join('');
  return new Response(body, { headers: { 'Content-Type': 'text/event-stream' } });
}

describe('parseSseChunk', () => {
  it('splits complete events and keeps the partial rest', () => {
    const { messages, rest } = parseSseChunk('event: progress\ndata: {"a":1}\n\n: comment\n\nevent: progress\nda');
    expect(messages).toEqual([{ event: 'progress', data: '{"a":1}' }]);
    expect(rest).toBe('event: progress\nda');
  });
});

describe('JobReportsPage summary', () => {
  it('shows the summary, follows live progress, and downloads the item report', async () => {
    mockApi({
      [`GET /jobs/${JOB}/report`]: () => json(report),
      [`GET /jobs/${JOB}/progress`]: () =>
        sse({ ...report, status: 'completed', counts: { ...report.counts, done: 3, pending: 0 }, bytes_done: 3000 }),
      [`GET /jobs/${JOB}/report/export`]: () =>
        new Response('a,b\r\n', {
          headers: { 'Content-Type': 'text/csv', 'Content-Disposition': 'attachment; filename="items.csv"' },
        }),
    });
    renderAt(`/jobs/${JOB}/reports`, '/jobs/:jobId/reports', <JobReportsPage />);
    expect(await screen.findByRole('heading', { name: t('reports.title') })).toBeTruthy();
    await screen.findByText(t('reports.summary.status', { status: t('jobs.statuses.completed') }));
    const table = screen.getByRole('table', { name: t('reports.summary.byStatus') });
    expect(within(table).getByText(t('reports.itemStatuses.done')).nextSibling?.textContent).toBe('3');
    expect(screen.getByText('PATH_TOO_LONG')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: t('reports.summary.itemsCsv') }));
    await waitFor(() => expect(saved).toEqual(['items.csv']));
    const exportCall = calls.find((c) => c.path.endsWith('/report/export'));
    expect(exportCall?.search).toBe('?kind=items&format=csv');
  });
});

describe('AssessmentPanel', () => {
  it('requests an assessment and shows risks and path problems', async () => {
    const done: Schemas['ReportOut'] = {
      id: 'r1',
      job_id: JOB,
      kind: 'assessment',
      status: 'completed',
      digest: 'a'.repeat(64),
      requested_by: 'admin@example.com',
      created_at: '2026-06-01T12:00:00Z',
      finished_at: '2026-06-01T12:01:00Z',
      error: null,
      data: {
        total_items: 3,
        total_bytes: 130,
        total_versions: 2,
        items_with_versions: 0,
        dest_quota_free: null,
        counts_by_type: { file: 2, folder: 1 },
        largest: [{ path: '/a.txt', type: 'file', size: 100 }],
        unsupported: [],
        path_violations: [{ path: '/bad:name', projected_path: '/bad_name', reason: 'invalid_chars' }],
        shares: [{ path: '/a.txt', principal: 'anyone', principal_type: 'anyone', role: 'reader' }],
        risks: [{ kind: 'unmapped_user', path: null, principal: 'zed@src.example' }],
      },
    };
    let requested = false;
    mockApi({
      [`GET /jobs/${JOB}/assessment`]: () =>
        requested ? json(done) : json({ code: 'ASSESSMENT_NOT_FOUND', message: 'errors.report.assessment_not_found' }, 404),
      [`POST /jobs/${JOB}/assessment`]: () => {
        requested = true;
        return json({ ...done, status: 'requested', data: null, finished_at: null }, 202);
      },
    });
    renderAt(`/jobs/${JOB}`, '/jobs/:jobId', <AssessmentPanel jobId={JOB} />);
    expect(await screen.findByText(t('reports.assessment.none'))).toBeTruthy();
    fireEvent.click(await screen.findByRole('button', { name: t('reports.assessment.run') }));
    expect(await screen.findByText(t('reports.statuses.requested'))).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: t('reports.refresh') }));
    const risks = await screen.findByRole('table', { name: t('reports.assessment.risks') });
    expect(within(risks).getByText(t('reports.assessment.riskKinds.unmapped_user'))).toBeTruthy();
    const paths = screen.getByRole('table', { name: t('reports.assessment.pathViolations') });
    expect(within(paths).getByText(t('reports.assessment.violations.invalid_chars'))).toBeTruthy();
    expect(screen.getByRole('button', { name: t('reports.pdf') })).toBeTruthy();
  });

  it('hides the run button from viewers', async () => {
    mockApi(
      { [`GET /jobs/${JOB}/assessment`]: () => json({ code: 'ASSESSMENT_NOT_FOUND', message: '' }, 404) },
      ['jobs:read', 'reports:read'],
    );
    renderAt(`/jobs/${JOB}`, '/jobs/:jobId', <AssessmentPanel jobId={JOB} />);
    expect(await screen.findByText(t('reports.assessment.none'))).toBeTruthy();
    expect(screen.queryByRole('button', { name: t('reports.assessment.run') })).toBeNull();
  });
});

describe('ValidationPanel', () => {
  it('lists differences with their reasons', async () => {
    const run: Schemas['ValidationRunOut'] = {
      id: 'v1',
      job_id: JOB,
      batch_id: null,
      status: 'completed',
      requested_by: 'system',
      matched: 1,
      mismatched: 1,
      missing: 1,
      requeued: 2,
      summary: { source_items: 3, source_bytes: 30, source_folders: 0, dest_items: 2, dest_bytes: 20, dest_folders: 0 },
      created_at: '2026-06-01T12:00:00Z',
      finished_at: '2026-06-01T12:01:00Z',
      error: null,
      items: [
        { item_id: 'i1', source_path: '/gone', dest_path: null, outcome: 'missing', reason: 'missing', requeued: true, details: null },
        { item_id: 'i2', source_path: '/b', dest_path: '/b', outcome: 'mismatched', reason: 'size,hash', requeued: true, details: null },
        { item_id: 'i3', source_path: '/c', dest_path: '/c', outcome: 'matched', reason: null, requeued: false, details: null },
      ],
    };
    mockApi({ [`GET /jobs/${JOB}/validation`]: () => json(run) });
    renderAt(`/jobs/${JOB}`, '/jobs/:jobId', <ValidationPanel jobId={JOB} />);
    const table = await screen.findByRole('table', { name: t('reports.validation.differences') });
    expect(within(table).getAllByRole('row')).toHaveLength(3); // header + 2 differences
    expect(
      within(table).getByText(`${t('reports.validation.reasons.size')}, ${t('reports.validation.reasons.hash')}`),
    ).toBeTruthy();
    expect(screen.getByText(t('reports.validation.requeued'), { selector: 'dt' }).nextSibling?.textContent).toBe('2');
  });
});

describe('EstimatePanel', () => {
  it('builds the request body from the price draft', () => {
    expect(estimateBody({ computePrice: '0.5', egressPrice: ' ', currency: 'eur', workers: '4' })).toEqual({
      egress_billed: true,
      compute_price: 0.5,
      currency: 'EUR',
      workers: 4,
    });
  });

  it('shows the estimate next to the actuals', async () => {
    const estimate: Schemas['CostEstimateOut'] = {
      id: 'e1',
      job_id: JOB,
      plan_id: null,
      inputs: {},
      duration_s: 7200,
      compute_hours: 16,
      egress_bytes: 2_000_000_000,
      currency: 'USD',
      compute_price: 0.1,
      egress_price: 0.09,
      cost: 1.78,
      actual_duration_s: 3600,
      actual_compute_hours: 8,
      actual_egress_bytes: 1_000_000_000,
      actual_cost: 0.89,
      actual_recorded_at: '2026-06-01T13:00:00Z',
      created_by: 'admin@example.com',
      created_at: '2026-06-01T12:00:00Z',
    };
    mockApi({
      [`GET /jobs/${JOB}/estimate`]: () => json({ code: 'ESTIMATE_NOT_FOUND', message: '' }, 404),
      [`POST /jobs/${JOB}/estimate`]: () => json(estimate, 201),
    });
    renderAt(`/jobs/${JOB}`, '/jobs/:jobId', <EstimatePanel jobId={JOB} />);
    fireEvent.change(await screen.findByLabelText(t('reports.estimate.computePrice')), { target: { value: '0.1' } });
    fireEvent.click(screen.getByRole('button', { name: t('reports.estimate.run') }));
    const table = await screen.findByRole('table', { name: t('reports.estimate.resultCaption') });
    const cost = within(table).getByRole('rowheader', { name: t('reports.estimate.cost') }).parentElement!;
    expect(cost.textContent).toContain('$1.78');
    expect(cost.textContent).toContain('$0.89');
    expect(calls.find((c) => c.method === 'POST')?.body).toEqual({ egress_billed: true, compute_price: 0.1 });
  });
});

describe('AuditPage', () => {
  it('lists entries and verifies the export digest', async () => {
    const body = '{"action":"job.run"}\n';
    const digest = Array.from(
      new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(body))),
      (b) => b.toString(16).padStart(2, '0'),
    ).join('');
    mockApi({
      'GET /audit': () =>
        json({
          items: [
            {
              id: 7,
              ts: '2026-06-01T12:00:00Z',
              actor: 'admin@example.com',
              action: 'job.run',
              details: { job_id: JOB },
              prev_hash: null,
              entry_hash: 'f'.repeat(64),
            },
          ],
          total: 1,
          limit: 50,
          offset: 0,
        }),
      'GET /audit/export': () =>
        new Response(body, {
          headers: { 'Content-Type': 'application/x-ndjson', 'X-Content-SHA256': digest, 'X-Audit-Entries': '1' },
        }),
    });
    renderAt('/audit', '/audit', <AuditPage />);
    expect(await screen.findByText('job.run')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: t('audit.exportJsonl') }));
    expect(await screen.findByText(t('audit.exportVerified', { count: 1, digest }))).toBeTruthy();
    expect(saved).toEqual(['audit-log.jsonl']);
  });

  it('converts local times to instants', () => {
    expect(toInstant('')).toBeUndefined();
    expect(toInstant('2026-01-01T00:00')).toMatch(/Z$/);
  });
});

describe('ResidencyPage', () => {
  it('parses region lists', () => {
    expect(parseRegions('EU-West, eu-central;eu-west  bad_region')).toEqual({
      regions: ['eu-west', 'eu-central'],
      invalid: ['bad_region'],
    });
  });

  it('saves the permitted regions', async () => {
    const off: Schemas['ResidencyOut'] = {
      enabled: false,
      allowed_regions: [],
      worker_regions: ['eu-west'],
      updated_by: null,
      updated_at: null,
    };
    mockApi({
      'GET /residency': () => json(off),
      'PUT /residency': (call) =>
        json({ ...off, enabled: true, allowed_regions: (call.body as { allowed_regions: string[] }).allowed_regions }),
    });
    renderAt('/settings/residency', '/settings/residency', <ResidencyPage />);
    fireEvent.click(await screen.findByLabelText(t('residency.enabled')));
    const field = screen.getByLabelText(t('residency.regions'));
    fireEvent.change(field, { target: { value: 'eu_west' } });
    fireEvent.click(screen.getByRole('button', { name: t('residency.save') }));
    expect(await screen.findByText(t('residency.invalidRegions'))).toBeTruthy();
    fireEvent.change(field, { target: { value: 'eu-west, eu-central' } });
    fireEvent.click(screen.getByRole('button', { name: t('residency.save') }));
    expect(await screen.findByText(t('residency.saved'))).toBeTruthy();
    expect(calls.find((c) => c.method === 'PUT')?.body).toEqual({
      enabled: true,
      allowed_regions: ['eu-west', 'eu-central'],
    });
    expect(screen.getByText(t('residency.workers', { regions: 'eu-west' }))).toBeTruthy();
  });
});
