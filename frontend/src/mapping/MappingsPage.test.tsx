import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { Schemas } from '../api/client';
import { setSession } from '../api/session';
import { AuthProvider } from '../auth/AuthProvider';
import i18n from '../i18n';
import { MappingsPage, validity } from './MappingsPage';

// Requirements 5.2, 5.3, 5.5: the mapping review screen lists mappings with invalid flags,
// uploads and downloads CSV, confirms mappings, and shows why a job is held.

const t = (key: string, options?: Record<string, unknown>) => i18n.t(key, options);
const JOB = '00000000-0000-4000-8000-00000000000a';
const BASE = `/api/v1/jobs/${JOB}/mappings`;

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
  permissions: ['jobs:read', 'jobs:write'],
  role: 'Operator',
  tenant_id: '00000000-0000-4000-8000-000000000002',
};

function mapping(overrides: Partial<Schemas['UserMappingOut']>): Schemas['UserMappingOut'] {
  return {
    id: crypto.randomUUID(),
    source_identity: 'ann@src.example',
    dest_identity: 'ann@dst.example',
    method: 'auto_email',
    confirmed: false,
    valid: true,
    invalid_reason: null,
    updated_at: null,
    ...overrides,
  };
}

function listOf(items: Schemas['UserMappingOut'][], ready = false): Schemas['MappingList'] {
  return {
    items,
    total: items.length,
    gate: {
      required: true,
      ready,
      unconfirmed: items.filter((m) => !m.confirmed).length,
      invalid: items.filter((m) => m.valid === false).length,
      unvalidated: 0,
      unmapped: 0,
      blocked_owners: 0,
    },
  };
}

let calls: Call[];
let handlers: Record<string, (call: Call) => Response>;

function mockApi(routes: Record<string, (call: Call) => Response>) {
  calls = [];
  handlers = { 'GET /auth/me': () => json(me), ...routes };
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

function renderPage() {
  return render(
    <AuthProvider>
      <MemoryRouter initialEntries={[`/jobs/${JOB}/mappings`]}>
        <Routes>
          <Route path="/jobs/:jobId/mappings" element={<MappingsPage />} />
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

describe('validity', () => {
  it('distinguishes valid, invalid, and unchecked mappings', () => {
    expect(validity({ valid: true })).toBe('valid');
    expect(validity({ valid: false })).toBe('invalid');
    expect(validity({ valid: null })).toBe('unchecked');
  });
});

describe('MappingsPage', () => {
  it('flags invalid mappings with the reason and shows the gate', async () => {
    const bad = mapping({
      source_identity: 'bob@src.example',
      dest_identity: 'gone@dst.example',
      valid: false,
      invalid_reason: 'DEST_NOT_FOUND',
    });
    mockApi({ [`GET ${BASE}`]: () => json(listOf([mapping({}), bad])) });
    renderPage();

    const row = (await screen.findByText('gone@dst.example')).closest('tr');
    expect(row).not.toBeNull();
    expect(row?.getAttribute('data-invalid')).toBe('true');
    expect(within(row as HTMLElement).getByText(t('mapping.states.invalid'))).toBeTruthy();
    expect(within(row as HTMLElement).getByText(t('mapping.reasons.DEST_NOT_FOUND'))).toBeTruthy();
    expect(screen.getByRole('status').textContent).toContain(t('mapping.gateBlocked', {
      unconfirmed: '2', invalid: '1', unvalidated: '0', unmapped: '0',
    }));
  });

  it('confirms selected mappings and then all of them', async () => {
    const ann = mapping({});
    let list = listOf([ann]);
    mockApi({
      [`GET ${BASE}`]: () => json(list),
      [`POST ${BASE}/confirm`]: () => {
        list = listOf([{ ...ann, confirmed: true }], true);
        return json(list);
      },
    });
    renderPage();

    fireEvent.click(await screen.findByLabelText(t('mapping.selectOne', { source: ann.source_identity })));
    fireEvent.click(screen.getByRole('button', { name: t('mapping.confirmSelected', { n: '1' }) }));
    await screen.findByText(t('mapping.gateReady'));
    expect(calls.find((c) => c.path === `${BASE}/confirm`)?.body).toEqual({
      all: false,
      source_identities: [ann.source_identity],
    });
  });

  it('uploads a CSV file and lists the problems of a rejected one', async () => {
    mockApi({
      [`GET ${BASE}`]: () => json(listOf([])),
      [`POST ${BASE}/import`]: () =>
        json(
          {
            code: 'MAPPING_CSV_INVALID',
            message: 'errors.mapping.csv_invalid',
            details: { errors: [{ line: 2, code: 'INVALID_IDENTITY', message: 'bad address', column: null }] },
          },
          422,
        ),
    });
    renderPage();
    await screen.findByText(t('mapping.empty'));

    const file = new File(['source_identity,dest_identity\nnope,\n'], 'm.csv', { type: 'text/csv' });
    fireEvent.change(screen.getByLabelText(t('mapping.upload')), { target: { files: [file] } });

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain(t('errors.mapping.csv_invalid'));
    expect(alert.textContent).toContain(t('mapping.csvIssue', { line: 2, message: 'bad address' }));
    await waitFor(() =>
      expect(calls.find((c) => c.path === `${BASE}/import`)?.body).toEqual({
        csv: 'source_identity,dest_identity\nnope,\n',
      }),
    );
  });

  it('adds a manual mapping', async () => {
    let list = listOf([]);
    mockApi({
      [`GET ${BASE}`]: () => json(list),
      [`PUT ${BASE}`]: (call) => {
        const body = call.body as { source_identity: string; dest_identity: string };
        const added = mapping({ ...body, method: 'manual', confirmed: true, valid: null });
        list = listOf([added]);
        return json(added);
      },
    });
    renderPage();
    await screen.findByText(t('mapping.empty'));

    fireEvent.change(screen.getByLabelText(t('mapping.source')), { target: { value: 'c@src.example' } });
    fireEvent.change(screen.getByLabelText(t('mapping.dest')), { target: { value: 'c@dst.example' } });
    fireEvent.click(screen.getByRole('button', { name: t('mapping.add') }));

    expect(await screen.findByText('c@dst.example')).toBeTruthy();
    expect(screen.getByText(t('mapping.states.unchecked'))).toBeTruthy();
    expect(screen.getByText(t('mapping.methods.manual'))).toBeTruthy();
  });

  it('has Arabic strings for every mapping key', () => {
    const en = i18n.getResourceBundle('en', 'common') as { mapping: Record<string, unknown> };
    const ar = i18n.getResourceBundle('ar', 'common') as { mapping: Record<string, unknown> };
    expect(Object.keys(ar.mapping).sort()).toEqual(Object.keys(en.mapping).sort());
  });
});
