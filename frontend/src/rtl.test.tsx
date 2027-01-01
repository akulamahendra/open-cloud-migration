import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

import { DirectionProvider } from '@radix-ui/react-direction';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';

import { App } from './App';
import { Tabs } from './components/ui/Tabs';
import i18n, { LOCALE_STORAGE_KEY, applyDocumentLocale, setLocale } from './i18n';

// Vitest stubs CSS imports, so read the stylesheet from disk.
// Vitest runs from the frontend root.
const styles = readFileSync(resolve(process.cwd(), 'src/styles.css'), 'utf8');

// Requirement 28.6: a right-to-left locale renders the layout right to left.

const html = document.documentElement;

beforeAll(() => {
  // Radix Select calls these DOM APIs, which jsdom does not implement.
  Element.prototype.hasPointerCapture ??= () => false;
  Element.prototype.releasePointerCapture ??= () => undefined;
  Element.prototype.scrollIntoView ??= () => undefined;
});

beforeEach(() => {
  // No backend in unit tests: the setup status call fails and the shell still renders.
  vi.stubGlobal('fetch', vi.fn(() => Promise.reject(new TypeError('offline'))));
});

afterEach(async () => {
  await act(() => setLocale('en'));
  localStorage.removeItem(LOCALE_STORAGE_KEY);
  vi.unstubAllGlobals();
});

describe('document direction', () => {
  it('sets lang and dir on <html> when the locale changes', async () => {
    await act(() => setLocale('ar'));
    expect(html.lang).toBe('ar');
    expect(html.dir).toBe('rtl');
    expect(localStorage.getItem(LOCALE_STORAGE_KEY)).toBe('ar');

    await act(() => setLocale('en'));
    expect(html.lang).toBe('en');
    expect(html.dir).toBe('ltr');
  });

  it('derives the direction from the language code, so community RTL locales need no code', () => {
    for (const lng of ['he', 'fa', 'ur', 'ar-EG']) {
      applyDocumentLocale(lng);
      expect(html.lang).toBe(lng);
      expect(html.dir).toBe('rtl');
    }
    for (const lng of ['de', 'ja', 'en-GB']) {
      applyDocumentLocale(lng);
      expect(html.dir).toBe('ltr');
    }
    applyDocumentLocale(i18n.language);
  });
});

describe('RTL layout', () => {
  it('passes the locale direction to Radix primitives through the App', async () => {
    await act(() => setLocale('ar'));
    render(<App />);
    const picker = await screen.findByRole('combobox');
    expect(picker.getAttribute('dir')).toBe('rtl');

    await act(() => setLocale('en'));
    await waitFor(() => expect(screen.getByRole('combobox').getAttribute('dir')).toBe('ltr'));
  });

  it('switches <html dir> when a language is chosen in the picker', async () => {
    render(<App />);
    const picker = await screen.findByRole('combobox');
    fireEvent.keyDown(picker, { key: 'Enter' });
    fireEvent.click(await screen.findByRole('option', { name: 'العربية' }));
    await waitFor(() => expect(html.dir).toBe('rtl'));
    expect(html.lang).toBe('ar');
    expect(screen.getByRole('heading', { level: 1 }).textContent).toBe(i18n.t('app.title', { lng: 'ar' }));
  });

  it('mirrors arrow-key navigation in RTL tabs', async () => {
    const items = [
      { value: 'one', label: 'One', content: 'first' },
      { value: 'two', label: 'Two', content: 'second' },
    ];
    render(
      <DirectionProvider dir="rtl">
        <Tabs label="Channels" items={items} />
      </DirectionProvider>,
    );
    const [first, second] = screen.getAllByRole('tab');
    expect(screen.getByRole('tablist').closest('.tabs')?.getAttribute('dir')).toBe('rtl');
    act(() => first!.focus());
    // In RTL the next tab sits to the left, so ArrowLeft moves forward.
    fireEvent.keyDown(first!, { key: 'ArrowLeft' });
    await waitFor(() => expect(document.activeElement).toBe(second));
    expect(second!.getAttribute('aria-selected')).toBe('true');
  });

  it('lays out with logical CSS properties only', () => {
    const css = styles.replace(/\/\*[\s\S]*?\*\//g, '');
    const physical =
      /(?:^|[\s;{])(margin|padding|border)-(left|right)\b|(?:^|[\s;{])(left|right)\s*:|text-align\s*:\s*(left|right)|float\s*:\s*(left|right)/gm;
    expect(css.match(physical) ?? []).toEqual([]);
    expect(css).toContain('margin-inline-start');
    expect(css).toContain('inset-inline-start');
  });

  it('mirrors the centred dialog offset in RTL', () => {
    expect(styles).toMatch(/\[dir='rtl'\]\s*\.dialog-content\s*\{\s*translate:\s*50% -50%;/);
  });
});
