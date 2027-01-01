import type { Schemas } from '../api/client';

export type Provider = Schemas['SaaSProvider'];

export const PROVIDERS: readonly Provider[] = ['microsoft', 'google'];
