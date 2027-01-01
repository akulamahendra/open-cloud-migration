import { ApiError, NetworkError, type ErrorEnvelope } from './client';

// File downloads (CSV, PDF, JSON Lines) from typed openapi-fetch calls made with
// `parseAs: 'blob'`. Error replies are still JSON envelopes, so they become ApiError.

interface BlobResult {
  data?: Blob;
  error?: unknown;
  response: Response;
}

export interface Downloaded {
  blob: Blob;
  filename: string;
  response: Response;
}

/** The file name from `Content-Disposition`, else `fallback`. */
export function filenameOf(response: Response, fallback: string): string {
  const header = response.headers.get('Content-Disposition') ?? '';
  const match = /filename="?([^";]+)"?/i.exec(header);
  return match?.[1] ?? fallback;
}

export async function unwrapBlob(call: Promise<BlobResult>, fallback: string): Promise<Downloaded> {
  let result: BlobResult;
  try {
    result = await call;
  } catch (cause) {
    throw new NetworkError(cause);
  }
  const { data, error, response } = result;
  if (response.ok && data) {
    return { blob: data, filename: filenameOf(response, fallback), response };
  }
  if (error && typeof error === 'object' && 'code' in error) {
    throw new ApiError(response.status, error as ErrorEnvelope);
  }
  if (response.status >= 500 || response.ok) throw new NetworkError();
  throw new ApiError(response.status, {});
}

/** Hands a downloaded file to the browser. */
export function saveFile({ blob, filename }: Downloaded): void {
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.append(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}
