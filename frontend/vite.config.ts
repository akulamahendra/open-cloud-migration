import react from '@vitejs/plugin-react';
import { defineConfig } from 'vitest/config';

const API_ORIGIN = process.env.OCM_API_ORIGIN ?? 'http://localhost:8000';
const apiProxy = { '/api': API_ORIGIN, '/auth': API_ORIGIN };

export default defineConfig({
  plugins: [react()],
  build: {
    rollupOptions: {
      output: {
        manualChunks: { react: ['react', 'react-dom', 'react-router'], locale: ['i18next', 'react-i18next'] },
      },
    },
  },
  // The FastAPI service serves /api/v1 and /auth; proxy both in dev and preview.
  server: { proxy: apiProxy },
  preview: { proxy: apiProxy },
  test: {
    environment: 'jsdom',
    include: ['src/**/*.test.{ts,tsx}'],
    setupFiles: ['src/test/setup.ts'],
  },
});
