import { expect, test } from '@playwright/test';
import { tabTo } from './support/a11y';
import { mockApi } from './support/mockApi';

test('keyboard-only migration reaches approval in six screens and applies the approved hash', async ({ page }) => {
  await mockApi(page, { signedIn: true });
  const source = '00000000-0000-4000-8000-0000000000c1';
  const dest = '00000000-0000-4000-8000-0000000000c2';
  const plan = {
    id: 'p1', version: 1, plan_hash: 'a'.repeat(64), status: 'pending_approval', approved: false,
    actions: [{id: 'batch', type: 'create_batch'}], destructive_actions: 0,
    summary: { planner: 'rules', batches: [{name: 'First', owners: ['user@example.com']}], tz: 'UTC' },
  };
  const connections = [source, dest].map((id, i) => ({ id, name: 'Cloud ' + i, type: 'google_drive', has_credential: true }));
  await page.route('**/api/v1/connectors*', route => route.fulfill({json: {items: connections, total: 2}}));
  await page.route('**/api/v1/jobs', route => route.fulfill({status: 201, json: {id: 'j1', status: 'pending'}}));
  await page.route('**/jobs/j1/assessment', route => route.fulfill({json: {id: 'r1', status: 'requested'}}));
  await page.route('**/jobs/j1/wizard/mappings', route => route.fulfill({json: {
    provider: null, source_users: 1, dest_users: 1, exact_matches: 1,
    proposals: [{source_identity: 'user@example.com', dest_identity: 'user@example.com', method: 'email', confidence: 1}],
  }}));
  await page.route('**/jobs/j1/wizard/plan', route => route.fulfill({status: 201, json: plan}));
  await page.route('**/plans/p1/approve', route => {
    expect(route.request().postDataJSON()).toEqual({plan_hash: plan.plan_hash});
    plan.approved = true;
    plan.status = 'approved';
    return route.fulfill({json: plan});
  });
  await page.route('**/plans/p1/apply', route => {
    expect(plan.approved).toBe(true);
    return route.fulfill({json: {plan: {...plan, status: 'applied'}, jobs: {}, batches: [], schedules: []}});
  });
  await page.goto('/wizard?source=' + source + '&dest=' + dest);
  const steps = page.locator('ol.steps li');
  await expect(steps).toHaveCount(6);
  async function press(name: string, dialog = false) {
    const root = dialog ? page.getByRole('dialog') : page;
    const button = root.getByRole('button', {name, exact: true});
    await expect(button).toBeEnabled();
    await tabTo(page, button);
    await page.keyboard.press('Enter');
  }
  const actions = ['', 'Start discovery', 'Propose user mappings', 'Build the plan', ''];
  for (const [i, action] of actions.entries()) {
    await expect(steps.nth(i)).toHaveAttribute('aria-current', 'step');
    if (action) await press(action);
    await press('Next');
  }
  await expect(steps.nth(5)).toHaveAttribute('aria-current', 'step');
  for (const name of ['Approve plan', 'Apply plan']) {
    await press(name);
    await press(name, true);
    await expect(page.getByRole('dialog')).toHaveCount(0);
  }
  await expect(page.getByRole('link', {name: 'View the plan'})).toBeVisible();
});
