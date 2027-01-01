import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { Schemas } from '../api/client';
import { setSession } from '../api/session';
import { AuthProvider } from '../auth/AuthProvider';
import i18n from '../i18n';
import { MigrationWizardPage, WIZARD_STEPS, parseList, planRequest, type MappingRow } from './MigrationWizardPage';

// Requirement 21: the wizard reaches Plan_Approval in at most six screens, every proposal is
// editable, and without an LLM_Provider the rule-based proposals are used (21.9, 21.10).

const t = (key: string, options?: Record<string, unknown>) => i18n.t(key, options);
const SRC = '00000000-0000-4000-8000-0000000000c1';
const DST = '00000000-0000-4000-8000-0000000000c2';
const JOB = '00000000-0000-4000-8000-0000000000d1';
const PLAN = '00000000-0000-4000-8000-0000000000e1';
const HASH = 'c'.repeat(64);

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
  email: 'admin@example.com',
  method: 'password',
  permissions: ['plans:read', 'plans:write', 'plans:approve', 'jobs:read', 'jobs:write', 'connectors:read'],
  role: 'Admin',
  tenant_id: '00000000-0000-4000-8000-000000000002',
};

function plan(extra: Partial<Schemas['PlanOut']> = {}): Schemas['PlanOut'] {
  return {
    id: PLAN,
    lineage_id: PLAN,
    version: 1,
    name: 'Wizard plan',
    origin: 'wizard',
    status: 'pending_approval',
    source_ref: `job:${JOB}`,
    git_commit: null,
    plan_hash: HASH,
    actions: [{ id: 'batch-1', type: 'create_batch' }],
    destructive_actions: 0,
    ai_proposed_actions: 0,
    summary: {
      planner: 'rules',
      batches: [{ name: 'Batch 1', owners: ['ann@src.example'] }],
      initial_at: '2099-01-01T22:00:00',
      cutover_at: '2099-01-05T07:00:00',
      tz: 'UTC',
    },
    estimate: { duration_s: 7200, total_items: 3, total_bytes: 3000, cost: null, currency: null },
    approvals: [],
    approved: false,
    created_by: 'admin@example.com',
    created_at: '2099-01-01T00:00:00Z',
    applied_by: null,
    applied_at: null,
    ...extra,
  };
}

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
      const call = { method: request.method, path: url.pathname.replace('/api/v1', ''), body: text ? JSON.parse(text) : undefined };
      calls.push(call);
      const handler = handlers[`${call.method} ${call.path}`];
      return handler ? handler(call) : json({ code: 'NOT_FOUND', message: '' }, 404);
    }),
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

function connector(id: string, name: string): Schemas['ConnectorOut'] {
  return {
    id,
    name,
    type: 'google_drive',
    plugin_version: null,
    config: {},
    has_credential: true,
    credential_expires_at: null,
    created_at: '2099-01-01T00:00:00Z',
  } as Schemas['ConnectorOut'];
}

function renderWizard(query = `?source=${SRC}&dest=${DST}`) {
  return render(
    <AuthProvider>
      <MemoryRouter initialEntries={[`/wizard${query}`]}>
        <Routes>
          <Route path="/wizard" element={<MigrationWizardPage />} />
        </Routes>
      </MemoryRouter>
    </AuthProvider>,
  );
}

const next = () => fireEvent.click(screen.getByRole('button', { name: t('common.next') }));
const enabled = (name: string) => !(screen.getByRole('button', { name }) as HTMLButtonElement).disabled;

describe('Migration_Wizard', () => {
  it('has exactly six screens', () => {
    expect(WIZARD_STEPS).toEqual(['connect', 'discover', 'map', 'plan', 'estimate', 'approve']);
    expect(WIZARD_STEPS.length).toBeLessThanOrEqual(6);
  });

  it('builds the plan request from the reviewed rows', () => {
    const rows: MappingRow[] = [
      { source_identity: 'a@s', dest_identity: ' a@d ', method: 'email', confidence: 1, include: true },
      { source_identity: 'b@s', dest_identity: 'b@d', method: 'rules', confidence: 0.9, include: false },
      { source_identity: 'c@s', dest_identity: '', method: 'manual', confidence: 0, include: true },
    ];
    const body = planRequest(rows, 'Europe/Berlin', [{ name: 'W1', owners: 'a@s, b@s\nc@s' }], 'public.t1, ');
    expect(body.mappings).toEqual([{ source_identity: 'a@s', dest_identity: 'a@d', method: 'email' }]);
    expect(body.batches).toEqual([{ name: 'W1', owners: ['a@s', 'b@s', 'c@s'] }]);
    expect(body.overwrite_objects).toEqual(['public.t1']);
    expect(planRequest(rows, 'UTC', null, '').batches).toBeNull();
    expect(parseList(' x , ,y\n')).toEqual(['x', 'y']);
  });

  it('goes from source and destination to an applied plan without an LLM', async () => {
    mockApi({
      'GET /connectors': () =>
        json({ items: [connector(SRC, 'gws'), connector(DST, 'm365')], total: 2, limit: 200, offset: 0 }),
      'POST /jobs': () => json({ id: JOB, status: 'pending' }, 201),
      [`POST /jobs/${JOB}/assessment`]: () => json({ id: 'r1', status: 'requested', kind: 'assessment' }, 202),
      [`GET /jobs/${JOB}/assessment`]: () => json({ code: 'ASSESSMENT_NOT_FOUND', message: '' }, 404),
      [`POST /jobs/${JOB}/wizard/mappings`]: () =>
        json({
          provider: null,
          source_users: 2,
          dest_users: 2,
          exact_matches: 1,
          proposals: [
            { source_identity: 'ann@src.example', dest_identity: 'ann@dst.example', method: 'email', confidence: 1 },
            { source_identity: 'bob@old.example', dest_identity: 'bkumar@dst.example', method: 'rules', confidence: 0.85 },
          ],
        } satisfies Schemas['WizardMappingsOut']),
      [`POST /jobs/${JOB}/wizard/plan`]: () => json(plan(), 201),
      [`POST /plans/${PLAN}/approve`]: () => json(plan({ status: 'approved', approved: true })),
      [`POST /plans/${PLAN}/apply`]: () =>
        json({ plan: plan({ status: 'applied', approved: true }), jobs: {}, batches: [], schedules: [], mappings: 2, retried_items: 0 }),
    });
    renderWizard();
    const screens = new Set<string>();
    const current = () => document.querySelector('ol.steps li[aria-current="step"]')?.textContent ?? '';

    // 1 Connect: both connectors are chosen; Next moves on.
    await waitFor(() => expect(calls.some((c) => c.path === '/connectors')).toBe(true));
    screens.add(current());
    next();
    // 2 Discover: creates the job and requests the Assessment_Report.
    screens.add(current());
    fireEvent.click(screen.getByRole('button', { name: t('wizard.discover.start') }));
    await waitFor(() => expect(calls.some((c) => c.path === `/jobs/${JOB}/assessment` && c.method === 'POST')).toBe(true));
    const created = calls.find((c) => c.method === 'POST' && c.path === '/jobs');
    expect(created?.body).toMatchObject({ source_conn: SRC, dest_conn: DST, self_healing: true });
    await waitFor(() => expect(enabled(t('common.next'))).toBe(true));
    next();
    // 3 Map: rule-based proposals, edited before planning.
    screens.add(current());
    fireEvent.click(screen.getByRole('button', { name: t('wizard.map.propose') }));
    await screen.findByText(t('wizard.map.byRules'));
    const destField = screen.getByLabelText(t('wizard.map.destFor', { source: 'bob@old.example' }));
    fireEvent.change(destField, { target: { value: 'bob@dst.example' } });
    next();
    // 4 Plan: built by the rules; Batches are editable.
    screens.add(current());
    fireEvent.click(screen.getByRole('button', { name: t('wizard.plan.build') }));
    await screen.findByText(t('wizard.plan.planner', { planner: t('wizard.planners.rules') }));
    const sent = calls.find((c) => c.path === `/jobs/${JOB}/wizard/plan`)?.body as Schemas['WizardPlanIn'];
    expect(sent.mappings).toEqual([
      { source_identity: 'ann@src.example', dest_identity: 'ann@dst.example', method: 'email' },
      { source_identity: 'bob@old.example', dest_identity: 'bob@dst.example', method: 'manual' },
    ]);
    expect((screen.getByLabelText(t('wizard.plan.batchNameFor', { number: 1 })) as HTMLInputElement).value).toBe('Batch 1');
    next();
    // 5 Estimate: duration shown before approval.
    screens.add(current());
    expect(screen.getByText(t('wizard.estimate.hours', { hours: '2' }))).toBeTruthy();
    next();
    // 6 Approve: one approval of the hash shown, then apply.
    screens.add(current());
    expect(screen.queryByRole('button', { name: t('common.next') })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: t('plans.detail.approve') }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: t('plans.detail.approve') }));
    await waitFor(() => expect(enabled(t('plans.detail.apply'))).toBe(true));
    expect(calls.find((c) => c.path === `/plans/${PLAN}/approve`)?.body).toEqual({ plan_hash: HASH });
    fireEvent.click(screen.getByRole('button', { name: t('plans.detail.apply') }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: t('plans.detail.apply') }));
    await screen.findByText(t('wizard.approve.applied'));
    expect(screens.size).toBe(6);
  });

  it('cannot leave Connect until two different connectors are chosen', async () => {
    mockApi({ 'GET /connectors': () => json({ items: [connector(SRC, 'gws')], total: 1, limit: 200, offset: 0 }) });
    renderWizard(`?source=${SRC}&dest=${SRC}`);
    await screen.findByText(t('wizard.connect.same'));
    expect(enabled(t('common.next'))).toBe(false);
  });
});
