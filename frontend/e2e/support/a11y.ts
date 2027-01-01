import AxeBuilder from '@axe-core/playwright';
import { expect, type Locator, type Page } from '@playwright/test';

// Shared checks for Requirement 28.1 (WCAG 2.1 AA) and 28.2 (complete keyboard operation).

export const WCAG21AA = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa'];

/** Runs axe on the current page and fails with a readable list of violations. */
export async function expectNoAxeViolations(page: Page, label: string): Promise<void> {
  // An open Radix Select hides #root from assistive tech while focus stays in the
  // listbox; axe misreports that as aria-hidden-focus, so scans run with it closed.
  await expect(page.getByRole('listbox')).toHaveCount(0);
  const results = await new AxeBuilder({ page }).withTags(WCAG21AA).analyze();
  const violations = results.violations.map((violation) => ({
    id: violation.id,
    impact: violation.impact,
    help: violation.help,
    targets: violation.nodes.map((node) => node.target.join(' ')),
  }));
  expect(violations, `axe violations on ${label}`).toEqual([]);
}

/** A stable id for document.activeElement (0 for the body / no focus). */
async function focusId(page: Page): Promise<number> {
  return page.evaluate(() => {
    const w = window as unknown as { __focusIds?: WeakMap<Element, number>; __focusNext?: number };
    const el = document.activeElement;
    if (!el || el === document.body || el === document.documentElement) return 0;
    w.__focusIds ??= new WeakMap();
    let id = w.__focusIds.get(el);
    if (id === undefined) {
      id = w.__focusNext = (w.__focusNext ?? 0) + 1;
      w.__focusIds.set(el, id);
    }
    return id;
  });
}

/** Describes the focused element and whether it shows a visible focus indicator. */
async function focusedInfo(page: Page) {
  return page.evaluate(() => {
    const el = document.activeElement as HTMLElement | null;
    if (!el || el === document.body) return null;
    const style = getComputedStyle(el);
    const outline = style.outlineStyle !== 'none' && Number.parseFloat(style.outlineWidth) > 0;
    const shadow = style.boxShadow !== 'none';
    const label =
      `${el.tagName.toLowerCase()}${el.id ? `#${el.id}` : ''}` +
      `${el.getAttribute('role') ? `[role=${el.getAttribute('role')}]` : ''}` +
      ` "${(el.textContent ?? '').trim().slice(0, 30)}"`;
    return { label, visible: el.matches(':focus-visible') && (outline || shadow) };
  });
}

/** Fails unless the focused element shows a visible focus indicator (WCAG 2.4.7). */
export async function expectVisibleFocus(page: Page): Promise<void> {
  const info = await focusedInfo(page);
  expect(info, 'something has keyboard focus').not.toBeNull();
  expect(info?.visible, `visible focus indicator on ${info?.label}`).toBe(true);
}

async function isFocused(target: Locator): Promise<boolean> {
  return target.evaluate((el) => el === document.activeElement).catch(() => false);
}

/** Presses Tab (or Shift+Tab) until `target` has focus; fails if it is never reached. */
export async function tabTo(
  page: Page,
  target: Locator,
  { reverse = false, max = 40 }: { reverse?: boolean; max?: number } = {},
): Promise<void> {
  for (let i = 0; i <= max; i += 1) {
    if (await isFocused(target)) {
      await expectVisibleFocus(page);
      return;
    }
    await page.keyboard.press(reverse ? 'Shift+Tab' : 'Tab');
  }
  throw new Error(`Could not reach ${target.toString()} with ${reverse ? 'Shift+Tab' : 'Tab'}`);
}

/**
 * Walks the whole tab order forwards and backwards (WCAG 2.1.2 No Keyboard Trap).
 * Every press must move focus, each stop must show a focus indicator, and the walk
 * must leave the page or wrap to its start within `max` presses.
 */
export async function expectNoKeyboardTrap(page: Page, max = 60): Promise<string[]> {
  const visited: string[] = [];
  for (const key of ['Tab', 'Shift+Tab']) {
    // Start from the document, as after a fresh page load.
    await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur());
    const seen = new Set<number>();
    let previous = 0;
    let escaped = false;
    for (let i = 0; i < max; i += 1) {
      await page.keyboard.press(key);
      const id = await focusId(page);
      if (id === 0 || seen.has(id)) {
        escaped = true; // left the document or wrapped around
        break;
      }
      expect(id, `${key} moved focus away from the previous element`).not.toBe(previous);
      const info = await focusedInfo(page);
      expect(info?.visible, `visible focus indicator on ${info?.label}`).toBe(true);
      if (key === 'Tab' && info) visited.push(info.label);
      seen.add(id);
      previous = id;
    }
    expect(escaped, `${key} cycles through the page and leaves it`).toBe(true);
  }
  return visited;
}

/** Presses Tab `count` times inside a modal and checks focus never leaves `container`. */
export async function expectFocusTrapped(page: Page, container: Locator, count = 6): Promise<void> {
  for (const key of ['Tab', 'Shift+Tab']) {
    for (let i = 0; i < count; i += 1) {
      await page.keyboard.press(key);
      const inside = await container.evaluate((el) => el.contains(document.activeElement));
      expect(inside, `${key} keeps focus inside the dialog`).toBe(true);
      await expectVisibleFocus(page);
    }
  }
}
