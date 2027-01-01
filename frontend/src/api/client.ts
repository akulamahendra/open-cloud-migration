import createClient, { type Middleware } from 'openapi-fetch';
import { getSession, setSession } from './session';
import type { components, paths } from './schema';

// Typed client for the backend REST API. `paths` is generated from the backend OpenAPI
// document (npm run gen:api), so every call path, parameter, and body is checked against
// an OpenAPI operation at compile time (Req 22.1).

export type Schemas = components['schemas'];

/** The backend error envelope `{code, message, details, request_id}`. */
export interface ErrorEnvelope {
  code: string;
  message: string;
  details?: unknown;
  request_id?: string;
}

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  /** An i18n key such as `errors.auth.invalid_credentials`, or English text. */
  readonly messageKey: string;
  readonly details: unknown;

  constructor(status: number, envelope: Partial<ErrorEnvelope>) {
    super(envelope.code ?? `HTTP_${status}`);
    this.name = 'ApiError';
    this.status = status;
    this.code = envelope.code ?? `HTTP_${status}`;
    this.messageKey = envelope.message ?? '';
    this.details = envelope.details;
  }
}

/** The request never reached the API (offline, proxy down, or a non-JSON reply). */
export class NetworkError extends Error {
  constructor(cause?: unknown) {
    super('network error', { cause });
    this.name = 'NetworkError';
  }
}

const auth: Middleware = {
  onRequest({ request }) {
    const session = getSession();
    if (session && !request.headers.has('Authorization')) {
      request.headers.set('Authorization', `Bearer ${session.accessToken}`);
    }
    return request;
  },
  onResponse({ request, response }) {
    // A rejected session token means it expired or the secret rotated: sign out.
    if (response.status === 401 && request.headers.has('Authorization')) {
      setSession(null);
    }
    return response;
  },
};

export const api = createClient<paths>({
  // Absolute so the same client works in the browser and in jsdom tests.
  baseUrl: globalThis.location?.origin ?? '',
  // Late-bound so tests can replace globalThis.fetch.
  fetch: (request) => globalThis.fetch(request),
});
api.use(auth);

interface Result<T> {
  data?: T;
  error?: unknown;
  response: Response;
}

/** Returns the response data or throws ApiError / NetworkError. */
export async function unwrap<T>(call: Promise<Result<T>>): Promise<T> {
  let result: Result<T>;
  try {
    result = await call;
  } catch (cause) {
    throw new NetworkError(cause);
  }
  const { data, error, response } = result;
  if (response.ok) {
    const type = response.headers.get('Content-Type') ?? '';
    if (response.status !== 204 && !type.includes('json')) throw new NetworkError();
    return data as T;
  }
  if (error && typeof error === 'object' && 'code' in error) {
    throw new ApiError(response.status, error as ErrorEnvelope);
  }
  if (response.status >= 500 || !error) throw new NetworkError();
  throw new ApiError(response.status, {});
}
