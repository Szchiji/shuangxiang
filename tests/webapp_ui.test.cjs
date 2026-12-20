'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

// A deliberately small offline DOM: no browser, network or external packages.
class Element {
  constructor(tag = 'div') {
    this.tagName = tag.toUpperCase();
    this.value = '';
    this.textContent = '';
    this.children = [];
    this.listeners = {};
    this.hidden = false;
    this.disabled = false;
    const classes = new Set();
    this.classList = {
      add: (...names) => names.forEach(n => classes.add(n)),
      remove: (...names) => names.forEach(n => classes.delete(n)),
      contains: n => classes.has(n),
    };
    this.style = { removeProperty(name) { delete this[name]; } };
  }
  set innerHTML(value) { this.html = value; this.children = []; }
  get innerHTML() { return this.html || ''; }
  append(...children) { this.children.push(...children); }
  appendChild(child) { this.append(child); }
  addEventListener(type, handler) { (this.listeners[type] ||= []).push(handler); }
  async click() {
    if (this.disabled) return;
    for (const handler of this.listeners.click || []) await handler({ target: this });
  }
}

function app() {
  const html = fs.readFileSync(path.join(__dirname, '../webapp/index.html'), 'utf8');
  const elements = new Map([...html.matchAll(/id="([^"]+)"/g)].map(m => [m[1], new Element()]));
  const requests = [];
  const replies = [];
  const context = vm.createContext({
    window: { confirm: () => true },
    location: { search: '' },
    URLSearchParams,
    Element,
    document: {
      readyState: 'loading',
      getElementById: id => elements.get(id) || null,
      createElement: tag => new Element(tag),
      createTextNode: text => ({ textContent: text }),
      addEventListener() {},
    },
    getComputedStyle: el => ({ display: el.style.display || 'block' }),
    fetch: async (url, options) => {
      requests.push({ url, ...options, body: options.body && JSON.parse(options.body) });
      assert.ok(replies.length, 'Every request must have an explicit offline response');
      const reply = replies.shift();
      if (reply instanceof Error) throw reply;
      const data = typeof reply === 'function' ? await reply() : reply;
      return { ok: !data.error, status: data.error ? 400 : 200, json: async () => data };
    },
  });
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../webapp/app.js'), 'utf8'), context);
  return { el: id => elements.get(id), run: code => vm.runInContext(code, context), replies, requests };
}

const channel = { title: '原频道', chat: '@original', url: 'https://t.me/original' };
function channels(a) { return JSON.parse(a.run('JSON.stringify(_fsubChannels)')); }
async function loadChannels(a) {
  a.replies.push({ force_sub_channels: [channel] });
  await a.run('loadForceSub()');
}
function fillChannel(a, chat = '@new') {
  a.el('fsub-add-title').value = '新频道';
  a.el('fsub-add-chat').value = chat;
  a.el('fsub-add-url').value = 'https://t.me/new';
}

test('failed channel creation keeps the saved list; retry sends only one new channel', async () => {
  const a = app();
  await loadChannels(a);
  a.run('startCreateFsub()');
  fillChannel(a);
  a.replies.push({ error: '保存失败' });
  await a.el('fsub-save-btn').click();
  assert.deepEqual(channels(a), [channel]);
  assert.equal(a.el('fsub-add-chat').value, '@new');
  assert.match(a.el('fsub-msg').textContent, /保存失败/);
  a.replies.push({ ok: true });
  await a.el('fsub-save-btn').click();
  assert.equal(channels(a).length, 2);
  assert.equal(a.requests.at(-1).body.force_sub_text.split('\n').length, 2);
});

test('failed channel edit retains the saved row and the editable draft', async () => {
  const a = app();
  await loadChannels(a);
  a.run('startEditFsub(0)');
  fillChannel(a);
  a.replies.push(new Error('offline'));
  await a.el('fsub-save-btn').click();
  assert.deepEqual(channels(a), [channel]);
  assert.equal(a.el('fsub-add-chat').value, '@new');
});

test('failed deletion retains the channel and displays an error in the list view', async () => {
  const a = app();
  await loadChannels(a);
  const deleteButton = a.el('fsub-list').children[0].children[1].children[1];
  a.replies.push({ error: '删除保存失败' });
  await deleteButton.click();
  // Also allow old non-awaiting click handlers to finish their request.
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(channels(a), [channel]);
  assert.match(a.el('fsub-list-msg').textContent, /删除保存失败/);
  assert.equal(a.el('fsub-list-view').hidden, false);
});

test('successful channel deletion commits the removal', async () => {
  const a = app();
  await loadChannels(a);
  const deleteButton = a.el('fsub-list').children[0].children[1].children[1];
  a.replies.push({ ok: true });
  await deleteButton.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(channels(a), []);
  assert.equal(a.requests.at(-1).body.force_sub_text, '');
});

test('failed welcome media clear does not discard the media fields', async () => {
  const a = app();
  a.el('welcome-media-type').value = 'photo';
  a.el('welcome-media-id').value = 'offline-test-media';
  a.replies.push({ error: '保存失败' });
  await a.el('clear-welcome-media').click();
  assert.equal(a.el('welcome-media-type').value, 'photo');
  assert.equal(a.el('welcome-media-id').value, 'offline-test-media');
  assert.match(a.el('welcome-media-msg').textContent, /保存失败/);
});

test('successful welcome media clear empties the fields', async () => {
  const a = app();
  a.el('welcome-media-type').value = 'photo';
  a.el('welcome-media-id').value = 'offline-test-media';
  a.replies.push({ ok: true });
  await a.el('clear-welcome-media').click();
  assert.equal(a.el('welcome-media-type').value, '');
  assert.equal(a.el('welcome-media-id').value, '');
  assert.deepEqual(a.requests[0].body, { welcome_media_type: '', welcome_media_id: '' });
});

test('welcome media clear preserves a newer draft entered during the request', async () => {
  const a = app();
  a.el('welcome-media-type').value = 'photo';
  a.el('welcome-media-id').value = 'old-media';
  let finish;
  a.replies.push(() => new Promise(resolve => { finish = resolve; }));
  const pending = a.el('clear-welcome-media').click();
  a.el('welcome-media-type').value = 'video';
  a.el('welcome-media-id').value = 'new-media';
  finish({ ok: true });
  await pending;
  assert.equal(a.el('welcome-media-type').value, 'video');
  assert.equal(a.el('welcome-media-id').value, 'new-media');
});
