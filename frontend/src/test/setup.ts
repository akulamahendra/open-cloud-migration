import { cleanup } from '@testing-library/react';
import fc from 'fast-check';
import { afterEach } from 'vitest';

import '../i18n';

// Design: Testing Strategy. Every fast-check property runs at least 100 examples.
export const MIN_NUM_RUNS = 100;
fc.configureGlobal({ numRuns: MIN_NUM_RUNS });

afterEach(() => {
  cleanup();
});
