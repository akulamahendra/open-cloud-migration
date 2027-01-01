import { useMemo } from 'react';
import { useTranslation } from 'react-i18next';

// Locale-aware formatting with the Intl APIs (Req 28.5). Every function takes the
// locale explicitly so it is testable; useFormatters() binds the selected locale.

export type DateInput = Date | string | number;

function toDate(value: DateInput): Date | null {
  const date = value instanceof Date ? value : new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}

export function formatNumber(
  value: number,
  locale: string,
  options?: Intl.NumberFormatOptions,
): string {
  return new Intl.NumberFormat(locale, options).format(value);
}

/** Formats a ratio (0.25) as a percentage (25%). */
export function formatPercent(ratio: number, locale: string): string {
  return formatNumber(ratio, locale, { style: 'percent', maximumFractionDigits: 1 });
}

export function formatDateTime(
  value: DateInput,
  locale: string,
  options: Intl.DateTimeFormatOptions = { dateStyle: 'medium', timeStyle: 'short' },
): string {
  const date = toDate(value);
  return date ? new Intl.DateTimeFormat(locale, options).format(date) : '';
}

export function formatDate(value: DateInput, locale: string): string {
  return formatDateTime(value, locale, { dateStyle: 'medium' });
}

const BYTE_UNITS = ['byte', 'kilobyte', 'megabyte', 'gigabyte', 'terabyte', 'petabyte'] as const;

/** Formats a size with decimal (SI) units, matching the Intl unit names: 1 kB = 1000 B. */
export function formatBytes(bytes: number, locale: string): string {
  let value = Math.abs(bytes);
  let index = 0;
  while (value >= 1000 && index < BYTE_UNITS.length - 1) {
    value /= 1000;
    index += 1;
  }
  return formatNumber(Math.sign(bytes) * value, locale, {
    style: 'unit',
    unit: BYTE_UNITS[index],
    unitDisplay: 'short',
    maximumFractionDigits: index === 0 ? 0 : 1,
  });
}

/** The native name of a locale, e.g. "العربية" for ar, for the language picker. */
export function localeDisplayName(locale: string): string {
  try {
    return new Intl.DisplayNames([locale], { type: 'language' }).of(locale) ?? locale;
  } catch {
    return locale;
  }
}

export function useFormatters() {
  const { i18n } = useTranslation();
  const locale = i18n.resolvedLanguage ?? i18n.language;
  return useMemo(
    () => ({
      locale,
      number: (value: number, options?: Intl.NumberFormatOptions) =>
        formatNumber(value, locale, options),
      percent: (ratio: number) => formatPercent(ratio, locale),
      dateTime: (value: DateInput) => formatDateTime(value, locale),
      date: (value: DateInput) => formatDate(value, locale),
      bytes: (bytes: number) => formatBytes(bytes, locale),
    }),
    [locale],
  );
}
