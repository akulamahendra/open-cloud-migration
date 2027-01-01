import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';

import { App } from './App';
import en from './locales/en/common.json';

describe('App', () => {
  it('renders the title from the en locale bundle', () => {
    render(<App />);
    expect(screen.getByRole('heading', { level: 1 }).textContent).toBe(en.app.title);
  });
});
