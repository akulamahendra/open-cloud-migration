import { expect, test, type Page, type Route } from '@playwright/test';
import { tabTo } from './support/a11y';
import { mockApi } from './support/mockApi';

// Task 40.2 (Req 21.1, 13.5, 8.2): one migration from the wizard through Plan_Approval,
// execution, the validation report and a batch rollback. The API is an in-memory stand-in
// whose "fake connectors" copy three files when the approved plan is applied, so each
// screen shows state produced by the step before it.

const SOURCE = '00000000-0000-4000-8000-0000000000c1';
const DEST = '00000000-0000-4000-8000-0000000000c2';
const JOB = 'j1';
const BATCH = 'b1';
const FILES = [
  { id: 'i1', path: '/Docs/a.txt', size: 100 },
  { id: 'i2', path: '/Docs/b.txt', size: 200 },
  { id: 'i3', path: '/Docs/c.txt', size: 300 },
];

interface Backend {
  approvedHash: string | null;
  applied: boolean;
  copied: string[];
  validated: boolean;
  rolledBack: boolean;
  calls: string[];
}

function json(route: Route, body: unknown, status = 200) {
  return route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
}

async function fakeBackend(page: Page): Promise<Backend> {
  const state: Backend = {
    approvedHash: null, applied: false, copied: [], validated: false, rolledBack: false, calls: [],
  };
  const plan = {
    id: 'p1', version: 1, plan_hash: 'b'.repeat(64), status: 'pending_approval', approved: false,
    actions: [{ id: 'batch', type: 'create_batch' }], destructive_actions: 0,
    summary: { planner: 'rules', batches: [{ name: 'First', owners: ['user@example.com'] }], tz: 'UTC' },
  };
  const connections = [SOURCE, DEST].map((id, i) => ({
    id, name: i ? 'Fake destination' : 'Fake source', type: 'fake', has_credential: true,
  }));
  const bytes = FILES.reduce((sum, f) => sum + f.size, 0);
  const now = '2026-03-14T10:00:00Z';

  await page.route('**/api/v1/connectors*', (route) => json(route, { items: connections, total: 2 }));
  await page.route('**/api/v1/jobs', (route) => json(route, { id: JOB, status: 'pending' }, 201));
  await page.route(`**/jobs/${JOB}/assessment`, (route) => json(route, { id: 'r1', status: 'requested' }));
  await page.route(`**/jobs/${JOB}/wizard/mappings`, (route) => json(route, {
    provider: null, source_users: 1, dest_users: 1, exact_matches: 1,
    proposals: [{ source_identity: 'user@example.com', dest_identity: 'user@example.com', method: 'email', confidence: 1 }],
  }));
  await page.route(`**/jobs/${JOB}/wizard/plan`, (route) => json(route, plan, 201));
  await page.route('**/plans/p1/approve', (route) => {
    state.approvedHash = (route.request().postDataJSON() as { plan_hash: string }).plan_hash;
    Object.assign(plan, { approved: true, status: 'approved' });
    return json(route, plan);
  });
  await page.route('**/plans/p1/apply', (route) => {
    // The Plan_Approval gate: nothing runs before the exact hash was approved.
    if (state.approvedHash !== plan.plan_hash) {
      return json(route, { code: 'PLAN_NOT_APPROVED', message: 'errors.plan.not_approved' }, 409);
    }
    state.applied = true;
    state.copied = FILES.map((f) => f.path); // the fake connectors transfer the batch
    state.calls.push('apply');
    return json(route, { plan: { ...plan, status: 'applied' }, jobs: { job: JOB }, batches: [BATCH], schedules: [] });
  });
  await page.route(`**/jobs/${JOB}/report`, (route) => json(route, {
    kind: 'summary', job_id: JOB, generated_at: now, started_at: now, finished_at: now,
    status: state.applied ? 'completed' : 'pending',
    total_items: FILES.length, bytes_total: bytes, bytes_done: state.applied ? bytes : 0,
    counts: state.applied ? { completed: state.copied.length } : { pending: FILES.length },
    errors_by_code: {}, duration_s: 12, throughput_bytes_per_s: 50, throughput_items_per_s: 0.25,
  }));
  const validation = () => ({
    id: 'v1', job_id: JOB, batch_id: null, status: 'completed', requested_by: 'admin@example.com',
    created_at: now, finished_at: now, error: null,
    matched: 2, mismatched: 1, missing: 0, requeued: 1,
    summary: { source_items: 3, source_bytes: bytes, source_folders: 1, dest_items: 3, dest_bytes: bytes - 1, dest_folders: 1 },
    items: FILES.map((f, i) => ({
      item_id: f.id, source_path: f.path, dest_path: f.path,
      outcome: i === 1 ? 'mismatched' : 'matched', reason: i === 1 ? 'hash' : null,
      requeued: i === 1, details: null,
    })),
  });
  await page.route(`**/jobs/${JOB}/validation*`, (route) => {
    const method = route.request().method();
    if (method === 'POST') {
      if (!state.applied) return json(route, { code: 'INVALID_JOB_TRANSITION', message: 'x' }, 409);
      state.validated = true;
      state.calls.push('validate');
      return json(route, validation(), 202);
    }
    return state.validated
      ? json(route, validation())
      : json(route, { code: 'VALIDATION_NOT_FOUND', message: 'errors.validation.not_found' }, 404);
  });
  await page.route(`**/jobs/${JOB}/batches?*`, (route) => json(route, {
    items: [{
      id: BATCH, job_id: JOB, name: 'First', item_count: state.copied.length,
      status: state.rolledBack ? 'rolled_back' : 'completed', created_at: now, validated_at: now,
    }],
    total: 1, limit: 200, offset: 0,
  }));
  const preview = {
    batch_id: BATCH, total: 3, reversible: 2, irreversible: 1, reasons: { NO_PRIOR_VERSION: 1 },
    items: FILES.map((f, i) => ({
      item_id: f.id, source_path: f.path, reversible: i !== 2, reasons: i === 2 ? ['NO_PRIOR_VERSION'] : [],
    })),
  };
  const rollbackRun = () => ({
    id: 'rb1', job_id: JOB, batch_id: BATCH, status: 'completed', requested_by: 'admin@example.com',
    requested_at: now, finished_at: now, reversible: 2, reversed: 2, irreversible: 1, failed: 0,
    items: FILES.map((f, i) => ({
      item_id: f.id, source_path: f.path, outcome: i === 2 ? 'irreversible' : 'reversed',
      reasons: i === 2 ? ['NO_PRIOR_VERSION'] : [],
    })),
  });
  await page.route(`**/jobs/${JOB}/batches/${BATCH}/rollback/report`, (route) => state.rolledBack
    ? json(route, rollbackRun())
    : json(route, { code: 'ROLLBACK_NOT_FOUND', message: 'errors.rollback.not_found' }, 404));
  await page.route(`**/jobs/${JOB}/batches/${BATCH}/rollback`, (route) => {
    if (route.request().method() === 'GET') return json(route, preview);
    expect(route.request().postDataJSON()).toEqual({ confirm: true });
    state.rolledBack = true;
    state.copied = FILES.filter((_, i) => i === 2).map((f) => f.path); // the irreversible item stays
    state.calls.push('rollback');
    return json(route, rollbackRun(), 202);
  });
  return state;
}

async function press(page: Page, name: string, dialog = false) {
  const root = dialog ? page.getByRole('dialog') : page;
  const button = root.getByRole('button', { name, exact: true });
  await expect(button).toBeEnabled();
  await tabTo(page, button);
  await page.keyboard.press('Enter');
}

test('wizard to approval, execution, validation report and rollback', async ({ page }) => {
  await mockApi(page, { signedIn: true });
  const backend = await fakeBackend(page);

  // 1. Wizard through Plan_Approval and apply (Req 21.1).
  await page.goto(`/wizard?source=${SOURCE}&dest=${DEST}`);
  const steps = page.locator('ol.steps li');
  await expect(steps).toHaveCount(6);
  for (const [i, action] of ['', 'Start discovery', 'Propose user mappings', 'Build the plan', ''].entries()) {
    await expect(steps.nth(i)).toHaveAttribute('aria-current', 'step');
    if (action) await press(page, action);
    await press(page, 'Next');
  }
  for (const name of ['Approve plan', 'Apply plan']) {
    await press(page, name);
    await press(page, name, true);
    await expect(page.getByRole('dialog')).toHaveCount(0);
  }
  expect(backend.approvedHash).toBe('b'.repeat(64));
  expect(backend.copied).toHaveLength(3);

  // 2. Execution: the job summary shows the completed transfer.
  await page.goto(`/jobs/${JOB}/reports`);
  await expect(page.getByRole('status').filter({ hasText: 'Job status: Completed.' })).toBeVisible();

  // 3. Validation report (Req 13.5).
  await page.getByRole('tab', { name: 'Validation' }).click();
  await expect(page.getByText('This job has not been validated yet.')).toBeVisible();
  await press(page, 'Validate now');
  const differences = page.getByRole('table', { name: 'Differences' });
  await expect(differences.locator('tr[data-outcome="mismatched"]')).toHaveCount(1);
  await expect(differences).toContainText('/Docs/b.txt');
  await expect(differences).toContainText('Content hash differs');

  // 4. Rollback: preview, confirmation, report (Req 8.2).
  await page.goto(`/jobs/${JOB}/batches`);
  await page.getByRole('link', { name: 'Roll back batch First' }).click();
  await expect(page.getByRole('heading', { name: 'Before you roll back' })).toBeVisible();
  await expect(page.getByRole('table', { name: 'Items that cannot be reversed' })).toContainText('/Docs/c.txt');
  expect(backend.rolledBack).toBe(false);
  await press(page, 'Roll back batch');
  await expect(page.getByRole('dialog')).toContainText('2 items will be reversed. 1 items cannot be reversed');
  await press(page, 'Roll back', true);
  await expect(page.getByRole('status').filter({ hasText: 'Rollback finished.' })).toContainText(
    '2 reversed, 1 could not be reversed, 0 failed.',
  );
  await expect(page.locator('tr[data-outcome="irreversible"]')).toContainText('/Docs/c.txt');

  expect(backend.calls).toEqual(['apply', 'validate', 'rollback']);
  expect(backend.copied).toEqual(['/Docs/c.txt']);
});
