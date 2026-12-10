// HTTPS 模式（2.0 自建服务器）：一次请求已经按超时报错后就停下。还没发出的不再发（登录慢、回 401 后重新登录
// 再发的那次都算），已经发出的叫停，免得用户看到"网络不太好"以为没提交、后台却把写操作补发出去，再点就交了两次。
// 切到后台时定时器会停：回到前台时登录先回来、超时的定时器后到，也按钟点不发、马上按超时报；发出的那次只等到期限为止。
// 登录没成功时（没带凭证）回的 401 不清本地存的凭证（可能是别的请求刚登录好存下的）。
// 我的数据：改名、删除的结果回来时已经离开页面，就不在别的页面上弹提示、不刷新（本机记录照样清）。
// 依赖都用替身，不读 legal.js 或本机配置；定时器用假时钟，不真等。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const AI_OFF = require('./helpers/ai-off.js');
const format = require('../utils/format.js');
const conditions = require('../utils/conditions.js');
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

const SESSION = 'youjuSession';
const LOGIN = '/api/v1/auth/login';
const FOLLOWS = '/api/v1/me/follows';

// 连自建服务器的 api.js。respond(req) 决定每个 wx.request 怎么回：{ after, code, data } 回状态码，
// { after, fail: true } 调用失败，null 一直不回。wx.login 等 loginDelay 毫秒后给 code。
// 叫停（abort）只做记录、不拦后面的回调：用来确认就算回调还是来了，也不会再重新登录、重发；
// abortFails 时像微信一样叫停后马上回 fail（request:fail abort）。
// lag(ms)：api.js 自己的定时器晚多少毫秒才到（模拟切到后台时定时器停了），登录、请求的回调照常按时到
function httpsApi({ respond, stored = null, loginDelay = 0, at = [], abortFails = false, lag = () => 0 } = {}) {
  const clock = fakeClock();
  const sent = [];
  const logins = [];
  const storage = new Map(stored ? [[SESSION, stored]] : []);
  const wx = {
    login(o) {
      logins.push(clock.now);
      clock.setTimeout(() => o.success({ code: `c${logins.length}` }), loginDelay);
    },
    request(o) {
      const req = { at: clock.now, url: o.url.replace('https://api.example.com', ''), method: o.method, auth: (o.header && o.header.Authorization) || '', timeout: o.timeout, aborted: null };
      sent.push(req);
      const step = respond(req);
      if (step) {
        clock.setTimeout(() => (step.fail
          ? o.fail({ errMsg: 'request:fail' })
          : o.success({ statusCode: step.code, data: step.data || (step.code === 200 ? { ok: 1 } : {}) })), step.after);
      }
      return {
        abort() {
          if (req.aborted !== null) return;
          req.aborted = clock.now;
          if (abortFails) clock.setTimeout(() => o.fail({ errMsg: 'request:fail abort' }), 0);
        },
      };
    },
    getStorageSync: (key) => storage.get(key), setStorageSync: (key, value) => storage.set(key, value), removeStorageSync: (key) => storage.delete(key),
    showLoading() {}, hideLoading() {},
  };
  // 到某个时间点做点别的（比如别的请求刚登录好、存下新凭证）
  for (const [ms, fn] of at) clock.setTimeout(() => fn(storage), ms);
  const api = load('utils/api.js', {
    './config.js': { apiBaseUrl: 'https://api.example.com', cloudEnv: '', cloudService: 'api', devBaseUrl: '', templates: {} },
    '../mock/data.js': {}, './mockSearch.js': { mockSearch() {} }, './format.js': format,
  }, { Date: clock.Date, setTimeout: (fn, ms) => clock.setTimeout(fn, ms + lag(ms)), clearTimeout: clock.clearTimeout, wx });
  return { api, clock, sent, logins, storage, to: (url) => sent.filter((r) => r.url === url) };
}

async function outcome(h, call) {
  let result;
  call(h.api).then((value) => { result = { value }; }, (error) => { result = { error, at: h.clock.now }; });
  await drive(h.clock);
  return result;
}

const loggedIn = (token) => ({ after: 0, code: 200, data: { token, expiresIn: 3600 } });

test('写操作（HTTPS）：登录慢、15 秒到了已经报"网络不太好"：登录好了也不再把这次提交发出去', async () => {
  // wx.login 5 秒、登录接口 12 秒：17 秒才登录好，这次提交 15 秒时已经报超时
  const h = httpsApi({ loginDelay: 5000, respond: (r) => (r.url === LOGIN ? { ...loggedIn('t1'), after: 12000 } : { after: 100, code: 200 }) });
  const r = await outcome(h, (api) => api.createFollow('关注名称', {}));
  assert.equal(r.error && r.error.timeout, true);
  assert.equal(r.at, 15000);
  assert.equal(h.to(FOLLOWS).length, 0, '超时以后不该再发出这次提交');
  // 登录本身照常完成、存下凭证，下一次直接用
  assert.equal(h.storage.get(SESSION).token, 't1');
  // 登录 6 秒就好了：照常发出，只等剩下的 9 秒
  const quick = httpsApi({ loginDelay: 1000, respond: (r2) => (r2.url === LOGIN ? { ...loggedIn('t2'), after: 5000 } : { after: 100, code: 200 }) });
  const done = await outcome(quick, (api) => api.createFollow('关注名称', {}));
  assert.deepEqual(done.value, { ok: 1 });
  assert.deepEqual(quick.to(FOLLOWS).map((x) => [x.at, x.timeout, x.auth]), [[6000, 9000, 'Bearer t2']]);
});

test('写操作（HTTPS）：凭证过期回 401、重新登录跨过 15 秒：不再重发；超时以后才到的 401 也不再重新登录', async () => {
  // 14.9 秒回 401，重新登录要 3 秒：15 秒报超时，17.9 秒登录好以后不再重发
  let h = httpsApi({
    stored: { token: 'old', expiresAt: 3600e3 }, loginDelay: 1000,
    respond: (r) => (r.url === LOGIN ? { ...loggedIn('new'), after: 2000 } : { after: 14900, code: 401 }),
  });
  let r = await outcome(h, (api) => api.createFollow('关注名称', {}));
  assert.equal(r.error && r.error.timeout, true);
  assert.equal(r.at, 15000);
  assert.deepEqual(h.to(FOLLOWS).map((x) => x.auth), ['Bearer old'], '只发了一次（带旧凭证）');
  assert.equal(h.storage.get(SESSION).token, 'new', '重新登录照常完成，下次用新凭证');
  // 15 秒时叫停了还在等的那次；就算 401 还是在 16 秒回来了，也不再重新登录、不再重发
  h = httpsApi({ stored: { token: 'old', expiresAt: 3600e3 }, respond: (r2) => (r2.url === LOGIN ? loggedIn('new') : { after: 16000, code: 401 }) });
  r = await outcome(h, (api) => api.createFollow('关注名称', {}));
  assert.equal(r.error && r.error.timeout, true);
  assert.equal(h.to(FOLLOWS).length, 1);
  assert.equal(h.to(FOLLOWS)[0].aborted, 15000);
  assert.equal(h.logins.length, 0);
  assert.equal(h.to(LOGIN).length, 0);
  // 5 秒回 401、重新登录 2 秒：7 秒带新凭证重发，只等剩下的 8 秒
  h = httpsApi({
    stored: { token: 'old', expiresAt: 3600e3 }, loginDelay: 1000,
    respond: (r2) => (r2.url === LOGIN ? { ...loggedIn('new'), after: 1000 } : (r2.auth === 'Bearer old' ? { after: 5000, code: 401 } : { after: 100, code: 200 })),
  });
  r = await outcome(h, (api) => api.createFollow('关注名称', {}));
  assert.deepEqual(r.value, { ok: 1 });
  assert.deepEqual(h.to(FOLLOWS).map((x) => [x.at, x.timeout, x.auth]), [[0, 15000, 'Bearer old'], [7000, 8000, 'Bearer new']]);
  // 重发的那次一直没回：15 秒照常报超时，叫停的是重发的那次
  h = httpsApi({
    stored: { token: 'old', expiresAt: 3600e3 }, loginDelay: 1000,
    respond: (r2) => (r2.url === LOGIN ? { ...loggedIn('new'), after: 1000 } : (r2.auth === 'Bearer old' ? { after: 5000, code: 401 } : null)),
  });
  r = await outcome(h, (api) => api.createFollow('关注名称', {}));
  assert.equal(r.error && r.error.timeout, true);
  assert.equal(r.at, 15000);
  assert.deepEqual(h.to(FOLLOWS).map((x) => [x.at, x.aborted]), [[0, null], [7000, 15000]]);
});

test('超时报错时叫停还在等的请求：读数据每次都叫停，附件分段、导出也一样', async () => {
  const stored = { token: 't', expiresAt: 3600e3 };
  let h = httpsApi({ stored, respond: () => null });
  let r = await outcome(h, (api) => api.request('/api/v1/calendar'));
  assert.equal(r.error && r.error.timeout, true);
  assert.deepEqual(h.sent.map((x) => [x.at, x.aborted]), [[0, 15000], [16500, 30000]]);
  // 微信叫停后马上回 fail（request:fail abort）：已经按超时报过，不重复处理，照常 1.5 秒后再发一次
  h = httpsApi({ stored, respond: () => null, abortFails: true });
  r = await outcome(h, (api) => api.request('/api/v1/calendar'));
  assert.equal(r.error && r.error.timeout, true);
  assert.equal(r.at, 30000);
  assert.deepEqual(h.sent.map((x) => [x.at, x.timeout, x.aborted]), [[0, 15000, 15000], [16500, 13500, 30000]]);
  h = httpsApi({ stored, respond: () => null });
  r = await outcome(h, (api) => api.attachmentPart(5, 'v1', 0));
  assert.equal(r.error && r.error.timeout, true);
  assert.deepEqual(h.sent.map((x) => x.aborted), [15000, 30000]);
  h = httpsApi({ stored, respond: () => null });
  r = await outcome(h, (api) => api.exportFile([1, 2], 'xlsx'));
  assert.ok(r.error);
  assert.deepEqual(h.sent.map((x) => [x.url, x.aborted]), [['/api/v1/exports', 30000]]);
  // 正常回来的不叫停
  h = httpsApi({ stored, respond: () => ({ after: 200, code: 200 }) });
  r = await outcome(h, (api) => api.request('/api/v1/calendar'));
  assert.deepEqual(r.value, { ok: 1 });
  assert.equal(h.sent[0].aborted, null);
});

test('登录没成功、没带凭证发出去回 401：不清掉别的请求刚存下的新凭证，重发时就用它', async () => {
  // 1 秒时登录失败，这次提交不带凭证发出；2 秒时别的请求登录好、存下 fresh；3 秒这次回 401
  const h = httpsApi({
    at: [[2000, (storage) => storage.set(SESSION, { token: 'fresh', expiresAt: 3600e3 })]],
    respond: (r) => {
      if (r.url === LOGIN) return { after: 1000, code: 500 };
      return r.auth ? { after: 100, code: 200 } : { after: 2000, code: 401 };
    },
  });
  const r = await outcome(h, (api) => api.createFollow('关注名称', {}));
  assert.deepEqual(r.value, { ok: 1 });
  assert.equal(h.storage.get(SESSION).token, 'fresh', '别的请求存下的新凭证不该被清掉');
  assert.deepEqual(h.to(FOLLOWS).map((x) => x.auth), ['', 'Bearer fresh']);
  assert.equal(h.to(LOGIN).length, 1, '有新凭证就不用再登录');
});

test('切到后台时超时的定时器停了，回到前台登录先回来：已过期限就不发出这次提交，马上按超时报', async () => {
  // 15 秒的超时定时器在后台停了 3 秒、18 秒才到；登录 16 秒回来：这时已过 15 秒的期限，不发，16 秒就报超时
  const late = (ms) => (ms === 15000 ? 3000 : 0);
  let h = httpsApi({ loginDelay: 1000, lag: late, respond: (r) => (r.url === LOGIN ? { ...loggedIn('t1'), after: 15000 } : { after: 100, code: 200 }) });
  let r = await outcome(h, (api) => api.createFollow('关注名称', {}));
  assert.equal(r.error && r.error.timeout, true);
  assert.equal(r.at, 16000, '不等后到的定时器');
  assert.equal(h.to(FOLLOWS).length, 0, '过了期限不该再发出这次提交');
  // 回 401 后重新登录、登录好时已过期限：也不重发，登录好就报超时
  h = httpsApi({
    stored: { token: 'old', expiresAt: 3600e3 }, loginDelay: 1000, lag: late,
    respond: (r2) => (r2.url === LOGIN ? { ...loggedIn('new'), after: 2000 } : { after: 13000, code: 401 }),
  });
  r = await outcome(h, (api) => api.createFollow('关注名称', {}));
  assert.equal(r.error && r.error.timeout, true);
  assert.equal(r.at, 16000);
  assert.deepEqual(h.to(FOLLOWS).map((x) => x.auth), ['Bearer old'], '16 秒登录好时已过期限，不重发');
  // 401 到的时候已过期限（16 秒到，定时器还停着）：清掉旧凭证，但不再重新登录，马上报超时
  h = httpsApi({ stored: { token: 'old', expiresAt: 3600e3 }, lag: late, respond: (r2) => (r2.url === LOGIN ? loggedIn('new') : { after: 16000, code: 401 }) });
  r = await outcome(h, (api) => api.createFollow('关注名称', {}));
  assert.equal(r.error && r.error.timeout, true);
  assert.equal(r.at, 16000);
  assert.equal(h.logins.length, 0, '过了期限不再重新登录');
  assert.equal(h.to(FOLLOWS).length, 1);
  assert.equal(h.storage.get(SESSION), undefined, '回 401 的旧凭证照样清掉，下次重新登录');
  // 读数据：过了期限马上报，照常在 30 秒的总时长里再试一次
  h = httpsApi({ loginDelay: 1000, lag: late, respond: (r2) => (r2.url === LOGIN ? { ...loggedIn('t1'), after: 15000 } : { after: 100, code: 200 }) });
  r = await outcome(h, (api) => api.request('/api/v1/calendar'));
  assert.deepEqual(r.value, { ok: 1 });
  assert.deepEqual(h.sent.filter((x) => x.url !== LOGIN).map((x) => [x.at, x.timeout]), [[17500, 12500]], '16 秒报超时、1.5 秒后再发，只等到 30 秒');
});

// 我的数据页：结果回来前用户离开了页面
function myDataPage() {
  const toasts = [];
  const calls = { load: 0, forgot: [] };
  const pending = [];
  const later = () => { let settle; const promise = new Promise((resolve, reject) => { settle = { resolve, reject }; }); pending.push(settle); return promise; };
  const page = load('pages/my-data/index.js', {
    '../../utils/api.js': { renameFollow: later, deleteAdvisorTask: later, myData: () => { calls.load += 1; return new Promise(() => {}); } },
    '../../utils/conditions.js': conditions,
    '../../utils/consent.js': { loginOpen: () => true, remindAny: () => false, withdrawAccount: () => Promise.resolve(false) },
    '../../utils/advisor.js': advisor,
    '../../utils/exports.js': { removeAdvisorTask: (id) => calls.forgot.push(id) },
    '../../utils/exporter.js': { remove: () => true },
  }, { wx: { showModal: (m) => m.success({ confirm: true, content: '新名称' }), showToast: (o) => toasts.push(o.title) } });
  page.data.tasks = [{ id: 9, queued: false, stuck: false }];
  return { page, toasts, calls, pending };
}

test('我的数据：改名、删除的结果回来时已经离开页面，不在别的页面上弹提示、不刷新；本机的工具记录照样清', async () => {
  const h = myDataPage();
  h.page.onShow();
  assert.equal(h.calls.load, 1);
  h.page.rename({ currentTarget: { dataset: { id: 7, name: '旧名称' } } });
  h.page.rename({ currentTarget: { dataset: { id: 8, name: '旧名称' } } });
  h.page.remove({ currentTarget: { dataset: { kind: 'task', id: 9 } } });
  h.page.onHide();
  h.pending[0].resolve();
  h.pending[1].reject(new Error('没改成'));
  h.pending[2].resolve();
  await flush();
  assert.deepEqual(h.toasts, []);
  assert.equal(h.calls.load, 1, '离开以后不刷新');
  assert.deepEqual(h.calls.forgot, [9], '本机的工具记录照样清掉');
  // 回到页面再操作：照常提示、刷新
  h.page.onShow();
  h.page.rename({ currentTarget: { dataset: { id: 7, name: '旧名称' } } });
  h.pending[3].resolve();
  await flush();
  assert.deepEqual(h.toasts, ['已改名']);
  assert.equal(h.calls.load, 3);
  // 离开（关掉页面）也一样
  h.page.remove({ currentTarget: { dataset: { kind: 'task', id: 9 } } });
  h.page.onUnload();
  h.pending[4].reject(Object.assign(new Error('已经没有这条'), { status: 404 }));
  await flush();
  assert.deepEqual(h.toasts, ['已改名']);
  assert.deepEqual(h.calls.forgot, [9, 9]);
});
