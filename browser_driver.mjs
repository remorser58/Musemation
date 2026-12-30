// Persistent browser transport for Duetomation and Musemation. Node >= 22.
// Only this fixed protocol reaches the private Chromium CDP pipes. No arbitrary
// evaluate command, cookie export, token replay or alternate provider is exposed.
//
// Duet's observed page/channel contract was researched from agent-tincan:
// Copyright (c) 2026 Matthew Charles Van Horn, MIT; extension/ops.js and send.js,
// commit bfb7e057218511a35aed34fdc66f030ca5d558f6.
// Muse selectors were researched from www222fff/muse2api (MIT, Copyright 2026
// www222fff), e316a463756422d078cd30e493306ed86247e3a9, and conmale289/muse2api
// (MIT, Copyright (c) 2026 MUSE2API Authors),
// 3da31f6a21155554ea63f4edff2026b22f3781e5. See THIRD_PARTY_NOTICES.md.
// This is a separately implemented bounded transport, not those projects' API.
import { execFileSync, spawn } from 'node:child_process';
import { createHash, randomUUID } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const FRAME = 1024 * 1024;
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const hash = value => createHash('sha256').update(value).digest('hex');
const fail = code => Object.assign(new Error(code), { code });
const bounded = (value, size) => typeof value === 'string' && value.isWellFormed() && Buffer.byteLength(value) <= size;
const codeOf = error => /^[a-z_]{1,80}$/.test(error?.code ?? '') ? error.code : 'browser_operation_failed';

const ASIDE_PROFILE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const CHROME_PROFILE = /^(?:Default|Profile [1-9][0-9]{0,3})$/;
// JSON for a line of its own, or for JavaScript source. JSON leaves U+2028 and U+2029 as they are,
// and a reader that works line by line breaks the text there.
const wire = value => JSON.stringify(value).replace(/\u2028/g, '\\u2028').replace(/\u2029/g, '\\u2029');
// The same in ASCII alone, for a reader that takes bytes as they come and could split a character.
const ascii = value => JSON.stringify(value).replace(/[\u007f-\uffff]/g, c => '\\u' + c.charCodeAt(0).toString(16).padStart(4, '0'));

const windows = process.platform === 'win32';
// A native executable or an interpreter and script. Never accept a drive-relative
// path on Windows, where isAbsolute alone also accepts a path like /command.
const absolute = file => typeof file === 'string' && path.isAbsolute(file) && path.parse(path.normalize(file)).root !== '\\';
const argv = tool => Array.isArray(tool) ? tool : [tool];
const executable = file => absolute(file) && !(windows && /\.(cmd|bat)$/i.test(file));
const validTool = tool => (!Array.isArray(tool) || tool.length === 2) && argv(tool).every(executable);
function launchTool(tool, args, options) {
  const [file, ...prefix] = argv(tool);
  return spawn(file, [...prefix, ...args], { ...options, windowsHide: true });
}

// Windows stat has no owner, access list or safe open-without-following-links flag.
// Read and write through host_os, including the data itself, so a second open cannot
// substitute a different file. Only a missing state file means there is no receipt.
function windowsState(operation, name, { limit, input } = {}) {
  const bridge = fileURLToPath(new URL('./browser_bridge.py', import.meta.url));
  try {
    return execFileSync(process.env.TWOAPI_PYTHON,
      ['-B', '-S', bridge, '--driver-state', operation, name, ...(limit ? [String(limit)] : [])],
      { input, encoding: 'utf8', stdio: ['pipe', 'pipe', 'ignore'], windowsHide: true, timeout: 5000 });
  } catch { throw fail(operation === 'directory' ? 'browser_directory_refused' : 'browser_state_refused'); }
}

export function canonicalConfig(raw) {
  if (!raw || !['duetomation', 'musemation'].includes(raw.provider)) throw fail('unknown_browser_provider');
  const duet = raw.provider === 'duetomation';
  let url;
  try { url = new URL(raw.url); } catch { throw fail('browser_url_refused'); }
  if (url.protocol !== 'https:' || url.hostname !== (duet ? 'claude.ai' : 'muse.ai') ||
      (url.port && url.port !== '443') || url.username || url.password || url.search || url.hash ||
      !(duet ? /^\/duet(?:\/chan_[A-Za-z0-9]{8,64})?\/?$/.test(url.pathname) : /^\/(?:thread\/new\/?)?$/.test(url.pathname))) {
    throw fail('browser_url_refused');
  }
  // An attached session sends through a browser profile its owner already signed in to: an Aside
  // Browser profile, or a Google Chrome profile on macOS. It has no Chromium and no profile
  // directory of its own, only the receipts.
  const aside = raw.aside ?? null, chrome = raw.chrome ?? null;
  if (aside && (typeof aside.profile !== 'string' || !ASIDE_PROFILE.test(aside.profile) ||
      !validTool(aside.command))) throw fail('browser_session_refused');
  if (chrome && (aside || typeof chrome.profile !== 'string' || !CHROME_PROFILE.test(chrome.profile) ||
      !validTool(chrome.command) || !validTool(chrome.opener))) throw fail('browser_session_refused');
  const attached = aside || chrome;
  const owned = attached ? ['receipts'] : ['profile', 'receipts'];
  if (!attached && !executable(raw.chromium)) throw fail('browser_path_refused');
  for (const name of owned) {
    if (!absolute(raw[name])) throw fail('browser_path_refused');
    if (windows) { windowsState('directory', raw[name]); continue; }
    const st = fs.lstatSync(raw[name]);
    if (!st.isDirectory() || st.isSymbolicLink() || st.uid !== process.getuid() || (st.mode & 0o077) ||
        fs.realpathSync(raw[name]) !== raw[name]) throw fail('browser_directory_refused');
  }
  const channel = duet ? url.pathname.split('/')[2] || null : null;
  if (attached) {
    return { provider: raw.provider, chromium: null, profile: null, receipts: raw.receipts, url: url.href,
      headless: false, channel, aside: aside && { profile: aside.profile, command: aside.command },
      chrome: chrome && { profile: chrome.profile, command: chrome.command, opener: chrome.opener } };
  }
  const marker = readPrivate(path.join(raw.profile, 'bridge-profile.json'), 256);
  if (marker?.provider !== raw.provider || marker?.format !== 1 || marker?.purpose !== 'dedicated-2api-browser') {
    throw fail('browser_profile_refused');
  }
  return { provider: raw.provider, chromium: raw.chromium, profile: raw.profile, receipts: raw.receipts,
    url: url.href, headless: raw.headless === true, channel };
}

function readPrivate(filename, maximum = FRAME) {
  let fd;
  try {
    if (windows) return JSON.parse(windowsState('read', filename, { limit: maximum }));
    fd = fs.openSync(filename, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK);
    const st = fs.fstatSync(fd);
    if (!st.isFile() || st.uid !== process.getuid() || (st.mode & 0o077) || st.nlink !== 1 || st.size > maximum) {
      throw fail('browser_state_refused');
    }
    return JSON.parse(fs.readFileSync(fd, 'utf8'));
  } catch (error) {
    if (error.code === 'ENOENT') return null;
    throw fail('browser_state_refused');
  } finally { if (fd !== undefined) fs.closeSync(fd); }
}

function savePrivate(filename, value) {
  if (windows) {
    windowsState('save', filename, { input: JSON.stringify(value) });
    return;
  }
  const temp = filename + '.' + randomUUID() + '.tmp';
  let fd;
  try {
    fd = fs.openSync(temp, fs.constants.O_CREAT | fs.constants.O_EXCL | fs.constants.O_WRONLY | fs.constants.O_NOFOLLOW, 0o600);
    fs.writeFileSync(fd, JSON.stringify(value));
    fs.fsyncSync(fd);
    fs.closeSync(fd); fd = undefined;
    fs.renameSync(temp, filename);
    const directory = fs.openSync(path.dirname(filename), fs.constants.O_RDONLY);
    try { fs.fsyncSync(directory); } finally { fs.closeSync(directory); }
  } finally {
    if (fd !== undefined) fs.closeSync(fd);
    try { fs.unlinkSync(temp); } catch (error) { if (error.code !== 'ENOENT') throw error; }
  }
}

export class Receipts {
  constructor(folder, provider) { this.folder = folder; this.provider = provider; }
  filename(id) { return path.join(this.folder, hash(id) + '.json'); }
  get(id, prompt) {
    const record = readPrivate(this.filename(id));
    if (record === null) return null;
    if (record.version !== 1 || record.provider !== this.provider || record.job_id !== id ||
        record.prompt_sha256 !== hash(prompt) || !['click_started', 'acknowledged', 'completed'].includes(record.phase)) {
      throw fail('browser_receipt_conflict');
    }
    if (record.phase === 'completed' && (!bounded(record.output, 65536) || !record.output.trim() || record.output.includes('\0'))) {
      throw fail('browser_state_refused');
    }
    return record;
  }
  drop(id) { fs.rmSync(this.filename(id), { force: true }); }
  save(id, prompt, phase, output = null) {
    savePrivate(this.filename(id), { version: 1, provider: this.provider, job_id: id,
      prompt_sha256: hash(prompt), phase, output, at: new Date().toISOString() });
  }
  identity(value) {
    const digest = hash(JSON.stringify(value));
    const filename = path.join(this.folder, 'account-identity.json');
    const saved = readPrivate(filename, 512);
    if (saved !== null && (saved.version !== 1 || saved.provider !== this.provider || saved.sha256 !== digest)) {
      throw fail('browser_account_changed');
    }
    if (saved === null) savePrivate(filename, { version: 1, provider: this.provider, sha256: digest });
    return digest;
  }
}

export class CdpPipe {
  constructor(child) {
    this.child = child; this.sequence = 0; this.pending = new Map(); this.buffer = ''; this.dead = false;
    child.stdio[4].setEncoding('utf8');
    child.stdio[4].on('data', chunk => {
      this.buffer += chunk;
      if (Buffer.byteLength(this.buffer) > 4 * FRAME) return this.disconnect();
      for (let end; (end = this.buffer.indexOf('\0')) !== -1;) {
        const packet = this.buffer.slice(0, end); this.buffer = this.buffer.slice(end + 1);
        let data;
        try { data = JSON.parse(packet); } catch { this.disconnect(); return; }
        const waiting = this.pending.get(data.id);
        if (waiting) {
          this.pending.delete(data.id); clearTimeout(waiting.timer);
          if (data.error) waiting.reject(fail('browser_protocol_error'));
          else waiting.resolve(data.result || {});
        }
      }
    });
    child.once('error', () => this.disconnect());
    child.once('exit', () => this.disconnect());
    child.stdio[3].once('error', () => this.disconnect());
    child.stdio[4].once('error', () => this.disconnect());
    child.stdio[4].once('end', () => this.disconnect());
  }
  static launch(config, fixtureArgs = []) {
    // fixtureArgs is only used by imported offline tests. The stdin protocol
    // never accepts browser flags, a debug address, scripts or a target ID.
    // Chromium stops the page of a window that another covers whole, and a turn there neither
    // sends nor ends. The three switches after the first row ask it to keep such a page going.
    const args = ['--remote-debugging-pipe', '--user-data-dir=' + config.profile, '--no-first-run',
      '--no-default-browser-check', '--disable-dev-shm-usage', '--disable-background-networking',
      '--disable-backgrounding-occluded-windows', '--disable-renderer-backgrounding', '--disable-background-timer-throttling',
      ...(config.headless ? ['--headless=new'] : []), ...fixtureArgs, 'about:blank'];
    return new CdpPipe(spawn(config.chromium, args, { stdio: ['ignore', 'ignore', 'ignore', 'pipe', 'pipe'] }));
  }
  call(method, params = {}, sessionId = undefined, ms = 15000) {
    if (this.dead) return Promise.reject(fail('browser_disconnected'));
    const id = ++this.sequence;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => { this.pending.delete(id); reject(fail('browser_protocol_timeout')); }, ms);
      this.pending.set(id, { resolve, reject, timer });
      this.child.stdio[3].write(JSON.stringify({ id, method, params, ...(sessionId ? { sessionId } : {}) }) + '\0', error => {
        if (error) this.disconnect();
      });
    });
  }
  disconnect() {
    if (this.dead) return;
    this.dead = true;
    for (const p of this.pending.values()) { clearTimeout(p.timer); p.reject(fail('browser_disconnected')); }
    this.pending.clear();
    // A browser helper can outlive its parent. Release our owned pipe ends
    // even then; an inherited descriptor must not keep the driver alive.
    this.child.stdio[3].destroy();
    this.child.stdio[4].destroy();
  }
  async close() {
    try { if (!this.dead) await this.call('Browser.close', {}, undefined, 1000); } catch {}
    this.disconnect();
    const child = this.child;
    const exited = () => child.exitCode !== null || child.signalCode !== null;
    const waitExit = ms => new Promise(resolve => {
      if (exited()) return resolve(true);
      const done = () => { clearTimeout(timer); child.removeListener('exit', done); resolve(exited()); };
      const timer = setTimeout(done, ms);
      child.once('exit', done);
    });
    // Browser.close acknowledges the request before profile/helper shutdown
    // finishes. Let that orderly exit complete before escalating to signals.
    if (!(await waitExit(1000))) {
      child.kill('SIGTERM');
      if (!(await waitExit(500))) {
        child.kill('SIGKILL');
        if (!(await waitExit(500))) throw fail('browser_shutdown_incomplete');
      }
    }
  }
}

export class Page {
  constructor(pipe, session, target) { this.pipe = pipe; this.session = session; this.target = target; }
  static async create(pipe) {
    const { targetId } = await pipe.call('Target.createTarget', { url: 'about:blank' });
    const { sessionId } = await pipe.call('Target.attachToTarget', { targetId, flatten: true });
    await pipe.call('Page.enable', {}, sessionId);
    await pipe.call('Runtime.enable', {}, sessionId);
    return new Page(pipe, sessionId, targetId);
  }
  async evaluate(fn, arg = null, ms = 15000) {
    const result = await this.pipe.call('Runtime.evaluate', { expression: '(' + fn.toString() + ')(' + JSON.stringify(arg) + ')',
      awaitPromise: true, returnByValue: true, userGesture: false }, this.session, ms);
    if (result.exceptionDetails || result.result?.subtype === 'error') throw fail('browser_page_changed');
    return result.result?.value;
  }
  async navigate(url, timeout = 20000) {
    const until = Date.now() + timeout;
    const remaining = () => {
      const ms = until - Date.now();
      if (ms <= 0) throw fail('browser_navigation_timeout');
      return ms;
    };
    const previous = await this.pipe.call('Page.getFrameTree', {}, this.session, remaining());
    const oldLoader = previous.frameTree?.frame?.loaderId;
    const response = await this.pipe.call('Page.navigate', { url }, this.session, remaining());
    if (response.errorText) throw fail('browser_navigation_failed');
    while (Date.now() < until) {
      try {
        const tree = await this.pipe.call('Page.getFrameTree', {}, this.session, remaining());
        const loader = tree.frameTree?.frame?.loaderId;
        // Auth/application redirects can commit a different loader before the
        // first poll. Require a fresh document, not the obsolete original ID.
        const committed = !response.loaderId || loader === response.loaderId ||
          (typeof oldLoader === 'string' && typeof loader === 'string' && loader !== oldLoader);
        if (committed && await this.evaluate(() => document.readyState === 'complete', null, remaining())) {
          remaining(); return;
        }
      } catch (error) {
        if (error.code === 'browser_disconnected' || error.code === 'browser_navigation_timeout') throw error;
      }
      await sleep(Math.min(100, remaining()));
    }
    throw fail('browser_navigation_timeout');
  }
}

// A helper process that answers each JSON line it is given with one JSON line of the same id.
// `input` is where the lines go, when that is not the input of the process that was started.
class LineLink {
  constructor(child, input = child.stdin) {
    this.child = child; this.input = input; this.sequence = 0; this.pending = new Map(); this.buffer = ''; this.dead = false; this.ended = false;
    child.stdout.setEncoding('utf8');
    child.stdout.on('data', chunk => {
      this.buffer += chunk;
      if (Buffer.byteLength(this.buffer) > 4 * FRAME) return this.disconnect();
      for (let end; (end = this.buffer.indexOf('\n')) !== -1;) {
        const line = this.buffer.slice(0, end); this.buffer = this.buffer.slice(end + 1);
        let data;
        try { data = JSON.parse(line); } catch { continue; }
        const waiting = this.pending.get(data?.id);
        if (!waiting) continue;
        this.pending.delete(data.id); clearTimeout(waiting.timer);
        waiting.resolve(data);
      }
    });
    // The far end of the pipes may outlive the process that was started here, so the end of the
    // output, not the exit of that process, is the end of the link.
    child.once('error', () => { this.ended = true; this.disconnect(); });
    input.on('error', () => this.disconnect());
    child.stdout.once('end', () => { this.ended = true; this.disconnect(); });
  }
  // Sends the line `message` makes of a fresh id and gives the line that answers it.
  send(message, ms) {
    if (this.dead) return Promise.reject(fail('browser_disconnected'));
    const id = ++this.sequence;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => { this.pending.delete(id); reject(fail('browser_protocol_timeout')); }, ms);
      this.pending.set(id, { resolve, reject, timer });
      this.input.write(message(id) + '\n', error => {
        if (error) this.disconnect();
      });
    });
  }
  disconnect() {
    if (this.dead && this.pending.size === 0) return;
    this.dead = true;
    for (const p of this.pending.values()) { clearTimeout(p.timer); p.reject(fail('browser_disconnected')); }
    this.pending.clear();
  }
  // Ends the helper's input and waits, for `ms`, until its output ends. A helper that stays is stopped.
  async leave(ms = 1000) {
    this.disconnect();
    const child = this.child;
    const waitEnd = wait => new Promise(resolve => {
      if (this.ended) return resolve(true);
      const done = () => { clearTimeout(timer); child.stdout.removeListener('end', done); resolve(this.ended); };
      const timer = setTimeout(done, wait);
      child.stdout.once('end', done);
    });
    this.input.destroy();
    if (!(await waitEnd(ms))) {
      child.kill('SIGTERM');
      if (!(await waitEnd(500))) { child.kill('SIGKILL'); await waitEnd(500); }
    }
    child.stdout.destroy();
  }
}

// Stands between the driver and `aside mcp` and outlives the driver. Aside stops at the first
// signal and leaves its tab open when it goes, so a stop that reaches every process of the
// product at once would leave the tab in its owner's browser. This process is therefore started
// outside the product's process tree. When its input ends, however the driver went, it has Aside
// close the session's tab and only then lets Aside go. It ends within seconds of that.
function asideRelay(profile, title, ...command) {
  for (const signal of ['SIGTERM', 'SIGINT', 'SIGHUP']) process.on(signal, () => {});
  const aside = launchTool(command, ['mcp', '--profile', profile], { stdio: ['pipe', 'pipe', 'ignore'] });
  const leave = () => process.exit(0);
  let closing = false, tail = '';
  aside.once('error', leave);
  aside.stdin.on('error', () => {});
  process.stdout.on('error', () => {});  // the driver is gone and nobody reads the answers
  aside.stdout.setEncoding('utf8');
  aside.stdout.on('data', chunk => {
    if (!closing) return void process.stdout.write(chunk);
    tail += chunk;
    for (let end; (end = tail.indexOf('\n')) !== -1;) {
      const line = tail.slice(0, end); tail = tail.slice(end + 1);
      try { if (JSON.parse(line).id === '2api-close') aside.stdin.end(); } catch {}
    }
  });
  aside.stdout.once('end', leave);
  process.stdin.on('data', chunk => { aside.stdin.write(chunk); });
  const close = () => {
    if (closing) return;
    closing = true;
    aside.stdin.write(wire({ jsonrpc: '2.0', id: '2api-close', method: 'tools/call', params: { name: 'repl', arguments: {
      code: 'if (typeof twoapiTab !== "undefined") await closeTab(twoapiTab);', agent: 'other', title } } }) + '\n');
    // An Aside that does not answer is let go all the same.
    setTimeout(() => aside.stdin.end(), 5000);
    setTimeout(() => { aside.kill('SIGKILL'); leave(); }, 8000);
  };
  // The driver's end of the pipe is gone, whether it was closed or broke.
  process.stdin.once('end', close);
  process.stdin.once('error', close);
}

// An Aside Browser profile its owner already signed in to, reached through Aside's own MCP
// server. The driver opens one tab there, which Aside keeps out of its owner's tab strip, and
// runs the same fixed page functions in it. It takes nothing from any other tab and no cookie or
// saved password. The tab is closed when the session ends.
export class AsideLink extends LineLink {
  constructor(child, title) { super(child, child.stdio[3]); this.title = title; }
  static async open(config) {
    const title = config.provider === 'duetomation' ? 'Duet2api' : 'Muse2api';
    // The bridge supplies the OS launcher separately from the protocol. The relay keeps
    // a pipe on fd 3 because Node closes a launcher's stdin when the launcher exits.
    const [launcher, ...prefix] = JSON.parse(process.env.TWOAPI_DETACH);
    const link = new AsideLink(spawn(launcher, [...prefix, process.execPath, fileURLToPath(import.meta.url),
      '--aside-relay', config.aside.profile, title, ...argv(config.aside.command)],
    { stdio: ['ignore', 'pipe', 'ignore', 'pipe'], detached: true, windowsHide: true }), title);
    try {
      await link.call('initialize', { protocolVersion: '2025-06-18', capabilities: {},
        clientInfo: { name: '2api-browser', version: '1' } }, 15000);
      link.input.write(JSON.stringify({ jsonrpc: '2.0', method: 'notifications/initialized' }) + '\n');
    } catch { await link.close(); throw fail('aside_unavailable'); }
    return link;
  }
  async call(method, params, ms) {
    const data = await this.send(id => wire({ jsonrpc: '2.0', id, method, params }), ms);
    if (data.error) throw fail('aside_protocol_error');
    return data.result || {};
  }
  // One call of Aside's REPL. The answer is the line that starts with a mark only this call
  // knows, so no page text can pose as it. Without that line the printed text is the error.
  async exec(code, ms) {
    const mark = '2api:' + randomUUID() + ':';
    const result = await this.call('tools/call', { name: 'repl',
      arguments: { code: code(JSON.stringify(mark)), agent: 'other', title: this.title } }, ms + 3000);
    const text = (Array.isArray(result.content) ? result.content : [])
      .map(part => part?.type === 'text' && typeof part.text === 'string' ? part.text : '').join('\n');
    const line = text.split('\n').find(item => item.startsWith(mark));
    return line === undefined ? { error: text.slice(0, 400) } : { answer: line.slice(mark.length) };
  }
  // Runs statements that end in `return` and gives { ok, value }. A throw there is { ok: false }.
  async run(body, ms = 15000) {
    const { answer } = await this.exec(mark => 'try { const value = await (async () => { ' + body + ' })(); ' +
      'console.log(' + mark + ' + JSON.stringify({ ok: true, value: value ?? null })); } ' +
      'catch (error) { console.log(' + mark + ' + JSON.stringify({ ok: false })); }', ms);
    try { return JSON.parse(answer); } catch { return { ok: false }; }
  }
  // The relay closes the tab when this end of its input goes, and then ends itself.
  async close() { await this.leave(7000); }
}

// The same two operations as Page, carried out in the attached profile's tab.
export class AsidePage {
  constructor(link) { this.link = link; }
  static async create(link, url) {
    // A top-level declaration: Aside keeps it for the later calls of this session.
    const opened = await link.exec(mark => 'const twoapiTab = await openTab(' + wire(url) + '); ' +
      'console.log(' + mark + ' + twoapiTab.targetId);', 30000);
    if (opened.answer === undefined) throw fail(/not connected/i.test(opened.error) ? 'aside_profile_disconnected' : 'aside_tab_unavailable');
    return new AsidePage(link);
  }
  // A tab its owner closed cannot come back: the bridge must start a new session.
  async lost() {
    const seen = await this.link.run('return (await listBrowserTabs()).some(tab => tab.targetId === twoapiTab.targetId);', 5000);
    if (!seen.ok || seen.value !== true) this.link.disconnect();
    return this.link.dead;
  }
  async evaluate(fn, arg = null, ms = 15000) {
    const answer = await this.link.run('return await twoapiTab.evaluate(' + fn.toString() + ', ' + wire(arg) + ');', ms);
    if (answer.ok) return answer.value;
    throw fail(await this.lost() ? 'browser_disconnected' : 'browser_page_changed');
  }
  async navigate(url, timeout = 20000) {
    const until = Date.now() + timeout;
    const moved = await this.link.run('await twoapiTab.goto(' + wire(url) + ', { timeout: ' + timeout + ' }); return true;', timeout);
    if (!moved.ok) throw fail(await this.lost() ? 'browser_disconnected' : 'browser_navigation_failed');
    while (Date.now() < until) {
      try {
        if (await this.evaluate(() => document.readyState === 'complete', null, Math.max(1000, until - Date.now()))) return;
      } catch (error) { if (error.code === 'browser_disconnected') throw error; }
      await sleep(100);
    }
    throw fail('browser_navigation_timeout');
  }
  // Aside shows a session's tab to its owner only when the tab is handed over, with a note of why.
  async show(reason) {
    await this.link.run('if (typeof handOff === "function") await handOff(twoapiTab, { reason: ' + wire(reason) + ' }); ' +
      'else await twoapiTab.bringToFront(); return true;', 10000);
  }
}

// What the driver has osascript run to reach Google Chrome on macOS: one JSON line in, one out,
// ASCII only. It works the one tab of the session. To find that tab it looks at the address of
// windows that opened after the session asked for its own, and at no other tab's.
function chromeHelper() {
  const chrome = Application('com.google.Chrome');
  const input = $.NSFileHandle.fileHandleWithStandardInput, output = $.NSFileHandle.fileHandleWithStandardOutput;
  const tab = request => chrome.windows.byId(request.window).tabs.byId(request.tab);
  const gone = () => Object.assign(new Error('gone'), { errorNumber: -1728 });
  // The application its owner is working in, by bundle ID. Asking takes no permission. The run
  // loop keeps that answer current, and nothing else in this program ever runs it.
  const working = () => {
    try {
      $.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(0.01));
      return $.NSWorkspace.sharedWorkspace.frontmostApplication.bundleIdentifier.js;
    } catch { return null; }
  };
  let owned = null;
  // Chrome's windows, the front one first, in one question: no window that closes meanwhile can fail it.
  const order = () => chrome.windows.id().map(String);
  // Puts a window on top of Chrome's own, unless it is in the Dock.
  const top = id => { try { const window = chrome.windows.byId(id); if (!window.minimized()) window.index = 1; } catch {} };
  const act = request => {
    // The windows that are open before the session asks for its own, the front one first.
    if (request.op === 'windows') return { ids: chrome.running() ? order() : [], app: working() };
    if (request.op === 'find') {
      if (!chrome.running()) return {};
      for (const window of chrome.windows()) {
        if (request.before.includes(String(window.id()))) continue;
        const tabs = window.tabs();
        if (tabs.length === 1 && String(tabs[0].url()).endsWith(request.marker)) return owned = { window: window.id(), tab: tabs[0].id() };
      }
      return {};
    }
    if (request.op === 'activate') {
      const apps = $.NSRunningApplication.runningApplicationsWithBundleIdentifier(request.app);
      if (Number(apps.count) > 0) apps.objectAtIndex(0).activateWithOptions(2);
      return {};
    }
    // An event to a Chrome that has quit would start it again.
    if (!chrome.running()) throw gone();
    if (request.op === 'run') return { value: tab(request).execute({ javascript: request.source }) ?? null };
    if (request.op === 'state') return { loading: tab(request).loading() === true };
    if (request.op === 'front') return { window: order()[0] ?? null, app: working() };
    if (request.op === 'raise') { top(request.window); return {}; }
    if (request.op === 'sight') {
      // Chrome stops a page it shows nowhere. With another application in front, the session's
      // window goes on top of Chrome's own, which takes nothing from that application. With
      // Chrome in front it would take the keyboard: it stays, and one that was put on top goes
      // back under the window it was put over.
      const mine = String(request.window), first = order()[0] ?? null;
      const front = working(), away = typeof front === 'string' && front !== 'com.google.Chrome';
      if (first === mine) {
        if (away || request.under == null) return {};
        top(request.under);
        return { under: null };
      }
      if (!request.unseen || !away || chrome.windows.byId(request.window).minimized()) return { under: null };
      chrome.windows.byId(request.window).index = 1;
      return { moved: true, under: first };
    }
    // The window the session's was put over is on top again, unless its owner changed the order since.
    if (request.op === 'settle') { if (order()[0] === String(request.window)) top(request.under); return {}; }
    if (request.op === 'own') owned = { window: request.window, tab: request.tab };
    else if (request.op === 'goto') tab(request).url = request.url;
    else if (request.op === 'show') { chrome.windows.byId(request.window).index = 1; chrome.activate(); }
    return {};
  };
  // -1728, -1719: the tab or its window is gone. -1743: macOS does not let this program control
  // Chrome. 12, 13: Chrome's own refusals to run a script, by the profile's setting or by policy.
  const codes = { '-1728': 'gone', '-1719': 'gone', '-1743': 'chrome_automation_denied',
    12: 'chrome_scripting_off', 13: 'chrome_scripting_blocked' };
  let buffer = '';
  for (;;) {
    const data = input.availableData;
    // The length arrives as text, and "0" is truthy. The end of the input is the end of the
    // session, however the driver went, and the tab goes with it.
    if (Number(data.length) === 0) {
      try { if (owned && chrome.running()) tab(owned).close(); } catch {}
      return;
    }
    buffer += $.NSString.alloc.initWithDataEncoding(data, $.NSASCIIStringEncoding).js;
    for (let end; (end = buffer.indexOf('\n')) !== -1;) {
      const line = buffer.slice(0, end); buffer = buffer.slice(end + 1);
      let request, answer;
      try { request = JSON.parse(line); } catch { continue; }
      try { answer = { id: request.id, result: act(request) }; }
      catch (error) { answer = { id: request.id, error: codes[error.errorNumber] || 'chrome_request_failed' }; }
      const text = JSON.stringify(answer).replace(/[\u007f-\uffff]/g, c => '\\u' + c.charCodeAt(0).toString(16).padStart(4, '0'));
      output.writeData($(text + '\n').dataUsingEncoding($.NSASCIIStringEncoding));
    }
  }
}

// Chrome gives a script's value at once and runs it in a world of its own, which the page's own
// scripts cannot read. A promise is kept there under a name only this call knows and asked for again.
export function chromeCall(fn, arg, slot) {
  let out;
  try { out = fn(arg); } catch { return JSON.stringify({ ok: false }); }
  if (!out || typeof out.then !== 'function') return JSON.stringify({ ok: true, value: out ?? null });
  const calls = globalThis.__private2apiCalls ||= {};
  calls[slot] = null;
  out.then(value => { calls[slot] = { ok: true, value: value ?? null }; }, () => { calls[slot] = { ok: false }; });
  return JSON.stringify({ pending: true });
}
export function chromePoll(slot) {
  const calls = globalThis.__private2apiCalls;
  if (!calls || !(slot in calls)) return JSON.stringify({ ok: false });
  if (!calls[slot]) return JSON.stringify({ pending: true });
  const done = calls[slot];
  delete calls[slot];
  return JSON.stringify(done);
}

// A Google Chrome profile its owner already signed in to, on macOS. The driver has Chrome open
// one window of its own in that profile and runs the same fixed page functions in its tab through
// Apple Events, which the owner allows per profile (View > Developer > Allow JavaScript from
// Apple Events). It takes nothing from any other tab and no cookie or saved password.
export class ChromeLink {
  // How long a helper may take over one step before its answer counts as lost. It is far more
  // than a step takes, and never the time a caller has left: a healthy helper is not replaced.
  constructor(config) { this.config = config; this.dead = false; this.owned = null; this.patience = 5000; this.helper = this.start(); }
  static open(config) { return new ChromeLink(config); }
  // The helper closes the session's tab when its input ends, so it has to outlast the driver: it
  // stands outside the group a stop is sent to, and does not take the signals of a stop itself.
  start() {
    const command = argv(this.config.chrome.command);
    const helper = process.platform === 'darwin' ?
      ['/bin/sh', '-c', 'trap "" TERM HUP INT; exec "$0" "$@"', ...command] : command;
    return new LineLink(launchTool(helper, ['-l', 'JavaScript', '-e',
      'ObjC.import("Foundation");\nObjC.import("AppKit");\nfunction run() { (' + chromeHelper.toString() + ')(); }'],
    { stdio: ['pipe', 'pipe', 'ignore'], detached: true }));
  }
  async call(op, args) {
    if (this.dead) throw fail('browser_disconnected');
    let answer;
    try { answer = await this.helper.send(id => ascii({ id, op, ...args }), this.patience); }
    catch (error) {
      if (error.code !== 'browser_protocol_timeout') { this.dead = true; throw error; }
      // Chrome drops the answer of a script whose document is replaced under it, and the helper
      // then waits for that answer for minutes. Another helper takes over the same tab. The
      // script may have run, so it is not sent again: its page changed.
      this.helper.disconnect(); this.helper.child.kill('SIGKILL');
      this.helper = this.start();
      if (this.owned) {
        try { await this.helper.send(id => ascii({ id, op: 'own', ...this.owned }), this.patience); }
        catch { this.dead = true; throw fail('browser_disconnected'); }
      }
      throw fail('browser_page_changed');
    }
    if (answer.error === 'gone') {
      // A tab its owner closed cannot come back: the bridge must start a new session.
      this.dead = true;
      throw fail('browser_disconnected');
    }
    if (answer.error) throw fail(answer.error);
    if (op === 'find' && answer.result?.window != null) this.owned = answer.result;
    return answer.result || {};
  }
  async close() { this.dead = true; await this.helper.leave(); }
}

// The same two operations as Page, carried out in the attached profile's tab.
export class ChromePage {
  constructor(link, where) { this.link = link; this.where = where; this.under = null; }
  static async create(link, config, wait = 20000) {
    // LaunchServices hands the request to the Chrome that runs already, or starts it, so Chrome is
    // never a child of this process. The marked page tells the new window from the owner's own.
    const marker = '2api-' + randomUUID();
    const before = await link.call('windows', {});
    const opened = await new Promise(resolve => {
      const opener = launchTool(config.chrome.opener, ['-n', '-g', '-b', 'com.google.Chrome', '--args',
        '--profile-directory=' + config.chrome.profile, '--new-window', 'data:text/plain,' + marker], { stdio: 'ignore' });
      opener.once('error', () => resolve(false));
      opener.once('exit', code => resolve(code === 0));
    });
    if (!opened) throw fail('chrome_window_unavailable');
    let found = {};
    for (const until = Date.now() + wait; ;) {
      try { found = await link.call('find', { marker, before: before.ids }); }
      catch (error) { if (!['chrome_request_failed', 'browser_page_changed'].includes(error.code)) throw error; }  // Chrome may still be starting
      if (found.window != null) break;
      if (Date.now() >= until) throw fail('chrome_window_unavailable');
      await sleep(150);
    }
    const page = new ChromePage(link, { window: found.window, tab: found.tab });
    await page.giveBack(before, config.chrome.opener);
    // With scripts off the window stays, and status says so until the owner turns them on.
    try { await page.navigate(config.url); }
    catch (error) { if (error.code !== 'chrome_scripting_off') throw error; }
    return page;
  }
  // Chrome brings a new window, and itself, to the front, and what its owner types would then go
  // there. Once that has happened the front goes back: to the Chrome window that had it, and to
  // the application its owner was working in.
  async giveBack(before, opener) {
    const chrome = 'com.google.Chrome', mine = String(this.where.window);
    const front = () => this.link.call('front', {});
    for (const until = Date.now() + 2000; String((await front()).window) !== mine && Date.now() < until;) await sleep(40);
    if (before.ids.length) await this.link.call('raise', { window: before.ids[0] });
    if (typeof before.app !== 'string' || !/^[A-Za-z0-9.-]{1,155}$/.test(before.app) || before.app === chrome) return;
    if ((await front()).app !== chrome) return;
    await this.link.call('activate', { app: before.app });
    for (const until = Date.now() + 500; Date.now() < until; await sleep(40)) if ((await front()).app === before.app) return;
    // The system may bring an application forward where another program may not.
    await new Promise(resolve => {
      const again = launchTool(opener, ['-b', before.app], { stdio: 'ignore' });
      again.once('error', resolve); again.once('exit', resolve);
    });
  }
  async evaluate(fn, arg = null, ms = 15000) {
    const until = Date.now() + ms, slot = randomUUID();
    const read = async source => {
      const { value } = await this.link.call('run', { ...this.where, source });
      try { return JSON.parse(value); } catch { throw fail('browser_page_changed'); }
    };
    let answer = await read('(' + chromeCall.toString() + ')(' + fn.toString() + ', ' + ascii(arg) + ', ' + ascii(slot) + ')');
    while (answer?.pending) {
      if (Date.now() >= until) throw fail('browser_protocol_timeout');
      await sleep(20);
      answer = await read('(' + chromePoll.toString() + ')(' + ascii(slot) + ')');
    }
    if (answer?.ok) return answer.value;
    throw fail('browser_page_changed');
  }
  async navigate(url, timeout = 20000) {
    const until = Date.now() + timeout, leaving = randomUUID();
    // A script in the page makes the move: an address given to Chrome itself brings the window
    // to the front, over whatever its owner is doing. The document that is about to go carries a
    // mark, and a page without it is the new one.
    let moved = false;
    try {
      moved = await this.evaluate(({ mark, target }) => { globalThis.__private2apiLeaving = mark; location.replace(target); return true; },
        { mark: leaving, target: url }, 3000);
    } catch (error) { if (error.code === 'browser_disconnected') throw error; }
    // Where no script runs yet, Chrome is given the address, and the window comes forward.
    if (!moved) await this.link.call('goto', { ...this.where, url });
    while (Date.now() < until) {
      try {
        // No script while the tab loads: the answer of one that meets the new document is lost.
        if (!(await this.link.call('state', this.where)).loading &&
            await this.evaluate(mark => globalThis.__private2apiLeaving !== mark && location.protocol === 'https:' &&
              document.readyState === 'complete', leaving, 2000)) return;
      } catch (error) { if (!['browser_page_changed', 'browser_protocol_timeout'].includes(error.code)) throw error; }
      await sleep(100);
    }
    throw fail('browser_navigation_timeout');
  }
  // Handed to its owner, the window is theirs to place: nothing is put back over it.
  async show() { this.under = null; await this.link.call('show', this.where); }
  // Chrome stops a page it shows nowhere: one whose window is covered whole, is in the Dock or is
  // on another desktop. Such a page takes no message and ends no answer until it shows again.
  async unseen() { return await this.evaluate(() => document.visibilityState === 'hidden', null, 3000) === true; }
  // Sees to it that the page shows, where that takes nothing from its owner, and says whether it
  // does. `under` is the window this one was put over, which gets its place back.
  async sight() {
    const unseen = await this.unseen();
    if (!unseen && this.under == null) return true;
    const answer = await this.link.call('sight', { window: this.where.window, under: this.under, unseen });
    if ('under' in answer) this.under = answer.under;
    if (!unseen) return true;
    if (!answer.moved) return false;
    for (const until = Date.now() + 2000; Date.now() < until; await sleep(100)) if (!(await this.unseen())) return true;
    return false;
  }
  async settle() {
    const under = this.under;
    this.under = null;
    if (under != null) await this.link.call('settle', { window: this.where.window, under });
  }
}

// These fixed functions execute inside the owned page. Arguments are JSON data;
// no response, prompt, DOM text or model text is evaluated as host code.
export function pageFacts(provider) {
  const visible = node => node && !!(node.offsetWidth || node.offsetHeight || node.getClientRects().length);
  const first = selectors => selectors.flatMap(s => [...document.querySelectorAll(s)]).find(visible);
  const duet = provider === 'duetomation';
  const composer = first(duet ? ['textarea[aria-label^="#"][aria-label$=" 채널에 메시지를 입력하세요"]', 'textarea[placeholder^="Message #"]', 'textarea[aria-label^="Message"]', 'textarea[placeholder^="Message"]'] : ['textarea']);
  const login = !!first(['input[type="email"]', 'input[type="password"]', 'a[href="/login"]', '[data-testid="login-button"]']) ||
    (provider === 'musemation' && !!first(['input[autocomplete~="username"][inputmode="email"]']));
  // Cloudflare titles its check in the visitor's language. Its settings object has one name everywhere.
  const challenge = /just a moment|attention required|잠시만 기다리/i.test(document.title) ||
    (typeof globalThis._cf_chl_opt === 'object' && globalThis._cf_chl_opt !== null) ||
    !!first(['iframe[src*="challenges.cloudflare.com"]', 'iframe[src*="recaptcha"]']);
  const notices = [...document.querySelectorAll('[role="alert"]')].filter(visible)
    .filter(el => !el.closest('[class*="bubble"], [data-message-id]')).map(el => el.innerText || '').join('\n').slice(0, 1000);
  const hydration = document.querySelector('[data-hatch-shell-hydration-state]');
  return { href: location.href, login, challenge, composer: !!composer, draft: !!composer?.value,
    ready: document.readyState === 'complete' && !!composer && !composer.disabled &&
      (!hydration || hydration.getAttribute('data-hatch-shell-hydration-state') === 'hydrated'),
    quota: /out of credits|usage limit|limit reached|token limit/i.test(notices) };
}

export function museSnapshot(token = null) {
  const shown = node => node && !!(node.offsetWidth || node.offsetHeight || node.getClientRects().length);
  const all = [...document.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]')];
  const users = all.filter(el => /chat-user-bubble/.test(el.className));
  const agents = all.filter(el => /hatch-agent-bubble-bg/.test(el.className));
  const stop = [...document.querySelectorAll('[data-testid="hatch-composer-stop-button"], button[aria-label*="Stop" i], button[aria-label*="停止"]')].some(shown);
  const input = [...document.querySelectorAll('textarea')].find(shown);
  // A bubble opens with a label that only screen readers get ("You:"). It is not part of the message.
  const said = el => {
    let text = el.innerText || '';
    for (const label of el.querySelectorAll('.sr-only')) {
      const lead = label.innerText || '';
      if (lead && text.startsWith(lead)) text = text.slice(lead.length);
    }
    return text.trim();
  };
  return { href: location.href, userCount: users.length, lastUser: users.length ? said(users.at(-1)) : '',
    agentCount: agents.length, text: agents.map(said).filter(Boolean).join('\n\n'), generating: stop,
    approval: [...document.querySelectorAll('[data-testid="hatch-inline-approval-card"]')].some(shown),
    inputEmpty: !!input && !input.value,
    watch: token && globalThis.__private2apiWatch?.token === token ? {
      sawGeneration: globalThis.__private2apiWatch.sawGeneration,
      ended: globalThis.__private2apiWatch.ended,
      armed: globalThis.__private2apiWatch.armed } : null };
}

export function startMuseWatch({ token }) {
  const previous = globalThis.__private2apiWatch;
  previous?.stop?.();
  const state = { token, provider: 'musemation', armed: false, sawGeneration: false, ended: false, active: false };
  const sample = () => {
    const visible = el => el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
    const active = [...document.querySelectorAll('[data-testid="hatch-composer-stop-button"], button[aria-label*="Stop" i], button[aria-label*="停止"]')].some(visible);
    if (state.armed) {
      if (active) { state.sawGeneration = true; state.ended = false; }
      else if (state.active && state.sawGeneration) state.ended = true;
    }
    state.active = active;
  };
  const observer = new MutationObserver(sample);
  observer.observe(document.documentElement, { childList: true, subtree: true, attributes: true,
    attributeFilter: ['class', 'style', 'hidden', 'aria-label', 'data-testid'] });
  state.stop = () => observer.disconnect();
  globalThis.__private2apiWatch = state;
  sample();
  return { ok: !state.active };
}

export async function startDuetWatch({ token, channel, identity }) {
  globalThis.__private2apiWatch?.stop?.();
  const controller = new AbortController();
  const state = { token, provider: 'duetomation', armed: false, sawGeneration: false, ended: false,
    active: null, connected: false, closed: false, error: null };
  const roots = new Map();
  state.stop = () => controller.abort();
  globalThis.__private2apiWatch = state;
  let settle;
  const initial = new Promise(resolve => { settle = resolve; });
  const timer = setTimeout(() => { controller.abort(); settle(false); }, 5000);
  void (async () => {
    try {
      const response = await fetch('/v1/code/channels/' + channel + '/messages/stream?from=tail', {
        headers: { 'x-organization-uuid': identity.organization, 'anthropic-version': '2023-06-01', accept: 'text/event-stream' },
        credentials: 'include', cache: 'no-store', signal: controller.signal });
      if (!response.ok || !response.body || !response.headers.get('content-type')?.includes('event-stream')) throw new Error('stream');
      const reader = response.body.getReader(); const decoder = new TextDecoder(); let buffer = '';
      for (;;) {
        const { value, done } = await reader.read(); if (done) break;
        buffer += decoder.decode(value, { stream: true });
        if (buffer.length > 131072) throw new Error('frame');
        buffer = buffer.replace(/\r\n/g, '\n');
        for (let end; (end = buffer.indexOf('\n\n')) !== -1;) {
          const block = buffer.slice(0, end); buffer = buffer.slice(end + 2);
          if (block.match(/^event: ?(.*)$/m)?.[1] !== 'session_activity') continue;
          const raw = block.split('\n').filter(line => line.startsWith('data:')).map(line => line.slice(5).trimStart()).join('\n');
          let event; try { event = JSON.parse(raw); } catch { throw new Error('event'); }
          if (typeof event?.working !== 'boolean' || (event.thread_root_id != null && typeof event.thread_root_id !== 'string')) throw new Error('schema');
          if (roots.size >= 1024 && !roots.has(event.thread_root_id || '')) throw new Error('roots');
          roots.set(event.thread_root_id || '', event.working);
          const active = [...roots.values()].some(Boolean);
          if (state.armed) {
            if (active) { state.sawGeneration = true; state.ended = false; }
            else if (state.active && state.sawGeneration) state.ended = true;
          }
          state.active = active; state.connected = true;
          clearTimeout(timer); settle(true);
        }
      }
    } catch { state.error = 'browser_activity_disconnected'; }
    finally { state.closed = true; clearTimeout(timer); settle(false); }
  })();
  const ok = await initial;
  return { ok: ok && !state.active && !state.closed };
}

export function readDuetWatch(token) {
  const state = globalThis.__private2apiWatch;
  if (!state || state.token !== token || state.provider !== 'duetomation') return null;
  return { active: state.active, connected: state.connected, closed: state.closed, error: state.error,
    sawGeneration: state.sawGeneration, ended: state.ended, armed: state.armed };
}

export function stopWatch(token) {
  const state = globalThis.__private2apiWatch;
  if (state?.token === token) { state.stop?.(); delete globalThis.__private2apiWatch; }
}

export function compose({ provider, prompt }) {
  const shown = el => el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
  const selectors = provider === 'duetomation' ? ['textarea[aria-label^="#"][aria-label$=" 채널에 메시지를 입력하세요"]', 'textarea[placeholder^="Message #"]', 'textarea[aria-label^="Message"]', 'textarea[placeholder^="Message"]'] : ['textarea'];
  const input = selectors.flatMap(s => [...document.querySelectorAll(s)]).find(shown);
  if (!input || input.disabled) return { ok: false, code: 'browser_composer_missing' };
  if (input.value) return { ok: false, code: 'browser_draft_present' };
  input.focus();
  Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set.call(input, prompt);
  input.dispatchEvent(new Event('input', { bubbles: true }));
  input.dispatchEvent(new Event('change', { bubbles: true }));
  return { ok: input.value === prompt };
}

export function sendReady({ provider, prompt, click, token = null }) {
  const shown = el => el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
  const selectors = provider === 'duetomation' ? ['textarea[aria-label^="#"][aria-label$=" 채널에 메시지를 입력하세요"]', 'textarea[placeholder^="Message #"]', 'textarea[aria-label^="Message"]', 'textarea[placeholder^="Message"]'] : ['textarea'];
  const input = selectors.flatMap(s => [...document.querySelectorAll(s)]).find(shown);
  if (!input || input.value !== prompt || input.disabled) return false;
  const button = [...document.querySelectorAll('button,[role="button"]')].find(el => shown(el) &&
    (provider === 'duetomation' ? ['Send', '보내기'].includes(el.getAttribute('aria-label')) :
      /send|보내기|发送|發送|submit/i.test((el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('data-testid') || ''))));
  if (!button || button.disabled || button.getAttribute('aria-disabled') === 'true') return false;
  if (click) {
    const watch = globalThis.__private2apiWatch;
    if (!token || watch?.token !== token || watch.provider !== provider || watch.active !== false || watch.closed) return false;
    watch.armed = true; watch.sawGeneration = false; watch.ended = false;
    button.click();
  }
  return true;
}

export async function duetSnapshot({ channel, streamMs = 2500, readActivity = true, openActivity = true, quietMs = 60000 }) {
  const read = async (url, headers = {}) => {
    const controller = new AbortController(); const timer = setTimeout(() => controller.abort(), 4000);
    try {
      const r = await fetch(url, { headers, credentials: 'include', cache: 'no-store', signal: controller.signal });
      if (r.status === 401) return { error: 'login_required' };
      // A refused request slows this page down for now. It says nothing about the account's usage limit.
      if (r.status === 429) return { error: 'browser_rate_limited' };
      if (!r.ok || !r.headers.get('content-type')?.includes('json')) return { error: 'browser_channel_unavailable' };
      if (!r.body) return { error: 'browser_page_changed' };
      const reader = r.body.getReader(), decoder = new TextDecoder(); let text = '', size = 0;
      for (;;) {
        const { value, done } = await reader.read(); if (done) break;
        size += value.byteLength;
        if (size > 1024 * 1024) { await reader.cancel(); return { error: 'browser_page_changed' }; }
        text += decoder.decode(value, { stream: true });
      }
      text += decoder.decode();
      return JSON.parse(text);
    } catch { return { error: 'browser_read_failed' }; }
    finally { clearTimeout(timer); }
  };
  let record, headers, organization;
  const ask = async uuid => {
    const h = { 'x-organization-uuid': uuid, 'anthropic-version': '2023-06-01' };
    const value = await read('/v1/code/channels/' + channel, h);
    if (value.channel?.id === channel) { record = value.channel; headers = h; organization = uuid; }
    return value.error === 'login_required' || value.error === 'browser_rate_limited' ? value.error : null;
  };
  // The organization that showed this channel last time is asked first. Its channel record is
  // checked in full every time, so only the search for the organization is skipped.
  const known = globalThis.__private2apiOrganization;
  if (known?.channel === channel) { const stopped = await ask(known.uuid); if (stopped) return { code: stopped }; }
  if (!record) {
    delete globalThis.__private2apiOrganization;
    const organizations = await read('/api/organizations');
    if (!Array.isArray(organizations)) return { code: organizations.error || 'browser_page_changed' };
    if (!organizations.length) return { code: 'login_required' };
    for (const org of organizations.slice(0, 16)) {
      if (typeof org?.uuid !== 'string' || !/^[A-Za-z0-9-]{1,64}$/.test(org.uuid)) continue;
      const stopped = await ask(org.uuid);
      if (record) { globalThis.__private2apiOrganization = { channel, uuid: org.uuid }; break; }
      if (stopped) return { code: stopped };
    }
  }
  if (!record) return { code: 'browser_channel_unavailable' };
  if (record.membership?.role !== 'owner' || typeof record.membership.account_id !== 'string' || !record.membership.account_id ||
      record.visibility !== 'private' || record.archived_at || record.disabled_at || record.members_truncated === true ||
      !Array.isArray(record.members) || record.members.length > 1 ||
      record.members.some(m => m?.role !== 'owner' || m.account_id !== record.membership.account_id) ||
      !Array.isArray(record.guests) || record.guests.length ||
      typeof record.agent_id !== 'string' || !record.agent_id) return { code: 'browser_channel_refused' };
  const timeline = await read('/v1/code/channels/' + channel + '/timeline?limit=32', headers);
  if (!Array.isArray(timeline.data)) return { code: timeline.error || 'browser_page_changed' };
  const items = [];
  for (const message of timeline.data) {
    if (typeof message?.id !== 'string' || typeof message.created_at !== 'string' || !Number.isFinite(Date.parse(message.created_at))) return { code: 'browser_page_changed' };
    if (message.server_notice === true || message.in_timeline === false) continue;
    const role = message.author_account_id === record.membership.account_id ? 'owner' :
      message.author_agent_id === record.agent_id ? 'assistant' : 'other';
    items.push({ id: message.id, at: message.created_at, role, text: typeof message.body === 'string' ? message.body.slice(0, 131072) : '' });
  }
  items.sort((a, b) => Date.parse(a.at) - Date.parse(b.at));
  if (!readActivity) return { code: 'ok', items, working: null, identity: { organization, owner: record.membership.account_id }, channel };
  // One stream per page reports activity for as long as it stays open. The provider
  // rate limits an account that opens a new one for every check.
  let watch = globalThis.__private2apiActivity, opened = false;
  if (watch && !watch.closed && (watch.channel !== channel || watch.organization !== organization ||
      Date.now() - (watch.settled ? watch.heardAt : watch.openedAt) > quietMs)) watch.stop();
  if ((!watch || watch.closed) && openActivity) {
    const controller = new AbortController(); let settle;
    const made = { channel, organization, roots: new Map(), seen: false, settled: false, closed: false, limited: false,
      openedAt: Date.now(), heardAt: Date.now() };
    made.first = new Promise(resolve => { settle = resolve; });
    made.stop = () => { made.closed = true; controller.abort(); settle(); };
    // The stream starts with the current activity, which is complete once another event follows or streamMs pass.
    const complete = () => { if (made.seen && !made.closed) { made.settled = true; settle(); } };
    const timer = setTimeout(complete, streamMs);
    void (async () => {
      try {
        const r = await fetch('/v1/code/channels/' + channel + '/messages/stream?from=tail', {
          headers: { ...headers, accept: 'text/event-stream' }, credentials: 'include', cache: 'no-store', signal: controller.signal });
        made.limited = r.status === 429;
        if (!r.ok || !r.body || !r.headers.get('content-type')?.includes('event-stream')) return;
        const reader = r.body.getReader(); const decoder = new TextDecoder(); let buffer = '';
        for (;;) {
          const { value, done } = await reader.read(); if (done) return;
          made.heardAt = Date.now();
          buffer += decoder.decode(value, { stream: true }).replace(/\r\n/g, '\n');
          if (buffer.length > 131072) return;
          for (let end; (end = buffer.indexOf('\n\n')) !== -1;) {
            const block = buffer.slice(0, end); buffer = buffer.slice(end + 2);
            const event = block.match(/^event: ?(.*)$/m)?.[1]; if (event === undefined) continue;
            if (event !== 'session_activity') { complete(); continue; }
            let data; try { data = JSON.parse(block.match(/^data: ?(.*)$/m)?.[1]); } catch { continue; }
            if (typeof data?.working !== 'boolean') continue;
            if (made.roots.size >= 1024 && !made.roots.has(data.thread_root_id || '')) return;
            made.roots.set(data.thread_root_id || '', data.working); made.seen = true;
            if (Date.now() - made.openedAt >= streamMs) complete();
          }
        }
      } catch {} finally { clearTimeout(timer); made.stop(); }
    })();
    watch = globalThis.__private2apiActivity = made; opened = true;
  }
  if (watch && !watch.closed && !watch.settled) {
    let timer;
    await Promise.race([watch.first, new Promise(resolve => { timer = setTimeout(resolve, streamMs + 250); })]);
    clearTimeout(timer);
  }
  const live = !!watch && !watch.closed && watch.settled;
  const ids = new Set(items.map(item => item.id));
  const working = live ? [...watch.roots].some(([root, on]) => on && (!root || ids.has(root))) : null;
  return { code: 'ok', items, working, activity: live ? 'live' : watch?.limited ? 'limited' : 'unavailable', opened,
    identity: { organization, owner: record.membership.account_id }, channel };
}

// Unknown activity is not proof of an idle channel, and it is not a working one either.
const activityCode = working => working === false ? 'ready' : working ? 'browser_provider_busy' : 'browser_activity_unavailable';

export class BrowserDriver {
  constructor(config, { page = null, pipe = null } = {}) {
    this.config = config; this.page = page; this.pipe = pipe; this.busy = false; this.closed = false;
    this.receipts = new Receipts(config.receipts, config.provider); this.lastCode = 'browser_starting';
    this.activityAt = 0; this.activityWait = 0;
  }
  async start() {
    if (!this.page && (this.config.aside || this.config.chrome)) {
      this.pipe = this.config.aside ? await AsideLink.open(this.config) : ChromeLink.open(this.config);
      try {
        this.page = this.config.aside ? await AsidePage.create(this.pipe, this.config.url) :
          await ChromePage.create(this.pipe, this.config);
      } catch (error) { await this.pipe.close(); throw error; }
    } else if (!this.page) {
      this.pipe = CdpPipe.launch(this.config);
      this.page = await Page.create(this.pipe);
      await this.page.navigate(this.config.url);
    }
    return { started: true, provider: this.config.provider };
  }
  details(code, ready = false, extra = {}) {
    this.lastCode = code;
    return { ready, code, provider: this.config.provider, transport: 'browser',
      context: this.config.provider === 'duetomation' ? 'persistent_private_channel' : 'fresh_thread_per_job',
      account_identity_verified: false, restart_required: this.closed || this.pipe?.dead === true, ...extra };
  }
  async facts() {
    const facts = await this.page.evaluate(pageFacts, this.config.provider);
    if (!facts || typeof facts.href !== 'string') throw fail('browser_page_changed');
    const current = new URL(facts.href);
    const host = this.config.provider === 'duetomation' ? 'claude.ai' : 'muse.ai';
    if (current.hostname !== host || current.protocol !== 'https:') throw fail('login_required');
    // Muse holds an account here until its owner proves their age. Nobody else can do that.
    if (facts.challenge || (this.config.provider === 'musemation' && /^\/access\/verification(?:\/|$)/.test(current.pathname))) throw fail('browser_human_check_required');
    if (facts.login || /^\/(?:login|logout|signin|auth)(?:\/|$)/.test(current.pathname)) throw fail('login_required');
    if (facts.quota) throw fail('quota_exhausted');
    return facts;
  }
  async duet(readActivity = true, channel = this.config.channel) {
    if (!channel) throw fail('browser_channel_required');
    const facts = await this.facts();
    if (new URL(facts.href).pathname.replace(/\/$/, '') !== '/duet/' + channel) throw fail('browser_channel_changed');
    const snapshot = await this.page.evaluate(duetSnapshot, { channel, readActivity, openActivity: Date.now() >= this.activityAt }, 22000);
    if (!snapshot || snapshot.code !== 'ok') throw fail(snapshot?.code || 'browser_page_changed');
    if (snapshot.opened) {
      // A stream may be replaced after a short gap. A refused one waits longer before each further attempt.
      this.activityWait = snapshot.activity === 'limited' ? Math.min(300000, Math.max(30000, this.activityWait * 2)) : 0;
      this.activityAt = Date.now() + Math.max(15000, this.activityWait);
    }
    snapshot.identityHash = this.receipts.identity(snapshot.identity);
    return snapshot;
  }
  async status() {
    if (this.closed) return this.details('browser_closed');
    if (this.busy) return this.details('browser_busy');
    // A window that was put on top for a job that did not come goes back under.
    try { await this.page.settle?.(); } catch (error) { return this.details(codeOf(error)); }
    return this.look();
  }
  // The queue asks for this when a job waits and the session's window shows nowhere.
  async sight() {
    if (this.closed) return this.details('browser_closed');
    if (this.busy) return this.details('browser_busy');
    try { await this.page.sight?.(); } catch (error) { return this.details(codeOf(error)); }
    return this.look();
  }
  // Before anything is typed, a window that shows nowhere ends the turn: nothing was sent.
  async inSight() { if (this.page.sight && !(await this.page.sight())) throw fail('browser_window_hidden'); }
  async look() {
    try {
      const facts = await this.facts();
      if (await this.page.unseen?.()) return this.details('browser_window_hidden');
      if (this.config.provider === 'duetomation' && !this.config.channel &&
          !new URL(facts.href).pathname.startsWith('/duet/chan_')) return this.details('browser_channel_required');
      if (!facts.ready) return this.details('browser_page_not_ready');
      if (facts.draft) return this.details('browser_draft_present');
      if (this.config.provider === 'duetomation') {
        if (!this.config.channel) {
          // Setup may discover a channel the owner opened. It cannot send until the
          // server starts with that channel explicitly bound to the profile.
          const selected = new URL(facts.href).pathname.match(/^\/duet\/(chan_[A-Za-z0-9]{8,64})\/?$/);
          if (!selected) return this.details('browser_channel_required');
          const checked = await this.duet(false, selected[1]);
          return this.details('browser_channel_selected', false,
            { account_identity_verified: true, channel: checked.channel });
        }
        const state = await this.duet();
        return this.details(activityCode(state.working), state.working === false,
          { account_identity_verified: true, account_identity_sha256: state.identityHash, channel: this.config.channel });
      }
      const state = await this.page.evaluate(museSnapshot);
      return this.details(state.generating || state.approval ? 'browser_provider_busy' : 'ready', !state.generating && !state.approval);
    } catch (error) { return this.details(codeOf(error)); }
  }
  async ask(id, prompt, seconds) {
    if (this.busy || this.closed) return { outcome: 'failed', output: null, code: 'browser_busy' };
    if (typeof id !== 'string' || !/^[A-Za-z0-9._:-]{1,96}$/.test(id) || !bounded(prompt, 49152) || !prompt.trim() || prompt.includes('\0') ||
        typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds < 1 || seconds > 86400) return { outcome: 'failed', output: null, code: 'invalid_browser_request' };
    this.busy = true;
    let attempted = false, watchToken = null;
    const until = Date.now() + seconds * 1000;
    const remaining = () => { if (this.closed || Date.now() >= until) throw fail('browser_turn_timeout'); };
    // Whoever asked stops waiting when the time is up, and must then take the turn for one that
    // may have been sent. Before anything is sent it ends a little ahead of that, as one that was not.
    const ahead = until - Math.min(5000, seconds * 250);
    const unsent = () => { if (this.closed || Date.now() >= ahead) throw fail('browser_turn_timeout'); };
    try {
      const saved = this.receipts.get(id, prompt);
      if (saved) return { outcome: saved.phase === 'completed' ? 'completed' : 'uncertain', output: saved.phase === 'completed' ? saved.output : null, replay: true };
      unsent(); await this.inSight();
      if (this.config.provider === 'musemation') await this.page.navigate('https://muse.ai/thread/new');
      let facts;
      while (true) {
        unsent(); await this.inSight(); facts = await this.facts();
        if (facts.ready) break;
        await sleep(150);
      }
      if (facts.draft) throw fail('browser_draft_present');
      let base;
      if (this.config.provider === 'duetomation') {
        base = await this.duet();
        if (base.working !== false) throw fail(activityCode(base.working));
      } else {
        base = await this.page.evaluate(museSnapshot);
        if (new URL(base.href).pathname.replace(/\/$/, '') !== '/thread/new' || base.userCount || base.agentCount || base.generating || base.approval) {
          throw fail('browser_fresh_thread_unverified');
        }
      }
      watchToken = randomUUID();
      const watched = this.config.provider === 'duetomation' ?
        await this.page.evaluate(startDuetWatch, { token: watchToken, channel: this.config.channel, identity: base.identity }, 7000) :
        await this.page.evaluate(startMuseWatch, { token: watchToken });
      if (!watched?.ok) throw fail('browser_activity_unavailable');
      const filled = await this.page.evaluate(compose, { provider: this.config.provider, prompt });
      if (!filled?.ok) throw fail(filled?.code || 'browser_composer_changed');
      while (true) {
        unsent(); await this.inSight(); await this.facts();
        if (await this.page.evaluate(sendReady, { provider: this.config.provider, prompt, click: false })) break;
        await sleep(100);
      }
      if (this.config.provider === 'duetomation') {
        // Re-check the channel after typing and immediately before crossing the fence.
        base = await this.duet();
        if (base.working !== false) throw fail(activityCode(base.working));
      }
      unsent(); await this.inSight();
      this.receipts.save(id, prompt, 'click_started');
      attempted = true;
      const sent = await this.page.evaluate(sendReady, { provider: this.config.provider, prompt, click: true, token: watchToken });
      if (sent === false) {
        // The page function says no before it clicks: the text, the button or the watch was no
        // longer what the turn had left there. Nothing was sent, and the record of the attempt goes.
        this.receipts.drop(id);
        attempted = false;
        throw fail('browser_composer_changed');
      }
      if (sent !== true) throw fail('browser_send_unconfirmed');
      const output = this.config.provider === 'duetomation' ? await this.waitDuet(id, prompt, base, remaining, watchToken) : await this.waitMuse(id, prompt, base, remaining, watchToken);
      if (!bounded(output, 65536) || !output.trim() || output.includes('\0')) throw fail('browser_output_invalid');
      this.receipts.save(id, prompt, 'completed', output);
      return { outcome: 'completed', output };
    } catch (error) {
      let code = codeOf(error);
      // A turn that ran out of time in a window that shows nowhere stopped there, not at the provider.
      if (code === 'browser_turn_timeout' && !this.closed) { try { if (await this.page.unseen?.()) code = 'browser_window_hidden'; } catch {} }
      return { outcome: attempted ? 'uncertain' : ['login_required', 'quota_exhausted'].includes(code) ? code : 'failed', output: null, code };
    } finally {
      if (watchToken) { try { await this.page.evaluate(stopWatch, watchToken, 1000); } catch {} }
      try { await this.page.settle?.(); } catch {}
      this.busy = false;
    }
  }
  async waitMuse(id, prompt, base, remaining, watchToken) {
    let acknowledged = false, last = '', stableAt = Date.now(), thread = null;
    while (true) {
      remaining(); await this.page.sight?.(); await this.facts();
      const state = await this.page.evaluate(museSnapshot, watchToken);
      const current = new URL(state.href);
      if (current.hostname !== 'muse.ai' || !/^\/thread\/[A-Za-z0-9_-]+\/?$/.test(current.pathname)) throw fail('browser_thread_changed');
      if (state.approval) throw fail('browser_approval_required');
      if (!state.watch?.armed) throw fail('browser_activity_disconnected');
      if (state.userCount > base.userCount + 1) throw fail('browser_concurrent_user_message');
      if (!acknowledged && state.userCount === base.userCount + 1 && state.lastUser === prompt.trim() && state.inputEmpty && current.pathname !== '/thread/new') {
        acknowledged = true; thread = current.pathname;
        this.receipts.save(id, prompt, 'acknowledged');
      }
      if (acknowledged && (state.userCount !== base.userCount + 1 || state.lastUser !== prompt.trim())) {
        throw fail('browser_user_message_changed');
      }
      if (thread && current.pathname !== thread) throw fail('browser_thread_changed');
      if (state.text !== last || state.generating) { last = state.text; stableAt = Date.now(); }
      // No timeout-based forced completion: observe the active->inactive UI
      // transition and this request's new message before accepting the answer.
      if (acknowledged && state.watch.sawGeneration && state.watch.ended && state.agentCount > base.agentCount && state.text && !state.generating && Date.now() - stableAt >= 1500) return state.text;
      await sleep(100);
    }
  }
  async waitDuet(id, prompt, base, remaining, watchToken) {
    const prior = new Set(base.items.map(item => item.id));
    let acknowledged = null, last = '', stableAt = Date.now();
    while (true) {
      remaining(); await this.page.sight?.(); const state = await this.duet(false);
      const watch = await this.page.evaluate(readDuetWatch, watchToken);
      if (!watch?.armed || !watch.connected || watch.closed || watch.error) throw fail('browser_activity_disconnected');
      const fresh = state.items.filter(item => !prior.has(item.id));
      const owner = fresh.filter(item => item.role === 'owner');
      if (owner.length > 1 || (owner.length === 1 && owner[0].text.trim() !== prompt.trim())) throw fail('browser_concurrent_user_message');
      if (!acknowledged && owner.length === 1) {
        acknowledged = owner[0]; this.receipts.save(id, prompt, 'acknowledged');
      }
      // A limited timeline cannot prove completeness once this turn's own
      // message has left the page. Never return a truncated tail as a result.
      if (acknowledged && !state.items.some(item => item.id === acknowledged.id)) throw fail('browser_timeline_window_exceeded');
      if (fresh.some(item => item.role === 'other')) throw fail('browser_channel_changed');
      const replies = acknowledged ? fresh.filter(item => item.role === 'assistant' && Date.parse(item.at) >= Date.parse(acknowledged.at)) : [];
      const text = replies.map(item => item.text).filter(Boolean).join('\n\n');
      if (text !== last || watch.active !== false) { last = text; stableAt = Date.now(); }
      if (acknowledged && watch.sawGeneration && watch.ended && text && watch.active === false && Date.now() - stableAt >= 1500) return text;
      await sleep(150);
    }
  }
  // Brings the tab of an attached profile forward when its owner has to act in it.
  // Shows the tab of an attached profile to its owner, who has to act in it, with `reason` as the note.
  async show(reason) {
    const note = bounded(reason, 400) && reason.trim() ? reason : (this.config.provider === 'duetomation' ? 'Duet2api' : 'Muse2api') + ' needs you in this tab.';
    await this.page.show?.(note);
    return { shown: true };
  }
  async close() { this.closed = true; await this.pipe?.close(); }
}

export function serveProtocol(input, output, factory = config => new BrowserDriver(config)) {
  let buffer = '', driver = null, initializing = false, closed = false;
  const emit = (id, result, error) => {
    if (closed) return;
    output.write(JSON.stringify(error ? { id, error } : { id, result }) + '\n');
  };
  const handle = async line => {
    let request;
    try { request = JSON.parse(line); } catch { return; }
    if (!request || !Number.isSafeInteger(request.id) || request.id < 1) return;
    try {
      if (request.op === 'start') {
        if (driver || initializing) throw fail('browser_already_started');
        initializing = true;
        if (Number(process.versions.node.split('.')[0]) < 22) throw fail('node_version_unsupported');
        try { driver = factory(canonicalConfig(request)); emit(request.id, await driver.start()); }
        finally { initializing = false; }
      } else {
        if (!driver || initializing) throw fail('browser_not_started');
        if (request.op === 'status') emit(request.id, await driver.status());
        else if (request.op === 'show') emit(request.id, await driver.show(request.reason));
        else if (request.op === 'sight') emit(request.id, await driver.sight());
        else if (request.op === 'ask') emit(request.id, await driver.ask(request.job_id, request.prompt, request.timeout));
        else throw fail('unknown_browser_operation');
      }
    } catch (error) { emit(request.id, null, codeOf(error)); }
  };
  input.setEncoding('utf8');
  input.on('data', chunk => {
    buffer += chunk;
    if (Buffer.byteLength(buffer) > FRAME) { void shutdown(); input.destroy(); return; }
    for (let end; (end = buffer.indexOf('\n')) !== -1;) {
      const line = buffer.slice(0, end); buffer = buffer.slice(end + 1); void handle(line);
    }
  });
  let stopping;
  const shutdown = () => {
    closed = true;
    return stopping ??= Promise.resolve(driver?.close());
  };
  input.once('end', shutdown);
  input.once('error', shutdown);
  return { shutdown };
}

let isEntrypoint = false;
try { isEntrypoint = !!process.argv[1] && import.meta.url === pathToFileURL(fs.realpathSync(process.argv[1])).href; } catch {}
if (isEntrypoint && process.argv[2] === '--aside-relay') {
  asideRelay(...process.argv.slice(3));
} else if (isEntrypoint) {
  if (!windows) process.umask(0o077);
  const server = serveProtocol(process.stdin, process.stdout);
  const leave = async () => { await server.shutdown(); process.exit(0); };
  // Windows ends a session through the input pipe. Do not wait for unrelated turn timers.
  process.stdin.once('end', leave);
  process.stdin.once('error', leave);
  process.stdin.once('close', leave);
  for (const signal of ['SIGTERM', 'SIGINT', 'SIGHUP']) process.once(signal, leave);
}
