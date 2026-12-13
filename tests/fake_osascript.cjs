#!/usr/bin/env node
// Stand-in for `osascript`, `open` and the Google Chrome they reach, in offline tests. A test copies
// this file to `<dir>/osascript` and `<dir>/open` and writes `<dir>/chrome.json`, read again at
// every step so a test can change it while a session runs:
//   page          what the tab answers each fixed page function, by function name
//   slow          { name: n }: that function answers through a promise, n later scripts after it
//   scripting     false: the profile does not let scripts run (Chrome's error 12)
//   denied        true: macOS does not let this program control Chrome (-1743)
//   running       false: Chrome has quit
//   window        false: `open` succeeds and no window appears
//   openFails     true: `open` leaves with status 1
//   startAfter    a move begins only after the tab was asked this many times whether it loads
//   commitAfter   once begun, it takes this many later steps (scripts or such questions) to arrive
//   hang          true: the next script never answers (the setting is taken back as it is used)
//   dropTabAfter  the owner closes the tab after this many page functions
// As osascript it runs the helper source it is given, unchanged, against that Chrome. Everything
// Chrome is asked goes to `<dir>/chrome.log`, one JSON object a line.
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const folder = path.dirname(process.argv[1]);
const file = name => path.join(folder, name);
const live = () => JSON.parse(fs.readFileSync(file('chrome.json'), 'utf8'));
const note = entry => fs.appendFileSync(file('chrome.log'), JSON.stringify(entry) + '\n');
const windows = () => { try { return JSON.parse(fs.readFileSync(file('chrome.windows'), 'utf8')); } catch { return []; } };
const keep = rows => fs.writeFileSync(file('chrome.windows'), JSON.stringify(rows));
const args = process.argv.slice(2);

if (path.basename(process.argv[1]) === 'open') {
  note({ op: 'open', args });
  if (live().openFails) process.exit(1);
  if (live().window !== false) {
    const rows = windows(), number = 500 + rows.length + 1;
    keep([...rows, { id: String(number), tab: String(number + 1000), url: args.at(-1) }]);
  }
  process.exit(0);
}
if (args.length !== 4 || args[0] !== '-l' || args[1] !== 'JavaScript' || args[2] !== '-e') process.exit(2);

const refuse = number => Object.assign(new Error('refused'), { errorNumber: number });
const pages = new Map();  // tab id -> the document it shows, with its own script world
let asked = 0;

function world(url) {
  return { url, waiting: [], next: null, context: vm.createContext({
    location: { href: url, protocol: new URL(url).protocol }, document: { readyState: 'complete' } }) };
}
function tabObject(windowId, tabId) {
  const row = () => {
    if (live().denied) throw refuse(-1743);
    const found = windows().find(item => item.id === String(windowId) && item.tab === String(tabId));
    if (!found) throw refuse(-1728);
    return found;
  };
  const shut = () => keep(windows().filter(item => item.tab !== String(tabId)));
  const page = () => {
    const found = row();
    if (!pages.has(found.tab)) pages.set(found.tab, world(found.url));
    return pages.get(found.tab);
  };
  return {
    id: () => row().tab,
    get url() { return () => row().url; },
    set url(value) {
      note({ op: 'goto', url: value });
      page().next = { url: value, wait: live().startAfter || 0, left: live().commitAfter || 0 };
    },
    // A move that has begun comes one step nearer, and arrives when none is left.
    advance() {
      const shown = page();
      if (!shown.next || shown.next.wait > 0 || shown.next.left-- > 0) return shown;
      const { url } = shown.next;
      keep(windows().map(item => item.tab === String(tabId) ? { ...item, url } : item));
      pages.set(String(tabId), world(url));
      note({ op: 'commit', url });
      return pages.get(String(tabId));
    },
    loading() {
      const shown = page();
      if (shown.next && shown.next.wait > 0) { shown.next.wait -= 1; return false; }
      return !!this.advance().next;
    },
    execute({ javascript }) {
      const config = live();
      page();
      if (config.scripting === false) throw refuse(12);
      if (config.hang) {
        fs.writeFileSync(file('chrome.json'), JSON.stringify({ ...config, hang: undefined }));
        for (;;) Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 1000);
      }
      const shown = this.advance();
      for (const late of shown.waiting.splice(0)) {
        if (late.left-- <= 0) late.resolve(late.value); else shown.waiting.push(late);
      }
      // The script is the driver's wrapper called with a page function, its argument and a name.
      const [wrapper, fn, arg, slot] = vm.runInContext('((w) => (...rest) => [w, ...rest])' + javascript, shown.context);
      if (typeof fn !== 'function') return vm.runInContext(javascript, shown.context);  // asking again for a promise
      if (!fn.name) return wrapper(fn, arg, slot);  // the driver's own checks run as they are
      if (config.dropTabAfter !== undefined && asked >= config.dropTabAfter) { shut(); throw refuse(-1728); }
      asked += 1;
      note({ op: 'evaluate', fn: fn.name, arg });
      const answer = (config.page || {})[fn.name];
      const value = answer && answer.href === null ? { ...answer, href: shown.url } : answer;
      const polls = (config.slow || {})[fn.name];
      return wrapper(polls === undefined ? () => value :
        () => ({ then: resolve => { shown.waiting.push({ resolve, value, left: polls }); } }), arg, slot);
    },
    // The note comes first: whoever sees the window gone finds it written.
    close() { row(); note({ op: 'close' }); shut(); },
  };
}
function windowObject(id) {
  const tabs = () => windows().filter(item => item.id === String(id)).map(item => tabObject(id, item.tab));
  tabs.byId = tab => tabObject(id, tab);
  return { id: () => String(id), tabs,
    set index(value) { if (!windows().some(item => item.id === String(id))) throw refuse(-1728); note({ op: 'front' }); } };
}
function Application(id) {
  if (id !== 'com.google.Chrome') throw new Error('unknown application');
  const all = () => { if (live().denied) throw refuse(-1743); return windows().map(item => windowObject(item.id)); };
  all.byId = windowObject;
  return { running: () => live().running !== false, windows: all, activate: () => note({ op: 'activate' }) };
}

// The parts of Foundation the helper uses. A length arrives as text, as it does in osascript.
function read() {
  const chunk = Buffer.alloc(65536);
  for (;;) {
    try { return chunk.subarray(0, fs.readSync(0, chunk, 0, chunk.length, null)); }
    catch (error) {
      if (error.code === 'EOF') return chunk.subarray(0, 0);
      if (error.code !== 'EAGAIN') throw error;
      Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 2);
    }
  }
}
const $ = text => ({ dataUsingEncoding: () => ({ bytes: Buffer.from(String(text), 'latin1') }) });
$.NSASCIIStringEncoding = 1;
$.NSFileHandle = {
  fileHandleWithStandardInput: { get availableData() {
    const bytes = read();
    if (bytes.some(byte => byte > 126)) note({ op: 'input', ascii: false });
    return { length: String(bytes.length), bytes };
  } },
  fileHandleWithStandardOutput: { writeData: data => fs.writeSync(1, data.bytes) },
};
$.NSString = { alloc: { initWithDataEncoding: data => ({ js: data.bytes.toString('latin1') }) } };

note({ op: 'session' });
vm.runInContext(args[3] + '\nrun();', vm.createContext({ ObjC: { import() {} }, $, Application }));
note({ op: 'exit' });
