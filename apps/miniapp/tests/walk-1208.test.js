// 12/08 连线上服务器走查找到的三处"用不了"：搜索框粘贴长标题被服务端拒收、查名单超时后反复重发、
// 导出记录名称和替代关系没带到结果页。依赖都用替身，不读 legal.js 或本机配置。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const AI_OFF = require('./helpers/ai-off.js');
const { parse } = require('./helpers/wxml.js');
const format = require('../utils/format.js');
const conditions = require('../utils/conditions.js');
const regions = require('../utils/regions.js');

const read = (file) => fs.readFileSync(path.join(__dirname, '..', file), 'utf8');
const flush = async (n = 6) => { for (let i = 0; i < n; i += 1) await new Promise((resolve) => setImmediate(resolve)); };
const event = (dataset) => ({ currentTarget: { dataset } });
const plain = (value) => JSON.parse(JSON.stringify(value));
const daywatch = { watchDay() {}, stopDay() {} };
const params = (url) => Object.fromEntries(new URL(url, 'https://test.invalid').searchParams);

function load(file, deps = {}, globals = {}) {
  let def;
  const module = { exports: {} };
  vm.runInNewContext(read(file), {
    module, setTimeout, clearTimeout,
    require(name) {
      if (Object.hasOwn(deps, name)) return deps[name];
      if (/(^|\/)pages\.js$/.test(name)) return require('./helpers/package-pages-default.js').pages;
      if (/ai-access\.js$/.test(name)) return AI_OFF;
      throw new Error(`${file} 缺少依赖 ${name}`);
    },
    Page(d) { def = d; }, Component(d) { def = d; }, ...globals,
  }, { filename: file });
  return def ? { ...def, data: plain(def.data), setData(values) { Object.assign(this.data, values); } } : module.exports;
}

function inputs(file) {
  const found = [];
  const visit = (node) => { if (node.tag === 'input') found.push(node); (node.children || []).forEach(visit); };
  visit(parse(read(file)));
  return found;
}

// ---- 搜索框：最多 50 个字，和服务端 /api/v1/search 的 q 上限一致 ----

function searchPage() {
  const calls = [];
  const page = load('pages/search/index.js', {
    '../../utils/regions.js': regions,
    '../../utils/api.js': { search: (p) => { calls.push(p); return Promise.resolve({ total: 0, total_all: 0, items: [] }); } },
    '../../utils/format.js': format, '../../utils/daywatch.js': daywatch, '../../utils/exporter.js': {},
    '../../utils/consent.js': { loginOpen: () => false }, '../../utils/subscribe.js': { remindOpen: () => true }, '../../utils/conditions.js': conditions,
    '../../utils/coverage.js': { loadCoverage: () => Promise.resolve({}), notCoveredNames: () => '', allUncovered: () => [] },
  }, { wx: {} });
  return { page, calls };
}

test('搜索框最多输入 50 个字（服务端 q 上限）：粘贴整条长标题只留前 50 个字，不再被拒收', () => {
  const { page } = searchPage();
  const [box] = inputs('pages/search/index.wxml').filter((n) => /search-input/.test(n.attrs.class || ''));
  assert.equal(box.attrs.maxlength, '{{qMax}}');
  assert.equal(page.data.qMax, 50);
  // 服务端的上限写在后台接口参数里；两边要一起改
  assert.match(read('../../backend/src/youju/api/v1.py'), /q: Annotated\[str \| None, Query\(max_length=50, description="标题或文号关键词"\)\]/);
});

test('输入事件超过 50 个字（输入框的限制没拦住时）也只取前 50 个字去查，并把输入框里的换成截短的', async () => {
  const { page, calls } = searchPage();
  page.onLoad({}); await flush();
  const long = '生态环境部关于二〇二六年十一月一日至十一月三十日作出的海洋工程建设项目生态环境影响评价文件审批决定的公告';
  assert.ok(Array.from(long).length > 50);
  assert.equal(page.onInput({ detail: { value: long } }), long.slice(0, 50));
  assert.equal(page.data.q, long.slice(0, 50));
  await new Promise((resolve) => setTimeout(resolve, 350)); await flush();
  assert.equal(calls.at(-1).q, long.slice(0, 50));
  // 没超不返回，输入框照常
  assert.equal(page.onInput({ detail: { value: '高新技术企业' } }), undefined);
  assert.equal(page.data.q, '高新技术企业');
  // 按字符截：第 50 个字是表情时不拆成半个
  const emoji = `${'甲'.repeat(49)}😀😀`;
  assert.equal(page.onInput({ detail: { value: emoji } }), `${'甲'.repeat(49)}😀`);
  clearTimeout(page.inputTimer);
});

test('网址带进来的关键词（旧的转发、关注）超过 50 个字时只取前 50 个字去查', async () => {
  const { page, calls } = searchPage();
  const long = '关于组织开展二〇二六年度省级专精特新中小企业认定和已认定企业复核工作以及优质中小企业梯度培育工作的通知';
  assert.ok(Array.from(long).length > 50);
  page.onLoad({ q: encodeURIComponent(long) }); await flush();
  assert.equal(page.data.q, long.slice(0, 50));
  assert.equal(calls.at(-1).q, long.slice(0, 50));
  // 不超过的照旧
  const short = searchPage();
  short.page.onLoad({ q: encodeURIComponent('高新技术企业') }); await flush();
  assert.equal(short.calls.at(-1).q, '高新技术企业');
});

test('查名单的输入框最多 100 个字，和服务端查名单的上限一致', () => {
  const [box] = inputs('pages/lists/index.wxml').filter((n) => /search-input/.test(n.attrs.class || ''));
  assert.equal(box.attrs.maxlength, '100');
  assert.match(read('../../backend/src/youju/api/v1.py'), /Query\(min_length=2, max_length=100, description="企业全称（也认统一社会信用代码）"\)/);
});

// ---- 查名单（自建服务器）：最多等 30 秒，超时不重发 ----

function https() {
  const requests = []; const timers = []; let next = 1;
  const storage = new Map([['youjuSession', { token: 'ys1.t', expiresAt: Date.now() + 3600e3 }]]);
  const wx = {
    request(options) { requests.push(options); },
    login() { throw new Error('凭证已有，不该再登录'); },
    getStorageSync: (key) => storage.get(key), setStorageSync: (key, value) => storage.set(key, value), removeStorageSync: (key) => storage.delete(key),
    showLoading() {}, hideLoading() {},
  };
  // 定时器由测试手动触发：不真等 15、30 秒
  const setTimer = (fn, delay) => { const id = next; next += 1; timers.push({ id, fn, delay }); return id; };
  const clearTimer = (id) => { const i = timers.findIndex((t) => t.id === id); if (i >= 0) timers.splice(i, 1); };
  const module = { exports: {} };
  vm.runInNewContext(read('utils/api.js'), {
    module, Date, Math, Promise, setTimeout: setTimer, clearTimeout: clearTimer, wx,
    require(name) {
      if (name === './config.js') return { apiBaseUrl: 'https://api.example.com', cloudEnv: '', cloudService: 'api' };
      if (name === '../mock/data.js' || name === './mockSearch.js' || name === './format.js') return {};
      throw new Error(`未提供依赖 ${name}`);
    },
  }, { filename: 'utils/api.js' });
  const fire = (delay) => {
    const i = timers.findIndex((t) => t.delay === delay);
    assert.ok(i >= 0, `没有 ${delay} 毫秒的定时器（现有 ${timers.map((t) => t.delay).join('、') || '无'}）`);
    const [timer] = timers.splice(i, 1);
    timer.fn();
  };
  return { api: module.exports, requests, timers, fire };
}

test('查名单最多等 30 秒；到时没回就报"查询超时"，不再重发', async () => {
  const h = https();
  const result = h.api.lookup('某某科技有限公司');
  await flush();
  assert.equal(h.requests.length, 1);
  assert.equal(h.requests[0].url, `https://api.example.com/api/v1/lists/lookup?q=${encodeURIComponent('某某科技有限公司')}`);
  assert.equal(h.requests[0].timeout, 30000);
  h.fire(30000);
  await assert.rejects(result, (err) => err.message === '查询超时，请稍后再试' && err.timeout === true);
  await flush();
  assert.equal(h.requests.length, 1);
  assert.deepEqual(h.timers.map((t) => t.delay), []);
});

test('查名单：微信自己报超时也不重发；没连上、网关 502 照旧重试', async () => {
  const h = https();
  const first = h.api.lookup('某某科技有限公司');
  await flush();
  h.requests[0].fail({ errMsg: 'request:fail timeout' });
  await assert.rejects(first, (err) => err.message === '查询超时，请稍后再试');
  await flush();
  assert.equal(h.requests.length, 1);

  const second = h.api.lookup('某某科技有限公司');
  await flush();
  h.requests[1].fail({ errMsg: 'request:fail ssl hand shake error' });
  await flush();
  h.fire(1500);
  await flush();
  assert.equal(h.requests.length, 3);
  h.requests[2].success({ statusCode: 502, data: '' });
  await flush();
  h.fire(3000);
  await flush();
  assert.equal(h.requests.length, 4);
  h.requests[3].success({ statusCode: 200, data: { items: [], similar: [] } });
  assert.deepEqual(plain(await second), { items: [], similar: [] });
});

test('查名单：服务端的答复（如 422）照原话报，不改成"查询超时"', async () => {
  const h = https();
  const result = h.api.lookup('某某');
  await flush();
  h.requests[0].success({ statusCode: 422, data: { detail: '请输入企业全称' } });
  await assert.rejects(result, (err) => err.message === '请输入企业全称' && err.status === 422);
});

test('别的读请求不变：照旧等 15 秒，超时按原来的规则重发', async () => {
  const h = https();
  const result = h.api.request('/api/v1/search', { q: '高企' });
  await flush();
  assert.equal(h.requests[0].timeout, 15000);
  h.fire(15000);
  await flush();
  h.fire(1500);
  await flush();
  assert.equal(h.requests.length, 2);
  h.requests[1].success({ statusCode: 200, data: { items: [] } });
  assert.deepEqual(plain(await result), { items: [] });
});

// ---- 导出记录：名称和替代关系带到结果页 ----

function exporterWith(routes) {
  const module = { exports: {} };
  vm.runInNewContext(read('utils/exporter.js'), {
    module, Date, Promise,
    require(name) {
      if (name === './api.js') return { isLive: () => true };
      if (name === './format.js') return format;
      if (name === './exports.js') return {};
      throw new Error(`未提供依赖 ${name}`);
    },
    wx: { navigateTo: (o) => { routes.push(o.url); o.success(); }, showToast() {} },
  }, { filename: 'utils/exporter.js' });
  return module.exports;
}

test('previewDocs 把导出记录名称和要替代的记录编号带到结果页；没给就不带', async () => {
  const routes = [];
  const exporter = exporterWith(routes);
  await exporter.previewDocs(['12', '34'], { label: '“高企” · 江苏 · 申报通知', replaces: 1765180800123, current: true });
  assert.deepEqual(params(routes[0]), { ids: '12,34', current: '1', label: '“高企” · 江苏 · 申报通知', replaces: '1765180800123' });
  await exporter.previewDocs(['12']);
  assert.deepEqual(params(routes[1]), { ids: '12', current: '0' });
  // 名称里的 %、&、= 原样带过去
  await exporter.previewDocs(['12'], { label: '增长 20% & 以上=达标' });
  assert.equal(params(routes[2]).label, '增长 20% & 以上=达标');
  // 编号不是正整数的不带
  await exporter.previewDocs(['12'], { replaces: 'demo0' });
  await exporter.previewDocs(['12'], { replaces: -1 });
  assert.deepEqual([params(routes[3]), params(routes[4])], [{ ids: '12', current: '0' }, { ids: '12', current: '0' }]);
});

test('名称最多 80 个字（超了截短加"…"）；表情不拆成半个，别处截出来的半个去掉，不会让跳转报错', async () => {
  const routes = [];
  const exporter = exporterWith(routes);
  await exporter.previewDocs(['1'], { label: '甲'.repeat(100) });
  assert.equal(params(routes[0]).label, `${'甲'.repeat(79)}…`);
  await exporter.previewDocs(['1'], { label: `${'乙'.repeat(78)}😀😀😀` });
  assert.equal(params(routes[1]).label, `${'乙'.repeat(78)}😀…`);
  // 正好 80 个字的不截
  await exporter.previewDocs(['1'], { label: `${'丁'.repeat(78)}😀😀` });
  assert.equal(params(routes[2]).label, `${'丁'.repeat(78)}😀😀`);
  // 详情页按 UTF-16 截 30 个字，可能截出半个表情
  await exporter.previewDocs(['1'], { label: `${'丙'.repeat(29)}😀`.slice(0, 30) });
  assert.equal(params(routes[3]).label, '丙'.repeat(29));
});

function resultsPage(saved) {
  return load('pages/results/index.js', {
    '../../utils/api.js': { exportPreview: () => Promise.resolve({ kind: 'catalogue', title: '本次所选文件目录', revision: 'r1', total: 1, items: [] }) },
    '../../utils/exporter.js': { exportDocs: (ids, opts) => { saved.push({ ids, opts }); return Promise.resolve(true); } },
    '../../utils/format.js': format,
  }, { wx: {} });
}

test('结果页保存：导出记录用带来的名称，从导出记录进来的替代那一条；没带名称时照旧用结果标题', async () => {
  const saved = [];
  const page = resultsPage(saved);
  page.onLoad({ ids: '12%2C34', current: '1', label: encodeURIComponent('“高企” · 江苏 · 申报通知'), replaces: '1765180800123' });
  await page.onShow();
  await page.save();
  assert.deepEqual(plain(saved[0].ids), ['12', '34']);
  assert.equal(saved[0].opts.label, '“高企” · 江苏 · 申报通知');
  assert.equal(saved[0].opts.replaces, 1765180800123);
  assert.equal(saved[0].opts.revision, 'r1');

  const other = resultsPage(saved);
  other.onLoad({ ids: '56', current: '0' });
  await other.onShow();
  await other.save();
  assert.equal(saved[1].opts.label, '本次所选文件目录');
  assert.equal(saved[1].opts.replaces, undefined);

  // 编号不对的不替代；名称解不开的原样用
  const odd = resultsPage(saved);
  odd.onLoad({ ids: '56', label: '增长 20%', replaces: '12ab' });
  await odd.onShow();
  await odd.save();
  assert.equal(saved[2].opts.label, '增长 20%');
  assert.equal(saved[2].opts.replaces, undefined);
});

test('导出记录页：查看、查看当前结果都带上这条记录的名称和编号', () => {
  const previews = [];
  const record = { id: 1765180800123, label: '“高企” · 江苏 · 申报通知', ids: ['12', '34'], count: 2, format: 'xlsx', size: 2048, at: '2026-12-08T08:00:00.000Z', path: '/local/有据导出_x.xlsx' };
  const page = load('pages/files/index.js', {
    '../../utils/api.js': { isLive: () => true }, '../../utils/format.js': { shortTime: () => '' },
    '../../utils/exports.js': { list: () => [record] },
    '../../utils/exporter.js': { exists: () => true, removeFiles: () => 0, previewDocs: (ids, opts) => { previews.push({ ids, opts }); return Promise.resolve(true); } },
  }, { wx: { showToast() {} } });
  page.onShow();
  page.open(event({ index: 0 }));
  page.reexport(event({ index: 0 }));
  assert.deepEqual(plain(previews), [
    { ids: ['12', '34'], opts: { current: true, label: '“高企” · 江苏 · 申报通知', replaces: 1765180800123 } },
    { ids: ['12', '34'], opts: { current: true, label: '“高企” · 江苏 · 申报通知', replaces: 1765180800123 } },
  ]);
});

test('截止页导出一份：记录名称用这份文件的标题（超过 30 个字截短），不再都叫"截止"', () => {
  const previews = [];
  const page = load('pages/report/index.js', {
    '../../utils/api.js': {}, '../../utils/regions.js': regions,
    '../../utils/exporter.js': { previewDocs: (ids, opts) => { previews.push({ ids, opts }); return Promise.resolve(true); } },
    '../../utils/format.js': format, '../../utils/daywatch.js': daywatch,
    '../../utils/cache.js': { readCache: () => null, writeCache() {}, cachedLabel: () => '' },
  }, { getApp: () => ({ globalData: {} }), wx: {} });
  const long = '关于组织开展二〇二六年度省级专精特新中小企业认定和复核工作的通知';
  page.exportOne(event({ id: '77', title: '关于申报高新技术企业的通知' }));
  page.exportOne(event({ id: '78', title: long }));
  page.exportOne(event({ id: '79' }));
  assert.deepEqual(plain(previews), [
    { ids: ['77'], opts: { label: '关于申报高新技术企业的通知' } },
    { ids: ['78'], opts: { label: `${long.slice(0, 30)}…` } },
    { ids: ['79'], opts: { label: '截止' } },
  ]);
  assert.match(read('pages/report/index.wxml'), /data-id="\{\{item\.docId\}\}" data-title="\{\{item\.title\}\}" catchtap="exportOne">导出<\/text>/);
});
