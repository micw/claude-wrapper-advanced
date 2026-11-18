'use strict';

// Runs inside the compiled Bun CLI. It observes only /v1/messages metadata and writes
// JSONL to a dedicated inherited fd. Capture is deliberately fail-open: it must never
// alter a request, response body, or turn outcome.
const fs = require('node:fs');

const originalFetch = globalThis.fetch;
const fd = Number(process.env.CLAUDE_TURN_HEADERS_FD);
let sequence = 0;

function emit(value) {
  if (!Number.isInteger(fd) || fd < 0) return;
  try {
    fs.writeSync(fd, `${JSON.stringify({capture: 'claude-turn-headers-v1', ...value})}\n`);
  } catch {
    // Telemetry must never break inference.
  }
}

function requestUrl(input) {
  try {
    if (typeof input === 'string' || input instanceof URL) return new URL(input);
    if (input && typeof input.url === 'string') return new URL(input.url);
  } catch {}
  return null;
}

function requestModel(init) {
  // SDK request bodies are JSON strings. Parse only the model discriminator; neither
  // retain nor emit the prompt/body. The generous cap only prevents accidental parsing
  // of an unbounded nonstandard body and is above the wrapper's request limit.
  const body = init?.body;
  if (typeof body !== 'string' || body.length > (64 << 20)) return null;
  try {
    const parsed = JSON.parse(body);
    return typeof parsed?.model === 'string' ? parsed.model : null;
  } catch {
    return null;
  }
}

function limitHeaders(headers) {
  const result = {};
  try {
    for (const [name, value] of headers.entries()) {
      const lower = name.toLowerCase();
      if (lower.startsWith('anthropic-ratelimit-unified-')) result[lower] = value;
    }
  } catch {}
  return result;
}

function captureFetch(fetch) {
  return async function capturedFetch(input, init) {
    const url = requestUrl(input);
    if (!url || url.pathname !== '/v1/messages') return fetch.call(this, input, init);

    const id = ++sequence;
    emit({kind: 'request', id, model: requestModel(init)});
    try {
      const response = await fetch.call(this, input, init);
      emit({kind: 'response', id, status: response.status, headers: limitHeaders(response.headers)});
      return response;
    } catch (error) {
      emit({kind: 'fetch_error', id});
      throw error;
    }
  };
}

if (typeof originalFetch === 'function' && Number.isInteger(fd) && fd >= 0) {
  globalThis.fetch = captureFetch(originalFetch);
  // Since 2.1.327 the CLI can use a dedicated Bun FetchSession pool instead of
  // global fetch. Its prototype fetch getter is non-configurable, but sessions
  // are extensible and the constructor is writable. Preserve native construction,
  // TLS/pool options, close(), identity and response bodies; observe only fetch.
  if (typeof Bun !== 'undefined' && typeof Bun.FetchSession === 'function') {
    try {
      Bun.FetchSession = new Proxy(Bun.FetchSession, {
        construct(target, args, newTarget) {
          const session = Reflect.construct(target, args, newTarget);
          try {
            const fetch = session.fetch;
            if (typeof fetch === 'function') {
              Object.defineProperty(session, 'fetch', {value: captureFetch(fetch)});
            }
          } catch {
            // A future runtime may seal sessions. Keep inference working.
          }
          return session;
        },
      });
    } catch {
      // A future runtime may make the constructor read-only.
    }
  }
  emit({kind: 'preload_ready'});
}
