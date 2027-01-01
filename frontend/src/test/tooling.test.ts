// @vitest-environment node
import { ESLint } from 'eslint';
import fc from 'fast-check';
import { describe, expect, it } from 'vitest';

import { MIN_NUM_RUNS } from './setup';

describe('fast-check configuration', () => {
  it('runs at least 100 examples per property', () => {
    expect(fc.readConfigureGlobal().numRuns).toBeGreaterThanOrEqual(MIN_NUM_RUNS);
  });
});

describe('ESLint i18next/no-literal-string (Req 28.3)', () => {
  const eslint = new ESLint();

  it('rejects a hardcoded user-facing string in a component', async () => {
    const [result] = await eslint.lintText(
      'export function Bad() { return <p>Hello world</p>; }\n',
      { filePath: 'src/Bad.tsx' },
    );
    const ruleIds = result?.messages.map((m) => m.ruleId) ?? [];
    expect(ruleIds).toContain('i18next/no-literal-string');
  });

  it('accepts a translated string', async () => {
    const [result] = await eslint.lintText(
      "import { useTranslation } from 'react-i18next';\n" +
        "export function Good() { const { t } = useTranslation(); return <p>{t('app.title')}</p>; }\n",
      { filePath: 'src/Good.tsx' },
    );
    expect(result?.messages.filter((m) => m.ruleId === 'i18next/no-literal-string')).toEqual([]);
  });
});
