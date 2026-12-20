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
      toggle: (name, force) => {
        const add = force === undefined ? !classes.has(name) : force;
        if (add) classes.add(name); else classes.delete(name);
        return add;
      },
    };
    this.style = { removeProperty(name) { delete this[name]; } };
  }
  set innerHTML(value) { this.html = value; this.children = []; }
  get innerHTML() { return this.html || ''; }
  append(...children) { this.children.push(...children); }
  appendChild(child) { this.append(child); }
  addEventListener(type, handler) { (this.listeners[type] ||= []).push(handler); }
  setAttribute(name, value) { (this.attributes ||= {})[name] = String(value); }
  removeAttribute(name) { delete (this.attributes ||= {})[name]; }
  focus() { this.focused = true; }
  querySelector() { return null; }
  async emit(type) {
    for (const handler of this.listeners[type] || []) await handler({ target: this });
  }
  async click() {
    if (this.disabled) return;
    for (const handler of this.listeners.click || []) await handler({ target: this });
  }
}

function app() {
  const html = fs.readFileSync(path.join(__dirname, '../webapp/index.html'), 'utf8');
  const elements = new Map([...html.matchAll(/id="([^"]+)"/g)].map(m => [m[1], new Element()]));
  for (const [id, element] of elements) element.id = id;
  const find = (element, id) => element.id === id ? element : element.children.map(child => find(child, id)).find(Boolean);
  const getElement = id => elements.get(id) || [...elements.values()].map(element => find(element, id)).find(Boolean) || null;
  const requests = [];
  const replies = [];
  const context = vm.createContext({
    window: { confirm: () => true },
    location: { search: '' },
    URLSearchParams,
    Element,
    document: {
      readyState: 'loading',
      getElementById: getElement,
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
  return { el: getElement, run: code => vm.runInContext(code, context), replies, requests };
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

function guardSnapshot(overrides = {}) {
  const config = {
    mode: 'standard', action: 'block', captcha: true, trust_reply: true,
    block_link: true, block_contact: true, block_forward: false, block_photo: false,
    block_video: false, block_file: false, block_via: true, duplicate: true,
    scan_qr: false, network: false, verify_seconds: 60, attempts: 3,
    cooldown: 30, limit: 0, window: 300, threshold: 5,
  };
  return {
    config,
    presets: Object.fromEntries(['off', 'light', 'standard', 'strict'].map(mode => [mode,
      { ...config, mode, threshold: mode === 'strict' ? 9 : 5, network: true }])),
    stats: { today: 7, restricted: 2, trusted: 4 },
    users: [], can_edit: true, ...overrides,
  };
}
async function loadGuard(a, snapshot = guardSnapshot()) {
  a.replies.push(snapshot);
  await a.run('loadGuard()');
}

test('guard loads the flat snapshot and saves the full typed config without a wrapper', async () => {
  const a = app();
  const snapshot = guardSnapshot();
  await loadGuard(a, snapshot);
  assert.equal(a.requests[0].url, '/api/0/guard');
  assert.equal(a.el('guard-stat-today').textContent, '7');
  assert.equal(a.el('guard-stat-restricted').textContent, '2');
  assert.equal(a.el('guard-stat-trusted').textContent, '4');
  assert.equal(a.el('guard-limit').value, 0);
  assert.equal(a.el('guard-network').checked, false);
  a.replies.push(snapshot);
  await a.el('guard-save').click();
  assert.equal(a.requests[1].method, 'POST');
  assert.deepEqual(a.requests[1].body, snapshot.config);
  assert.match(a.el('guard-msg').textContent, /已保存/);
});

test('guard applies exact server preset values, preserves network and switches edits to custom', async () => {
  const a = app();
  await loadGuard(a);
  a.el('guard-mode').value = 'strict';
  await a.el('guard-mode').emit('change');
  assert.equal(a.el('guard-threshold').value, 9);
  assert.equal(a.el('guard-network').checked, false);
  assert.equal(a.el('guard-mode').value, 'strict');
  a.el('guard-network').checked = true;
  await a.el('guard-network').emit('change');
  assert.equal(a.el('guard-mode').value, 'strict');
  a.el('guard-block_photo').checked = true;
  await a.el('guard-block_photo').emit('change');
  assert.equal(a.el('guard-mode').value, 'custom');
  assert.match(a.el('guard-permission').textContent, /未保存/);
  assert.equal(a.run('_guardData.presets.strict.block_photo'), false);
});

test('guard off uses the server preset and does not write legacy settings', async () => {
  const a = app();
  await loadGuard(a);
  a.el('guard-mode').value = 'off';
  await a.el('guard-mode').emit('change');
  assert.match(a.el('guard-mode-hint').textContent, /旧基础设置/);
  a.replies.push(guardSnapshot({ config: { ...guardSnapshot().presets.off, network: false } }));
  await a.el('guard-save').click();
  assert.equal(a.requests.at(-1).url, '/api/0/guard');
  assert.equal(a.requests.at(-1).body.mode, 'off');
  assert.equal(a.requests.at(-1).body.network, false);
  assert.ok(!a.requests.some(request => request.url.includes('/settings')));
});

test('guard missing presets do not invent values or silently opt into network', async () => {
  const a = app();
  const snapshot = guardSnapshot({ presets: {} });
  delete snapshot.config.network;
  await loadGuard(a, snapshot);
  a.el('guard-mode').value = 'strict';
  await a.el('guard-mode').emit('change');
  assert.equal(a.el('guard-mode').value, 'custom');
  assert.equal(a.el('guard-threshold').value, 5);
  assert.equal(a.el('guard-network').checked, false);
  assert.match(a.el('guard-msg').textContent, /未提供/);
});

test('guard validates every numeric range, integers and empty values before sending', async () => {
  const a = app();
  await loadGuard(a);
  for (const [key, min, max] of [
    ['verify_seconds', 30, 300], ['attempts', 1, 5], ['cooldown', 1, 1440],
    ['limit', 0, 20], ['window', 60, 3600], ['threshold', 2, 20],
  ]) {
    for (const value of ['', min - 1, max + 1, min + 0.5, 'abc']) {
      a.el('guard-' + key).value = value;
      await a.el('guard-save').click();
      assert.equal(a.requests.length, 1, key + ': ' + value);
      assert.match(a.el('guard-msg').textContent, /整数/);
    }
    a.el('guard-' + key).value = min;
  }
  a.replies.push(guardSnapshot());
  await a.el('guard-save').click();
  assert.equal(a.requests.length, 2);
  assert.equal(a.requests[1].body.limit, 0);
});

test('guard readonly blocks config and user mutation even through direct calls', async () => {
  const a = app();
  await loadGuard(a, guardSnapshot({ can_edit: false, users: [{ user_id: 123 }] }));
  for (const id of ['guard-save', 'guard-mode', 'guard-captcha', 'guard-network', 'guard-action', 'guard-user-id', 'guard-user-trust', 'guard-user-reset', 'guard-user-release']) {
    assert.equal(a.el(id).disabled, true, id);
  }
  assert.equal(a.el('guard-users').children[0].children[1].disabled, true);
  assert.match(a.el('guard-permission').textContent, /只读/);
  a.el('guard-user-id').value = '123';
  await a.run('saveGuard()');
  await a.run("guardUserAction('trust')");
  assert.equal(a.requests.length, 1);
});

test('guard save errors preserve draft and committed state; retry accepts the snapshot', async () => {
  const a = app();
  await loadGuard(a);
  a.el('guard-threshold').value = '8';
  await a.el('guard-threshold').emit('input');
  a.replies.push(new Error('offline'));
  await a.el('guard-save').click();
  assert.equal(a.el('guard-threshold').value, '8');
  assert.equal(a.run('_guardData.config.threshold'), 5);
  assert.match(a.el('guard-msg').textContent, /保存失败/);
  assert.equal(a.el('guard-save').disabled, false);
  const snapshot = guardSnapshot();
  snapshot.config.threshold = 8;
  snapshot.config.mode = 'custom';
  a.replies.push(snapshot);
  await a.el('guard-save').click();
  assert.equal(a.run('_guardDirty'), false);
  assert.equal(a.run('_guardData.config.threshold'), 8);
});

test('guard initial loading failure is retryable and never enables writes', async () => {
  const a = app();
  a.replies.push({ error: '接口尚未接入' });
  await a.el('guard-refresh').click();
  assert.match(a.el('guard-msg').textContent, /接口尚未接入/);
  assert.equal(a.el('guard-save').disabled, true);
  assert.equal(a.el('guard-refresh').disabled, false);
  await loadGuard(a);
  assert.equal(a.el('guard-save').disabled, false);
});

test('guard user actions send the exact contract and preserve an unsaved settings draft', async () => {
  const a = app();
  await loadGuard(a);
  a.el('guard-threshold').value = '10';
  await a.el('guard-threshold').emit('input');
  a.el('guard-user-id').value = '123456789';
  for (const action of ['trust', 'reset', 'release']) {
    a.replies.push(guardSnapshot({ stats: { today: 9, restricted: 0, trusted: 8 } }));
    await a.el('guard-user-' + action).click();
    assert.equal(a.requests.at(-1).url, '/api/0/guard/user');
    assert.deepEqual(a.requests.at(-1).body, { user_id: 123456789, action });
    assert.equal(a.el('guard-threshold').value, '10');
    assert.equal(a.el('guard-mode').value, 'custom');
    assert.equal(a.el('guard-stat-trusted').textContent, '8');
  }
  for (const id of ['', '0', '-1', '12abc', '1.5', '9007199254740992']) {
    a.el('guard-user-id').value = id;
    await a.el('guard-user-trust').click();
    assert.equal(a.requests.length, 4);
    assert.match(a.el('guard-user-msg').textContent, /有效/);
  }
});

test('guard user errors retain state and pending operations prevent duplicate writes', async () => {
  const a = app();
  await loadGuard(a);
  a.el('guard-user-id').value = '123';
  let finish;
  a.replies.push(() => new Promise(resolve => { finish = resolve; }));
  const pending = a.el('guard-user-trust').click();
  await a.run("guardUserAction('reset')");
  await a.el('guard-save').click();
  assert.equal(a.requests.length, 2);
  assert.equal(a.el('guard-mode').disabled, true);
  finish({ error: '权限已变更' });
  await pending;
  assert.match(a.el('guard-user-msg').textContent, /权限已变更/);
  assert.equal(a.el('guard-stat-trusted').textContent, '4');
  assert.equal(a.el('guard-user-trust').disabled, false);
});

test('guard recent users use Unix seconds, escape untrusted text and support ID selection', async () => {
  const a = app();
  const users = Array.from({ length: 51 }, (_, index) => ({ user_id: 100 + index,
    trusted: true, verified: false, restricted_until: Math.floor(Date.now() / 1000) + 3600,
    score: 0, reason: '<img src=x onerror=alert(1)>' }));
  await loadGuard(a, guardSnapshot({ users }));
  assert.equal(a.el('guard-users').children.length, 50);
  const [info, pick] = a.el('guard-users').children[0].children;
  assert.match(info.innerHTML, /已信任.*未验证.*限制至/);
  assert.match(info.innerHTML, /风险分：0/);
  assert.match(info.innerHTML, /&lt;img/);
  assert.ok(!info.innerHTML.includes('<img'));
  await pick.click();
  assert.equal(a.el('guard-user-id').value, '100');
});

test('guard log filter uses one reason and shows escaped Chinese rule details', async () => {
  const a = app();
  a.el('logs-reason').value = 'guard';
  a.replies.push({ items: [{ reason: 'guard', rule: '内容风险：二维码 <测试>', message_summary: '广告', user_id: null }], total: 1 });
  await a.el('logs-refresh').click();
  assert.equal(a.requests[0].url, '/api/0/intercept_logs?limit=100&reason=guard');
  assert.match(a.el('logs-list').children[0].innerHTML, /防广告/);
  assert.match(a.el('logs-list').children[0].innerHTML, /内容风险：二维码 &lt;测试&gt;/);
});

test('guard refresh and user confirmation cancellation leave drafts and server untouched', async () => {
  const a = app();
  await loadGuard(a);
  a.el('guard-attempts').value = '4';
  await a.el('guard-attempts').emit('input');
  a.run('window.confirm = () => false');
  await a.el('guard-refresh').click();
  a.el('guard-user-id').value = '123';
  await a.el('guard-user-reset').click();
  assert.equal(a.requests.length, 1);
  assert.equal(a.el('guard-attempts').value, '4');
  assert.equal(a.run('_guardDirty'), true);
  a.run('window.confirm = () => true');
  a.replies.push(guardSnapshot());
  await a.el('guard-refresh').click();
  assert.equal(a.el('guard-attempts').value, 3);
  assert.equal(a.run('_guardDirty'), false);
});

test('guard rejects malformed save replies without losing a valid editable draft', async () => {
  const a = app();
  await loadGuard(a);
  a.el('guard-action').value = 'log';
  await a.el('guard-action').emit('change');
  a.replies.push({ ok: true });
  await a.el('guard-save').click();
  assert.match(a.el('guard-msg').textContent, /响应格式错误/);
  assert.equal(a.el('guard-action').value, 'log');
  assert.equal(a.run('_guardData.config.action'), 'block');
  assert.equal(a.run('_guardDirty'), true);
  assert.equal(a.el('guard-save').disabled, false);
});

function navigationApp(legacy = '') {
  const a = app();
  const html = fs.readFileSync(path.join(__dirname, '../webapp/index.html'), 'utf8');
  const tabs = [...html.matchAll(/class="nav-item[^"]*" data-tab="([^"]+)" title="([^"]+)"/g)]
    .map(match => ({ tab: match[1], title: match[2] }));
  a.run(`
    localStorage = { getItem: () => ${JSON.stringify(legacy)}, setItem() {} };
    document.documentElement = new Element();
    document.body = new Element();
    var navItems = ${JSON.stringify(tabs)}.map(({ tab, title }) => {
      const item = new Element('button'); item.dataset = { tab }; item.title = title;
      if (tab === 'settings') item.classList.add('active');
      return item;
    });
    var panels = navItems.map(item => document.getElementById('tab-' + item.dataset.tab));
    panels[0].classList.add('active');
    document.querySelectorAll = selector => selector === '.nav-item' ? navItems : selector === '.tab' ? panels : [];
    document.querySelector = selector => selector === '.nav-item.active' ? navItems.find(item => item.classList.contains('active')) : null;
    document.events = {};
    document.addEventListener = (name, callback) => { (document.events[name] ||= []).push(callback); };
    window.matchMedia = () => ({ matches: false });
    window.addEventListener = () => {};
    window.scrollTo = () => {};
    document.getElementById('sidebar').querySelectorAll = () => navItems;
    var loads = {};
    var failedLoads = new Set();
    for (const name of ['loadStats', 'loadBanned', 'loadAutoReplies', 'loadFilters', 'loadForceSub', 'loadGuard', 'loadInterceptLogs', 'loadScheduledMessages', 'loadBroadcastEstimate', 'loadOpsUsers', 'loadQuickReplies', 'loadStaff', 'loadAuditLogs']) {
      globalThis[name] = () => { loads[name] = (loads[name] || 0) + 1; return !failedLoads.has(name); };
    }
    initSidebar();
    initTabs();
  `);
  return { ...a, tabs, nav: tab => a.run(`navItems.find(item => item.dataset.tab === ${JSON.stringify(tab)}).click()`) };
}

test('drawer starts closed regardless of legacy desktop preference', () => {
  for (const legacy of ['', 'collapsed', 'hidden']) {
    const a = navigationApp(legacy);
    assert.equal(a.el('sidebar').hidden, true, legacy);
    assert.equal(a.el('sidebar').inert, true);
    assert.equal(a.el('sidebar-reopen').hidden, false);
    assert.equal(a.el('sidebar-reopen').attributes['aria-expanded'], 'false');
  }
});

test('drawer repeatedly closes through button, backdrop, Escape and all 13 menu choices', async () => {
  const a = navigationApp();
  assert.equal(a.tabs.length, 13);
  assert.equal(new Set(a.tabs.map(item => item.tab)).size, 13);
  for (const closer of ['sidebar-hide', 'sidebar-backdrop', 'Escape']) {
    for (let round = 0; round < 3; round++) {
      await a.el('sidebar-reopen').click();
      assert.equal(a.el('sidebar').hidden, false);
      assert.equal(a.el('content').inert, true);
      assert.equal(a.el('sidebar-hide').focused, true);
      if (closer === 'Escape') a.run(`document.events.keydown[0]({ key: 'Escape', preventDefault() {} })`);
      else await a.el(closer).click();
      assert.equal(a.el('sidebar').hidden, true);
      assert.equal(a.el('content').inert, false);
      assert.equal(a.el('sidebar-reopen').focused, true);
    }
  }
  for (const { tab, title } of a.tabs) {
    await a.el('sidebar-reopen').click();
    await a.nav(tab);
    assert.equal(a.el('sidebar').hidden, true, tab);
    assert.equal(a.el('tab-' + tab).classList.contains('active'), true);
    assert.equal(a.run("navItems.filter(item => item.classList.contains('active')).length"), 1);
    assert.equal(a.run("navItems.filter(item => item.attributes['aria-current'] === 'page').length"), 1);
    assert.equal(a.el('current-page').textContent, title);
  }
});

test('returning to editor pages keeps draft values and does not reload or reset subviews', async () => {
  const a = navigationApp();
  for (const tab of ['auto-reply', 'filters', 'force-sub', 'guard', 'scheduled', 'quick-replies', 'staff']) {
    await a.nav(tab);
    a.el('welcome-text').value = 'unsaved draft';
    const before = a.run('JSON.stringify(loads)');
    await a.nav('settings');
    await a.nav(tab);
    assert.equal(a.run('JSON.stringify(loads)'), before, tab);
    assert.equal(a.el('welcome-text').value, 'unsaved draft');
  }
});

test('failed auto-reply deletion reports an error without closing the editor or reloading', async () => {
  const a = app();
  a.run(`var refreshed = false; var reset = false;
    loadAutoReplies = async () => { refreshed = true; };
    resetArForm = () => { reset = true; };
    _arEditId = 7;`);
  a.replies.push({ error: '离线删除失败' });
  await a.run('deleteAR(7)');
  assert.equal(a.run('refreshed'), false);
  assert.equal(a.run('reset'), false);
  assert.match(a.el('ar-list-msg').textContent, /离线删除失败/);
});

test('failed scheduled delete, toggle and bulk deletion retain selection and show a visible error', async () => {
  for (const operation of ['deleteSm(7)', 'toggleSm(7, false)', 'bulk']) {
    const a = app();
    a.run(`var refreshed = false; var reset = false;
      loadScheduledMessages = async () => { refreshed = true; };
      resetSmForm = () => { reset = true; };
      _smEditId = 7; _smSelected.add(7);`);
    a.replies.push({ error: '离线操作失败' });
    if (operation === 'bulk') await a.el('sm-bulk-delete').click();
    else await a.run(operation);
    assert.equal(a.run('refreshed'), false, operation);
    assert.equal(a.run('reset'), false, operation);
    assert.equal(a.run('_smSelected.has(7)'), true, operation);
    assert.match(a.el('sm-msg').textContent, /离线操作失败/);
  }
});

test('ban from logs reports request failure on the current logs page', async () => {
  const a = app();
  a.el('tab-logs').classList.add('active');
  a.replies.push({ error: '本地保存失败' });
  await a.run('banUser(123)');
  assert.match(a.el('logs-msg').textContent, /本地保存失败/);
});

test('a failed initial editor-page load can be retried by choosing that page again', async () => {
  const a = navigationApp();
  a.run(`failedLoads.add('loadQuickReplies');`);
  await a.nav('quick-replies');
  await a.nav('settings');
  await a.nav('quick-replies');
  assert.equal(a.run('loads.loadQuickReplies'), 2);
});
