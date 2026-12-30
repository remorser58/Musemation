// Offline contracts and optional real Chromium data: fixtures. No provider login.
// TWOAPI_TEST_CHROMIUM=/absolute/path/to/chrome enables the native DOM smoke.
// The fixture uses a fresh temporary profile, denies DNS, and retains sandboxing.
import assert from 'node:assert/strict';
import { execFileSync, spawn } from 'node:child_process';
import { EventEmitter } from 'node:events';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import readline from 'node:readline';
import { PassThrough } from 'node:stream';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';
import { BrowserDriver, CdpPipe, ChromeLink, ChromePage, Page, Receipts, canonicalConfig, chromeCall, chromePoll,
  compose, duetSnapshot, museSnapshot, pageFacts, readDuetWatch, sendReady, serveProtocol, startDuetWatch,
  startMuseWatch, stopWatch } from '../browser_driver.mjs';

const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
const native = process.env.TWOAPI_TEST_CHROMIUM;
const windows = process.platform === 'win32';
const root = fileURLToPath(new URL('../', import.meta.url));
// Direct node --test runs need the same launcher as a driver started by the bridge.
function python(code, ...args) {
  return execFileSync(process.env.TWOAPI_PYTHON || (windows ? 'python' : 'python3'),
    ['-B', '-c', 'import host_os, json, sys; ' + code, ...args], { cwd: root, encoding: 'utf8', windowsHide: true });
}
// Children inherit the access list of this private folder on Windows.
const temporary = fs.mkdtempSync(path.join(fs.realpathSync(os.tmpdir()), 'twoapi-tests-'));
test.after(() => fs.rmSync(temporary, { recursive: true, force: true }));
const scratch = path.join(temporary, 'private');
const [interpreter, detach] = JSON.parse(python(
  'host_os.private_directory(sys.argv[1]); print(json.dumps([sys.executable, host_os.DETACH]))', scratch));
process.env.TWOAPI_PYTHON = interpreter;
process.env.TWOAPI_DETACH = JSON.stringify(detach);
// Windows needs an interpreter for a script. Both paths are separate arguments, including spaces.
const executable = file => windows ? [process.execPath, file] : file;

function processRows() {
  const [command, ...args] = windows ? ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
    'Get-CimInstance Win32_Process | ForEach-Object { "$($_.ProcessId) $($_.ParentProcessId) running" }'] :
    ['ps', '-axo', 'pid=,ppid=,stat='];
  const rows = execFileSync(command, args, { encoding: 'utf8', timeout: 2000, windowsHide: true })
    .trim().split('\n').map(line => line.trim().split(/\s+/))
    .filter(parts => parts.length === 3)
    .map(([pid, parent, state]) => ({ pid: Number(pid), parent: Number(parent), state }));
  assert.ok(rows.some(row => row.pid === process.pid), 'the process list must include this test');
  return rows;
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
  const folder = fs.mkdtempSync(path.join(scratch, 'driver-'));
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
      case 'pageFacts': return { href: this.href, ready: this.mode !== 'unready', draft: this.mode === 'draft' || (!this.clicks && !!this.prompt),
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
        ] : [{ id: 'old', at: '2026-01-01T00:00:00Z', role: 'assistant', text: 'stale answer' }], ...this.activity?.(args) };
      case 'startMuseWatch': case 'startDuetWatch': this.token = args.token; return { ok: true };
      case 'readDuetWatch': return { active: false, connected: true, closed: this.mode === 'disconnect',
        armed: !!this.clicks, sawGeneration: this.mode !== 'no-generation', ended: this.mode !== 'no-generation' };
      case 'compose': this.prompt = args.prompt; return { ok: true };
      case 'sendReady':
        if (!args.click) return true;
        if (this.mode === 'refused') return false;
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

test('a click the page function refuses was not made: the turn fails and leaves no record of an attempt', async t => {
  const { page, driver } = fakeDriver(t, 'musemation', 'refused');
  const refused = await driver.ask('job', 'fixture prompt', 5);
  assert.deepEqual([refused.outcome, refused.code, page.clicks], ['failed', 'browser_composer_changed', 0]);
  assert.equal(driver.receipts.get('job', 'fixture prompt'), null);
  // Nothing holds the same job back once the page takes it.
  page.mode = 'complete'; page.prompt = '';
  const again = await driver.ask('job', 'fixture prompt', 5);
  assert.deepEqual([again.outcome, again.output, again.replay], ['completed', 'fixture answer', undefined]);
});

test('a turn that cannot begin ends ahead of its time, as one that was not sent', async t => {
  const { page, driver } = fakeDriver(t, 'musemation', 'unready');
  const started = Date.now();
  const turn = await driver.ask('job', 'fixture prompt', 4);
  assert.deepEqual([turn.outcome, turn.code, page.clicks], ['failed', 'browser_turn_timeout', 0]);
  // It ends a second before the four are up, while whoever asked still waits for the answer.
  assert.ok(Date.now() - started < 3900);
  assert.equal(driver.receipts.get('job', 'fixture prompt'), null);
});

test('configuration pins HTTPS provider, dedicated marker, private paths and flags', t => {
  const raw = fixture(t);
  assert.equal(canonicalConfig(raw).provider, 'musemation');
  for (const url of ['http://muse.ai/thread/new', 'https://muse.ai.evil.invalid/thread/new',
    'https://muse.ai/thread/old', 'https://muse.ai/thread/new?key=secret']) {
    assert.throws(() => canonicalConfig({ ...raw, url }), { code: 'browser_url_refused' });
  }
  assert.equal(canonicalConfig({ ...raw, extraArgs: ['--no-sandbox'] }).extraArgs, undefined);
  if (windows) {
    for (const chromium of [path.join(raw.profile, 'browser.cmd'), '/browser.exe']) {
      assert.throws(() => canonicalConfig({ ...raw, chromium }), { code: 'browser_path_refused' });
    }
  }
  const expose = file => windows ?
    python('sys.path.insert(0, "tests"); import host_support; host_support.expose(sys.argv[1])', file) : fs.chmodSync(file, 0o755);
  expose(path.join(raw.profile, 'bridge-profile.json'));
  assert.throws(() => canonicalConfig(raw), { code: 'browser_state_refused' });
  expose(raw.profile);
  assert.throws(() => canonicalConfig(raw), { code: 'browser_directory_refused' });
});

test('durable receipt phases, prompt binding, private mode and account pin', t => {
  const config = fixture(t), store = new Receipts(config.receipts, config.provider);
  store.save('job', 'prompt', 'click_started');
  assert.equal(store.get('job', 'prompt').phase, 'click_started');
  if (windows) python('host_os.check_private(sys.argv[1])', store.filename('job'));
  else assert.equal(fs.statSync(store.filename('job')).mode & 0o777, 0o600);
  assert.throws(() => store.get('job', 'different'), { code: 'browser_receipt_conflict' });
  store.save('job', 'prompt', 'completed', 'answer');
  assert.equal(store.get('job', 'prompt').output, 'answer');
  const identity = store.identity({ organization: 'one', owner: 'owner' });
  assert.equal(store.identity({ organization: 'one', owner: 'owner' }), identity);
  assert.throws(() => store.identity({ organization: 'one', owner: 'another' }), { code: 'browser_account_changed' });
  fs.linkSync(store.filename('job'), path.join(config.receipts, 'alias.json'));
  assert.throws(() => store.get('job', 'prompt'), { code: 'browser_state_refused' });
  fs.unlinkSync(store.filename('job'));
  // A directory junction needs no symlink privilege on Windows. Both are reparse points.
  if (windows) fs.symlinkSync(config.profile, store.filename('job'), 'junction');
  else fs.symlinkSync(path.join(config.profile, 'bridge-profile.json'), store.filename('job'));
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

// A response body that hands over one chunk for each read, so a test knows when the page has consumed it.
function liveBody(signal, initial) {
  let deliver = null; const asked = [];
  const wanted = () => new Promise(resolve => { deliver ? resolve() : asked.push(resolve); });
  const encode = text => new TextEncoder().encode(text);
  let source;
  const body = new ReadableStream({
    start(controller) {
      source = controller; controller.enqueue(encode(initial));
      signal.addEventListener('abort', () => { try { controller.error(new Error('aborted')); } catch {} });
    },
    pull(controller) {
      return new Promise(done => {
        deliver = text => { deliver = null; controller.enqueue(encode(text)); done(); };
        asked.splice(0).forEach(resolve => resolve());
      });
    },
  }, { highWaterMark: 0 });
  return { body, end: () => source.close(), async feed(text) { await wanted(); deliver(text); await wanted(); } };
}
const activity = (working, root = null) =>
  'event: session_activity\ndata: ' + JSON.stringify({ working, thread_root_id: root }) + '\n\n';
function duetRoutes(stream, timeline = []) {
  const owner = { role: 'owner', account_id: 'owner' };
  return async (url, options) => {
    if (url === '/api/organizations') return Response.json([{ uuid: 'fixture-org' }]);
    if (url.includes('/timeline?')) return Response.json({ data: timeline });
    if (url.endsWith('/messages/stream?from=tail')) return stream(options);
    return Response.json({ channel: { id: 'chan_12345678', membership: owner, visibility: 'private',
      members: [owner], guests: [], agent_id: 'assistant' } });
  };
}

test('Duet activity checks share one provider stream and follow its later events', async () => {
  const streams = [];
  const context = pageContext(duetRoutes(options => {
    streams.push(liveBody(options.signal, ': keepalive\n\n' + activity(false) + 'event: session_model\ndata: {}\n\n'));
    return new Response(streams.at(-1).body, { headers: { 'content-type': 'text/event-stream' } });
  }, [{ id: 'recent-thread', created_at: '2026-01-01T00:00:00Z', author_account_id: 'owner', body: 'question' }]));
  // The long window fails this test by timeout if a check waits for it, not for the stream's own events.
  const read = () => inPage(context, duetSnapshot, { channel: 'chan_12345678', streamMs: 600000 });
  const first = await read();
  assert.deepEqual([first.working, first.activity, first.opened], [false, 'live', true]);
  await streams[0].feed(activity(true));
  const second = await read();
  assert.deepEqual([second.working, second.opened], [true, false]);
  await streams[0].feed(activity(false) + activity(true, 'thread-outside-the-timeline'));
  assert.equal((await read()).working, false);
  await streams[0].feed(activity(true, 'recent-thread'));
  assert.equal((await read()).working, true);
  assert.equal(streams.length, 1);
  streams[0].end();
  const reopened = await read();
  assert.deepEqual([reopened.working, reopened.opened, streams.length], [false, true, 2]);
  vm.runInContext('globalThis.__private2apiActivity.stop()', context);
});

test('a refused Duet activity stream leaves activity unknown and reopens only when allowed', async () => {
  let opens = 0;
  const context = pageContext(duetRoutes(() => { opens++; return new Response('slow down', { status: 429 }); }));
  const read = openActivity => inPage(context, duetSnapshot, { channel: 'chan_12345678', streamMs: 600000, openActivity });
  const refused = await read(true);
  assert.deepEqual([refused.code, refused.working, refused.activity, refused.opened], ['ok', null, 'limited', true]);
  const held = await read(false);
  assert.deepEqual([held.working, held.activity, held.opened, opens], [null, 'limited', false, 1]);
  assert.equal((await read(true)).opened, true);
  assert.equal(opens, 2);
});

test('a Duet activity stream that went quiet is replaced', async () => {
  const streams = [];
  const context = pageContext(duetRoutes(options => {
    streams.push(liveBody(options.signal, activity(false) + 'event: session_model\ndata: {}\n\n'));
    return new Response(streams.at(-1).body, { headers: { 'content-type': 'text/event-stream' } });
  }));
  const read = quietMs => inPage(context, duetSnapshot, { channel: 'chan_12345678', streamMs: 600000, quietMs });
  assert.equal((await read(600000)).opened, true);
  assert.equal((await read(600000)).opened, false);
  const replaced = await read(-1);
  assert.deepEqual([replaced.working, replaced.opened, streams.length], [false, true, 2]);
  vm.runInContext('globalThis.__private2apiActivity.stop()', context);
});

test('Duet readiness names unknown activity and spaces out attempts to reopen a refused stream', async t => {
  const { driver, page } = fakeDriver(t, 'duetomation');
  const asked = [], realNow = Date.now; let now = realNow();
  Date.now = () => now; t.after(() => { Date.now = realNow; });
  let seen = { working: null, activity: 'limited' };
  page.activity = args => { asked.push(args.openActivity); return { ...seen, opened: args.openActivity }; };
  const status = await driver.status();
  assert.deepEqual([status.code, status.ready, status.account_identity_verified], ['browser_activity_unavailable', false, true]);
  now += 29999; await driver.status();
  now += 1; await driver.status();
  now += 59999; await driver.status();
  now += 1; await driver.status();
  assert.deepEqual(asked, [true, false, true, false, true]);
  // A stream that opens ends the growing wait: the next refusal starts from the shortest one again.
  seen = { working: false, activity: 'live' };
  now += 120000; assert.equal((await driver.status()).code, 'ready');
  seen = { working: null, activity: 'limited' };
  now += 15000; await driver.status();
  now += 29999; await driver.status();
  now += 1; await driver.status();
  assert.deepEqual(asked.slice(5), [true, true, false, true]);
});

test('unknown Duet activity refuses a request before any input', async t => {
  const { driver, page } = fakeDriver(t, 'duetomation');
  page.activity = () => ({ working: null, activity: 'unavailable', opened: false });
  const result = await driver.ask('job', 'fixture prompt', 2);
  assert.deepEqual([result.outcome, result.code], ['failed', 'browser_activity_unavailable']);
  assert.equal(page.calls.includes('compose'), false);
  assert.equal(page.clicks, 0);
});

const ASIDE = '11111111-2222-4333-8444-555555555555';
const signedIn = [{ profileId: ASIDE, label: 'personal', connected: true }];
const musePage = { pageFacts: { href: null, ready: true, draft: false, login: false, challenge: false, quota: false },
  museSnapshot: { href: null, generating: false, approval: false } };
// The Aside CLI as a scripted executable in a private directory. asked() is what it was asked.
function fakeAside(t, script) {
  const folder = fs.mkdtempSync(path.join(scratch, 'aside-'));
  t.after(() => fs.rmSync(folder, { recursive: true, force: true }));
  const command = path.join(folder, 'aside');
  fs.copyFileSync(new URL('./fake_aside.cjs', import.meta.url), command); fs.chmodSync(command, 0o700);
  fs.writeFileSync(command + '.json', JSON.stringify(script));
  const noted = () => { try { return fs.readFileSync(command + '.log', 'utf8').trim().split('\n').map(line => JSON.parse(line)); } catch { return []; } };
  return { folder, command: executable(command), noted, asked: () => noted().filter(row => row.op !== 'exit') };
}
function attached(t, script) {
  const { receipts, url } = fixture(t), aside = fakeAside(t, script);
  return { aside, config: canonicalConfig({ provider: 'musemation', receipts, url, aside: { profile: ASIDE, command: aside.command } }) };
}

test('an attached Aside profile needs a valid ID and CLI path, and no browser or profile of its own', t => {
  const { receipts, url } = fixture(t);
  const command = path.join(receipts, 'aside');
  const config = canonicalConfig({ provider: 'musemation', receipts, url, aside: { profile: ASIDE, command } });
  assert.deepEqual([config.chromium, config.profile, config.aside], [null, null, { profile: ASIDE, command }]);
  for (const aside of [{ profile: 'Default', command }, { profile: ASIDE, command: 'aside' }, { profile: ASIDE },
    { profile: ASIDE, command: [command, '--flag'] }, { profile: ASIDE, command: [command, command, command] }]) {
    assert.throws(() => canonicalConfig({ provider: 'musemation', receipts, url, aside }), { code: 'browser_session_refused' });
  }
});

test('the driver works one tab of an attached Aside profile and closes it on the way out', async t => {
  const { aside, config } = attached(t, { profiles: signedIn, page: musePage });
  const driver = new BrowserDriver(config);
  t.after(() => driver.close());
  await driver.start();
  const status = await driver.status();
  assert.deepEqual([status.code, status.ready, status.restart_required], ['ready', true, false]);
  // Aside keeps the tab out of its owner's sight until it is handed over, with the reason.
  await driver.show('Sign in here.');
  await driver.show();
  await driver.close();
  const asked = aside.asked();
  assert.deepEqual(asked.filter(row => row.op !== 'evaluate'), [{ op: 'session', profile: ASIDE },
    { op: 'openTab', url: 'https://muse.ai/thread/new' }, { op: 'handOff', reason: 'Sign in here.' },
    { op: 'handOff', reason: 'Muse2api needs you in this tab.' }, { op: 'closeTab' }]);
  assert.deepEqual(asked.filter(row => row.op === 'evaluate').map(row => [row.fn, row.arg]),
    [['pageFacts', 'musemation'], ['museSnapshot', null]]);
});

test('an Aside that cannot hand a tab over still has the tab brought forward', async t => {
  const { aside, config } = attached(t, { profiles: signedIn, page: musePage, handOff: false });
  const driver = new BrowserDriver(config);
  t.after(() => driver.close());
  await driver.start();
  await driver.show('Sign in here.');
  await driver.close();
  assert.deepEqual(aside.asked().map(row => row.op), ['session', 'openTab', 'show', 'closeTab']);
});

test('the Aside tab goes with the session, even when the driver is killed outright', async t => {
  const { aside, config } = attached(t, { profiles: signedIn, page: musePage });
  const driver = spawn(process.execPath, [fileURLToPath(new URL('../browser_driver.mjs', import.meta.url))],
    { stdio: ['pipe', 'pipe', 'ignore'] });
  t.after(() => driver.kill('SIGKILL'));
  const lines = readline.createInterface({ input: driver.stdout })[Symbol.asyncIterator]();
  const ask = async request => { driver.stdin.write(JSON.stringify(request) + '\n'); return JSON.parse((await lines.next()).value); };
  assert.deepEqual((await ask({ id: 1, op: 'start', provider: config.provider, receipts: config.receipts, url: config.url,
    aside: config.aside })).result, { started: true, provider: 'musemation' });
  assert.equal((await ask({ id: 2, op: 'status' })).result.code, 'ready');
  const gone = new Promise(resolve => driver.once('exit', resolve));
  const left = written(aside.folder, () => aside.noted().at(-1)?.op === 'exit');
  driver.kill('SIGKILL');
  await gone;
  assert.equal(await left, true);
  // Aside was asked to close the tab before it was let go.
  assert.deepEqual(aside.noted().slice(-2).map(row => row.op), ['closeTab', 'exit']);
});

test('an attached profile that is closed, unknown or without its CLI fails the start with a cause', async t => {
  for (const [profiles, code] of [[[{ ...signedIn[0], connected: false }], 'aside_profile_disconnected'], [[], 'aside_tab_unavailable']]) {
    const { aside, config } = attached(t, { profiles, page: musePage });
    await assert.rejects(new BrowserDriver(config).start(), { code });
    assert.deepEqual(aside.asked(), [{ op: 'session', profile: ASIDE }]);
  }
  const { config } = attached(t, { profiles: signedIn });
  config.aside.command = path.join(config.receipts, 'aside-missing');
  await assert.rejects(new BrowserDriver(config).start(), { code: 'aside_unavailable' });
});

test('a tab its owner closed ends the attached session, so the bridge starts a new one', async t => {
  const { config } = attached(t, { profiles: signedIn, page: musePage, dropTabAfter: 2 });
  const driver = new BrowserDriver(config);
  t.after(() => driver.close());
  await driver.start();
  assert.equal((await driver.status()).code, 'ready');
  const lost = await driver.status();
  assert.deepEqual([lost.code, lost.ready, lost.restart_required], ['browser_disconnected', false, true]);
  await driver.close();
});

test("Muse's age check asks for the owner, not for a composer that will not come", async t => {
  const { driver, page } = fakeDriver(t);
  page.href = 'https://muse.ai/access/verification';
  const waiting = await driver.status();
  assert.deepEqual([waiting.code, waiting.ready], ['browser_human_check_required', false]);
  page.href = 'https://muse.ai/thread/new';
  assert.equal((await driver.status()).code, 'ready');
  const duet = fakeDriver(t, 'duetomation');
  duet.page.href = 'https://claude.ai/access/verification';
  assert.notEqual((await duet.driver.status()).code, 'browser_human_check_required');
});

test('keepalive comments keep a quiet Duet activity stream, and only silence replaces it', async () => {
  const streams = []; let now = 1000000;
  const context = pageContext(duetRoutes(options => {
    streams.push(liveBody(options.signal, activity(false) + 'event: session_model\ndata: {}\n\n'));
    return new Response(streams.at(-1).body, { headers: { 'content-type': 'text/event-stream' } });
  }));
  context.Date = { now: () => now, parse: Date.parse };
  const read = () => inPage(context, duetSnapshot, { channel: 'chan_12345678', streamMs: 600000, quietMs: 60000 });
  assert.equal((await read()).opened, true);
  now += 45000;
  await streams[0].feed(': keepalive\n\n');
  now += 45000;
  // 90 seconds after it opened, 45 after its last comment.
  assert.deepEqual([(await read()).opened, streams.length], [false, 1]);
  now += 60001;
  const replaced = await read();
  assert.deepEqual([replaced.opened, replaced.working, streams.length], [true, false, 2]);
  vm.runInContext('globalThis.__private2apiActivity.stop()', context);
});

test("Cloudflare's check is recognized whatever language its title is in", () => {
  const facts = (title, extra = {}) => inPage(vm.createContext({ location: { href: 'https://claude.ai/duet' },
    document: { title, readyState: 'complete', querySelector: () => null, querySelectorAll: () => [] }, ...extra }),
  pageFacts, 'duetomation');
  assert.equal(facts('Just a moment...').challenge, true);
  assert.equal(facts('잠시만 기다리십시오…').challenge, true);
  assert.equal(facts('Un instant…', { _cf_chl_opt: { cZone: 'claude.ai' } }).challenge, true);
  assert.equal(facts('Claude Duet').challenge, false);
  assert.equal(facts('Claude Duet', { _cf_chl_opt: null }).challenge, false);
});

test('a prompt reaches the attached tab as data, whatever characters it carries', async t => {
  const { aside, config } = attached(t, { profiles: signedIn, page: musePage });
  const driver = new BrowserDriver(config);
  t.after(() => driver.close());
  await driver.start();
  const prompt = 'a "double" \'single\' `tick` ${injected} */ // \u2028\u2029 \\ \n</script> ' +
    '"); await closeTab(twoapiTab); ("';
  await driver.page.evaluate(compose, { provider: 'musemation', prompt });
  const seen = aside.asked().filter(row => row.op === 'evaluate').at(-1);
  assert.deepEqual([seen.fn, seen.arg], ['compose', { provider: 'musemation', prompt }]);
  assert.equal(aside.asked().some(row => row.op === 'closeTab'), false);
  await driver.close();
});

const CHROME = 'Profile 7';
// osascript and open as scripted executables in a private directory, with the Chrome they reach.
// asked() is what that Chrome was asked. set() changes how it behaves from then on.
// Resolves once `seen()` holds for a folder another process writes into, or after `ms`.
function written(folder, seen, ms = 5000) {
  return new Promise(resolve => {
    const done = () => { clearTimeout(timer); watcher.close(); resolve(seen()); };
    const watcher = fs.watch(folder, () => { if (seen()) done(); });
    const timer = setTimeout(done, ms);
    if (seen()) done();
  });
}

function fakeChrome(t, script, open = []) {
  const folder = fs.mkdtempSync(path.join(scratch, 'chrome-'));
  t.after(() => fs.rmSync(folder, { recursive: true, force: true }));
  for (const name of ['osascript', 'open']) {
    fs.copyFileSync(new URL('./fake_osascript.cjs', import.meta.url), path.join(folder, name));
    fs.chmodSync(path.join(folder, name), 0o700);
  }
  const set = value => fs.writeFileSync(path.join(folder, 'chrome.json'), JSON.stringify(value));
  const text = name => { try { return fs.readFileSync(path.join(folder, name), 'utf8'); } catch { return ''; } };
  set(script);
  fs.writeFileSync(path.join(folder, 'chrome.windows'), JSON.stringify(open));
  const noted = () => text('chrome.log').trim().split('\n').filter(Boolean).map(line => JSON.parse(line));
  return { folder, command: executable(path.join(folder, 'osascript')), opener: executable(path.join(folder, 'open')), set,
    asked: () => noted().filter(row => !['session', 'exit', 'look'].includes(row.op)),
    exited: () => noted().at(-1)?.op === 'exit',
    // The tabs whose address Chrome was asked for.
    looked: () => [...new Set(noted().filter(row => row.op === 'look').map(row => row.tab))],
    front: () => text('chrome.front'),
    windows: () => JSON.parse(text('chrome.windows') || '[]') };
}
function chromeSession(t, script, open = []) {
  const { receipts, url } = fixture(t), chrome = fakeChrome(t, script, open);
  return { chrome, config: canonicalConfig({ provider: 'musemation', receipts, url,
    chrome: { profile: CHROME, command: chrome.command, opener: chrome.opener } }) };
}

test('an attached Chrome profile needs a directory name and absolute tools, and no Aside profile beside it', t => {
  const { receipts, url } = fixture(t), tools = { command: path.join(receipts, 'osascript'), opener: path.join(receipts, 'open') };
  const config = canonicalConfig({ provider: 'musemation', receipts, url, chrome: { profile: CHROME, ...tools } });
  assert.deepEqual([config.chromium, config.profile, config.aside, config.chrome], [null, null, null, { profile: CHROME, ...tools }]);
  for (const chrome of [{ profile: 'Profile 0', ...tools }, { profile: '../Default', ...tools }, { profile: 'Guest Profile', ...tools },
    { profile: CHROME, ...tools, command: 'osascript' }, { profile: CHROME, command: tools.command }]) {
    assert.throws(() => canonicalConfig({ provider: 'musemation', receipts, url, chrome }), { code: 'browser_session_refused' });
  }
  assert.throws(() => canonicalConfig({ provider: 'musemation', receipts, url, chrome: { profile: CHROME, ...tools },
    aside: { profile: ASIDE, command: path.join(receipts, 'aside') } }), { code: 'browser_session_refused' });
});

test('the driver works a window of its own in an attached Chrome profile and closes it on the way out', async t => {
  const { chrome, config } = chromeSession(t, { page: musePage });
  const driver = new BrowserDriver(config);
  t.after(() => driver.close());
  await driver.start();
  assert.equal(chrome.windows().length, 1);
  const mine = chrome.windows()[0].id;
  const status = await driver.status();
  assert.deepEqual([status.code, status.ready, status.restart_required], ['ready', true, false]);
  await driver.show();
  await driver.close();
  const [opened, ...asked] = chrome.asked();
  assert.deepEqual([opened.op, opened.args.slice(0, 7)], ['open',
    ['-n', '-g', '-b', 'com.google.Chrome', '--args', '--profile-directory=' + CHROME, '--new-window']]);
  assert.match(opened.args[7], /^data:text\/plain,2api-[0-9a-f-]{36}$/);
  const url = 'https://muse.ai/thread/new';
  assert.deepEqual(asked.filter(row => row.op !== 'evaluate'),
    [{ op: 'replace', url }, { op: 'commit', url }, { op: 'front', window: mine }, { op: 'activate' }, { op: 'close' }]);
  assert.deepEqual(asked.filter(row => row.op === 'evaluate').map(row => [row.fn, row.arg]),
    [['pageFacts', 'musemation'], ['museSnapshot', null]]);
  assert.deepEqual(chrome.windows(), []);
});

test("the session looks at no tab of its owner's windows, and gives the front back to what had it", async t => {
  const theirs = [{ id: '77', tab: '1077', url: 'https://mail.example/inbox' }, { id: '77', tab: '1078', url: 'https://bank.example/' },
    { id: '78', tab: '1079', url: 'https://notes.example/' }];
  const { chrome, config } = chromeSession(t, { page: musePage, front: 'com.apple.Terminal' }, theirs);
  const driver = new BrowserDriver(config);
  t.after(() => driver.close());
  await driver.start();
  const mine = chrome.windows().find(row => !['77', '78'].includes(row.id));
  // Only the address of its own tab was ever asked for.
  assert.deepEqual(chrome.looked(), [mine.tab]);
  // The new window had taken the front, and Chrome with it. Before the session goes anywhere,
  // window 77 is the front window again and the terminal is the application in front.
  assert.deepEqual(chrome.asked().slice(0, 4).map(row => [row.op, row.window ?? row.app ?? row.url ?? null]),
    [['open', null], ['front', '77'], ['forward', 'com.apple.Terminal'], ['replace', 'https://muse.ai/thread/new']]);
  // The page's own script made the move. An address given to Chrome would bring the window forward again.
  assert.equal(chrome.asked().some(row => ['goto', 'activate'].includes(row.op)), false);
  assert.deepEqual(chrome.windows().map(row => row.tab), ['1077', '1078', mine.tab, '1079']);
  assert.equal(chrome.front(), 'com.apple.Terminal');
  assert.equal((await driver.status()).code, 'ready');
  await driver.close();
  assert.deepEqual(chrome.windows(), theirs);
});

test('where the helper may not bring an application forward, the system is asked to', async t => {
  const { chrome, config } = chromeSession(t, { page: musePage, front: 'com.apple.Terminal', activation: false });
  const driver = new BrowserDriver(config);
  t.after(() => driver.close());
  await driver.start();
  assert.deepEqual(chrome.asked().filter(row => row.op === 'forward').map(row => [row.by, row.app]),
    [['helper', 'com.apple.Terminal'], ['open', 'com.apple.Terminal']]);
  assert.equal(chrome.front(), 'com.apple.Terminal');
  await driver.close();
});

test('a move in the Chrome tab is over only when the new document is there', async t => {
  const { chrome, config } = chromeSession(t, { page: musePage });
  const driver = new BrowserDriver(config);
  t.after(() => driver.close());
  await driver.start();
  // The address is the same as before, and for a moment the tab does not say that it loads: only
  // a new document tells the move from the old page.
  chrome.set({ page: musePage, startAfter: 2, commitAfter: 3 });
  await driver.page.navigate('https://muse.ai/thread/new');
  assert.deepEqual(chrome.asked().filter(row => ['goto', 'replace', 'commit'].includes(row.op)).map(row => row.op),
    ['replace', 'commit', 'replace', 'commit']);
  await driver.close();
});

test('a script whose answer never comes costs one helper, not the session or its tab', async t => {
  const { chrome, config } = chromeSession(t, { page: musePage });
  const driver = new BrowserDriver(config);
  t.after(() => driver.close());
  await driver.start();
  chrome.set({ page: musePage, hang: true });
  driver.pipe.patience = 200;
  // The script may have run, so it is not sent again. Its page counts as changed.
  await assert.rejects(driver.page.evaluate(museSnapshot), { code: 'browser_page_changed' });
  driver.pipe.patience = 5000;
  const after = await driver.status();
  assert.deepEqual([after.code, after.restart_required, chrome.windows().length], ['ready', false, 1]);
  await driver.close();
  // The helper that took over was told which tab is the session's, and closes it.
  assert.deepEqual([chrome.windows(), chrome.asked().at(-1).op], [[], 'close']);
});

test('a page function that answers later in the Chrome tab is asked again until it does', async t => {
  const { chrome, config } = chromeSession(t, { page: musePage, slow: { museSnapshot: 3 } });
  const driver = new BrowserDriver(config);
  t.after(() => driver.close());
  await driver.start();
  assert.deepEqual(await driver.page.evaluate(museSnapshot), { ...musePage.museSnapshot, href: 'https://muse.ai/thread/new' });
  chrome.set({ page: musePage, slow: { museSnapshot: 1000000 } });
  await assert.rejects(driver.page.evaluate(museSnapshot, null, 300), { code: 'browser_protocol_timeout' });
  await driver.close();
});

test('a page function that throws or rejects in the Chrome tab is a changed page, not a value', async () => {
  const context = vm.createContext({});
  const call = (fn, slot) => JSON.parse(vm.runInContext('(' + chromeCall + ')(' + fn + ', 2, ' + JSON.stringify(slot) + ')', context));
  const again = slot => JSON.parse(vm.runInContext('(' + chromePoll + ')(' + JSON.stringify(slot) + ')', context));
  assert.deepEqual(call('() => { throw new Error("x"); }', 'a'), { ok: false });
  assert.deepEqual(call('() => undefined', 'b'), { ok: true, value: null });
  assert.deepEqual(call('n => ({ twice: n * 2 })', 'c'), { ok: true, value: { twice: 4 } });
  assert.deepEqual([call('() => Promise.reject(new Error("x"))', 'd'), call('async n => n + 5', 'e')], [{ pending: true }, { pending: true }]);
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual([again('d'), again('e')], [{ ok: false }, { ok: true, value: 7 }]);
  // An answer is given once. A name nobody holds is a page that changed under the call.
  assert.deepEqual([again('e'), again('never')], [{ ok: false }, { ok: false }]);
});

test('a Chrome profile that takes no scripts keeps its window and says so until its owner allows them', async t => {
  const { chrome, config } = chromeSession(t, { page: musePage, scripting: false });
  const driver = new BrowserDriver(config);
  t.after(() => driver.close());
  await driver.start();
  const off = await driver.status();
  assert.deepEqual([off.code, off.ready, off.restart_required, chrome.windows().length], ['chrome_scripting_off', false, false, 1]);
  // With no script to make the move, Chrome itself was given the address.
  assert.deepEqual(chrome.asked().filter(row => ['goto', 'replace'].includes(row.op)).map(row => row.op), ['goto']);
  chrome.set({ page: musePage });
  assert.equal((await driver.status()).code, 'ready');
  await driver.close();
});

test('a Chrome that may not be controlled, or that opens no window, fails the start with a cause', async t => {
  const denied = chromeSession(t, { page: musePage, denied: true });
  await assert.rejects(new BrowserDriver(denied.config).start(), { code: 'chrome_automation_denied' });
  const failing = chromeSession(t, { openFails: true });
  await assert.rejects(new BrowserDriver(failing.config).start(), { code: 'chrome_window_unavailable' });
  assert.deepEqual(failing.chrome.asked().map(row => row.op), ['open']);
  const none = chromeSession(t, { window: false });
  const link = ChromeLink.open(none.config);
  t.after(() => link.close());
  await assert.rejects(ChromePage.create(link, none.config, 300), { code: 'chrome_window_unavailable' });
});

test('a Chrome tab its owner closed, or a Chrome that has quit, ends the session and is not opened again', async t => {
  const { config } = chromeSession(t, { page: musePage, dropTabAfter: 2 });
  const driver = new BrowserDriver(config);
  t.after(() => driver.close());
  await driver.start();
  assert.equal((await driver.status()).code, 'ready');
  const lost = await driver.status();
  assert.deepEqual([lost.code, lost.ready, lost.restart_required], ['browser_disconnected', false, true]);
  await driver.close();
  const quit = chromeSession(t, { page: musePage });
  const second = new BrowserDriver(quit.config);
  t.after(() => second.close());
  await second.start();
  quit.chrome.set({ page: musePage, running: false });
  const before = quit.chrome.asked().length;
  assert.equal((await second.status()).code, 'browser_disconnected');
  await second.close();
  assert.equal(quit.chrome.asked().length, before);
});

// Chrome stops a page it shows nowhere. Window 77 is its owner's and lies over the session's.
const OVER = [{ id: '77', tab: '1077', url: 'https://mail.example/inbox' }];
const moves = (chrome, from) => chrome.asked().slice(from).filter(row => ['front', 'activate', 'forward', 'open'].includes(row.op))
  .map(row => [row.op, row.window ?? row.app ?? null]);

test("a Chrome window that shows nowhere takes no job; for one it goes on top of Chrome's own and back after", async t => {
  const script = { page: musePage, front: 'com.apple.Terminal', hidden: 'covered' };
  const { chrome, config } = chromeSession(t, script, OVER);
  const driver = new BrowserDriver(config);
  t.after(() => driver.close());
  await driver.start();
  const mine = chrome.windows().find(row => row.id !== '77').id;
  assert.deepEqual(chrome.windows().map(row => row.id), ['77', mine]);
  const covered = await driver.status();
  assert.deepEqual([covered.code, covered.ready, covered.restart_required], ['browser_window_hidden', false, false]);
  // A look alone moves nothing. With a job waiting the window goes on top of Chrome's own: the
  // terminal stays the application in front, and nothing takes its keyboard.
  let from = chrome.asked().length;
  const seen = await driver.sight();
  assert.deepEqual([seen.code, seen.ready], ['ready', true]);
  assert.deepEqual(moves(chrome, from), [['front', mine]]);
  assert.equal(chrome.front(), 'com.apple.Terminal');
  // The turn is over (this one before anything was typed), and window 77 is on top again.
  chrome.set({ ...script, page: { ...musePage, pageFacts: { ...musePage.pageFacts, draft: true } } });
  from = chrome.asked().length;
  const turn = await driver.ask('job-seen', 'hello', 5);
  assert.deepEqual([turn.outcome, turn.code], ['failed', 'browser_draft_present']);
  assert.deepEqual(moves(chrome, from), [['front', '77']]);
  assert.deepEqual(chrome.windows().map(row => row.id), ['77', mine]);
  // So it is when no job came: the next look puts it back and says what it sees.
  chrome.set(script);
  await driver.sight();
  from = chrome.asked().length;
  assert.equal((await driver.status()).code, 'browser_window_hidden');
  assert.deepEqual(moves(chrome, from), [['front', '77']]);
  await driver.close();
});

test('with Chrome in front the window stays where it is, and a turn ends before anything is typed', async t => {
  const { chrome, config } = chromeSession(t, { page: musePage, hidden: 'covered' }, OVER);
  const driver = new BrowserDriver(config);
  t.after(() => driver.close());
  await driver.start();
  const from = chrome.asked().length;
  // On top of the window its owner works in, it would take what they type.
  assert.equal((await driver.sight()).code, 'browser_window_hidden');
  const turn = await driver.ask('job-unseen', 'hello', 5);
  assert.deepEqual([turn.outcome, turn.code, turn.output], ['failed', 'browser_window_hidden', null]);
  assert.deepEqual(chrome.asked().slice(from).filter(row => row.op !== 'evaluate' || row.fn !== 'pageFacts'), []);
  assert.equal(chrome.windows()[0].id, '77');
  await driver.close();
});

test('when its owner comes to Chrome, a window that was put on top goes back under theirs', async t => {
  const { chrome, config } = chromeSession(t, { page: musePage, front: 'com.apple.Terminal', hidden: 'covered' }, OVER);
  const driver = new BrowserDriver(config);
  t.after(() => driver.close());
  await driver.start();
  const mine = chrome.windows().find(row => row.id !== '77').id;
  assert.equal((await driver.sight()).code, 'ready');
  assert.equal(chrome.windows()[0].id, mine);
  fs.writeFileSync(path.join(chrome.folder, 'chrome.front'), 'com.google.Chrome');
  const from = chrome.asked().length;
  await driver.page.sight();
  assert.deepEqual(moves(chrome, from), [['front', '77']]);
  assert.equal((await driver.sight()).code, 'browser_window_hidden');
  assert.deepEqual(chrome.windows().map(row => row.id), ['77', mine]);
  await driver.close();
});

test('a window handed to its owner is not put back under another', async t => {
  const { chrome, config } = chromeSession(t, { page: musePage, front: 'com.apple.Terminal', hidden: 'covered' }, OVER);
  const driver = new BrowserDriver(config);
  t.after(() => driver.close());
  await driver.start();
  const mine = chrome.windows().find(row => row.id !== '77').id;
  assert.equal((await driver.sight()).code, 'ready');
  await driver.show('sign in here');
  const from = chrome.asked().length;
  // The looks that follow leave it where its owner now works in it.
  assert.equal((await driver.status()).code, 'ready');
  assert.equal((await driver.status()).code, 'ready');
  assert.deepEqual(moves(chrome, from), []);
  assert.equal(chrome.windows()[0].id, mine);
  await driver.close();
});

test('a turn whose time ran out in a window that shows nowhere says so, and one in sight does not', async t => {
  const page = { ...musePage, museSnapshot: { href: null, generating: false, approval: false, userCount: 0, agentCount: 0, lastUser: '',
    text: '', inputEmpty: true, watch: { armed: true, sawGeneration: false, ended: false } },
  startMuseWatch: { ok: true }, compose: { ok: true }, sendReady: true };
  const script = { page, front: 'com.apple.Terminal' };
  const { chrome, config } = chromeSession(t, script, OVER);
  const driver = new BrowserDriver(config);
  t.after(() => driver.close());
  await driver.start();
  const clicked = id => written(chrome.folder, () => chrome.asked().some(row => row.fn === 'sendReady' && row.arg.click));
  const plain = await driver.ask('job-plain', 'hello', 1);
  assert.deepEqual([plain.outcome, plain.code], ['uncertain', 'browser_turn_timeout']);
  // The message has gone when the page stops showing, wherever its window is put.
  fs.rmSync(path.join(chrome.folder, 'chrome.log'));
  const turn = driver.ask('job-hidden', 'hello again', 3);
  assert.equal(await clicked(), true);
  chrome.set({ ...script, hidden: true });
  const stopped = await turn;
  assert.deepEqual([stopped.outcome, stopped.code, stopped.output], ['uncertain', 'browser_window_hidden', null]);
  assert.equal(chrome.windows()[0].id, '77');
  await driver.close();
});

test('a prompt reaches the Chrome tab as data, in plain ASCII lines, whatever characters it carries', async t => {
  const { chrome, config } = chromeSession(t, { page: musePage });
  const driver = new BrowserDriver(config);
  t.after(() => driver.close());
  await driver.start();
  const prompt = 'a "double" \'single\' `tick` ${injected} */ // \u2028\u2029 \\ \n</script> 한글 😀 é ' +
    '"); tab(request).close(); ("';
  await driver.page.evaluate(compose, { provider: 'musemation', prompt });
  const seen = chrome.asked().filter(row => row.op === 'evaluate').at(-1);
  assert.deepEqual([seen.fn, seen.arg], ['compose', { provider: 'musemation', prompt }]);
  assert.equal(chrome.asked().some(row => ['close', 'input'].includes(row.op)), false);
  await driver.close();
});

test('the Chrome window goes with the session, even when the driver is killed outright', async t => {
  const { chrome, config } = chromeSession(t, { page: musePage });
  const driver = spawn(process.execPath, [fileURLToPath(new URL('../browser_driver.mjs', import.meta.url))],
    { stdio: ['pipe', 'pipe', 'ignore'] });
  t.after(() => driver.kill('SIGKILL'));
  const lines = readline.createInterface({ input: driver.stdout })[Symbol.asyncIterator]();
  const ask = async request => { driver.stdin.write(JSON.stringify(request) + '\n'); return JSON.parse((await lines.next()).value); };
  assert.deepEqual((await ask({ id: 1, op: 'start', provider: config.provider, receipts: config.receipts, url: config.url,
    chrome: config.chrome })).result, { started: true, provider: 'musemation' });
  assert.equal(chrome.windows().length, 1);
  assert.equal((await ask({ id: 2, op: 'status' })).result.code, 'ready');
  const gone = new Promise(resolve => driver.once('exit', resolve));
  // The detached helper records its exit after updating the window list.
  const closed = written(chrome.folder, () => chrome.exited() && chrome.windows().length === 0);
  driver.kill('SIGKILL');
  await gone;
  assert.equal(await closed, true);
  assert.equal(chrome.asked().at(-1).op, 'close');
});

test("Muse's label for screen readers is not read as part of a message", () => {
  const bubble = (kind, label, text) => ({ className: 'hatch-chat-groupable-bubble ' + kind,
    innerText: (label ? label + '\n\n' : '') + text,
    querySelectorAll: selector => selector === '.sr-only' && label ? [{ innerText: label }] : [] });
  const bubbles = [bubble('bg-chat-user-bubble', '나:', '첫 줄\n둘째 줄'), bubble('bg-[var(--hatch-agent-bubble-bg)]', null, '나: 로 시작하는 답')];
  const state = inPage(vm.createContext({ location: { href: 'https://muse.ai/thread/t1' },
    document: { querySelectorAll: selector => selector.startsWith('div[class*="hatch-chat-groupable-bubble"]') ? bubbles : [] } }),
  museSnapshot, null);
  assert.deepEqual([state.userCount, state.lastUser, state.agentCount, state.text], [1, '첫 줄\n둘째 줄', 1, '나: 로 시작하는 답']);
});

test('a Duet check asks the organization that showed the channel last time and searches again when it stops', async () => {
  const asked = []; let home = 'fixture-org', signedOut = false;
  const owner = { role: 'owner', account_id: 'owner' };
  const context = pageContext(async (url, options) => {
    asked.push(url === '/api/organizations' ? 'organizations' : url.includes('/timeline?') ? 'timeline' : 'channel');
    if (signedOut) return new Response('', { status: 401 });
    if (url === '/api/organizations') return Response.json([{ uuid: 'first-org' }, { uuid: 'fixture-org' }]);
    if (url.includes('/timeline?')) return Response.json({ data: [] });
    if (options.headers['x-organization-uuid'] !== home) return Response.json({ error: 'not found' }, { status: 404 });
    return Response.json({ channel: { id: 'chan_12345678', membership: owner, visibility: 'private',
      members: [owner], guests: [], agent_id: 'assistant' } });
  });
  const read = () => inPage(context, duetSnapshot, { channel: 'chan_12345678', readActivity: false });
  assert.equal((await read()).identity.organization, 'fixture-org');
  assert.deepEqual(asked.splice(0), ['organizations', 'channel', 'channel', 'timeline']);
  assert.equal((await read()).identity.organization, 'fixture-org');
  assert.deepEqual(asked.splice(0), ['channel', 'timeline']);
  home = 'first-org';
  assert.equal((await read()).identity.organization, 'first-org');
  assert.deepEqual(asked.splice(0), ['channel', 'organizations', 'channel', 'timeline']);
  signedOut = true;
  assert.equal((await read()).code, 'login_required');
  assert.deepEqual(asked.splice(0), ['channel']);
});

test('a refused Duet read is the provider slowing the page down, not a spent usage limit', async t => {
  for (const refused of ['organizations', 'channel', 'timeline']) {
    const asked = [];
    const owner = { role: 'owner', account_id: 'owner' };
    const context = pageContext(async url => {
      const kind = url === '/api/organizations' ? 'organizations' : url.includes('/timeline?') ? 'timeline' : 'channel';
      asked.push(kind);
      if (kind === refused) return new Response('slow down', { status: 429 });
      if (kind === 'organizations') return Response.json([{ uuid: 'fixture-org' }, { uuid: 'other-org' }]);
      if (kind === 'timeline') return Response.json({ data: [] });
      return Response.json({ channel: { id: 'chan_12345678', membership: owner, visibility: 'private',
        members: [owner], guests: [], agent_id: 'assistant' } });
    });
    const result = await inPage(context, duetSnapshot, { channel: 'chan_12345678', readActivity: false });
    assert.equal(result.code, 'browser_rate_limited', refused);
    // The first refusal ends the check. No other organization is tried against a provider that said to wait.
    assert.equal(asked.at(-1), refused);
    assert.equal(asked.filter(kind => kind === refused).length, 1);
  }
  const { driver, page } = fakeDriver(t, 'duetomation');
  page.activity = () => ({ code: 'browser_rate_limited' });
  const status = await driver.status();
  assert.deepEqual([status.code, status.ready], ['browser_rate_limited', false]);
  const turn = await driver.ask('job', 'fixture prompt', 2);
  assert.deepEqual([turn.outcome, turn.code, page.clicks], ['failed', 'browser_rate_limited', 0]);
  // The page's own limit notice is still the account's limit.
  page.activity = null;
  const evaluate = page.evaluate.bind(page);
  page.evaluate = async (fn, args) => {
    const value = await evaluate(fn, args);
    return fn.name === 'pageFacts' ? { ...value, quota: true } : value;
  };
  assert.equal((await driver.ask('other', 'fixture prompt', 2)).outcome, 'quota_exhausted');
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
      'const label=document.createElement("span");label.className="sr-only";label.textContent="You:";' +
      'const said=document.createElement("p");said.textContent=input.value;user.append(label,said);' +
      'document.body.append(user);input.value="";' +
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
