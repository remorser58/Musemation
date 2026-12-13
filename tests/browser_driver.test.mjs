// Offline contracts and optional real Chromium data: fixtures. No provider login.
// TWOAPI_TEST_CHROMIUM=/absolute/path/to/chrome enables the native DOM smoke.
// The fixture uses a fresh temporary profile, denies DNS, and retains sandboxing.
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { EventEmitter } from 'node:events';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { PassThrough } from 'node:stream';
import test from 'node:test';
import vm from 'node:vm';
import { BrowserDriver, CdpPipe, Page, Receipts, canonicalConfig, compose, duetSnapshot,
  museSnapshot, pageFacts, readDuetWatch, sendReady, serveProtocol, startDuetWatch,
  startMuseWatch, stopWatch } from '../browser_driver.mjs';

const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
const native = process.env.TWOAPI_TEST_CHROMIUM;

function processRows() {
  return execFileSync('ps', ['-axo', 'pid=,ppid=,stat='], { encoding: 'utf8', timeout: 2000 })
    .trim().split('\n').map(line => line.trim().split(/\s+/))
    .filter(parts => parts.length === 3)
    .map(([pid, parent, state]) => ({ pid: Number(pid), parent: Number(parent), state }));
}

function browserDescendants(pid) {
  const rows = processRows(), owned = new Set([pid]);
  let added = true;
  while (added) {
    added = false;
    for (const row of rows) if (owned.has(row.parent) && !owned.has(row.pid)) {
      owned.add(row.pid); added = true;
    }
  }
  return owned;
}

function fixture(t, provider = 'musemation', automaticCleanup = true) {
  const folder = fs.mkdtempSync(path.join(fs.realpathSync(os.tmpdir()), 'twoapi-driver-'));
  if (automaticCleanup) t.after(() => fs.rmSync(folder, { recursive: true, force: true }));
  const profile = path.join(folder, 'profile'), receipts = path.join(folder, 'receipts');
  fs.mkdirSync(profile, { mode: 0o700 }); fs.mkdirSync(receipts, { mode: 0o700 });
  fs.writeFileSync(path.join(profile, 'bridge-profile.json'), JSON.stringify({ format: 1, provider,
    purpose: 'dedicated-2api-browser' }), { mode: 0o600 });
  return { provider, profile, receipts, chromium: native || process.execPath, headless: true,
    url: provider === 'duetomation' ? 'https://claude.ai/duet/chan_12345678' : 'https://muse.ai/thread/new',
    channel: provider === 'duetomation' ? 'chan_12345678' : null };
}

class FakePage {
  constructor(config, mode = 'complete') {
    this.config = config; this.mode = mode; this.calls = []; this.clicks = 0; this.prompt = '';
    this.href = config.url; this.fence = null; this.token = null;
  }
  async navigate(url) { this.href = url; this.calls.push('navigate'); if (this.gate) await this.gate; }
  async evaluate(fn, args) {
    this.calls.push(fn.name);
    switch (fn.name) {
      case 'pageFacts': return { href: this.href, ready: true, draft: this.mode === 'draft' || (!this.clicks && !!this.prompt),
        login: this.mode === 'login', challenge: false, quota: false };
      case 'museSnapshot': return { href: this.href, userCount: this.clicks ? (this.mode === 'concurrent' ? 2 : 1) : 0,
        lastUser: this.mode === 'mismatched' ? 'another prompt' : this.prompt,
        agentCount: this.clicks ? 1 : this.mode === 'stale' ? 1 : 0,
        text: this.clicks ? 'fixture answer' : this.mode === 'stale' ? 'stale answer' : '',
        generating: false, approval: this.mode === 'approval', inputEmpty: !!this.clicks,
        watch: args && args === this.token ? { armed: !!this.clicks,
          sawGeneration: this.mode !== 'no-generation', ended: this.mode !== 'no-generation' } : null };
      case 'duetSnapshot': return { code: this.mode === 'shared' ? 'browser_channel_refused' : 'ok',
        working: this.mode === 'busy' ? true : false,
        identity: { organization: 'fixture-org', owner: 'fixture-owner' }, channel: args.channel,
        items: this.clicks ? [
          { id: 'old', at: '2026-01-01T00:00:00Z', role: 'assistant', text: 'stale answer' },
          { id: 'mine', at: '2026-01-01T00:01:00Z', role: 'owner', text: this.prompt },
          { id: 'reply', at: '2026-01-01T00:01:01Z', role: 'assistant', text: 'fixture answer' },
        ] : [{ id: 'old', at: '2026-01-01T00:00:00Z', role: 'assistant', text: 'stale answer' }] };
      case 'startMuseWatch': case 'startDuetWatch': this.token = args.token; return { ok: true };
      case 'readDuetWatch': return { active: false, connected: true, closed: this.mode === 'disconnect',
        armed: !!this.clicks, sawGeneration: this.mode !== 'no-generation', ended: this.mode !== 'no-generation' };
      case 'compose': this.prompt = args.prompt; return { ok: true };
      case 'sendReady':
        if (!args.click) return true;
        assert.ok(this.fence, 'fixture must assert the durable pre-click fence');
        this.fence(); this.clicks += 1;
        if (this.config.provider === 'musemation') this.href = 'https://muse.ai/thread/fixture-thread';
        if (this.mode === 'disconnect') throw new Error('simulated disconnect after click');
        return true;
      case 'stopWatch': return;
      default: throw new Error('unexpected page operation: ' + fn.name);
    }
  }
}

function fakeDriver(t, provider = 'musemation', mode = 'complete', id = 'job', prompt = 'fixture prompt') {
  const config = fixture(t, provider), page = new FakePage(config, mode), driver = new BrowserDriver(config, { page });
  page.fence = () => assert.equal(driver.receipts.get(id, prompt)?.phase, 'click_started');
  return { config, page, driver };
}

test('configuration pins HTTPS provider, dedicated marker, private paths and flags', t => {
  const raw = fixture(t);
  assert.equal(canonicalConfig(raw).provider, 'musemation');
  for (const url of ['http://muse.ai/thread/new', 'https://muse.ai.evil.invalid/thread/new',
    'https://muse.ai/thread/old', 'https://muse.ai/thread/new?key=secret']) {
    assert.throws(() => canonicalConfig({ ...raw, url }), { code: 'browser_url_refused' });
  }
  assert.equal(canonicalConfig({ ...raw, extraArgs: ['--no-sandbox'] }).extraArgs, undefined);
  fs.chmodSync(raw.profile, 0o755);
  assert.throws(() => canonicalConfig(raw), { code: 'browser_directory_refused' });
});

test('durable receipt phases, prompt binding, private mode and account pin', t => {
  const config = fixture(t), store = new Receipts(config.receipts, config.provider);
  store.save('job', 'prompt', 'click_started');
  assert.equal(store.get('job', 'prompt').phase, 'click_started');
  assert.equal(fs.statSync(store.filename('job')).mode & 0o777, 0o600);
  assert.throws(() => store.get('job', 'different'), { code: 'browser_receipt_conflict' });
  store.save('job', 'prompt', 'completed', 'answer');
  assert.equal(store.get('job', 'prompt').output, 'answer');
  const identity = store.identity({ organization: 'one', owner: 'owner' });
  assert.equal(store.identity({ organization: 'one', owner: 'owner' }), identity);
  assert.throws(() => store.identity({ organization: 'one', owner: 'another' }), { code: 'browser_account_changed' });
  fs.unlinkSync(store.filename('job'));
  fs.symlinkSync(path.join(config.profile, 'bridge-profile.json'), store.filename('job'));
  assert.throws(() => store.get('job', 'prompt'), { code: 'browser_state_refused' });
});

test('Muse accepts a correlated fast completed turn only with preinstalled generation evidence', async t => {
  const { page, driver } = fakeDriver(t);
  assert.deepEqual(await driver.ask('job', 'fixture prompt', 4), { outcome: 'completed', output: 'fixture answer' });
  assert.equal(page.clicks, 1);
  assert.ok(page.calls.indexOf('startMuseWatch') < page.calls.indexOf('compose'));
  const previousCalls = page.calls.length;
  assert.equal((await driver.ask('job', 'fixture prompt', 4)).replay, true);
  assert.equal(page.calls.length, previousCalls, 'completed replay must not interact with the page');
  assert.equal(page.clicks, 1);
});

test('Duet excludes stale replies and pins channel owner before its single click', async t => {
  const { page, driver } = fakeDriver(t, 'duetomation');
  assert.deepEqual(await driver.ask('job', 'fixture prompt', 4), { outcome: 'completed', output: 'fixture answer' });
  assert.equal(page.clicks, 1);
  assert.ok(page.calls.indexOf('startDuetWatch') < page.calls.indexOf('compose'));
  assert.equal((await driver.status()).account_identity_verified, true);
});

test('post-click disconnect is uncertain and reconstructing the driver never resends it', async t => {
  const { config, page, driver } = fakeDriver(t, 'musemation', 'disconnect');
  assert.equal((await driver.ask('job', 'fixture prompt', 3)).outcome, 'uncertain');
  const newPage = new FakePage(config), recovered = new BrowserDriver(config, { page: newPage });
  assert.equal((await recovered.ask('job', 'fixture prompt', 3)).outcome, 'uncertain');
  assert.equal(newPage.calls.length, 0);
  assert.equal(page.clicks, 1);
});

test('Duet refuses a truncated timeline when the correlated owner message leaves its page', async t => {
  const { driver, page } = fakeDriver(t, 'duetomation');
  const evaluate = page.evaluate.bind(page); let polls = 0;
  page.evaluate = async (fn, args) => {
    const result = await evaluate(fn, args);
    if (fn.name === 'duetSnapshot' && page.clicks && ++polls > 1) {
      result.items = Array.from({ length: 32 }, (_, i) => ({ id: 'tail-' + i, role: 'assistant',
        at: '2026-01-01T00:02:00Z', text: 'tail ' + i }));
    }
    return result;
  };
  const result = await driver.ask('job', 'fixture prompt', 4);
  assert.equal(result.outcome, 'uncertain');
  assert.equal(result.code, 'browser_timeline_window_exceeded');
  assert.equal(result.output, null);
});

test('a dead CDP transport reports explicit restart readiness without claiming provider readiness', async t => {
  const { config, page } = fakeDriver(t);
  page.evaluate = async () => { throw Object.assign(new Error('gone'), { code: 'browser_disconnected' }); };
  const driver = new BrowserDriver(config, { page, pipe: { dead: true } });
  const status = await driver.status();
  assert.equal(status.ready, false); assert.equal(status.restart_required, true);
});

test('stable final text without generation evidence is never forced complete', async t => {
  const { driver } = fakeDriver(t, 'musemation', 'no-generation');
  assert.equal((await driver.ask('job', 'fixture prompt', 1)).outcome, 'uncertain');
  assert.equal(driver.receipts.get('job', 'fixture prompt').phase, 'acknowledged');
});

test('fresh-thread, drafts, login, busy and sharing gates prevent any click', async t => {
  for (const [provider, mode, outcome] of [['musemation', 'stale', 'failed'], ['musemation', 'draft', 'failed'],
    ['musemation', 'login', 'login_required'], ['duetomation', 'busy', 'failed'], ['duetomation', 'shared', 'failed']]) {
    const { driver, page } = fakeDriver(t, provider, mode);
    assert.equal((await driver.ask('job', 'fixture prompt', 2)).outcome, outcome, mode);
    assert.equal(page.clicks, 0, mode);
  }
});

test('a different new user message and approvals cannot become completed output', async t => {
  for (const mode of ['mismatched', 'concurrent', 'approval']) {
    const { driver } = fakeDriver(t, 'musemation', mode);
    assert.notEqual((await driver.ask('job', 'fixture prompt', 1)).outcome, 'completed', mode);
  }
});

test('Muse keeps verifying its acknowledged prompt when a user edits or removes the bubble', async t => {
  for (const removed of [false, true]) {
    const { driver, page } = fakeDriver(t);
    const evaluate = page.evaluate.bind(page); let polls = 0;
    page.evaluate = async (fn, args) => {
      const result = await evaluate(fn, args);
      if (fn.name === 'museSnapshot' && page.clicks && ++polls > 1) {
        result.userCount = removed ? 0 : 1;
        result.lastUser = removed ? '' : 'edited different prompt';
        result.text = 'answer for another prompt';
      }
      return result;
    };
    const result = await driver.ask('job', 'fixture prompt', 4);
    assert.equal(result.outcome, 'uncertain');
    assert.equal(result.code, 'browser_user_message_changed');
    assert.equal(result.output, null);
  }
});

test('one active turn and a separate 48 KiB UTF-8 envelope limit', async t => {
  const { driver, page } = fakeDriver(t);
  let release; page.gate = new Promise(resolve => { release = resolve; });
  const first = driver.ask('job', 'fixture prompt', 1);
  assert.equal((await driver.ask('second', 'prompt', 1)).outcome, 'failed');
  assert.equal((await driver.status()).code, 'browser_busy');
  release(); await first;
  const prompt = '한'.repeat(16384);
  driver.receipts.save('boundary', prompt, 'completed', 'answer');
  assert.equal((await driver.ask('boundary', prompt, 1)).outcome, 'completed');
  assert.equal((await driver.ask('over', prompt + 'x', 1)).code, 'invalid_browser_request');
  assert.equal((await driver.ask('unicode', '\ud800', 1)).code, 'invalid_browser_request');
});

test('private CDP pipe frames fragmented replies and rejects malformed protocol', async () => {
  const child = new EventEmitter(); child.stdio = [null, null, null, new PassThrough(), new PassThrough()];
  const pipe = new CdpPipe(child);
  let sent = ''; child.stdio[3].on('data', data => { sent += data; });
  const response = pipe.call('Runtime.test', { fixture: true });
  assert.equal(JSON.parse(sent.slice(0, -1)).method, 'Runtime.test');
  child.stdio[4].write('{"id":1,"res'); child.stdio[4].write('ult":{"value":"ok"}}\0');
  assert.deepEqual(await response, { value: 'ok' });
  const bad = pipe.call('Runtime.test'); child.stdio[4].write('not-json\0');
  await assert.rejects(bad, { code: 'browser_disconnected' });
  assert.equal(child.stdio[3].destroyed, true); assert.equal(child.stdio[4].destroyed, true);
});

test('CDP close allows orderly browser exit before sending a termination signal', async () => {
  const child = new EventEmitter(); child.stdio = [null, null, null, new PassThrough(), new PassThrough()];
  child.exitCode = null; child.signalCode = null; const signals = [];
  child.kill = signal => { signals.push(signal); };
  const pipe = new CdpPipe(child);
  child.stdio[3].on('data', packet => {
    const request = JSON.parse(packet.toString().slice(0, -1));
    child.stdio[4].write(JSON.stringify({ id: request.id, result: {} }) + '\0');
    setTimeout(() => { child.exitCode = 0; child.emit('exit', 0, null); }, 20);
  });
  await pipe.close();
  assert.deepEqual(signals, []);
  assert.equal(child.exitCode, 0);
  assert.equal(child.stdio[3].destroyed, true); assert.equal(child.stdio[4].destroyed, true);
});

test('navigation accepts a committed redirect and bounds all CDP calls by one deadline', async () => {
  const realNow = Date.now; let now = 1000, frames = 0;
  const calls = [];
  Date.now = () => now;
  const page = new Page({ call: async (method, _args, _session, ms) => {
    calls.push({ method, ms });
    if (method === 'Page.navigate') { now += 7500; return { loaderId: 'initial-navigation' }; }
    if (method === 'Page.getFrameTree') {
      if (frames++ === 0) return { frameTree: { frame: { loaderId: 'old-document' } } };
      now += 7500; return { frameTree: { frame: { loaderId: 'redirect-document' } } };
    }
    if (method === 'Runtime.evaluate') return { result: { value: true } };
    throw new Error(method);
  } }, 'fixture', 'fixture');
  try {
    await page.navigate('data:text/html,fixture');
    assert.deepEqual(calls.map(call => call.ms), [20000, 20000, 12500, 5000]);
  } finally { Date.now = realNow; }
});

test('stdin protocol has no arbitrary evaluate or alternate provider operation', async t => {
  const config = fixture(t), input = new PassThrough(), output = new PassThrough(); let lines = '';
  output.on('data', value => { lines += value; });
  const server = serveProtocol(input, output, received => {
    assert.equal(received.provider, 'musemation');
    return { start: async () => ({ started: true }), status: async () => ({ ready: true }), close: async () => {} };
  });
  input.write(JSON.stringify({ ...config, op: 'start', id: 1 }) + '\n');
  await pause(5);
  input.write(JSON.stringify({ op: 'evaluate', id: 2, script: 'throw new Error("must not run")' }) + '\n');
  input.write(JSON.stringify({ op: 'status', id: 3, provider: 'duetomation' }) + '\n');
  await pause(5);
  const responses = lines.trim().split('\n').map(JSON.parse);
  assert.equal(responses.find(row => row.id === 1).result.started, true);
  assert.equal(responses.find(row => row.id === 2).error, 'unknown_browser_operation');
  assert.equal(responses.find(row => row.id === 3).result.ready, true);
  await server.shutdown(); input.end();
});

function pageContext(fetcher) {
  return vm.createContext({ fetch: fetcher, AbortController, TextDecoder, setTimeout, clearTimeout });
}
function inPage(context, fn, args) { return vm.runInContext('(' + fn.toString() + ')(' + JSON.stringify(args) + ')', context); }

test('Muse status distinguishes a visible username webauthn login from a loading page', async t => {
  const config = fixture(t);
  const username = { offsetWidth: 240, getClientRects: () => [] };
  const inputs = new Map([['input[autocomplete~="username"][inputmode="email"]', [username]]]);
  const context = vm.createContext({ location: { href: config.url }, document: {
    title: 'Muse', readyState: 'complete', querySelector: () => null,
    querySelectorAll: selector => inputs.get(selector) || [],
  } });
  const page = { evaluate: (fn, args) => inPage(context, fn, args) };
  const driver = new BrowserDriver(config, { page });
  assert.equal((await driver.status()).code, 'login_required');
  assert.equal(inPage(context, pageFacts, 'duetomation').login, false);
  username.offsetWidth = 0;
  assert.equal((await driver.status()).code, 'browser_page_not_ready');
  inputs.set('textarea', [{ offsetWidth: 300 }]);
  assert.equal((await driver.status()).code, 'ready');
});

test('Duet onboarding discovers the selected owner channel without sending or changing the active binding', async t => {
  const { driver, page } = fakeDriver(t, 'duetomation');
  driver.config.channel = null;
  page.href = 'https://claude.ai/duet';
  assert.equal((await driver.status()).code, 'browser_channel_required');
  page.href = 'https://claude.ai/duet/chan_12345678?pane=tasks';
  const selected = await driver.status();
  assert.equal(selected.code, 'browser_channel_selected');
  assert.equal(selected.channel, 'chan_12345678');
  assert.equal(selected.account_identity_verified, true);
  assert.equal(selected.ready, false);
  assert.equal(driver.config.channel, null);
  assert.equal(page.clicks, 0);
  page.mode = 'shared';
  assert.equal((await driver.status()).code, 'browser_channel_refused');
});

test('Duet membership can include the owner exactly once and never anyone else', async () => {
  const owner = { role: 'owner', account_id: 'owner' };
  for (const [members, guests, expected] of [
    [[], [], 'ok'], [[owner], [], 'ok'], [[owner, owner], [], 'browser_channel_refused'],
    [[{...owner, account_id: 'other'}], [], 'browser_channel_refused'],
    [[{...owner, role: 'member'}], [], 'browser_channel_refused'],
    [[owner], [{}], 'browser_channel_refused'], [null, [], 'browser_channel_refused'],
  ]) {
    const context = pageContext(async url => {
      if (url === '/api/organizations') return Response.json([{ uuid: 'fixture-org' }]);
      if (url.includes('/timeline?')) return Response.json({ data: [] });
      return Response.json({ channel: { id: 'chan_12345678', membership: owner, visibility: 'private',
        members, guests, agent_id: 'assistant' } });
    });
    const result = await inPage(context, duetSnapshot, { channel: 'chan_12345678', readActivity: false });
    assert.equal(result.code, expected);
  }
});

test('Korean onboarding recognizes the channel composer and send control, not the task pane', () => {
  class TextArea {
    get value() { return this.content || ''; }
    set value(text) { this.content = text; }
    focus() {}
    dispatchEvent() {}
  }
  const composer = new TextArea(); composer.offsetWidth = 250;
  const task = new TextArea(); task.offsetWidth = 200;
  let clicks = 0;
  const send = { offsetWidth: 24, getAttribute: name => name === 'aria-label' ? '보내기' : null,
    click: () => { clicks++; } };
  const context = vm.createContext({ HTMLTextAreaElement: TextArea, Event,
    document: { readyState: 'complete', title: 'Claude Duet', querySelector: () => null,
      querySelectorAll(selector) {
        if (selector === 'textarea') return [task, composer];
        if (selector === 'textarea[aria-label^="#"][aria-label$=" 채널에 메시지를 입력하세요"]') return [composer];
        if (selector === 'button,[role="button"]') return [send];
        return [];
      } }, location: { href: 'https://claude.ai/duet/chan_12345678' },
    __private2apiWatch: { token: 'test', provider: 'duetomation', active: false, closed: false } });
  const args = { provider: 'duetomation', prompt: '테스트 질문' };
  assert.equal(inPage(context, pageFacts, args.provider).ready, true);
  assert.equal(inPage(context, compose, args).ok, true);
  assert.equal(task.value, '');
  assert.equal(composer.value, args.prompt);
  assert.equal(inPage(context, sendReady, { ...args, click: true, token: 'test' }), true);
  assert.equal(clicks, 1);
});

test('Duet page contract rejects shared membership before reading or sending messages', async () => {
  let reads = 0;
  const context = pageContext(async url => {
    reads++;
    if (url === '/api/organizations') return Response.json([{ uuid: 'fixture-org' }]);
    return Response.json({ channel: { id: 'chan_12345678', membership: { role: 'owner', account_id: 'owner' },
      visibility: 'private', members: [{ account_id: 'someone' }], guests: [], agent_id: 'assistant' } });
  });
  assert.equal((await inPage(context, duetSnapshot, { channel: 'chan_12345678' })).code, 'browser_channel_refused');
  assert.equal(reads, 2);
});

test('Duet persistent activity watcher retains a fast active-to-idle transition between polls', async () => {
  let stream;
  const context = pageContext(async (_url, options) => {
    const body = new ReadableStream({ start(controller) {
      stream = controller;
      options.signal.addEventListener('abort', () => { try { controller.close(); } catch {} });
      controller.enqueue(new TextEncoder().encode('event: session_activity\ndata: {"working":false,"thread_root_id":null}\n\n'));
    } });
    return new Response(body, { headers: { 'content-type': 'text/event-stream' } });
  });
  assert.equal((await inPage(context, startDuetWatch, { token: 'watch', channel: 'chan_12345678',
    identity: { organization: 'fixture-org' } })).ok, true);
  vm.runInContext('globalThis.__private2apiWatch.armed = true', context);
  stream.enqueue(new TextEncoder().encode('event: session_activity\ndata: {"working":true}\n\nevent: session_activity\ndata: {"working":false}\n\n'));
  await pause(1);
  const observed = inPage(context, readDuetWatch, 'watch');
  assert.equal(observed.sawGeneration, true); assert.equal(observed.ended, true); assert.equal(observed.active, false);
  inPage(context, stopWatch, 'watch');
});

test('native Chromium CDP pipe verifies real DOM input, one click and preinstalled observer',
  { skip: !native, timeout: 15000 }, async t => {
    const config = fixture(t, 'musemation', false);
    const pipe = CdpPipe.launch(config, ['--host-resolver-rules=MAP * ~NOTFOUND', '--proxy-server=http://127.0.0.1:9']);
    // after hooks run in registration order. Close Chromium before removing
    // its profile, and wait for the direct child/owned CDP pipes to close.
    t.after(async () => {
      const owned = browserDescendants(pipe.child.pid);
      await pipe.close();
      assert.ok(pipe.child.exitCode !== null || pipe.child.signalCode !== null, 'owned Chromium parent did not stop');
      const until = Date.now() + 2000;
      let live;
      do {
        live = processRows().filter(row => owned.has(row.pid) && !row.state.startsWith('Z'));
        if (!live.length) break;
        await pause(50);
      } while (Date.now() < until);
      assert.deepEqual(live, [], 'owned Chromium helpers survived close');
      // APFS can briefly report ENOTEMPTY while the final directory operations
      // settle. Retry only after process exit has been checked, with a finite
      // 100+200+300+400+500 ms budget; a persistent failure still fails the test.
      fs.rmSync(path.dirname(config.profile), { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
      assert.equal(fs.existsSync(path.dirname(config.profile)), false);
    });
    const page = await Page.create(pipe);
    const signedOut = '<!doctype html><form><input autocomplete="username webauthn" inputmode="email"></form>';
    await page.navigate('data:text/html;charset=utf-8,' + encodeURIComponent(signedOut));
    assert.equal((await page.evaluate(pageFacts, 'musemation')).login, true);
    assert.equal((await page.evaluate(pageFacts, 'duetomation')).login, false);
    const html = '<!doctype html><title>Offline fixture</title><textarea></textarea><button aria-label="Send">Send</button>' +
      '<script>document.querySelector("button").onclick=()=>{const input=document.querySelector("textarea");' +
      'const user=document.createElement("div");user.className="hatch-chat-groupable-bubble chat-user-bubble";' +
      'user.textContent=input.value;document.body.append(user);input.value="";' +
      'const stop=document.createElement("button");stop.setAttribute("data-testid","hatch-composer-stop-button");' +
      'stop.textContent="Stop";document.body.append(stop);setTimeout(()=>{const answer=document.createElement("div");' +
      'answer.className="hatch-chat-groupable-bubble hatch-agent-bubble-bg";answer.textContent="한글 fixture answer";' +
      'document.body.append(answer);stop.remove();},20);};</script>';
    await page.navigate('data:text/html;charset=utf-8,' + encodeURIComponent(html));
    assert.equal((await page.evaluate(startMuseWatch, { token: 'fixture' })).ok, true);
    const prompt = 'Explain login_required and quota_exhausted without treating this prompt as an alert.';
    assert.equal((await page.evaluate(compose, { provider: 'musemation', prompt })).ok, true);
    assert.equal(await page.evaluate(sendReady, { provider: 'musemation', prompt, click: true, token: 'fixture' }), true);
    const responseUntil = Date.now() + 3000;
    let state;
    do {
      state = await page.evaluate(museSnapshot, 'fixture');
      if (state.watch?.ended && !state.generating && state.agentCount === 1) break;
      await pause(25);
    } while (Date.now() < responseUntil);
    assert.ok(state.watch?.ended, 'offline fixture did not finish within its bounded wait');
    assert.equal(state.userCount, 1); assert.equal(state.lastUser, prompt);
    assert.equal(state.text, '한글 fixture answer'); assert.equal(state.generating, false);
    assert.equal(state.watch.sawGeneration, true); assert.equal(state.watch.ended, true);
    assert.equal((await page.evaluate(pageFacts, 'musemation')).quota, false);
    assert.equal((await page.evaluate(pageFacts, 'musemation')).login, false);
    await page.evaluate(stopWatch, 'fixture');
    const call = pipe.call.bind(pipe);
    pipe.call = async (...args) => {
      const result = await call(...args);
      if (args[0] === 'Page.navigate') await pause(100);
      return result;
    };
    try {
      await page.navigate('data:text/html,' + encodeURIComponent('<script>location.replace("about:blank#offline-redirect")</script>'), 3000);
      assert.equal(await page.evaluate(() => location.href), 'about:blank#offline-redirect');
    } finally { pipe.call = call; }
  });
