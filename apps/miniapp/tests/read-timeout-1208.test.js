// HTTPS 模式（2.0 自建服务器）读数据总共最多等约 30 秒：每次最多 15 秒，超时再发一次、只等到 30 秒为止，然后报错；
// 写操作不变；云托管模式照旧 90 秒。顺带：请求参数里的半个字、结果页收事件出错、关注名称按字截。
// 依赖都用替身，不读 legal.js 或本机配置；定时器用假时钟，不真等。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const AI_OFF = require('./helpers/ai-off.js');
const format = require('../utils/format.js');
const conditions = require('../utils/conditions.js');
const regions = require('../utils/regions.js');
const advisor = require('../utils/advisor.js');

const read = (file) => fs.readFileSync(path.join(__dirname, '..', file), 'utf8');
const flush = async (n = 6) => { for (let i = 0; i < n; i += 1) await new Promise((resolve) => setImmediate(resolve)); };
const plain = (value) => JSON.parse(JSON.stringify(value));

function load(file, deps = {}, globals = {}) {
  let def;
  const module = { exports: {} };
  vm.runInNewContext(read(file), {
    module, setTimeout, clearTimeout, Promise,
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

function fakeClock() {
  const clock = { now: 0, timers: new Map(), seq: 0 };
  clock.Date = { now: () => clock.now };
  clock.setTimeout = (fn, ms) => { clock.seq += 1; clock.timers.set(clock.seq, { fn, at: clock.now + ms }); return clock.seq; };
  clock.clearTimeout = (id) => { clock.timers.delete(id); };
  return clock;
}

// 按时间先后触发定时器，直到没有定时器
async function drive(clock) {
  for (let i = 0; i < 200; i += 1) {
    await flush();
    if (!clock.timers.size) return;
    const [id, timer] = [...clock.timers.entries()].sort((a, b) => a[1].at - b[1].at)[0];
    clock.timers.delete(id);
    clock.now = Math.max(clock.now, timer.at);
    timer.fn();
  }
}

async function outcome({ api, clock }, call) {
  let result;
  call(api).then((value) => { result = { value }; }, (error) => { result = { error }; });
  await drive(clock);
  return { ...result, at: clock.now };
}

// 每次请求怎么回：{ after: 毫秒, code } 返回状态码；{ after, fail: true } 调用失败；null 一直不回。
// mode 'https'：连自建服务器（wx.request，已有登录凭证）；'cloud'：走云托管（callContainer）
function retryApi(plan, mode = 'https') {
  const clock = fakeClock();
  const sent = [];
  const answer = (o, fail) => {
    sent.push({ at: clock.now, method: o.method, url: o.url || o.path, timeout: o.timeout });
    const step = plan.shift();
    if (!step) return;
    clock.setTimeout(() => (step.fail
      ? fail({ errMsg: step.errMsg || 'request:fail' })
      : o.success({ statusCode: step.code, data: step.data || (step.code === 200 ? { ok: 1 } : {}) })), step.after);
  };
  const storage = new Map([['youjuSession', { token: 'ys1.t', expiresAt: 3600e3 }]]);
  const api = load('utils/api.js', {
    './config.js': mode === 'https'
      ? { apiBaseUrl: 'https://api.example.com', cloudEnv: '', cloudService: 'api', devBaseUrl: '', templates: {} }
      : { cloudEnv: 'prod-test', cloudService: 'api', devBaseUrl: '', templates: {} },
    '../mock/data.js': {}, './mockSearch.js': { mockSearch() {} }, './format.js': format,
  }, {
    Date: clock.Date, setTimeout: clock.setTimeout, clearTimeout: clock.clearTimeout,
    wx: {
      request: (o) => answer(o, o.fail),
      cloud: { callContainer: (o) => answer(o, o.fail) },
      login() { throw new Error('凭证已有，不该再登录'); },
      getStorageSync: (key) => storage.get(key), setStorageSync: (key, value) => storage.set(key, value), removeStorageSync: (key) => storage.delete(key),
      showLoading() {}, hideLoading() {},
    },
  });
  return { api, clock, sent, at: () => sent.map((s) => s.at), timeouts: () => sent.map((s) => s.timeout) };
}

test('读数据（HTTPS）：每次最多等 15 秒，超时就再发一次、只等到第一次发出后 30 秒，然后报错', async () => {
  let s = retryApi([null, null, null]);
  let r = await outcome(s, (api) => api.request('/api/v1/calendar'));
  assert.equal(r.error && r.error.timeout, true);
  assert.deepEqual(s.at(), [0, 16500]);
  assert.deepEqual(s.timeouts(), [15000, 13500]);
  assert.equal(r.at, 30000);
  // 第二次回来了就照常用
  s = retryApi([null, { after: 300, code: 200 }]);
  r = await outcome(s, (api) => api.request('/api/v1/calendar'));
  assert.deepEqual(r.value, { ok: 1 });
  assert.deepEqual(s.at(), [0, 16500]);
  // 调用方自己定的时间不到 1 秒时照它的等，不抬到 1 秒
  s = retryApi([]);
  r = await outcome(s, (api) => api.request('/api/v1/calendar', null, { timeout: 500 }));
  assert.equal(r.error && r.error.timeout, true);
  assert.deepEqual(s.at(), [0, 2000, 5500, 11000, 19500]);
  assert.deepEqual(s.timeouts(), [500, 500, 500, 500, 500]);
  assert.equal(r.at, 20000);
  // 先很快失败、再超时：后面那次只等到 30 秒为止，总共不超过 30 秒
  s = retryApi([{ after: 200, fail: true }, null, null]);
  r = await outcome(s, (api) => api.request('/api/v1/calendar'));
  assert.equal(r.error && r.error.timeout, true);
  assert.deepEqual(s.at(), [0, 1700, 19700]);
  assert.deepEqual(s.timeouts(), [15000, 15000, 10300]);
  assert.equal(r.at, 30000);
});

test('读数据（HTTPS）：网关 502/503/504、没连上也只在 30 秒里按 1.5、3、5、8、10 秒的间隔重试，剩下不到 1 秒时那次按 1 秒等；404 等不重试', async () => {
  let s = retryApi(Array.from({ length: 20 }, () => ({ after: 0, code: 503 })));
  let r = await outcome(s, (api) => api.request('/api/v1/calendar'));
  assert.equal(r.error.status, 503);
  assert.deepEqual(s.at(), [0, 1500, 4500, 9500, 17500, 27500]);
  // 最后一次只剩 2.5 秒
  assert.equal(s.timeouts().at(-1), 2500);
  assert.equal(r.at, 27500);
  // 第 5 次 2 秒后才回 503，第 6 次在 29.5 秒发出、只剩 0.5 秒：按 1 秒等，不发只等几百毫秒的请求
  s = retryApi([...Array.from({ length: 4 }, () => ({ after: 0, code: 503 })), { after: 2000, code: 503 }, null]);
  r = await outcome(s, (api) => api.request('/api/v1/calendar'));
  assert.equal(r.error && r.error.timeout, true);
  assert.deepEqual(s.at(), [0, 1500, 4500, 9500, 17500, 29500]);
  assert.equal(s.timeouts().at(-1), 1000);
  assert.equal(r.at, 30500);
  s = retryApi([{ after: 100, code: 502 }, { after: 100, fail: true }, { after: 100, code: 200 }]);
  r = await outcome(s, (api) => api.request('/api/v1/calendar'));
  assert.deepEqual(r.value, { ok: 1 });
  assert.deepEqual(s.at(), [0, 1600, 4700]);
  s = retryApi([{ after: 100, code: 404 }, { after: 100, code: 200 }]);
  r = await outcome(s, (api) => api.request('/api/v1/calendar'));
  assert.equal(r.error.status, 404);
  assert.deepEqual(s.at(), [0]);
});

test('查名单（HTTPS）：照旧最多等 30 秒、超时不重发；先没连上再发的那次只等到第一次发出后 30 秒', async () => {
  let s = retryApi([null]);
  let r = await outcome(s, (api) => api.lookup('某某科技有限公司'));
  assert.equal(r.error.message, '查询超时，请稍后再试');
  assert.deepEqual(s.at(), [0]);
  assert.deepEqual(s.timeouts(), [30000]);
  s = retryApi([{ after: 200, fail: true }, null]);
  r = await outcome(s, (api) => api.lookup('某某科技有限公司'));
  assert.equal(r.error.message, '查询超时，请稍后再试');
  assert.deepEqual(s.at(), [0, 1700]);
  assert.deepEqual(s.timeouts(), [30000, 28300]);
  assert.equal(r.at, 30000);
});

test('附件分段、工具结果文件、AI 开放状态（HTTPS）也是总共 30 秒为止', async () => {
  for (const call of [
    (api) => api.attachmentPart('7', 'abcdef0123456789', 0),
    (api) => api.advisorTaskPart('9', 0),
    (api) => api.advisorMode(),
  ]) {
    const s = retryApi([null, null, null]);
    const r = await outcome(s, call);
    assert.equal(r.error && r.error.timeout, true);
    assert.deepEqual(s.at(), [0, 16500]);
    assert.deepEqual(s.timeouts(), [15000, 13500]);
    assert.equal(r.at, 30000);
  }
  // 首页的申报季日期：取不到当作没有（返回 null），同样 30 秒为止
  const s = retryApi([null, null, null]);
  const r = await outcome(s, (api) => api.advisorSeason());
  assert.equal(r.value, null);
  assert.deepEqual(s.at(), [0, 16500]);
  assert.deepEqual(s.timeouts(), [15000, 13500]);
  assert.equal(r.at, 30000);
});

test('写操作（HTTPS）照旧只发一次、不重试', async () => {
  const s = retryApi([null, { after: 100, code: 200 }]);
  const r = await outcome(s, (api) => api.createFollow('关注名', { q: '高新' }));
  assert.equal(r.error && r.error.timeout, true);
  assert.equal(s.sent.length, 1);
  assert.equal(s.sent[0].method, 'POST');
  assert.equal(s.sent[0].timeout, 15000);
});

test('云托管模式不变：读数据照旧 90 秒为止，最后一次也等满 15 秒（不按剩下的时间截）', async () => {
  const s = retryApi([...Array.from({ length: 11 }, () => ({ after: 0, code: 503 })), null], 'cloud');
  // 附件分段不先问 admin，直接走接口服务的重试
  const r = await outcome(s, (api) => api.attachmentPart('7', 'abcdef0123456789', 0));
  assert.equal(r.error && r.error.timeout, true);
  assert.deepEqual(s.at(), [0, 1500, 4500, 9500, 17500, 27500, 37500, 47500, 57500, 67500, 77500, 87500]);
  assert.ok(s.timeouts().every((t) => t === 15000));
  assert.equal(r.at, 102500);
});

test('请求参数里有半个字（单独的代理字符）：去掉再发，不再整个请求发不出去；完整的表情照常', async () => {
  const s = retryApi([{ after: 0, code: 200 }, { after: 0, code: 200 }, { after: 0, code: 200 }]);
  await outcome(s, (api) => api.request('/api/v1/search', { q: '高新\uD83D', page: 0, empty: '', none: null }));
  assert.equal(s.sent[0].url, `https://api.example.com/api/v1/search?q=${encodeURIComponent('高新')}&page=0`);
  // 只有半个字的参数去掉后空了：不带这个参数
  await outcome(s, (api) => api.request('/api/v1/search', { q: '\uDE00' }));
  assert.equal(s.sent[1].url, 'https://api.example.com/api/v1/search');
  await outcome(s, (api) => api.lookup('某某😀科技'));
  assert.equal(s.sent[2].url, `https://api.example.com/api/v1/lists/lookup?q=${encodeURIComponent('某某😀科技')}`);
});

test('结果页：拿事件通道出错也照常打开，导出记录照旧用结果标题、新增一条', () => {
  const page = load('pages/results/index.js', {
    '../../utils/api.js': { exportPreview: () => new Promise(() => {}) },
    '../../utils/exporter.js': { RECORD_EVENT: 'exportRecord', exportDocs: () => Promise.resolve(true) },
    '../../utils/format.js': format,
  }, { wx: {} });
  page.getOpenerEventChannel = () => { throw new Error('事件通道出错'); };
  page.onLoad({ ids: '12%2C34', current: '1' });
  assert.deepEqual(plain(page.ids), ['12', '34']);
  assert.equal(page.data.current, true);
  assert.equal(page.label, '');
  assert.equal(page.replaces, undefined);
  const odd = load('pages/results/index.js', {
    '../../utils/api.js': { exportPreview: () => new Promise(() => {}) },
    '../../utils/exporter.js': { RECORD_EVENT: 'exportRecord', exportDocs: () => Promise.resolve(true) },
    '../../utils/format.js': format,
  }, { wx: {} });
  odd.getOpenerEventChannel = () => ({ on() { throw new Error('收事件出错'); } });
  odd.onLoad({ ids: '56', mode: 'advisor' });
  assert.equal(odd.data.advisor, true);
});

// 39 个字 + 一个表情 + 一个字：截到 40 个字时表情留整个，不截成半个
const LONG_NAME = `${'高'.repeat(39)}😀尾`;

test('搜索页关注：自己改的名称超过 40 个字时按字截，不把表情截成半个', async () => {
  const created = [];
  const page = load('pages/search/index.js', {
    '../../utils/regions.js': regions,
    '../../utils/api.js': {
      search: () => Promise.resolve({ total: 0, total_all: 0, items: [] }),
      createFollow: (name, c) => { created.push({ name, c }); return Promise.resolve({ id: 1 }); },
    },
    '../../utils/format.js': format, '../../utils/daywatch.js': { watchDay() {}, stopDay() {} }, '../../utils/exporter.js': {},
    '../../utils/consent.js': { loginOpen: () => true, ensureConsent: () => Promise.resolve(true) },
    '../../utils/subscribe.js': { remindOpen: () => false, requestOnce: () => Promise.resolve() }, '../../utils/conditions.js': conditions,
    '../../utils/coverage.js': { loadCoverage: () => Promise.resolve({}), notCoveredNames: () => '', allUncovered: () => [] },
  }, { wx: { showModal: (m) => m.success({ confirm: true, content: LONG_NAME }), showToast() {} } });
  page.onLoad({ q: encodeURIComponent('高新') }); await flush();
  page.follow(); await flush();
  assert.equal(created.length, 1);
  assert.equal(created[0].name, `${'高'.repeat(39)}😀`);
  assert.equal(Array.from(created[0].name).length, 40);
});

test('我的数据改关注名称：超过 40 个字时按字截，不把表情截成半个', async () => {
  const renamed = [];
  const page = load('pages/my-data/index.js', {
    '../../utils/api.js': {
      renameFollow: (id, name) => { renamed.push({ id, name }); return Promise.resolve(); },
      myData: () => new Promise(() => {}),
    },
    '../../utils/conditions.js': conditions,
    '../../utils/consent.js': { loginOpen: () => true, remindAny: () => false, withdrawAccount: () => Promise.resolve(false) },
    '../../utils/advisor.js': advisor,
  }, { wx: { showModal: (m) => m.success({ confirm: true, content: LONG_NAME }), showToast() {} } });
  page.rename({ currentTarget: { dataset: { id: 7, name: '旧名称' } } }); await flush();
  assert.deepEqual(plain(renamed), [{ id: 7, name: `${'高'.repeat(39)}😀` }]);
  // 原名已经是这 40 个字、只在后面多打了字：截完和原名一样，不发改名请求
  page.rename({ currentTarget: { dataset: { id: 8, name: `${'高'.repeat(39)}😀` } } }); await flush();
  assert.equal(renamed.length, 1);
});
