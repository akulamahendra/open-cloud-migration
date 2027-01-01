import type { Page, Request, Route } from '@playwright/test';
import type { components } from '../../src/api/schema';

// An in-memory stand-in for the FastAPI service, wired in with page.route so the e2e
// suite needs no backend. It answers only the calls the SPA makes; any other /api or
// /auth request is answered 404 and recorded so a test can assert none happened.

type Schemas = components['schemas'];

export const ADMIN_EMAIL = 'admin@example.com';
export const ADMIN_PASSWORD = 'correct horse battery staple';
const TOKEN = 'e2e-session-token';

export interface MockOptions {
  /** Fresh install: no users yet, so every page leads to the setup wizard. */
  needsAdmin?: boolean;
  settingsConfigured?: boolean;
  /** Start signed in (the session token is put in sessionStorage before the app loads). */
  signedIn?: boolean;
  /** Saved UI locale, e.g. `ar` for the right-to-left variant. */
  locale?: string;
}

export interface MockApi {
  /** Bodies sent to PUT /api/v1/setup/settings. */
  savedSettings: Schemas['PlatformSettings'][];
  /** Requests the mock does not know about. */
  unexpected: string[];
}

function session(): Schemas['SessionResponse'] {
  return {
    access_token: TOKEN,
    expires_at: new Date(Date.now() + 60 * 60 * 1000).toISOString(),
    token_type: 'bearer',
  };
}

const ME: Schemas['MeResponse'] = {
  id: '00000000-0000-4000-8000-000000000001',
  tenant_id: '00000000-0000-4000-8000-0000000000aa',
  email: ADMIN_EMAIL,
  role: 'Admin',
  method: 'password',
  permissions: ['plans:read', 'plans:write', 'plans:approve', 'connectors:read', 'self:read', 'jobs:read', 'jobs:write', 'settings:manage', 'users:manage'],
};

function job(n: number, status: Schemas['JobOut']['status']): Schemas['JobOut'] {
  return {
    id: `0000000${n}-1111-4000-8000-000000000000`,
    kind: 'storage',
    status,
    created_at: '2026-03-14T09:26:53Z',
    last_pass_at: null,
    plan_id: null,
    source_conn: '00000000-0000-4000-8000-0000000000b1',
    dest_conn: '00000000-0000-4000-8000-0000000000b2',
    scope: {},
    options: {},
    adaptive: true,
    self_healing: true,
    concurrency_min: 1,
    concurrency_max: 8,
    max_retries: 3,
  };
}

const JOBS: Schemas['Page_JobOut_'] = {
  items: [job(1, 'running'), job(2, 'completed'), job(3, 'failed')],
  total: 3,
  limit: 10,
  offset: 0,
};

function json(route: Route, status: number, body: unknown) {
  return route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
}

function error(route: Route, status: number, code: string, message: string) {
  return json(route, status, { code, message, details: null, request_id: 'e2e' });
}

function authorized(request: Request): boolean {
  return request.headers()['authorization'] === `Bearer ${TOKEN}`;
}

export async function mockApi(page: Page, options: MockOptions = {}): Promise<MockApi> {
  const state = {
    needsAdmin: options.needsAdmin ?? false,
    settingsConfigured: options.settingsConfigured ?? true,
  };
  const api: MockApi = { savedSettings: [], unexpected: [] };

  await page.addInitScript(
    ({ token, locale, signedIn, expiresAt }) => {
      // Runs before every document load; only seed once so the app's own changes persist.
      if (sessionStorage.getItem('e2e.seeded')) return;
      sessionStorage.setItem('e2e.seeded', '1');
      if (locale) localStorage.setItem('ocm.locale', locale);
      else localStorage.removeItem('ocm.locale');
      if (signedIn) {
        sessionStorage.setItem('ocm.session', JSON.stringify({ accessToken: token, expiresAt }));
      }
    },
    {
      token: TOKEN,
      locale: options.locale ?? null,
      signedIn: options.signedIn ?? false,
      expiresAt: session().expires_at,
    },
  );

  await page.route(
    (url) => url.pathname.startsWith('/api/') || url.pathname.startsWith('/auth/'),
    async (route) => {
      const request = route.request();
      const method = request.method();
      const path = new URL(request.url()).pathname;
      const key = `${method} ${path}`;

      switch (key) {
        case 'GET /api/v1/setup/status':
          return json(route, 200, {
            needs_admin: state.needsAdmin,
            settings_configured: state.settingsConfigured,
          } satisfies Schemas['SetupStatus']);
        case 'POST /api/v1/setup/admin':
          if (!state.needsAdmin) return error(route, 409, 'SETUP_COMPLETE', 'errors.setup.complete');
          state.needsAdmin = false;
          return json(route, 201, session());
        case 'PUT /api/v1/setup/settings':
          if (!authorized(request)) return error(route, 401, 'UNAUTHENTICATED', 'errors.unauthenticated');
          api.savedSettings.push(request.postDataJSON() as Schemas['PlatformSettings']);
          state.settingsConfigured = true;
          return json(route, 200, request.postDataJSON());
        case 'POST /auth/login': {
          const body = request.postDataJSON() as { email?: string; password?: string };
          if (body.email === ADMIN_EMAIL && body.password === ADMIN_PASSWORD) {
            return json(route, 200, session());
          }
          return error(route, 401, 'UNAUTHENTICATED', 'errors.auth.invalid_credentials');
        }
        case 'GET /auth/me':
          if (!authorized(request)) return error(route, 401, 'UNAUTHENTICATED', 'errors.unauthenticated');
          return json(route, 200, ME);
        case 'POST /auth/logout':
          if (!authorized(request)) return error(route, 401, 'UNAUTHENTICATED', 'errors.unauthenticated');
          return route.fulfill({ status: 204 });
        case 'GET /api/v1/jobs':
          if (!authorized(request)) return error(route, 401, 'UNAUTHENTICATED', 'errors.unauthenticated');
          return json(route, 200, JOBS);
        default:
          api.unexpected.push(key);
          return error(route, 404, 'NOT_FOUND', 'errors.codes.NOT_FOUND');
      }
    },
  );
  return api;
}
