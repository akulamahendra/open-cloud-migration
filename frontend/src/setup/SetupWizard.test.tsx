import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';

import type { Schemas } from '../api/client';
import { setSession } from '../api/session';
import { AuthProvider } from '../auth/AuthProvider';
import i18n from '../i18n';
import { SetupPage } from './SetupPage';
import { SetupStatusProvider } from './SetupStatusProvider';
import type { PlatformSettings, SettingsOut } from './settingsDraft';

// Requirement 27.6: on first start the UI presents a setup wizard that creates the first
// Administrator and configures TLS, notifications, and an optional LLM_Provider.

const t = (key: string, options?: Record<string, unknown>) => i18n.t(key, options);
const FUTURE = new Date(Date.now() + 3_600_000).toISOString();
const ADMIN_PASSWORD = 'correct horse battery staple';

interface Call {
  method: string;
  path: string;
  authorization: string | null;
  body: unknown;
}

type Handler = (call: Call) => Response | Promise<Response>;

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

const me: Schemas['MeResponse'] = {
  id: '00000000-0000-4000-8000-000000000001',
  email: 'admin@example.com',
  method: 'password',
  permissions: ['settings:manage'],
  role: 'Admin',
  tenant_id: '00000000-0000-4000-8000-000000000002',
};

let calls: Call[];
let routes: Record<string, Handler>;

/** Replaces fetch with a router over `routes`; every request is recorded in `calls`. */
function mockApi(handlers: Record<string, Handler>) {
  calls = [];
  routes = handlers;
  vi.stubGlobal(
    'fetch',
    vi.fn(async (request: Request) => {
      const url = new URL(request.url);
      const text = request.method === 'GET' ? '' : await request.text();
      const call: Call = {
        method: request.method,
        path: url.pathname,
        authorization: request.headers.get('Authorization'),
        body: text ? JSON.parse(text) : undefined,
      };
      calls.push(call);
      const handler = routes[`${call.method} ${call.path}`];
      return handler ? handler(call) : json({ code: 'NOT_FOUND', message: '' }, 404);
    }),
  );
}

const callsTo = (method: string, path: string) => calls.filter((c) => c.method === method && c.path === path);

function renderSetup() {
  return render(
    <SetupStatusProvider>
      <AuthProvider>
        <MemoryRouter initialEntries={['/setup']}>
          <Routes>
            <Route path="/setup" element={<SetupPage />} />
            <Route path="/" element={<p>dashboard</p>} />
            <Route path="/login" element={<p>login</p>} />
          </Routes>
        </MemoryRouter>
      </AuthProvider>
    </SetupStatusProvider>,
  );
}

const heading = () => screen.getByRole('heading', { level: 2 });

async function expectStep(current: number, total: number, step: string) {
  const title = t(`setup.steps.${step}`);
  await waitFor(() => expect(heading().textContent).toBe(t('setup.stepHeading', { current, total, title })));
}

function type(label: string, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}

function click(name: string) {
  fireEvent.click(screen.getByRole('button', { name }));
}

/** Opens a Radix Select with the keyboard and picks an option. */
async function choose(label: string, option: string) {
  fireEvent.keyDown(screen.getByRole('combobox', { name: label }), { key: 'Enter' });
  fireEvent.click(await screen.findByRole('option', { name: option }));
  await waitFor(() => expect(screen.queryByRole('listbox')).toBeNull());
}

const fieldError = (label: string) => {
  const input = screen.getByLabelText(label);
  const id = input.getAttribute('aria-describedby')?.split(' ').find((part) => part.endsWith('-error'));
  return id ? (document.getElementById(id)?.textContent ?? null) : null;
};

beforeAll(() => {
  // Radix Select calls these DOM APIs, which jsdom does not implement.
  Element.prototype.hasPointerCapture ??= () => false;
  Element.prototype.releasePointerCapture ??= () => undefined;
  Element.prototype.scrollIntoView ??= () => undefined;
});

beforeEach(async () => {
  await i18n.changeLanguage('en');
  setSession(null);
});

afterEach(() => {
  act(() => setSession(null));
  vi.unstubAllGlobals();
});

describe('first-run setup wizard', () => {
  function firstRunApi() {
    let needsAdmin = true;
    let configured = false;
    mockApi({
      'GET /api/v1/setup/status': () => json({ needs_admin: needsAdmin, settings_configured: configured }),
      'POST /api/v1/setup/admin': () => {
        needsAdmin = false;
        return json({ access_token: 'first-token', expires_at: FUTURE, token_type: 'bearer' }, 201);
      },
      'GET /auth/me': () => json(me),
      'PUT /api/v1/setup/settings': () => {
        configured = true;
        return json({});
      },
    });
  }

  async function createAdmin(email = 'Admin@Example.com') {
    await expectStep(1, 5, 'admin');
    type(t('auth.email'), email);
    type(t('auth.password'), ADMIN_PASSWORD);
    type(t('setup.admin.confirm'), ADMIN_PASSWORD);
    click(t('setup.admin.create'));
    await expectStep(2, 5, 'tls');
  }

  it('walks Administrator, TLS, notifications, external LLM with confirmation, review, and submit', async () => {
    firstRunApi();
    renderSetup();

    // Step 1: Administrator. Invalid input is reported without calling the API.
    await expectStep(1, 5, 'admin');
    const progress = screen.getByRole('list', { name: t('setup.progress') });
    expect(within(progress).getAllByRole('listitem').map((li) => li.textContent)).toEqual(
      ['admin', 'tls', 'notifications', 'llm', 'review'].map((id) => t(`setup.steps.${id}`)),
    );
    click(t('setup.admin.create'));
    expect(screen.getByRole('alert').textContent).toBe(t('validation.fixErrors'));
    expect(fieldError(t('auth.email'))).toBe(t('validation.email'));
    expect(fieldError(t('auth.password'))).toBe(t('validation.passwordLength', { min: 12 }));
    expect(callsTo('POST', '/api/v1/setup/admin')).toHaveLength(0);

    await createAdmin();
    expect(callsTo('POST', '/api/v1/setup/admin')[0]?.body).toEqual({
      email: 'Admin@Example.com',
      password: ADMIN_PASSWORD,
    });
    // The new session signs the Administrator in.
    await waitFor(() => expect(callsTo('GET', '/auth/me')[0]?.authorization).toBe('Bearer first-token'));
    // The Administrator already exists, so there is no way back to step 1.
    expect(screen.queryByRole('button', { name: t('common.back') })).toBeNull();
    expect(document.activeElement).toBe(heading());

    // Step 2: TLS with Let's Encrypt.
    await choose(t('setup.tls.mode'), t('setup.tls.modes.acme'));
    click(t('common.next'));
    expect(fieldError(t('setup.tls.hostname'))).toBe(t('validation.required'));
    expect(fieldError(t('setup.tls.acmeEmail'))).toBe(t('validation.email'));
    await expectStep(2, 5, 'tls');
    type(t('setup.tls.hostname'), 'ocm.example.com');
    type(t('setup.tls.acmeEmail'), 'ops@example.com');
    click(t('common.next'));
    await expectStep(3, 5, 'notifications');

    // Step 3: notifications by webhook.
    fireEvent.mouseDown(screen.getByRole('tab', { name: t('setup.notifications.webhook') }), { button: 0 });
    fireEvent.click(await screen.findByLabelText(t('setup.notifications.webhookEnabled')));
    type(t('setup.notifications.webhookUrl'), 'hooks.example.com');
    click(t('common.next'));
    // The tab holding the error stays open.
    expect(fieldError(t('setup.notifications.webhookUrl'))).toBe(t('validation.url'));
    type(t('setup.notifications.webhookUrl'), 'https://hooks.example.com/ocm');

    // Back keeps what was entered.
    click(t('common.back'));
    await expectStep(2, 5, 'tls');
    expect((screen.getByLabelText(t('setup.tls.hostname')) as HTMLInputElement).value).toBe('ocm.example.com');
    click(t('common.next'));
    await expectStep(3, 5, 'notifications');
    click(t('common.next'));
    await expectStep(4, 5, 'llm');

    // Step 4: an external LLM_Provider needs an API key and an explicit confirmation.
    fireEvent.click(screen.getByLabelText(t('setup.llm.enabled')));
    await choose(t('setup.llm.provider'), t('setup.llm.providers.openai'));
    expect(screen.getByText(t('setup.llm.externalHint'))).toBeTruthy();
    click(t('common.next'));
    expect(fieldError(t('setup.llm.apiKey'))).toBe(t('validation.required'));
    expect(screen.queryByRole('dialog')).toBeNull();
    type(t('setup.llm.apiKey'), 'sk-test');

    click(t('common.next'));
    let dialog = await screen.findByRole('dialog', { name: t('setup.llm.confirmTitle') });
    expect(dialog.textContent).toContain(t('setup.llm.providers.openai'));
    fireEvent.click(within(dialog).getByRole('button', { name: t('common.cancel') }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await expectStep(4, 5, 'llm');

    click(t('common.next'));
    dialog = await screen.findByRole('dialog', { name: t('setup.llm.confirmTitle') });
    fireEvent.click(within(dialog).getByRole('button', { name: t('setup.llm.confirmAccept') }));
    await expectStep(5, 5, 'review');

    // Step 5: review.
    const summary = Object.fromEntries(
      [...document.querySelectorAll('.summary div')].map((row) => [
        row.querySelector('dt')?.textContent,
        row.querySelector('dd')?.textContent,
      ]),
    );
    expect(summary).toEqual({
      [t('setup.review.admin')]: 'admin@example.com',
      [t('setup.tls.mode')]: t('setup.tls.modes.acme'),
      [t('setup.tls.hostname')]: 'ocm.example.com',
      [t('setup.notifications.email')]: t('common.no'),
      [t('setup.notifications.webhook')]: t('common.yes'),
      [t('setup.review.assistant')]: t('setup.llm.providers.openai'),
    });
    expect(callsTo('PUT', '/api/v1/setup/settings')).toHaveLength(0);

    // Submit.
    click(t('setup.finish'));
    expect(await screen.findByText('dashboard')).toBeTruthy();
    const [put] = callsTo('PUT', '/api/v1/setup/settings');
    expect(put?.authorization).toBe('Bearer first-token');
    const body = put?.body as PlatformSettings;
    expect(body.tls).toEqual({
      mode: 'acme',
      hostname: 'ocm.example.com',
      acme_email: 'ops@example.com',
      certificate_pem: null,
      private_key_pem: null,
    });
    expect(body.notifications).toMatchObject({
      email_enabled: false,
      webhook_enabled: true,
      webhook_url: 'https://hooks.example.com/ocm',
    });
    expect(body.llm).toEqual({
      enabled: true,
      provider: 'openai',
      base_url: null,
      model: null,
      api_key: 'sk-test',
      external_confirmed: true,
    });
  });

  it('skips the confirmation for a local Ollama provider', async () => {
    firstRunApi();
    renderSetup();
    await createAdmin();
    click(t('common.next'));
    await expectStep(3, 5, 'notifications');
    click(t('common.next'));
    await expectStep(4, 5, 'llm');
    fireEvent.click(screen.getByLabelText(t('setup.llm.enabled')));
    expect(screen.getByText(t('setup.llm.localHint'))).toBeTruthy();
    expect(screen.queryByLabelText(t('setup.llm.apiKey'))).toBeNull();
    click(t('common.next'));
    await expectStep(5, 5, 'review');
    expect(screen.queryByRole('dialog')).toBeNull();

    click(t('setup.finish'));
    expect(await screen.findByText('dashboard')).toBeTruthy();
    const body = callsTo('PUT', '/api/v1/setup/settings')[0]?.body as PlatformSettings;
    expect(body.tls.mode).toBe('self_signed');
    expect(body.llm).toMatchObject({ enabled: true, provider: 'ollama', external_confirmed: false });
  });

  it('shows the API error when setup was already completed elsewhere', async () => {
    mockApi({
      'GET /api/v1/setup/status': () => json({ needs_admin: true, settings_configured: false }),
      'POST /api/v1/setup/admin': () => json({ code: 'SETUP_COMPLETE', message: 'errors.setup.complete' }, 409),
    });
    renderSetup();
    await expectStep(1, 5, 'admin');
    type(t('auth.email'), 'admin@example.com');
    type(t('auth.password'), ADMIN_PASSWORD);
    type(t('setup.admin.confirm'), ADMIN_PASSWORD);
    click(t('setup.admin.create'));
    expect((await screen.findByRole('alert')).textContent).toBe(t('errors.setup.complete'));
    await expectStep(1, 5, 'admin');
    // The status is reloaded so the app can route to sign-in.
    await waitFor(() => expect(callsTo('GET', '/api/v1/setup/status').length).toBeGreaterThan(1));
  });
});

describe('settings wizard after setup', () => {
  const saved: SettingsOut = {
    configured: true,
    tls: { mode: 'proxy', hostname: null, acme_email: null, certificate_pem: null, has_private_key: false },
    notifications: {
      email_enabled: false,
      smtp_host: null,
      smtp_port: 587,
      smtp_username: null,
      has_smtp_password: false,
      smtp_starttls: true,
      from_address: null,
      recipients: [],
      webhook_enabled: false,
      webhook_url: null,
      has_webhook_secret: false,
    },
    llm: {
      enabled: true,
      provider: 'anthropic',
      base_url: null,
      model: 'claude',
      has_api_key: true,
      external_confirmed: true,
    },
  };

  it('loads saved settings, keeps stored secrets, and reports a failed save', async () => {
    let failNext = true;
    mockApi({
      'GET /api/v1/setup/status': () => json({ needs_admin: false, settings_configured: true }),
      'GET /auth/me': () => json(me),
      'GET /api/v1/setup/settings': () => json(saved),
      'PUT /api/v1/setup/settings': () => {
        if (!failNext) return json({});
        failNext = false;
        return json({ code: 'VALIDATION_ERROR', message: '' }, 422);
      },
    });
    act(() => setSession({ accessToken: 'admin-token', expiresAt: FUTURE }));
    renderSetup();

    // No Administrator step; the saved values fill the form.
    await expectStep(1, 4, 'tls');
    expect(screen.getByRole('combobox', { name: t('setup.tls.mode') }).textContent).toContain(
      t('setup.tls.modes.proxy'),
    );
    click(t('common.next'));
    await expectStep(2, 4, 'notifications');
    click(t('common.next'));
    await expectStep(3, 4, 'llm');
    expect(screen.getByText(t('setup.secretStored'))).toBeTruthy();
    // Already confirmed and a key is stored: no dialog, no API key needed.
    click(t('common.next'));
    await expectStep(4, 4, 'review');
    expect(screen.queryByRole('dialog')).toBeNull();

    click(t('setup.finish'));
    expect((await screen.findByRole('alert')).textContent).toBe(t('errors.codes.VALIDATION_ERROR'));
    await expectStep(4, 4, 'review');

    click(t('setup.finish'));
    expect(await screen.findByText('dashboard')).toBeTruthy();
    const puts = callsTo('PUT', '/api/v1/setup/settings');
    expect(puts).toHaveLength(2);
    expect(puts[1]?.authorization).toBe('Bearer admin-token');
    const body = puts[1]?.body as PlatformSettings;
    expect(body.tls.mode).toBe('proxy');
    expect(body.llm).toEqual({
      enabled: true,
      provider: 'anthropic',
      base_url: null,
      model: 'claude',
      api_key: null,
      external_confirmed: true,
    });
  });
});
