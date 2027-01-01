import { act, renderHook } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import i18n from '../i18n';
import {
  formatBytes,
  formatDate,
  formatDateTime,
  formatNumber,
  formatPercent,
  localeDisplayName,
  useFormatters,
} from './format';

// Requirement 28.5: dates, times, numbers, and sizes follow the selected locale.

const ARABIC_INDIC_DIGITS = /[\u0660-\u0669]/;
const ASCII_DIGITS = /[0-9]/;
// Midday UTC lands on the same calendar day in every common time zone.
const MID_MARCH = new Date('2024-03-15T12:00:00Z');

describe('formatNumber', () => {
  it('uses the grouping and decimal separators of the locale', () => {
    expect(formatNumber(1234567.5, 'en')).toBe('1,234,567.5');
    expect(formatNumber(1234567.5, 'de')).toBe('1.234.567,5');
  });

  it('renders Arabic-Indic digits and Arabic separators for an Arabic locale', () => {
    const text = formatNumber(1234567.5, 'ar-EG');
    expect(text).toBe('١٬٢٣٤٬٥٦٧٫٥');
    expect(text).not.toMatch(ASCII_DIGITS);
  });

  it('honours an explicit numbering system extension', () => {
    expect(formatNumber(2024, 'ar-u-nu-arab', { useGrouping: false })).toBe('٢٠٢٤');
  });
});

describe('formatPercent', () => {
  it('formats a ratio with one fraction digit', () => {
    expect(formatPercent(0.255, 'en')).toBe('25.5%');
    // CLDR appends an Arabic letter mark (U+061C) after the sign.
    expect(formatPercent(0.255, 'ar-EG')).toBe('٢٥٫٥٪\u061c');
  });
});

describe('formatBytes', () => {
  it('scales by SI units of 1000', () => {
    expect(formatBytes(0, 'en')).toBe('0 byte');
    expect(formatBytes(999, 'en')).toBe('999 byte');
    expect(formatBytes(1500, 'en')).toBe('1.5 kB');
    expect(formatBytes(2_500_000, 'en')).toBe('2.5 MB');
    expect(formatBytes(3e12, 'en')).toBe('3 TB');
  });

  it('stops at petabytes', () => {
    expect(formatBytes(5e18, 'en')).toBe('5,000 PB');
  });

  it('keeps the sign of a negative size', () => {
    expect(formatBytes(-1500, 'en')).toBe('-1.5 kB');
  });

  it('uses the decimal separator of the locale', () => {
    expect(formatBytes(1500, 'de')).toBe('1,5 kB');
  });

  it('uses Arabic digits and unit names for an Arabic locale', () => {
    const text = formatBytes(1500, 'ar-EG');
    expect(text).toContain('١٫٥');
    expect(text).toContain('كيلوبايت');
    expect(text).not.toMatch(ASCII_DIGITS);
  });
});

describe('formatDate and formatDateTime', () => {
  it('orders the day, month, and year per locale', () => {
    expect(formatDate(MID_MARCH, 'en-US')).toBe('Mar 15, 2024');
    expect(formatDate(MID_MARCH, 'de')).toBe('15.03.2024');
  });

  it('uses Arabic digits for an Arabic locale', () => {
    const text = formatDate(MID_MARCH, 'ar-EG');
    expect(text).toContain('٢٠٢٤');
    expect(text).toMatch(ARABIC_INDIC_DIGITS);
    expect(text).not.toMatch(ASCII_DIGITS);
  });

  it('accepts ISO strings and epoch milliseconds', () => {
    expect(formatDate('2024-03-15T12:00:00Z', 'en-US')).toBe('Mar 15, 2024');
    expect(formatDate(MID_MARCH.getTime(), 'en-US')).toBe('Mar 15, 2024');
  });

  it('includes the time in a date-time', () => {
    const text = formatDateTime(MID_MARCH, 'en-US', {
      dateStyle: 'medium',
      timeStyle: 'short',
      timeZone: 'UTC',
    });
    expect(text).toBe('Mar 15, 2024, 12:00 PM');
    const german = formatDateTime(MID_MARCH, 'de', {
      dateStyle: 'medium',
      timeStyle: 'short',
      timeZone: 'UTC',
    });
    expect(german).toBe('15.03.2024, 12:00');
  });

  it('returns an empty string for an invalid date', () => {
    expect(formatDate('not a date', 'en')).toBe('');
    expect(formatDateTime(Number.NaN, 'en')).toBe('');
  });
});

describe('localeDisplayName', () => {
  it('names each locale in its own language', () => {
    expect(localeDisplayName('en')).toBe('English');
    expect(localeDisplayName('ar')).toBe('العربية');
  });

  it('falls back to the code for an invalid tag', () => {
    expect(localeDisplayName('!!')).toBe('!!');
  });
});

describe('useFormatters', () => {
  afterEach(async () => {
    await act(() => i18n.changeLanguage('en'));
  });

  it('binds the selected locale and follows a language change', async () => {
    await act(() => i18n.changeLanguage('en'));
    const { result } = renderHook(() => useFormatters());
    expect(result.current.locale).toBe('en');
    expect(result.current.number(1234.5)).toBe('1,234.5');
    expect(result.current.bytes(1500)).toBe('1.5 kB');
    expect(result.current.percent(0.5)).toBe('50%');

    await act(() => i18n.changeLanguage('ar'));
    expect(result.current.locale).toBe('ar');
    expect(result.current.number(1234.5)).toBe(formatNumber(1234.5, 'ar'));
    expect(result.current.bytes(1500)).toBe(formatBytes(1500, 'ar'));
    expect(result.current.date(MID_MARCH)).toBe(formatDate(MID_MARCH, 'ar'));
    expect(result.current.dateTime(MID_MARCH)).toBe(formatDateTime(MID_MARCH, 'ar'));
    // Arabic unit names, whichever digits the runtime's CLDR picks for plain `ar`.
    expect(result.current.bytes(1500)).toContain('كيلوبايت');
  });
});
