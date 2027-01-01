import type { i18n as I18n } from 'i18next';
import { ApiError, NetworkError } from '../api/client';

/** The locale key that describes an error; API messages are i18n keys (design: Error Handling). */
export function errorMessageKey(error: unknown, i18n: I18n): string {
  if (error instanceof NetworkError) return 'errors.network';
  if (error instanceof ApiError) {
    if (error.messageKey && i18n.exists(error.messageKey)) return error.messageKey;
    const byCode = `errors.codes.${error.code}`;
    if (i18n.exists(byCode)) return byCode;
  }
  return 'errors.generic';
}
