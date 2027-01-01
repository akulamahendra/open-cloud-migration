import i18n from 'i18next';
import { initReactI18next } from 'react-i18next';

type Bundle = Record<string, unknown>;

// Every src/locales/<lang>/<namespace>.json file is picked up at build time, so a
// community locale is added by dropping in a folder, with no code changes (Req 28.4).
const modules = import.meta.glob<Bundle>('./locales/*/*.json', { eager: true, import: 'default' });

export const resources: Record<string, Record<string, Bundle>> = {};
for (const [path, bundle] of Object.entries(modules)) {
  const match = /\.\/locales\/([^/]+)\/([^/]+)\.json$/.exec(path);
  const lng = match?.[1];
  const ns = match?.[2];
  if (lng && ns) {
    (resources[lng] ??= {})[ns] = bundle;
  }
}

export const DEFAULT_LOCALE = 'en';
export const SUPPORTED_LOCALES: readonly string[] = Object.keys(resources).sort();
export const LOCALE_STORAGE_KEY = 'ocm.locale';

function storedLocale(): string | null {
  try {
    return globalThis.localStorage?.getItem(LOCALE_STORAGE_KEY) ?? null;
  } catch {
    return null; // storage can be disabled by browser policy
  }
}

/** Picks the saved locale, else the best browser match, else English. */
export function pickLocale(
  candidates: readonly string[],
  supported: readonly string[] = SUPPORTED_LOCALES,
): string {
  for (const candidate of candidates) {
    const lower = candidate.toLowerCase();
    const exact = supported.find((lng) => lng.toLowerCase() === lower);
    if (exact) return exact;
    const base = lower.split('-')[0];
    const partial = supported.find((lng) => lng.toLowerCase() === base);
    if (partial) return partial;
  }
  return DEFAULT_LOCALE;
}

function initialLocale(): string {
  const saved = storedLocale();
  const browser = globalThis.navigator?.languages ?? [];
  return pickLocale(saved ? [saved, ...browser] : browser);
}

/** Sets `lang` and `dir` on <html> so right-to-left locales lay out RTL (Req 28.6). */
export function applyDocumentLocale(lng: string): void {
  if (typeof document === 'undefined') return;
  document.documentElement.lang = lng;
  document.documentElement.dir = i18n.dir(lng);
}

export async function setLocale(lng: string): Promise<void> {
  await i18n.changeLanguage(lng);
  try {
    globalThis.localStorage?.setItem(LOCALE_STORAGE_KEY, lng);
  } catch {
    // The choice still applies for this page load.
  }
}

i18n.on('languageChanged', applyDocumentLocale);

void i18n.use(initReactI18next).init({
  resources,
  lng: initialLocale(),
  supportedLngs: SUPPORTED_LOCALES,
  // Missing keys in a community locale render the English string (Req 28.4, Property 52).
  fallbackLng: DEFAULT_LOCALE,
  defaultNS: 'common',
  returnNull: false,
  returnEmptyString: false,
  interpolation: { escapeValue: false },
});

applyDocumentLocale(i18n.language);

export default i18n;
