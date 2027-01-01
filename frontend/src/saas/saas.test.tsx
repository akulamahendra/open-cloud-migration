import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { Schemas } from '../api/client';
import { setSession } from '../api/session';
import { AuthProvider } from '../auth/AuthProvider';
import i18n from '../i18n';
import { offboardingBody, type OffboardingDraft } from './OffboardingPanel';
import { parseDays, priceBody, SaaSPage } from './SaaSPage';

// Requirement 17: inactive licenses and their monthly cost from entered prices (17.3, 17.5),
// apps and license lists (17.1, 17.2), and offboarding that runs only after confirmation (17.4).

const t = (key: string, options?: Record<string, unknown>) => i18n.t(key, options);
const CONN = '00000000-0000-4000-8000-0000000000c1';
const PLAN = '00000000-0000-4000-8000-0000000000a1';

interface Call {
  method: string;
  path: string;
  query: string;
  body: unknown;
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

const me: Schemas['MeResponse'] = {
  id: '00000000-0000-4000-8000-000000000001',
  email: 'admin@example.com',
  method: 'password',
  permissions: ['settings:manage', 'users:manage', 'connectors:read'],
  role: 'Admin',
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
      const call = {
        method: request.method,
        path: url.pathname,
        query: url.search,
        body: text ? JSON.parse(text) : undefined,
      };
      calls.push(call);
      const handler = handlers[`${call.method} ${call.path}`] ?? handlers[`${call.method} ${call.path.replace('/api/v1', '')}`];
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

function summary(cost: number, price: number | null): Schemas['SaaSSummaryOut'] {
  return {
    inactive_days: 90,
    apps: 1,
    licenses: 3,
    inactive: 2,
    unpriced_inactive: price === null ? 2 : 0,
    monthly_inactive_cost: cost,
    skus: [
      {
        provider: 'microsoft',
        sku: 'sku-e3',
        sku_name: 'ENTERPRISEPACK',
        unit_price: price,
        licenses: 3,
        inactive: 2,
        monthly_cost: cost,
      },
    ],
  };
}

const page = <T,>(items: T[]) => ({ items, total: items.length, limit: 50, offset: 0 });

const plan = (status: Schemas['OffboardingStatus']): Schemas['OffboardingOut'] => ({
  id: PLAN,
  connector_id: CONN,
  provider: 'microsoft',
  user: 'megan@contoso.com',
  status,
  steps: [
    { step: 'remove_licenses', status: status === 'planned' ? 'planned' : 'done' },
    { step: 'suspend', status: status === 'planned' ? 'planned' : 'done' },
  ],
  transfer_job_id: null,
  created_by: 'admin@example.com',
  created_at: '2026-06-01T12:00:00Z',
  confirmed_by: null,
  confirmed_at: null,
  finished_at: null,
  error: null,
});

function renderPage() {
  return render(
    <AuthProvider>
      <MemoryRouter>
        <SaaSPage />
      </MemoryRouter>
    </AuthProvider>,
  );
}

describe('helpers', () => {
  it('parses the threshold and the price fields', () => {
    expect(parseDays('90')).toBe(90);
    expect(parseDays(' 30 ')).toBe(30);
    expect(parseDays('0')).toBeNull();
    expect(parseDays('4000')).toBeNull();
    expect(parseDays('1.5')).toBeNull();
    expect(priceBody('google', 's', '12,5')).toEqual({ provider: 'google', sku: 's', unit_price: '12.5' });
    expect(priceBody('google', 's', '')).toEqual({ provider: 'google', sku: 's', unit_price: null });
    expect(priceBody('google', 's', '-1')).toBeNull();
    expect(priceBody('google', 's', '1.234')).toBeNull();
  });

  it('builds the offboarding body or names the problem', () => {
    const draft: OffboardingDraft = {
      connectorId: CONN,
      provider: 'google',
      user: ' bob@example.com ',
      transferSource: 'none',
      transferDest: 'none',
      transferKind: 'mail',
      removeLicenses: true,
      suspend: false,
    };
    expect(offboardingBody(draft)).toEqual({
      connector_id: CONN,
      provider: 'google',
      user: 'bob@example.com',
      transfer: null,
      remove_licenses: true,
      suspend: false,
    });
    expect(offboardingBody({ ...draft, user: 'bob' })).toEqual({ error: 'saas.offboarding.userInvalid' });
    expect(offboardingBody({ ...draft, removeLicenses: false })).toEqual({ error: 'saas.offboarding.noSteps' });
    expect(offboardingBody({ ...draft, transferSource: 'src' })).toEqual({ error: 'saas.offboarding.destRequired' });
    expect(offboardingBody({ ...draft, transferSource: 'src', transferDest: 'dst' })).toMatchObject({
      transfer: { source_conn: 'src', dest_conn: 'dst', kind: 'mail' },
    });
  });
});

describe('SaaSPage', () => {
  it('shows the inactive cost, saves a price, and lists licenses and apps', async () => {
    let priced = false;
    mockApi({
      'GET /api/v1/saas/summary': () => json(priced ? summary(46, 23) : summary(0, null)),
      'GET /api/v1/saas/apps': () =>
        json(
          page([
            {
              id: 'a1',
              connector_id: CONN,
              provider: 'microsoft',
              app_id: 'app-zoom',
              name: 'Zoom',
              source: 'oauth_grant',
              users: 3,
              scopes: ['User.Read'],
              synced_at: null,
            },
          ]),
        ),
      'GET /api/v1/saas/licenses': () =>
        json(
          page([
            {
              id: 'l1',
              connector_id: CONN,
              provider: 'microsoft',
              sku: 'sku-e3',
              sku_name: 'ENTERPRISEPACK',
              user: 'megan@contoso.com',
              last_sign_in: null,
              inactive: true,
              unit_price: null,
              synced_at: null,
            },
          ]),
        ),
      'GET /api/v1/connectors': () =>
        json(page([{ id: CONN, name: 'entra', type: 'entra', config: {}, has_credential: true }])),
      'GET /api/v1/saas/offboarding': () => json(page([])),
      'PUT /api/v1/saas/prices': () => {
        priced = true;
        return json({ provider: 'microsoft', sku: 'sku-e3', unit_price: 23, licenses: 3 });
      },
    });
    renderPage();

    await screen.findByText(t('saas.unpriced', { count: 2 }));
    expect(screen.getByText(t('saas.never'))).toBeTruthy();
    expect(screen.getByText('Zoom')).toBeTruthy();
    const summaryQuery = calls.find((c) => c.path === '/api/v1/saas/summary')?.query;
    expect(summaryQuery).toContain('inactive_days=90');
    expect(calls.find((c) => c.path === '/api/v1/saas/licenses')?.query).toContain('inactive=true');

    const field = screen.getByLabelText(t('saas.priceFor', { sku: 'ENTERPRISEPACK' }));
    fireEvent.change(field, { target: { value: '23' } });
    fireEvent.click(within(field.closest('form') as HTMLElement).getByRole('button', { name: t('saas.savePrice') }));
    await screen.findByText(t('saas.priceSaved'));
    expect(calls.find((c) => c.method === 'PUT')?.body).toEqual({
      provider: 'microsoft',
      sku: 'sku-e3',
      unit_price: '23',
    });
    await waitFor(() =>
      expect(screen.getByText(t('saas.monthlyCost')).nextElementSibling?.textContent).toBe('46.00'),
    );

    fireEvent.change(screen.getByLabelText(t('saas.inactiveDays'), { exact: false }), { target: { value: '0' } });
    fireEvent.click(screen.getByRole('button', { name: t('saas.apply') }));
    expect(await screen.findByText(t('saas.daysInvalid'))).toBeTruthy();
  });

  it('runs an offboarding plan only after confirmation', async () => {
    let current: Schemas['OffboardingOut'] | null = null;
    mockApi({
      'GET /api/v1/saas/summary': () => json({ ...summary(0, null), skus: [], unpriced_inactive: 0 }),
      'GET /api/v1/saas/apps': () => json(page([])),
      'GET /api/v1/saas/licenses': () => json(page([])),
      'GET /api/v1/connectors': () =>
        json(page([{ id: CONN, name: 'entra', type: 'entra', config: {}, has_credential: true }])),
      'GET /api/v1/saas/offboarding': () => json(page(current ? [current] : [])),
      'POST /api/v1/saas/offboarding': () => {
        current = plan('planned');
        return json(current, 201);
      },
      [`POST /api/v1/saas/offboarding/${PLAN}/confirm`]: () => {
        current = plan('running');
        return json(current, 202);
      },
    });
    renderPage();

    const user = await screen.findByLabelText(t('saas.offboarding.user'), { exact: false });
    fireEvent.change(user, { target: { value: 'megan@contoso.com' } });
    fireEvent.click(screen.getByRole('button', { name: t('saas.offboarding.create') }));
    const run = await screen.findByRole('button', { name: t('saas.offboarding.run') });
    expect(calls.find((c) => c.method === 'POST')?.body).toMatchObject({
      connector_id: CONN,
      provider: 'microsoft',
      user: 'megan@contoso.com',
      transfer: null,
      remove_licenses: true,
      suspend: true,
    });
    expect(calls.some((c) => c.path.endsWith('/confirm'))).toBe(false);

    fireEvent.click(run);
    const dialog = await screen.findByRole('dialog');
    expect(dialog.textContent).toContain('megan@contoso.com');
    expect(calls.some((c) => c.path.endsWith('/confirm'))).toBe(false);
    fireEvent.click(within(dialog).getByRole('button', { name: t('saas.offboarding.confirm') }));
    await screen.findByText(t('saas.offboarding.status.running'));
    expect(calls.find((c) => c.path.endsWith('/confirm'))?.body).toEqual({ confirm: true });
  });
});
