import { expect, test, type Page } from '@playwright/test';
import { expectNoAxeViolations } from './support/a11y';
import { ADMIN_EMAIL, ADMIN_PASSWORD, mockApi } from './support/mockApi';

// Requirement 28.1: every page and wizard step has zero WCAG 2.1 AA violations, in the
// default locale and in the right-to-left Arabic locale. Selectors use ids and roles so
// the same steps run in both languages.

const LOCALES = [
  { locale: 'en', dir: 'ltr' },
  { locale: 'ar', dir: 'rtl' },
] as const;

/** The 0-based index of the current wizard step in the progress list. */
async function expectStep(page: Page, index: number) {
  await expect(page.locator('ol.steps li').nth(index)).toHaveAttribute('aria-current', 'step');
}

async function chooseOption(page: Page, triggerId: string, index: number) {
  await page.locator(`#${triggerId}`).click();
  await page.getByRole('option').nth(index).click();
  await expect(page.getByRole('listbox')).toHaveCount(0);
}

for (const { locale, dir } of LOCALES) {
  test.describe(`WCAG 2.1 AA (${locale}, ${dir})`, () => {
    test('login page, including the failed sign-in state', async ({ page }) => {
      await mockApi(page, { locale });
      await page.goto('/login');
      await expect(page.locator('html')).toHaveAttribute('dir', dir);
      await expect(page.locator('#login-email')).toBeVisible();
      await expectNoAxeViolations(page, `login (${locale})`);

      await page.locator('#login-email').fill(ADMIN_EMAIL);
      await page.locator('#login-password').fill('wrong password');
      await page.locator('form button[type=submit]').click();
      await expect(page.getByRole('alert')).toBeVisible();
      await expectNoAxeViolations(page, `login error (${locale})`);
    });

    test('every setup wizard step and the external-provider dialog', async ({ page }) => {
      const api = await mockApi(page, { needsAdmin: true, settingsConfigured: false, locale });
      await page.goto('/');
      await expect(page).toHaveURL(/\/setup$/);
      await expect(page.locator('html')).toHaveAttribute('dir', dir);
      const next = page.locator('form button[type=submit]');

      // Step 1: Administrator, empty and with validation errors.
      await expectStep(page, 0);
      await expectNoAxeViolations(page, `admin step (${locale})`);
      await next.click();
      await expect(page.locator('#admin-email-error')).toBeVisible();
      await expectNoAxeViolations(page, `admin step with errors (${locale})`);
      await page.locator('#admin-email').fill(ADMIN_EMAIL);
      await page.locator('#admin-password').fill(ADMIN_PASSWORD);
      await page.locator('#admin-confirm').fill(ADMIN_PASSWORD);
      await next.click();

      // Step 2: TLS, default mode and ACME with its extra fields.
      await expectStep(page, 1);
      await expectNoAxeViolations(page, `TLS step (${locale})`);
      await chooseOption(page, 'tls-mode', 1);
      await expect(page.locator('#tls-acme-email')).toBeVisible();
      await expectNoAxeViolations(page, `TLS step, ACME (${locale})`);
      await page.locator('#tls-hostname').fill('ocm.example.com');
      await page.locator('#tls-acme-email').fill(ADMIN_EMAIL);
      await next.click();

      // Step 3: Notifications, both tabs with their fields shown.
      await expectStep(page, 2);
      await expectNoAxeViolations(page, `notifications step (${locale})`);
      await page.locator('#notify-email-enabled').check();
      await expect(page.locator('#notify-smtp-host')).toBeVisible();
      await expectNoAxeViolations(page, `notifications, email fields (${locale})`);
      await page.locator('#notify-email-enabled').uncheck();
      await page.getByRole('tab').nth(1).click();
      await page.locator('#notify-webhook-enabled').check();
      await expect(page.locator('#notify-webhook-url')).toBeVisible();
      await expectNoAxeViolations(page, `notifications, webhook tab (${locale})`);
      await page.locator('#notify-webhook-url').fill('https://hooks.example.com/ocm');
      await next.click();

      // Step 4: AI assistant, off, then an external provider and its confirmation dialog.
      await expectStep(page, 3);
      await expectNoAxeViolations(page, `AI assistant step (${locale})`);
      await page.locator('#llm-enabled').check();
      await chooseOption(page, 'llm-provider', 1);
      await expect(page.locator('#llm-api-key')).toBeVisible();
      await expectNoAxeViolations(page, `AI assistant, external provider (${locale})`);
      await page.locator('#llm-api-key').fill('sk-test');
      await next.click();
      const dialog = page.getByRole('dialog');
      await expect(dialog).toBeVisible();
      await expectNoAxeViolations(page, `external-provider dialog (${locale})`);
      await dialog.getByRole('button').nth(1).click();

      // Step 5: Review.
      await expectStep(page, 4);
      await expect(dialog).toHaveCount(0);
      await expectNoAxeViolations(page, `review step (${locale})`);
      await next.click();
      await expect(page.locator('#home-title')).toBeVisible();
      expect(api.savedSettings).toHaveLength(1);
      expect(api.unexpected).toEqual([]);
    });

    test('dashboard with jobs and the finish-setup banner', async ({ page }) => {
      const api = await mockApi(page, { signedIn: true, settingsConfigured: false, locale });
      await page.goto('/');
      await expect(page.locator('html')).toHaveAttribute('dir', dir);
      await expect(page.locator('#home-title')).toBeVisible();
      await expect(page.getByRole('table')).toBeVisible();
      await expect(page.locator('.banner.info')).toBeVisible();
      await expectNoAxeViolations(page, `dashboard (${locale})`);
      expect(api.unexpected).toEqual([]);
    });
  });
}
