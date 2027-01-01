// Feature: open-cloud-migration, Property 52: Locale fallback
// For any community locale bundle, every key absent from the bundle renders the English
// string, and no key resolves to an empty or raw key identifier.
// **Validates: Requirements 28.3, 28.4**
import fc from 'fast-check';
import i18next, { type InitOptions } from 'i18next';
import { describe, expect, it } from 'vitest';
import appI18n, { DEFAULT_LOCALE, pickLocale, resources, SUPPORTED_LOCALES } from './i18n';

type Tree = { [key: string]: unknown };

/** Flattens a nested bundle into dot-separated leaf keys with their string values. */
function leaves(tree: unknown, prefix = ''): [string, string][] {
  if (typeof tree === 'string') return [[prefix, tree]];
  if (tree === null || typeof tree !== 'object') return [];
  return Object.entries(tree as Tree).flatMap(([k, v]) => leaves(v, prefix ? `${prefix}.${k}` : k));
}

/** Rebuilds a nested bundle from dot-separated leaf keys. */
function nest(entries: readonly (readonly [string, string])[]): Tree {
  const root: Tree = {};
  for (const [key, value] of entries) {
    const parts = key.split('.');
    let node = root;
    for (const part of parts.slice(0, -1)) node = (node[part] ??= {}) as Tree;
    node[parts[parts.length - 1] as string] = value;
  }
  return root;
}

const enCommon = resources[DEFAULT_LOCALE]?.common;
const enLeaves = leaves(enCommon);
const enKeys = enLeaves.map(([k]) => k);

/**
 * A fresh i18next instance with the app's own init options (fallbackLng, returnNull,
 * returnEmptyString, defaultNS, ...), so the test exercises the shipped configuration.
 */
function instanceWith(bundles: Record<string, Tree>) {
  const inst = i18next.createInstance();
  const options: InitOptions = {
    ...(appI18n.options as InitOptions),
    resources: Object.fromEntries(Object.entries(bundles).map(([lng, b]) => [lng, { common: b }])),
    supportedLngs: Object.keys(bundles).sort(),
    lng: DEFAULT_LOCALE,
    initAsync: false,
  };
  void inst.init(options);
  return inst;
}

// Translated strings without interpolation or nesting syntax, never blank.
const translation = fc
  .string({ minLength: 1, maxLength: 24 })
  .filter((s) => s.trim() !== '' && !/[{}$]/.test(s));

/** A partial bundle: a random subset of English keys, each with a random translation. */
const partialBundle = fc
  .subarray(enKeys)
  .chain((keys) =>
    fc.tuple(...keys.map((k) => translation.map((v) => [k, v] as const))).map((pairs) => pairs),
  );

const letter = fc.constantFrom(...'abcdefghijklmnopqrstuvwxyz');
const region = fc.constantFrom('EG', 'SA', 'US', 'GB', 'BR', 'IN', 'MX', 'ZZ');

/** A two- or three-letter language code that has no bundle today. */
const newLocaleCode = fc
  .array(letter, { minLength: 2, maxLength: 3 })
  .map((cs) => cs.join(''))
  .filter((code) => !SUPPORTED_LOCALES.includes(code));

describe('Property 52: Locale fallback', () => {
  it('has English keys to test against', () => {
    expect(enKeys.length).toBeGreaterThan(0);
  });

  it('missing keys in any shipped or partial locale render English, never empty or the raw key', () => {
    const communityLocales = SUPPORTED_LOCALES.filter((l) => l !== DEFAULT_LOCALE);
    fc.assert(
      fc.property(
        fc.constantFrom(...communityLocales),
        partialBundle,
        fc.constantFrom(...enKeys),
        fc.option(region, { nil: undefined }),
        (lng, pairs, key, reg) => {
          const inst = instanceWith({ en: enCommon as Tree, [lng]: nest(pairs) });
          const requested = reg ? `${lng}-${reg}` : lng;
          const resolved = pickLocale([requested], inst.options.supportedLngs as string[]);
          expect(resolved).toBe(lng);

          const actual = inst.t(key, { lng: resolved });
          const english = inst.t(key, { lng: DEFAULT_LOCALE });
          const present = pairs.find(([k]) => k === key);
          expect(actual).toBe(present ? present[1] : english);
          expect(actual.trim()).not.toBe('');
          expect(actual).not.toBe(key);
        },
      ),
    );
  });

  it('a new locale bundle works with no code change, and region or unknown tags resolve sensibly', () => {
    fc.assert(
      fc.property(
        newLocaleCode,
        partialBundle,
        fc.constantFrom(...enKeys),
        region,
        newLocaleCode,
        (code, pairs, key, reg, unknown) => {
          fc.pre(unknown !== code);
          const bundles = { ...resources, [code]: { common: nest(pairs) } };
          const supported = Object.keys(bundles).sort();

          // Locale discovery: exact, region subtag, then English for unknown tags.
          expect(pickLocale([code], supported)).toBe(code);
          expect(pickLocale([`${code}-${reg}`], supported)).toBe(code);
          expect(pickLocale([`${unknown}-${reg}`, unknown], supported)).toBe(DEFAULT_LOCALE);

          const inst = instanceWith(
            Object.fromEntries(Object.entries(bundles).map(([l, b]) => [l, b.common as Tree])),
          );
          const actual = inst.t(key, { lng: code });
          const present = pairs.find(([k]) => k === key);
          expect(actual).toBe(present ? present[1] : inst.t(key, { lng: DEFAULT_LOCALE }));
          expect(actual.trim()).not.toBe('');
          expect(actual).not.toBe(key);
        },
      ),
    );
  });
});
