#!/usr/bin/env node
// Stand-in for the Aside CLI in offline tests. A test copies this file to `<dir>/aside` and
// writes `<dir>/aside.json`:
//   profiles      what `aside host profiles --json` lists: [{ profileId, label, connected }]
//   page          what the tab answers each fixed page function, by function name
//   dropTabAfter  the owner closes the tab after this many page functions
//   handOff       false: an Aside that cannot hand a tab over to its owner
// Everything it is asked goes to `<dir>/aside.log`, one JSON object a line.
'use strict';
const fs = require('node:fs');
const readline = require('node:readline');
const vm = require('node:vm');

const base = process.argv[1];
const script = JSON.parse(fs.readFileSync(base + '.json', 'utf8'));
const note = entry => fs.appendFileSync(base + '.log', JSON.stringify(entry) + '\n');
const args = process.argv.slice(2);

if (args.join(' ') === 'host profiles --json') {
  process.stdout.write(JSON.stringify({ profiles: script.profiles || [] }));
  process.exit(0);
}
if (args[0] !== 'mcp' || args[1] !== '--profile' || args.length !== 3) process.exit(2);

const profile = (script.profiles || []).find(row => row.profileId === args[2]);
note({ op: 'session', profile: args[2] });
let open = [], asked = 0, printed = [];

function openTab(url) {
  if (!profile) throw new Error('No browser profile has this ID');
  if (profile.connected !== true) throw new Error('The browser profile is not connected');
  const tab = {
    targetId: 'tab-' + (open.length + 1), url,
    async evaluate(fn, arg) {
      if (script.dropTabAfter !== undefined && asked >= script.dropTabAfter) {
        open = open.filter(item => item !== tab);
        throw new Error('Target closed');
      }
      asked += 1;
      if (!fn.name) return true; // the driver's own "has the page loaded" check
      note({ op: 'evaluate', fn: fn.name, arg });
      const answer = (script.page || {})[fn.name];
      return answer && answer.href === null ? { ...answer, href: tab.url } : answer;
    },
    async goto(target) { tab.url = target; note({ op: 'goto', url: target }); },
    async bringToFront() { note({ op: 'show' }); },
  };
  open.push(tab);
  note({ op: 'openTab', url });
  return tab;
}
const context = vm.createContext({
  console: { log: (...values) => printed.push(values.join(' ')) },
  openTab: async url => openTab(url),
  closeTab: async tab => { open = open.filter(item => item !== tab); note({ op: 'closeTab' }); },
  listBrowserTabs: async () => open.map(tab => ({ targetId: tab.targetId, url: tab.url })),
  ...(script.handOff === false ? {} : { handOff: async (tab, options) => {
    note({ op: 'handOff', reason: options && options.reason });
    return { shown: 'tab-strip', notified: true };
  } }),
});

async function repl(code) {
  printed = [];
  // Aside keeps a top-level declaration for the later calls of one session.
  const kept = code.replace(/^const (\w+) = /, 'globalThis.$1 = ');
  try { await vm.runInContext('(async () => { ' + kept + '\n})()', context); }
  catch (error) { printed.push('Error: ' + error.message); }
  return printed.join('\n');
}

const answer = (id, result) => process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id, result }) + '\n');
let turn = Promise.resolve();
readline.createInterface({ input: process.stdin }).on('line', line => {
  let message;
  try { message = JSON.parse(line); } catch { return; }
  if (message.method === 'initialize') {
    answer(message.id, { protocolVersion: message.params.protocolVersion, capabilities: {},
      serverInfo: { name: 'fake-aside', version: '0' } });
  } else if (message.method === 'tools/call' && message.params?.name === 'repl') {
    turn = turn.then(async () => answer(message.id,
      { content: [{ type: 'text', text: await repl(message.params.arguments.code) }] }));
  }
}).on('close', () => turn.then(() => { note({ op: 'exit' }); process.exit(0); }));
