'use strict';
// Keyless coverage of both CLI transports. No network or real auth files.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require('node:path').join(__dirname, '../app/turn_headers_preload.cjs'), 'utf8');

async function run(sealed = false) {
  const events = [];
  const response = {status: 200, headers: new Map([
    ['anthropic-ratelimit-unified-5h-utilization', '0.12'], ['authorization', 'DO_NOT_EMIT'],
  ])};
  let calls = 0;
  async function fetch(input, init) {
    calls++;
    assert.equal(init.marker, 42);
    if (init.fail) throw new Error('same-error');
    return response;
  }
  class FetchSession {
    constructor(options) { this.options = options; if (sealed) Object.preventExtensions(this); }
    get fetch() { return fetch; }
    close() { return 'closed'; }
  }
  const context = vm.createContext({URL, Bun: {FetchSession}, fetch,
    process: {env: {CLAUDE_TURN_HEADERS_FD: '3'}},
    require(name) { assert.equal(name, 'node:fs'); return {writeSync(fd, line) {
      assert.equal(fd, 3); events.push(JSON.parse(line));
    }}; },
  });
  vm.runInContext(source, context);
  const session = new context.Bun.FetchSession({tls: 'preserved'});
  assert.ok(session instanceof FetchSession);
  assert.equal(session.options.tls, 'preserved');
  assert.equal(session.close(), 'closed');
  for (const transport of [context.fetch, session.fetch]) {
    assert.equal(await transport('https://example.invalid/v1/messages?beta=true', {
      marker: 42, body: JSON.stringify({model: 'claude-fable-5-2', prompt: 'SECRET_PROMPT'}),
    }), response);
    await assert.rejects(transport('https://example.invalid/v1/messages', {marker: 42, fail: true}), /same-error/);
    await transport('https://example.invalid/other', {marker: 42});
  }
  assert.equal(calls, 6);
  assert.equal(events.filter(e => e.kind === 'response').length, sealed ? 1 : 2);
  assert.equal(events.filter(e => e.kind === 'fetch_error').length, sealed ? 1 : 2);
  assert.ok(!JSON.stringify(events).includes('SECRET_PROMPT'));
  assert.ok(!JSON.stringify(events).includes('DO_NOT_EMIT'));
  assert.ok(events.some(e => e.model === 'claude-fable-5-2'));
}
(async () => {await run(); await run(true); console.log('preload transports: PASS');})().catch(error => {
  console.error(error); process.exitCode = 1;
});
