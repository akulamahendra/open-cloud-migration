import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { Schemas } from '../api/client';
import { setSession } from '../api/session';
import { AuthProvider } from '../auth/AuthProvider';
import i18n from '../i18n';
import { PlanPage } from '../plans/PlanPage';
import { PlansPage } from '../plans/PlansPage';
import { AISettingsPage, parseFields, providerBody } from './AISettingsPage';

// Requirement 19.3: enabling an external LLM_Provider shows the allowlist fields to be sent
// and needs a confirmation; 18.7/19.4: AI unavailable is reported, nothing else breaks.
// Requirements 20.2, 21.7, 21.8: plans are approved for the hash shown and applied only then.

const t = (key: string, options?: Record<string, unknown>) => i18n.t(key, options);
const PLAN = '00000000-0000-4000-8000-0000000000a1';
const HASH = 'a'.repeat(64);

interface Call {
  method: string;
  path: string;
  body: unknown;
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

const me = (permissions: Schemas['Permission'][]): Schemas['MeResponse'] => ({
  id: '00000000-0000-4000-8000-000000000001',
  email: 'admin@example.com',
  method: 'password',
  permissions,
  role: 'Admin',
  tenant_id: '00000000-0000-4000-8000-000000000002',
});

let calls: Call[];

function mockApi(routes: Record<string, (call: Call) => Response>, permissions: Schemas['Permission'][]) {
  calls = [];
  const handlers: Record<string, (call: Call) => Response> = { 'GET /auth/me': () => json(me(permissions)), ...routes };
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

const FIELDS = ['groups.error_code', 'source_users.email'];

function provider(name: Schemas['LLMProviderName'], extra: Partial<Schemas['ProviderOut']> = {}): Schemas['ProviderOut'] {
  const external = name !== 'ollama';
  return {
    provider: name,
    enabled: !external,
    external,
    model: 'm',
    base_url: 'http://x',
    region: null,
    has_api_key: false,
    confirmed_fields: [],
    confirmation_current: !external,
    selected: !external,
    ...extra,
  };
}

const providers = (list: Schemas['ProviderOut'][]): Schemas['ProvidersOut'] => ({
  allowlist_version: 0,
  allowlist_fields: FIELDS,
  providers: list,
});

const unavailable: Schemas['AIStatusOut'] = {
  enabled: true,
  available: false,
  provider: 'ollama',
  external: false,
  model: 'llama3.1',
  region: null,
  reachable: false,
};

describe('AI settings helpers', () => {
  it('parses allowlist text and builds provider bodies', () => {
    expect(parseFields('a.b\n c , a.b;d')).toEqual(['a.b', 'c', 'd']);
    const draft = { provider: 'openai' as const, enabled: true, model: ' gpt ', region: 'eu', apiKey: 'k' };
    expect(providerBody(draft, FIELDS)).toEqual({
      provider: 'openai',
      enabled: true,
      model: 'gpt',
      region: 'eu',
      api_key: 'k',
      confirm_fields: FIELDS,
    });
    expect(providerBody({ ...draft, region: 'EU West' })).toBeNull();
    expect(providerBody({ ...draft, apiKey: '', model: '', region: '' })).toEqual({
      provider: 'openai',
      enabled: true,
      region: null,
    });
  });
});

describe('AISettingsPage', () => {
  it('reports AI as unavailable and confirms the fields before enabling OpenAI', async () => {
    let saved = providers([provider('openai'), provider('anthropic'), provider('ollama')]);
    mockApi(
      {
        'GET /ai/status': () => json(unavailable),
        'GET /ai/providers': () => json(saved),
        'GET /ai/allowlist': () => json({ version: 0, fields: FIELDS, max_len: 1024, denylist: ['body'] }),
        'PUT /ai/providers': () => {
          saved = providers([
            provider('openai', { enabled: true, has_api_key: true, selected: true, confirmed_fields: FIELDS, confirmation_current: true }),
            provider('anthropic'),
            provider('ollama', { selected: false }),
          ]);
          return json(saved);
        },
      },
      ['settings:manage'],
    );
    render(
      <AuthProvider>
        <MemoryRouter>
          <AISettingsPage />
        </MemoryRouter>
      </AuthProvider>,
    );
    expect(await screen.findByText(t('ai.status.unavailable'))).toBeTruthy();

    const name = t('ai.providerNames.openai');
    fireEvent.click(screen.getByLabelText(t('ai.providers.enabled', { provider: name })));
    fireEvent.change(screen.getAllByLabelText(t('ai.providers.apiKey'))[0] as HTMLElement, {
      target: { value: 'sk-test' },
    });
    fireEvent.click(screen.getByRole('button', { name: t('ai.providers.save', { provider: name }) }));

    // Nothing is sent before the confirmation; the dialog lists the allowlist fields.
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText(t('ai.confirm.title', { provider: name }))).toBeTruthy();
    expect(dialog.textContent).toContain(FIELDS.join(', '));
    expect(calls.some((c) => c.method === 'PUT')).toBe(false);

    fireEvent.click(within(dialog).getByRole('button', { name: t('ai.confirm.accept') }));
    await waitFor(() => expect(calls.some((c) => c.method === 'PUT')).toBe(true));
    const put = calls.find((c) => c.method === 'PUT');
    expect(put?.body).toEqual({
      provider: 'openai',
      enabled: true,
      model: 'm',
      region: null,
      api_key: 'sk-test',
      confirm_fields: FIELDS,
    });
    expect(await screen.findByText(t('ai.providers.saved'))).toBeTruthy();
  });
});

const planOut = (approved: boolean, status: Schemas['PlanStatus']): Schemas['PlanOut'] => ({
  id: PLAN,
  lineage_id: PLAN,
  version: 2,
  name: 'Wave 1',
  origin: 'ai',
  status,
  source_ref: null,
  git_commit: null,
  plan_hash: HASH,
  actions: [
    { id: 'batch-1', type: 'create_batch', job: 'job-1', ai_proposed: true },
    { id: 'db', type: 'database_overwrite', job: 'job-1', objects: ['t'] },
  ],
  destructive_actions: 1,
  ai_proposed_actions: 1,
  summary: {},
  estimate: null,
  approvals: [],
  approved,
  created_by: 'op@example.com',
  created_at: '2027-01-02T09:00:00Z',
  applied_by: null,
  applied_at: null,
});

const diff: Schemas['PlanDiffOut'] = {
  from_plan_id: PLAN,
  from_version: 1,
  to_plan_id: PLAN,
  to_version: 2,
  added: [],
  removed: [],
  changed: [{ id: 'db' }],
};

describe('Plans', () => {
  it('lists plans with their status', async () => {
    mockApi(
      { 'GET /plans': () => json({ items: [planOut(false, 'pending_approval')], total: 1, limit: 200, offset: 0 }) },
      ['plans:read'],
    );
    render(
      <AuthProvider>
        <MemoryRouter>
          <PlansPage />
        </MemoryRouter>
      </AuthProvider>,
    );
    expect(await screen.findByRole('link', { name: 'Wave 1' })).toBeTruthy();
    expect(screen.getByText(t('plans.statuses.pending_approval'))).toBeTruthy();
  });

  it('approves the shown hash, then applies', async () => {
    let current = planOut(false, 'pending_approval');
    mockApi(
      {
        [`GET /plans/${PLAN}`]: () => json(current),
        [`GET /plans/${PLAN}/diff`]: () => json(diff),
        [`POST /plans/${PLAN}/approve`]: () => {
          current = planOut(true, 'approved');
          return json(current);
        },
        [`POST /plans/${PLAN}/apply`]: () => {
          current = planOut(true, 'applied');
          return json({ plan: current, jobs: {}, batches: ['b'], schedules: ['s1', 's2'], mappings: 0, retried_items: 0 });
        },
      },
      ['plans:read', 'plans:write', 'plans:approve'],
    );
    render(
      <AuthProvider>
        <MemoryRouter initialEntries={[`/plans/${PLAN}`]}>
          <Routes>
            <Route path="/plans/:planId" element={<PlanPage />} />
          </Routes>
        </MemoryRouter>
      </AuthProvider>,
    );
    expect(await screen.findByText(HASH)).toBeTruthy();
    expect(screen.getByText('50% (1 / 2)')).toBeTruthy();
    expect(screen.getByText(t('plans.detail.destructiveWarning', { count: 1 }))).toBeTruthy();
    expect(screen.getByText(t('plans.detail.diffCounts', { added: 0, removed: 0, changed: 1 }))).toBeTruthy();
    const apply = screen.getByRole('button', { name: t('plans.detail.apply') }) as HTMLButtonElement;
    expect(apply.disabled).toBe(true); // not approved yet

    fireEvent.click(screen.getByRole('button', { name: t('plans.detail.approve') }));
    const dialog = await screen.findByRole('dialog');
    expect(dialog.textContent).toContain(HASH);
    fireEvent.click(within(dialog).getByRole('button', { name: t('plans.detail.approve') }));
    expect(await screen.findByText(t('plans.detail.approvedNotice'))).toBeTruthy();
    expect(calls.find((c) => c.path.endsWith('/approve'))?.body).toEqual({ plan_hash: HASH });

    fireEvent.click(screen.getByRole('button', { name: t('plans.detail.apply') }));
    const confirm = await screen.findByRole('dialog');
    fireEvent.click(within(confirm).getByRole('button', { name: t('plans.detail.apply') }));
    expect(
      await screen.findByText(t('plans.detail.appliedNotice', { jobs: 0, batches: 1, schedules: 2 })),
    ).toBeTruthy();
  });

  it('has Arabic strings for the new screens', () => {
    for (const key of ['nav.plans', 'nav.ai', 'plans.detail.approve', 'ai.confirm.body', 'errors.codes.AI_UNAVAILABLE']) {
      expect(i18n.exists(key, { lng: 'ar', fallbackLng: [] })).toBe(true);
    }
  });
});
