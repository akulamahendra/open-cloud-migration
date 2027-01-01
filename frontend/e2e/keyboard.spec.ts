import { expect, test, type Page } from '@playwright/test';
import {
  expectFocusTrapped,
  expectNoAxeViolations,
  expectNoKeyboardTrap,
  expectVisibleFocus,
  tabTo,
} from './support/a11y';
import { ADMIN_EMAIL, ADMIN_PASSWORD, mockApi } from './support/mockApi';

// Requirement 28.2: login and the whole setup wizard work with the keyboard alone.
// These tests only use page.keyboard to move focus and act; no clicks, no .focus().

const focused = (page: Page) => page.locator(':focus');

async function expectStep(page: Page, index: number) {
  await expect(page.locator('ol.steps li').nth(index)).toHaveAttribute('aria-current', 'step');
}

/** Tabs to an input and types into it. */
async function typeInto(page: Page, selector: string, text: string) {
  await tabTo(page, page.locator(selector));
  await page.keyboard.type(text);
}

/** Opens the focused Radix Select with `key` and waits for the highlighted option. */
async function openSelect(page: Page, key: string, highlighted: number) {
  await page.keyboard.press(key);
  await expect(page.getByRole('listbox')).toBeVisible();
  await expect(page.getByRole('option').nth(highlighted)).toBeFocused();
}

/** Moves the highlight in an open listbox and waits until it lands on option `index`. */
async function highlight(page: Page, key: string, index: number) {
  await page.keyboard.press(key);
  await expect(page.getByRole('option').nth(index)).toBeFocused();
}

async function pressSubmit(page: Page) {
  await tabTo(page, page.locator('form button[type=submit]'));
  await page.keyboard.press('Enter');
}

/** Creates the Administrator on step 1 using only the keyboard. */
async function createAdminByKeyboard(page: Page) {
  await expectStep(page, 0);
  await typeInto(page, '#admin-email', ADMIN_EMAIL);
  await typeInto(page, '#admin-password', ADMIN_PASSWORD);
  await typeInto(page, '#admin-confirm', ADMIN_PASSWORD);
  await pressSubmit(page);
  await expectStep(page, 1);
}

test('login works with the keyboard only, including the error path', async ({ page }) => {
  const api = await mockApi(page);
  await page.goto('/login');
  await expect(page.locator('#login-email')).toBeVisible();
  await expectNoKeyboardTrap(page);

  // The skip link is the first stop and moves focus to <main>.
  await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur());
  await page.keyboard.press('Tab');
  await expect(focused(page)).toHaveClass(/skip-link/);
  await expectVisibleFocus(page);
  await page.keyboard.press('Enter');
  await expect(page.locator('main')).toBeFocused();

  // A wrong password: the error is announced and receives focus.
  await typeInto(page, '#login-email', ADMIN_EMAIL);
  await typeInto(page, '#login-password', 'wrong password');
  await page.keyboard.press('Enter');
  const alert = page.getByRole('alert');
  await expect(alert).toBeVisible();
  await expect(alert).toBeFocused();

  // Fix the password and sign in with Enter.
  await tabTo(page, page.locator('#login-password'));
  await page.keyboard.press('ControlOrMeta+A');
  await page.keyboard.type(ADMIN_PASSWORD);
  await page.keyboard.press('Enter');
  await expect(page.locator('#home-title')).toBeVisible();
  await expect(page.getByRole('table')).toBeVisible();
  await expectNoKeyboardTrap(page);

  // Sign out is reachable too.
  await tabTo(page, page.locator('.user-menu button'));
  await page.keyboard.press('Enter');
  await expect(page.locator('#login-email')).toBeVisible();
  expect(api.unexpected).toEqual([]);
});

test('the whole setup wizard works with the keyboard only', async ({ page }) => {
  const api = await mockApi(page, { needsAdmin: true, settingsConfigured: false });
  await page.goto('/');
  await expect(page).toHaveURL(/\/setup$/);
  await expectStep(page, 0);
  await expectNoKeyboardTrap(page);

  // Step 1: Enter on an invalid form shows errors without leaving the step.
  await tabTo(page, page.locator('#admin-email'));
  await page.keyboard.press('Enter');
  await expect(page.locator('#admin-email-error')).toBeVisible();
  await expectStep(page, 0);
  await createAdminByKeyboard(page);

  // Step 2: TLS. Focus moved to the step heading; the Select is the next stop.
  await expect(page.locator('#setup-step-title')).toBeFocused();
  await expectNoKeyboardTrap(page);
  const tlsMode = page.locator('#tls-mode');
  await tabTo(page, tlsMode);
  // Arrow keys open the listbox and move the highlight; Escape closes it unchanged.
  const before = await tlsMode.textContent();
  await openSelect(page, 'ArrowDown', 0);
  await highlight(page, 'ArrowDown', 1);
  await page.keyboard.press('Escape');
  await expect(page.getByRole('listbox')).toHaveCount(0);
  await expect(tlsMode).toBeFocused();
  await expect(tlsMode).toHaveText(before ?? '');
  // Enter opens it; ArrowDown then Enter picks ACME and returns focus to the trigger.
  await openSelect(page, 'Enter', 0);
  await highlight(page, 'ArrowDown', 1);
  await page.keyboard.press('Enter');
  await expect(page.getByRole('listbox')).toHaveCount(0);
  await expect(tlsMode).toBeFocused();
  await expect(tlsMode).toContainText("Let's Encrypt (ACME)");
  await typeInto(page, '#tls-hostname', 'ocm.example.com');
  await typeInto(page, '#tls-acme-email', ADMIN_EMAIL);
  await pressSubmit(page);

  // Step 3: Notifications. Arrow keys move between the tabs.
  await expectStep(page, 2);
  await expectNoKeyboardTrap(page);
  const [emailTab, webhookTab] = [page.getByRole('tab').nth(0), page.getByRole('tab').nth(1)];
  await tabTo(page, emailTab);
  await expect(emailTab).toHaveAttribute('aria-selected', 'true');
  await page.keyboard.press('ArrowRight');
  await expect(webhookTab).toBeFocused();
  await expect(webhookTab).toHaveAttribute('aria-selected', 'true');
  await page.keyboard.press('ArrowLeft');
  await expect(emailTab).toBeFocused();
  await expect(emailTab).toHaveAttribute('aria-selected', 'true');
  await page.keyboard.press('End');
  await expect(webhookTab).toHaveAttribute('aria-selected', 'true');
  // Space toggles the checkbox; its field appears and is the next stop.
  await tabTo(page, page.locator('#notify-webhook-enabled'));
  await page.keyboard.press('Space');
  await expect(page.locator('#notify-webhook-enabled')).toBeChecked();
  await typeInto(page, '#notify-webhook-url', 'https://hooks.example.com/ocm');
  await pressSubmit(page);

  // Step 4: AI assistant with an external provider and its confirmation dialog.
  await expectStep(page, 3);
  await tabTo(page, page.locator('#llm-enabled'));
  await page.keyboard.press('Space');
  const provider = page.locator('#llm-provider');
  await tabTo(page, provider);
  await openSelect(page, 'Space', 0);
  await highlight(page, 'ArrowDown', 1);
  await page.keyboard.press('Enter');
  await expect(provider).toContainText('OpenAI');
  await expect(provider).toBeFocused();
  await typeInto(page, '#llm-api-key', 'sk-test');
  await expectNoKeyboardTrap(page);
  const next = page.locator('form button[type=submit]');
  await pressSubmit(page);

  const dialog = page.getByRole('dialog');
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText('OpenAI');
  // Focus moves into the dialog and Tab / Shift+Tab cannot leave it.
  await expect(dialog.locator(':focus')).toHaveCount(1);
  await expectFocusTrapped(page, dialog);
  // Escape closes it and focus returns to the button that opened it.
  await page.keyboard.press('Escape');
  await expect(dialog).toHaveCount(0);
  await expect(next).toBeFocused();
  await expectStep(page, 3);
  // Reopen with Enter, and the Cancel button also restores focus.
  await page.keyboard.press('Enter');
  await expect(dialog).toBeVisible();
  await tabTo(page, dialog.getByRole('button', { name: 'Cancel' }));
  await page.keyboard.press('Enter');
  await expect(dialog).toHaveCount(0);
  await expect(next).toBeFocused();
  // Reopen and accept.
  await page.keyboard.press('Enter');
  await expect(dialog).toBeVisible();
  await tabTo(page, dialog.getByRole('button', { name: 'Use this provider' }));
  await page.keyboard.press('Enter');
  await expect(dialog).toHaveCount(0);

  // Step 5: Review. Focus moves to the new step heading, not lost to <body>.
  await expectStep(page, 4);
  await expect(page.locator('#setup-step-title')).toBeFocused();
  await expectNoKeyboardTrap(page);
  // Back and Next keep the entered values.
  await tabTo(page, page.getByRole('button', { name: 'Back' }));
  await page.keyboard.press('Enter');
  await expectStep(page, 3);
  await expect(provider).toContainText('OpenAI');
  await pressSubmit(page); // already confirmed: no dialog this time
  await expectStep(page, 4);
  await pressSubmit(page);

  await expect(page.locator('#home-title')).toBeVisible();
  expect(api.savedSettings).toHaveLength(1);
  const saved = api.savedSettings[0];
  expect(saved?.tls).toMatchObject({ mode: 'acme', hostname: 'ocm.example.com', acme_email: ADMIN_EMAIL });
  expect(saved?.notifications).toMatchObject({
    email_enabled: false,
    webhook_enabled: true,
    webhook_url: 'https://hooks.example.com/ocm',
  });
  expect(saved?.llm).toMatchObject({
    enabled: true,
    provider: 'openai',
    api_key: 'sk-test',
    external_confirmed: true,
  });
  expect(api.unexpected).toEqual([]);
});

test('right-to-left: the language Select, wizard Select, and Tabs follow the keyboard', async ({
  page,
}) => {
  const api = await mockApi(page, { needsAdmin: true, settingsConfigured: false });
  await page.goto('/');
  await expect(page.locator('html')).toHaveAttribute('dir', 'ltr');

  // Switch to Arabic with the language picker: open, ArrowUp to "ar", Enter.
  const picker = page.locator('#language-picker');
  await tabTo(page, picker);
  await openSelect(page, 'Enter', 1); // options are sorted: ar, en
  await highlight(page, 'ArrowUp', 0);
  await page.keyboard.press('Enter');
  await expect(page.locator('html')).toHaveAttribute('dir', 'rtl');
  await expect(page.locator('html')).toHaveAttribute('lang', 'ar');
  await expect(picker).toBeFocused();
  await expectNoAxeViolations(page, 'admin step after switching to ar');
  await expectNoKeyboardTrap(page);

  await createAdminByKeyboard(page);

  // The TLS Select: vertical arrows, Home/End, and Enter work the same in RTL.
  const tlsMode = page.locator('#tls-mode');
  await tabTo(page, tlsMode);
  const selfSigned = (await tlsMode.textContent()) ?? '';
  await openSelect(page, 'ArrowDown', 0);
  await highlight(page, 'End', 3);
  await page.keyboard.press('Enter');
  await expect(page.getByRole('listbox')).toHaveCount(0);
  await expect(tlsMode).toBeFocused();
  await expect(tlsMode).not.toHaveText(selfSigned); // now "proxy", which needs no host
  await expect(page.locator('#tls-hostname')).toHaveCount(0);
  await openSelect(page, 'ArrowUp', 3);
  await highlight(page, 'Home', 0);
  await page.keyboard.press('Enter');
  await expect(tlsMode).toBeFocused();
  await expect(tlsMode).toHaveText(selfSigned);
  await pressSubmit(page);

  // Tabs mirror in RTL: ArrowLeft moves to the next tab, ArrowRight to the previous one.
  await expectStep(page, 2);
  const [emailTab, webhookTab] = [page.getByRole('tab').nth(0), page.getByRole('tab').nth(1)];
  await tabTo(page, emailTab);
  await page.keyboard.press('ArrowLeft');
  await expect(webhookTab).toBeFocused();
  await expect(webhookTab).toHaveAttribute('aria-selected', 'true');
  await page.keyboard.press('ArrowRight');
  await expect(emailTab).toBeFocused();
  await expect(emailTab).toHaveAttribute('aria-selected', 'true');
  await expectNoKeyboardTrap(page);
  await pressSubmit(page);

  // Finish the wizard (assistant off) from the keyboard.
  await expectStep(page, 3);
  await pressSubmit(page);
  await expectStep(page, 4);
  await pressSubmit(page);
  await expect(page.locator('#home-title')).toBeVisible();
  expect(api.savedSettings[0]?.tls.mode).toBe('self_signed');
  expect(api.unexpected).toEqual([]);
});
