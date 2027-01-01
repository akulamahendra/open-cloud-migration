import { api } from '../api/client';

// Live job progress over Server-Sent Events (Req 12.6). EventSource cannot send the
// Authorization header, so the stream is read with fetch through the typed client. The
// server sends an event right away and then every few seconds, well inside the 10 s the
// requirement allows, and ends the stream when the job reaches a terminal status.

export interface ProgressEvent {
  job_id: string;
  status: string;
  counts: Record<string, number>;
  total_items: number;
  bytes_total: number;
  bytes_done: number;
}

export interface SseMessage {
  event: string;
  data: string;
}

/** Splits complete SSE blocks off `buffer`; returns the messages and the unparsed rest. */
export function parseSseChunk(buffer: string): { messages: SseMessage[]; rest: string } {
  const messages: SseMessage[] = [];
  const blocks = buffer.replace(/\r\n/g, '\n').split('\n\n');
  const rest = blocks.pop() ?? '';
  for (const block of blocks) {
    let event = 'message';
    const data: string[] = [];
    for (const line of block.split('\n')) {
      if (line.startsWith(':')) continue;
      const [field, ...value] = line.split(':');
      const text = value.join(':').replace(/^ /, '');
      if (field === 'event') event = text;
      else if (field === 'data') data.push(text);
    }
    if (data.length) messages.push({ event, data: data.join('\n') });
  }
  return { messages, rest };
}

/** Reads the progress stream until it ends or `signal` aborts; calls `onEvent` per event. */
export async function followProgress(
  jobId: string,
  onEvent: (event: ProgressEvent) => void,
  signal: AbortSignal,
): Promise<void> {
  const { response } = await api.GET('/api/v1/jobs/{job_id}/progress', {
    params: { path: { job_id: jobId } },
    parseAs: 'stream',
    signal,
  });
  if (!response.ok || !response.body) throw new Error(`progress stream: HTTP ${response.status}`);
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const { messages, rest } = parseSseChunk(buffer);
    buffer = rest;
    for (const message of messages) {
      if (message.event === 'progress') onEvent(JSON.parse(message.data) as ProgressEvent);
    }
  }
  const { messages } = parseSseChunk(buffer + decoder.decode() + '\n\n');
  for (const message of messages) {
    if (message.event === 'progress') onEvent(JSON.parse(message.data) as ProgressEvent);
  }
}
