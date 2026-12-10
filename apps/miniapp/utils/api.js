// 数据接口：正式版走微信云托管（callContainer），开发时可连本机后端，都没配置时用演示数据。
// 2.0 自建服务器：config.apiBaseUrl 填了就用 wx.request 连这个 https 域名，带自己的登录凭证（见 ensureSession），
// 不再走云托管（callContainer、admin 先答、冷启动叫醒都不用：自己的服务器常开）。
// 接口返回格式与 mock/data.js 一致，页面不用区分数据来自哪里。
const config = require('./config.js');
const mock = require('../mock/data.js');
const { mockSearch } = require('./mockSearch.js');
const { daysUntil } = require('./format.js');

const TYPES = ['高新技术企业', '专精特新', '科技型中小企业', '其他'];

function copy(value) {
  return Promise.resolve(JSON.parse(JSON.stringify(value)));
}

// 三种连法：HTTPS（2.0 自建服务器）优先；其次云托管；都没有时开发用的本机后端
const HTTPS = Boolean(config.apiBaseUrl);
const CLOUD = !HTTPS && Boolean(config.cloudEnv);

function isLive() {
  return Boolean(config.apiBaseUrl || config.cloudEnv || config.devBaseUrl);
}

// ---- 自己的登录（只在 HTTPS 模式）：wx.login 拿 code → 服务器换 openid、发登录凭证（7 天）→ 每个请求带上 ----
// 凭证存在手机本地缓存里，过期、服务器回 401 时自动重新登录一次。同意协议前服务器不保存 openid（隐私保护指引一·1）
const SESSION_KEY = 'youjuSession';
let sessionPending = null;

function storedSession() {
  try {
    const saved = wx.getStorageSync(SESSION_KEY);
    if (saved && typeof saved.token === 'string' && saved.token && saved.expiresAt > Date.now() + 60000) return saved;
  } catch (e) { /* 读不到就重新登录 */ }
  return null;
}

// token 给了就只在本地存的还是它时才清：几个请求同时拿旧凭证回 401 时，后回来的不能把先回来的
// 那个刚换好的新凭证清掉
function forgetSession(token) {
  try {
    const saved = wx.getStorageSync(SESSION_KEY);
    if (token && saved && saved.token !== token) return;
    wx.removeStorageSync(SESSION_KEY);
  } catch (e) { /* 忽略 */ }
}

function loginOnce() {
  return new Promise((resolve, reject) => {
    wx.login({ success: (res) => (res && res.code ? resolve(res.code) : reject(new Error('微信登录失败'))), fail: () => reject(new Error('微信登录失败')) });
  }).then((code) => new Promise((resolve, reject) => {
    wx.request({
      url: `${config.apiBaseUrl}/api/v1/auth/login`,
      method: 'POST',
      header: { 'content-type': 'application/json' },
      data: { code },
      timeout: TIMEOUT,
      success: (res) => {
        const data = res && res.data;
        if (res.statusCode === 200 && data && typeof data.token === 'string' && data.expiresIn > 0) resolve(data);
        else reject(errorOf(res));
      },
      fail: () => reject(new Error('网络连接失败，请检查网络后重试')),
    });
  })).then((data) => {
    const saved = { token: data.token, expiresAt: Date.now() + data.expiresIn * 1000 };
    try { wx.setStorageSync(SESSION_KEY, saved); } catch (e) { /* 存不下就只用这一次 */ }
    return saved;
  });
}

// 同一时间只登录一次：几个请求一起等这一次
function ensureSession() {
  const saved = storedSession();
  if (saved) return Promise.resolve(saved);
  if (!sessionPending) {
    sessionPending = loginOnce().then(
      (saved) => { sessionPending = null; return saved; },
      (err) => { sessionPending = null; throw err; },
    );
  }
  return sessionPending;
}

// HTTPS 模式的一次请求：带上登录凭证；服务器回 401（凭证过期、换过密钥）就清掉、重新登录、再发一次（只重发一次）。
// 登录失败也照样发（不要身份的接口照常能用，要身份的会回 401，页面按原来的说法提示）。
// 返回 { abort }：调用方已经按超时报错时调它。还没发出的就不再发（登录慢、回 401 后重新登录再发的那次都算），
// 已经发出的不再等。不然用户看到"网络不太好"以为没提交，后台却把写操作补发出去，再点一次就提交了两次。
// 切到后台时定时器会停，回到前台时登录可能先回来、超时的定时器后到：所以发之前（含回 401 后重发之前）再按钟点
// 核对期限，过了就不发、马上按超时报，不等调用方的定时器（同 afterWake、withRetry）；发出去的这次也只等到期限为止
function httpsRequest(options) {
  let stopped = false;
  let task = null;
  const deadline = Date.now() + (options.timeout || TIMEOUT);
  const expired = () => {
    stopped = true;
    options.fail({ errMsg: 'request:fail timeout' });
  };
  const send = (retried) => ensureSession().then((saved) => saved, () => null).then((saved) => {
    if (stopped) return;
    const left = deadline - Date.now();
    if (left <= 0) { expired(); return; }
    const header = Object.assign({}, options.header, saved ? { Authorization: `Bearer ${saved.token}` } : {});
    const request = {
      url: config.apiBaseUrl + options.url,
      method: options.method,
      header,
      data: options.data,
      timeout: left,
      success: (res) => {
        if (res && res.statusCode === 401 && !retried) {
          // 没带凭证（登录没成功）发出去回的 401，不清本地存的：那可能是别的请求刚登录好存下的新凭证
          if (saved && saved.token) forgetSession(saved.token);
          if (stopped) return;
          // 已经过了期限：不再重新登录、重发，马上按超时报
          if (Date.now() >= deadline) { expired(); return; }
          send(true);
          return;
        }
        options.success(res);
      },
      fail: options.fail,
    };
    if (options.dataType) request.dataType = options.dataType;
    if (options.responseType) request.responseType = options.responseType;
    task = wx.request(request);
  });
  send(false);
  return {
    abort() {
      stopped = true;
      if (task && typeof task.abort === 'function') task.abort();
    },
  };
}

// 参数里有半个字（单独的代理字符，比如截断的表情）时 encodeURIComponent 会直接报错、请求发不出去：先去掉，去掉后空了就不带
function wholeText(value) {
  return Array.from(String(value)).filter((c) => !/^[\uD800-\uDFFF]$/.test(c)).join('');
}

function query(params) {
  const parts = Object.keys(params || {})
    .filter((k) => params[k] !== undefined && params[k] !== null)
    .map((k) => [k, wholeText(params[k])])
    .filter(([, value]) => value !== '')
    .map(([k, value]) => `${encodeURIComponent(k)}=${encodeURIComponent(value)}`);
  return parts.length ? `?${parts.join('&')}` : '';
}

function errorOf(res) {
  const detail = res && res.data && res.data.detail;
  const validation = res && res.statusCode === 422 ? '输入内容或筛选条件不符合要求，请检查后重试' : '';
  const err = new Error(typeof detail === 'string' ? detail : (detail && typeof detail.message === 'string' ? detail.message : validation || (res ? `服务暂时出错（${res.statusCode}），请稍后重试` : '网络连接失败，请检查网络后重试')));
  err.status = res ? res.statusCode : 0;
  err.detail = detail;
  if (detail && typeof detail.code === 'string') err.code = detail.code;
  return err;
}

// 本机记下的已同意协议版本（服务端才是准的；服务端返回 403 时清掉，下次操作重新请求同意）
const AGREED_KEY = 'youjuAgreedVersion';

function forgetAgreed() {
  try { wx.removeStorageSync(AGREED_KEY); } catch (e) { /* 忽略 */ }
}

// 冷启动（10/12 诊断）：接口服务空闲时缩到 0 个实例，下次请求要等新实例起来——10/12 实测空闲 25 分钟后
// 67 秒才第一次成功。期间网关可能回 502/503/504、调用很快失败，也可能一直不回到 15 秒超时。读数据（GET）
// 遇到这三种情况都接着重试，间隔 1.5、3、5、8 秒，之后每 10 秒一次，从第一次发出算起超过 90 秒就不再发新的请求；
// 写操作（POST 等）不重试（先叫醒接口服务再发，见 afterWake），404、422、500 等也不重试。
// HTTPS 模式（2.0 自建服务器常开，没有冷启动）不用 90 秒：读数据从第一次发出算总共最多等 30 秒——每次最多等 15 秒，
// 超时就再发一次、只等到 30 秒为止，还不行就报错；没连上、网关 502/503/504 也只在这 30 秒里按上面的间隔重试。
// 写操作在 HTTPS 模式本来就直接发、不重试，不变。
const RETRY_DELAYS = [1500, 3000, 5000, 8000, 10000];
const MAX_WAIT = 90000;
const HTTPS_MAX_WAIT = 30000;
const TIMEOUT = 15000;
const GATEWAY_CODES = [502, 503, 504];
const startupPages = new Map();
let startingRequests = 0;

function emitStartup() {
  startupPages.forEach((page) => page.setData({ serviceStarting: startingRequests > 0 }));
}
function watchStartup(page) {
  startupPages.set(page, page);
  page.setData({ serviceStarting: startingRequests > 0 });
}
function stopStartup(page) {
  startupPages.delete(page);
}

// token.cancelled 为真时不再发新的重试（admin 先回了，接口服务这边就停，"正在连接"提示也跟着消失）。
// opts.quiet：不显示页面上的"正在连接"提示（叫醒接口服务用）；opts.budget.until：到这个时间就不再发新的请求，
// 默认从第一次发出算 90 秒（HTTPS 模式 30 秒），别人可以把它往后推（见 wake）；opts.noTimeoutRetry：超时不重发（见 lookup）。
// attempt 收到离期限还剩多少毫秒，HTTPS 模式用它把这一次的等待截到期限为止（见 attemptTimeout）
function withRetry(attempt, method, token, opts) {
  let starting = false;
  const quiet = Boolean(opts && opts.quiet);
  const noTimeoutRetry = Boolean(opts && opts.noTimeoutRetry);
  const budget = (opts && opts.budget) || { until: Date.now() + (HTTPS ? HTTPS_MAX_WAIT : MAX_WAIT) };
  const stopped = () => Boolean(token && token.cancelled);
  const run = (n) => attempt(budget.until - Date.now()).catch((err) => {
    if (method !== 'GET' || !err || !err.retryable || (noTimeoutRetry && err.timeout) || stopped()) throw err;
    const delay = RETRY_DELAYS[Math.min(n, RETRY_DELAYS.length - 1)];
    if (Date.now() + delay >= budget.until) throw err;
    if (!starting && !quiet) { starting = true; startingRequests += 1; emitStartup(); }
    return new Promise((resolve) => setTimeout(resolve, delay)).then(() => {
      // 小程序切到后台后定时器可能很晚才恢复，必须在真正发送前再核对期限。
      if (stopped() || Date.now() >= budget.until) throw err;
      return run(n + 1);
    });
  });
  const finish = () => { if (starting) { startingRequests -= 1; emitStartup(); } };
  return run(0).then((value) => { finish(); return value; }, (err) => { finish(); throw err; });
}

// 这一次最多等多久：HTTPS 模式不超过离期限剩下的时间（剩下不到 1 秒按 1 秒算），也不超过调用方自己定的时间，
// 读数据总共最多约 30 秒；云托管照旧
function attemptTimeout(timeout, left) {
  return HTTPS ? Math.min(timeout, Math.max(1000, left)) : timeout;
}

// 15 秒没有返回：算超时（读数据的请求在期限内会再试：云托管 90 秒，HTTPS 30 秒）
function timeoutError() {
  const err = new Error('网络不太好，请稍后再试');
  err.timeout = true;
  err.retryable = true;
  return err;
}

// 调用失败（没有拿到响应，包括云托管自己报超时）：读数据的请求在期限内会再试（同上）
function callFailure(res) {
  const err = new Error('网络不太好，请稍后再试');
  err.retryable = true;
  if (/timeout|超时/i.test(String((res && res.errMsg) || ''))) err.timeout = true;
  return err;
}

// 冷启动（10/14 实测空闲后 1–5 分钟才恢复）：不需要身份的只读接口先走常驻的 admin 服务（后端 ADMIN_READ_PATHS，
// 首屏快照 10/12 起就这样）。admin 拦下（404 "Not Found"）、出错（5xx）、调用失败时马上改走接口服务；
// admin 8 秒没回，就同时去问接口服务，两边谁先回用谁（admin 最多等 30 秒），一边回了另一边就不再重试。
// 接口服务冷启动按上面的规则重试；接口自己的答复（如"该文件已下架"、422、429）直接报。
const ADMIN_READS = [
  /^\/api\/v1\/(home|coverage|search|calendar|snapshot)(\?|$)/,
  /^\/api\/v1\/reports\/(deadlines|lists)(\?|$)/,
  /^\/api\/v1\/lists\/(recent|lookup|record)(\?|$)/,
  /^\/api\/v1\/documents\/\d+(\?|$)/,
  // 本期清单：公众号文章点进来的第一屏（PR #287）
  /^\/api\/v1\/digests\/(latest|\d+)(\?|$)/,
];
const ADMIN_SERVICE = 'admin';
const ADMIN_FIRST_WAIT = 8000;
const ADMIN_TIMEOUT = 30000;

function adminRead(url, method) {
  return method === 'GET' && CLOUD && ADMIN_READS.some((re) => re.test(url));
}

function tryApiInstead(err) {
  if (!err || !err.status || err.retryable) return true;
  return err.status >= 500 || (err.status === 404 && err.message === 'Not Found');
}

// 接口服务最近一次答复的时间：收到它自己的任何答复都算（包括 404、422），网关的 502/503/504、调用失败、超时不算。
// 它空闲约 25 分钟后缩到 0 个实例，所以 20 分钟内答复过就当它醒着。
const WARM_FOR = 20 * 60 * 1000;
let apiAnsweredAt = null;
let answerGeneration = 0;

function noteAnswer(service, statusCode) {
  if (service !== config.cloudService || GATEWAY_CODES.includes(statusCode)) return;
  answerGeneration += 1;
  apiAnsweredAt = Date.now();
  // 别的请求先拿到了接口服务的答复：正在叫醒的不必再等自己那次 /health（Codex 审查）
  if (waking) waking.awake();
}

// 失败会撤销旧暖态，但早先请求的迟到失败不能覆盖后来收到的成功答复。
function availability(service) {
  const generation = answerGeneration;
  const failed = () => {
    if (CLOUD && service === config.cloudService && generation === answerGeneration) apiAnsweredAt = null;
  };
  return {
    failed,
    answered(code) {
      if (!CLOUD) return;
      if (GATEWAY_CODES.includes(code)) failed();
      else noteAnswer(service, code);
    },
  };
}

function apiAwake() {
  return !CLOUD || (apiAnsweredAt !== null && Date.now() - apiAnsweredAt < WARM_FOR);
}

// 写操作（同意协议、关注、纠错、删除、导出等）不自动重试，怕重复提交；接口服务刚缩到 0 时直接发，会很快失败
// 或等到超时（10/15 实测"我的"页面约 2 分钟才拿到登录状态）。所以先发 GET /health 叫醒它（按读数据的冷启动规则
// 重试：90 秒后不再发新的，最后一次最多再等 15 秒），接口服务有了答复（这次 /health 或别的请求）再发写操作。
// /health 不要身份、不记网络日志。打开小程序和回到前台时也悄悄叫一次（prewarm），多数时候用户点按钮时它已经醒了。
// 同一时间只叫一路；每次用户操作最多等 90 秒，后来加入的操作不延长先前操作的等待。
let waking = null;

function wake(extend) {
  if (apiAwake()) return Promise.resolve();
  if (waking) {
    if (extend) waking.budget.until = Math.max(waking.budget.until, Date.now() + MAX_WAIT);
    return waking.promise;
  }
  const budget = { until: Date.now() + MAX_WAIT };
  const token = { cancelled: false };
  let awake;
  const early = new Promise((resolve) => { awake = resolve; });
  const loop = withRetry(() => requestOnce('/health', 'GET', undefined, {}), 'GET', token, { quiet: true, budget });
  const promise = Promise.race([loop, early])
    .then(() => { token.cancelled = true; waking = null; }, (err) => { waking = null; throw err; });
  waking = { promise, budget, awake };
  return promise;
}

function prewarm() {
  // HTTPS 模式：服务器常开不用叫醒，打开时先悄悄登录好（登录不上不提示，真用到时会再登）
  if (HTTPS) { ensureSession().catch(() => { /* 忽略 */ }); return; }
  wake(false).catch(() => { /* 叫不醒不提示：用户真要提交时会再叫 */ });
}

// "正在连接…"：几个写操作同时等时只显示一个，最后一个等完才关。页面自己不会发写操作（都是用户点了才发），
// 导出、打开附件的提示都挡住整页，等的时候用户点不了别的，所以不会关掉别人的提示
let connecting = 0;
function showConnecting() {
  connecting += 1;
  if (connecting === 1) wx.showLoading({ title: '正在连接…', mask: true });
}
function hideConnecting() {
  connecting -= 1;
  if (connecting === 0) wx.hideLoading();
}

// 写操作：接口服务醒着就直接发；没醒先叫醒，等的时候显示"正在连接…"（ownLoading 为假时不显示，
// 用调用方自己的提示，如导出的"正在生成…"），叫不醒就不发，请用户过一会儿再试
function afterWake(send, ownLoading = true) {
  if (apiAwake()) return send();
  const until = Date.now() + MAX_WAIT;
  if (ownLoading) showConnecting();
  const done = () => { if (ownLoading) hideConnecting(); };
  const expired = new Error('服务正在启动，请过一分钟再试');
  let timer;
  const deadline = new Promise((resolve, reject) => {
    timer = setTimeout(() => reject(expired), MAX_WAIT);
  });
  const ready = wake(true).catch((err) => {
    // /health 答复了别的（如 500）也说明它醒了，照常发。
    if (!apiAwake()) throw err;
  });
  const finish = () => { clearTimeout(timer); done(); };
  return Promise.race([ready, deadline]).then(() => {
    finish();
    // 恢复到前台时即使预热先完成，也不提交已超过用户等待期限的写操作。
    if (Date.now() >= until) throw expired;
    return send();
  }, () => { finish(); throw expired; });
}

// options.timeout：这一次等多久（默认 15 秒）；options.noTimeoutRetry：超时不重发。这两项只用在不先问 admin 的读请求上
function request(path, params, options) {
  const url = path + query(params);
  const method = (options && options.method) || 'GET';
  const data = options && options.data;
  const header = Object.assign(method === 'GET' ? {} : { 'content-type': 'application/json' }, options && options.header);
  if (method !== 'GET') return afterWake(() => requestOnce(url, method, data, header));
  if (!adminRead(url, method)) {
    const timeout = (options && options.timeout) || TIMEOUT;
    return withRetry((left) => requestOnce(url, method, data, header, undefined, attemptTimeout(timeout, left)), method, null, { noTimeoutRetry: Boolean(options && options.noTimeoutRetry) });
  }
  return new Promise((resolve, reject) => {
    const token = { cancelled: false };
    let settled = false;
    let apiStarted = false;
    let timer = null;
    const settle = (fn, value) => {
      if (settled) return;
      settled = true; token.cancelled = true; clearTimeout(timer); fn(value);
    };
    const startApi = () => {
      if (apiStarted) return;
      apiStarted = true;
      withRetry(() => requestOnce(url, method, data, header), method, token)
        .then((value) => settle(resolve, value), (err) => settle(reject, err));
    };
    timer = setTimeout(startApi, ADMIN_FIRST_WAIT);
    requestOnce(url, method, data, header, ADMIN_SERVICE, ADMIN_TIMEOUT).then(
      (value) => settle(resolve, value),
      (err) => {
        if (!tryApiInstead(err)) { settle(reject, err); return; }
        clearTimeout(timer);
        startApi();
      },
    );
  });
}

function requestOnce(url, method, data, header, service, timeout = TIMEOUT) {
  return new Promise((resolve, reject) => {
    const target = service || config.cloudService;
    const state = availability(target);
    let settled = false;
    const finish = (fn, value) => { if (!settled) { settled = true; clearTimeout(timer); fn(value); } };
    const fail = (err) => { if (!settled) { state.failed(); finish(reject, err); } };
    // HTTPS 模式：超时报错后让这次请求停下（见 httpsRequest）
    let call = null;
    // 15 秒（走 admin 的只读请求 30 秒，8 秒没回会同时问接口服务）没有返回就算超时
    const timer = setTimeout(() => { fail(timeoutError()); if (call) call.abort(); }, timeout);
    const ok = (code) => code === 200 || code === 201 || code === 202 || code === 204;
    const done = (res) => {
      if (settled) return; // 忽略超时后的旧回调，不能改写新的暖态或同意记录
      state.answered(res.statusCode);
      if (ok(res.statusCode)) { finish(resolve, res.data); return; }
      // 403：服务端没有同意记录（如在别的设备注销过）或协议已更新
      if (res.statusCode === 403 && target === config.cloudService) forgetAgreed();
      const err = errorOf(res);
      if (GATEWAY_CODES.includes(res.statusCode)) err.retryable = true;
      finish(reject, err);
    };
    if (HTTPS) {
      call = httpsRequest({ url, method, header, data, timeout, success: done, fail: (res) => fail(callFailure(res)) });
    } else if (CLOUD) {
      wx.cloud.callContainer({
        config: { env: config.cloudEnv },
        path: url,
        method,
        header: Object.assign({ 'X-WX-SERVICE': service || config.cloudService }, header),
        data,
        timeout,
        success: done,
        fail: (res) => fail(callFailure(res)),
      });
    } else {
      wx.request({
        url: config.devBaseUrl + url,
        method,
        header,
        data,
        timeout: TIMEOUT,
        success: done,
        fail: () => finish(reject, new Error('连不上开发用的后端，请确认 youju serve 已启动')),
      });
    }
  });
}

// 首屏快照（10/12 冷启动诊断）：接口服务空闲后要 67 秒才能取到数据；admin 服务常驻、不冷启动，
// 打开时先从它取首页、截止页默认视图、查名单要用的公开数据（后端 /api/v1/snapshot），页面先显示它，
// 接口服务的实时数据回来再换掉。只试一次、不重试；取不到返回 null，页面照常等实时数据。
// 同一次打开里各页共用一份：60 秒内不重复取。
const SNAPSHOT_SERVICE = ADMIN_SERVICE;
const SNAPSHOT_REUSE = 60000;
let snapshotMemo = null;
function snapshotOnce() {
  if (snapshotMemo && Date.now() - snapshotMemo.at < SNAPSHOT_REUSE) return snapshotMemo.promise;
  let promise;
  if (CLOUD) promise = requestOnce('/api/v1/snapshot', 'GET', undefined, {}, SNAPSHOT_SERVICE);
  else if (HTTPS || config.devBaseUrl) promise = requestOnce('/api/v1/snapshot', 'GET', undefined, {});
  else promise = Promise.resolve(null);
  promise = promise.then((snap) => (snap && snap.home ? snap : null), () => null);
  snapshotMemo = { at: Date.now(), promise };
  return promise;
}

// 收录范围：已收录的地区（栏目数、最近更新时间）和还没收录的省份（验收 A8）
function coverage() {
  if (isLive()) return request('/api/v1/coverage');
  return copy(mock.coverage);
}

// group=1（D-055）：同一份部里通知的各地转发版本按组折叠、按组计数（管理台确认过的组才折叠）
// excerpts=1（D-061）：列表带主截止 due，8 天以后到期的可以是"机器摘录"；不带这个参数时接口和以前一样
const EXCERPTS = { excerpts: 1 };
// 首页（D-061）：本周统计和"7 天内截止"（dueSoon 只有核对过的，最多 5 条）来自 /home，
// 下面的列表是最新的 8 份申报通知（和搜索同一口径，已剔除不是企业能报的杂项）。
// 首页上只显示人工核对过的截止：列表那一请求不带 excerpts，不出现机器摘录的日期。
// 不限发布时间（搜索默认只看近 30 天；一个月没有新通知时列表不该是空的，同首屏快照）
function home() {
  if (isLive()) {
    return Promise.all([
      request('/api/v1/home', Object.assign({ group: 1 }, EXCERPTS)),
      request('/api/v1/search', { kind: '申报通知', time: '不限', limit: 8, offset: 0, group: 1 }),
    ]).then(([h, latest]) => Object.assign({}, h, { items: latest.items || [] }));
  }
  return copy({ stats: mock.stats, items: mock.home.filter((d) => d.kind === '申报通知'), dueSoon: [], dueSoonUnverifiedTotal: 0 });
}

function search(params) {
  if (isLive()) return request('/api/v1/search', Object.assign({}, params, { group: 1 }, EXCERPTS));
  return copy(mockSearch(mock.search.items, params));
}

// 截止页的列表。opts.verifiedOnly（"只看已核对"）时不带 excerpts，结果和以前的截止雷达一样只有核对过的
function deadlineReport(params, opts) {
  const verifiedOnly = Boolean(opts && opts.verifiedOnly);
  if (isLive()) return request('/api/v1/reports/deadlines', verifiedOnly ? params : Object.assign({}, params, EXCERPTS));
  const days = Number((params && params.days) || 7);
  const all = ((mock.reports && mock.reports.deadlines) || [])
    .filter((item) => !verifiedOnly || (item.source || 'verified') === 'verified')
    .map((item) => Object.assign({}, item, { remaining_days: daysUntil(item.date, undefined, item.time) }))
    // 演示数据和接口同一口径：机器摘录只给 8 天以后到期的
    .filter((item) => item.remaining_days >= ((item.source || 'verified') === 'excerpt' ? 8 : 0));
  const deptOf = (value) => (/科技/.test(value) ? '科技部门' : (/工业和信息化|经济和信息化|工信|经信/.test(value) ? '工信部门' : '其他部门'));
  const scoped = all
    .filter((item) => !params.province || item.province === params.province)
    .filter((item) => !params.city || item.city === params.city)
    .filter((item) => !params.district || item.district === params.district)
    .filter((item) => !params.dept || deptOf(item.dept) === params.dept);
  const filtered = scoped.filter((item) => item.remaining_days <= days);
  const summary = { 7: scoped.filter((x) => x.remaining_days <= 7).length, 14: scoped.filter((x) => x.remaining_days <= 14).length, 30: scoped.filter((x) => x.remaining_days <= 30).length };
  const by = (key) => filtered.reduce((out, item) => { out[item[key]] = (out[item[key]] || 0) + 1; return out; }, {});
  const page = Number(params.page || 1); const size = Number(params.size || 20);
  const soon = (mock.reports && mock.reports.unverifiedSoon) || { total: 0, items: [] };
  return copy(Object.assign({ days, summary, verified_total: ((mock.reports && mock.reports.deadlines) || []).filter((x) => (x.source || 'verified') === 'verified').length, by_province: by('province'), by_dept: filtered.reduce((out, item) => { const key = deptOf(item.dept); out[key] = (out[key] || 0) + 1; return out; }, {}), total: filtered.length, page, size, items: filtered.slice((page - 1) * size, page * size) }, verifiedOnly ? {} : { unverifiedSoon: soon }));
}

function listBoard(params) {
  if (isLive()) return request('/api/v1/reports/lists', params);
  const demo = mock.listBoard || {
    recent: { total: 0, items: [] },
    stats: { by_year: [], by_province: [], by_type: [] },
  };
  const page = Number((params && params.page) || 1);
  const size = Number((params && params.size) || 20);
  const allRecords = demo.recent.items || [];
  const year = params && params.year ? String(params.year) : '';
  const province = (params && params.province) || '';
  const type = (params && params.type) || '';
  const records = allRecords.filter((item) => (!year || String(item.year) === year)
    && (!province || item.province === province)
    && (!type || item.type === type));
  const statRows = (field) => {
    const grouped = {};
    records.forEach((item) => {
      const key = item[field];
      if (key === null || key === undefined) return;
      if (!grouped[key]) grouped[key] = { [field]: key, lists: 0, entries: 0 };
      grouped[key].lists += 1;
      if (item.count !== null && item.count !== undefined) grouped[key].entries += item.count;
    });
    return Object.values(grouped);
  };
  const stats = {
    by_year: statRows('year').sort((a, b) => b.year - a.year),
    by_province: statRows('province').sort((a, b) => a.province.localeCompare(b.province)),
    by_type: statRows('type').sort((a, b) => TYPES.indexOf(a.type) - TYPES.indexOf(b.type)),
  };
  return copy({
    days: Number((params && params.days) || 30),
    year: year ? Number(year) : null,
    province,
    type,
    recent: { total: records.length, page, size, items: records.slice((page - 1) * size, page * size) },
    stats,
  });
}

// 演示数据只有辽宁这一份完整详情；其他文件用列表里的信息拼出基本详情
function mockDetail(id) {
  if (mock.detail[id]) return copy(mock.detail[id]);
  const pools = [mock.home, mock.search.items, mock.lists.items, mock.follow.changes];
  for (const pool of pools) {
    const doc = pool.find((d) => d.id === id);
    if (doc) {
      return copy({
        id: doc.id, kind: doc.kind, tags: [doc.kind], category: doc.category || null, region: doc.region, title: doc.title, issuer: doc.issuer,
        date: doc.date, url: doc.url, status: doc.status || null, app_status: doc.app_status || null,
        deadline: null, points: [['发文机关', doc.issuer]], excerpt: null, attachments: [], checked: null,
      });
    }
  }
  return Promise.reject(new Error('没有找到这份文件'));
}

function detail(id) {
  if (isLive()) return request(`/api/v1/documents/${encodeURIComponent(id)}`);
  return mockDetail(id);
}

// 阅读内容只走真实接口，游标必须绑定同一来源版本，不能拼接新旧正文。
function reading(id, attachmentId, params = {}) {
  if (!isLive()) return Promise.reject(new Error('连接真实服务后可阅读内容'));
  const base = `/api/v1/documents/${encodeURIComponent(id)}`;
  const path = attachmentId ? `${base}/attachments/${encodeURIComponent(attachmentId)}/reading` : `${base}/reading`;
  return request(path, params);
}

// 日历每条的 id 是截止记录编号，打开详情用 docId（演示数据里两者相同）
// 日历要按全部事项计算"全部"份数：按 total 翻页取完（最多 1000 条）
function calendar(params = {}) {
  if (isLive()) {
    let soon = null;
    const page = (offset, acc, closed) => request('/api/v1/calendar', Object.assign({}, params, { limit: 200, offset }, EXCERPTS)).then((r) => {
      if (!soon) soon = r.unverifiedSoon || { total: 0, items: [] };
      const items = acc.concat(r.items).slice(0, 1000);
      const past = closed.concat(r.past || []).slice(0, 1000);
      const next = offset + 200;
      return next < Math.max(r.total, r.pastTotal || 0) && next < 1000 && (r.items.length || (r.past || []).length)
        ? page(next, items, past)
        : { items, past, total: r.total, pastTotal: r.pastTotal || 0, verifiedTotal: r.verifiedTotal, unverifiedSoon: soon, truncated: r.total > items.length || (r.pastTotal || 0) > past.length };
    });
    return page(0, [], []);
  }
  return copy({ items: mock.calendar.filter((d) => (!params.province || d.province === params.province) && (!params.city || d.city === params.city) && (!params.district || d.district === params.district)).map((d) => Object.assign({ docId: d.id }, d)), verifiedTotal: mock.calendar.filter((d) => d.verified).length });
}

// 本期清单（公众号方案 PR #287）：一期已发布周报的全部条目，按省份分好（国家部委在前，各省按条数从多到少），
// 每条和列表行同一格式（doc-row）。演示数据用首页的几份文件拼一期，页面标"演示数据"
const SECTION_ORDER = ['deadlines', 'applications', 'lists', 'policies'];
function mockDigest(params = {}) {
  const province = (d) => (d.region === '国家' ? '国家' : String(d.region || '').split(' · ')[0]);
  const section = (d) => (d.kind === '名单' ? 'lists' : d.kind === '政策' ? 'policies' : (d.deadline && d.deadline.verified ? 'deadlines' : 'applications'));
  const items = mock.home.map((d) => Object.assign({}, d, { province: province(d), section: section(d) }));
  const counts = {};
  items.forEach((d) => { counts[d.province] = (counts[d.province] || 0) + 1; });
  items.sort((a, b) => ((a.province !== '国家') - (b.province !== '国家')) || (counts[b.province] - counts[a.province])
    || a.province.localeCompare(b.province) || SECTION_ORDER.indexOf(a.section) - SECTION_ORDER.indexOf(b.section));
  const provinces = [];
  items.forEach((d) => { if (!provinces.some((p) => p.province === d.province)) provinces.push({ province: d.province, count: counts[d.province] }); });
  const chosen = params.province ? items.filter((d) => d.province === params.province) : items;
  const offset = params.offset || 0;
  return {
    id: 0, demo: true, title: '申报周报（演示数据）', weekStart: '2026-09-21', weekEnd: '2026-09-27', dataAt: '2026-09-28T07:30:00+08:00',
    provinces, province: params.province || '', items: chosen.slice(offset, offset + (params.limit || 100)), total: chosen.length, offset, hidden: 0,
  };
}
// params：province 只看一个省（国家部委是"国家"）、offset/limit 分页（每页最多 200 条）
function digest(id, params) {
  if (isLive()) return request(`/api/v1/digests/${encodeURIComponent(id)}`, params);
  return copy(mockDigest(params));
}
// "我的 → 本周周报"：全国版最近一期已发布的周报（还没有时 404）。同一次打开里 10 分钟内不重复问；
// 没问到（网络出错）的下次再问
const LATEST_REUSE = 10 * 60 * 1000;
let latestMemo = null;
function latestDigest() {
  if (!isLive()) return copy({ id: 0, demo: true, title: '申报周报（演示数据）', weekStart: '2026-09-21', weekEnd: '2026-09-27' });
  if (latestMemo && Date.now() - latestMemo.at < LATEST_REUSE) return latestMemo.promise;
  const promise = request('/api/v1/digests/latest');
  const memo = { at: Date.now(), promise };
  latestMemo = memo;
  promise.catch((err) => { if (!(err && err.status === 404) && latestMemo === memo) latestMemo = null; });
  return promise;
}

function lists() {
  if (isLive()) return request('/api/v1/lists/recent', { limit: 20, group: 1 }).then((r) => ({ week_total: r.week_total, total: r.total, items: r.items }));
  return copy(Object.assign({ total: mock.lists.week_total }, mock.lists));
}

// 查名单：按企业全称与名单原文比对；名称相近的另列（similar），不当作同一家。
// 演示数据只对虚构的"演示科技有限公司"给出结果，页面会标明"演示数据"
const DEMO_COMPANY = '演示科技有限公司';
const DEMO_ENTRY = 'DemoDemoDemoDemoDemoDemoDemoDemo';
// 查名单（HTTPS 模式）：最多等 30 秒，超时不重发，超时就提示"查询超时"；没连上、网关 502/503/504 照旧按通用规则重试
// （HTTPS 模式从第一次发出算总共也是 30 秒为止）
const LOOKUP_TIMEOUT = 30000;
function lookup(q) {
  if (HTTPS) {
    return request('/api/v1/lists/lookup', { q }, { timeout: LOOKUP_TIMEOUT, noTimeoutRetry: true }).catch((err) => {
      if (err && err.timeout) err.message = '查询超时，请稍后再试';
      throw err;
    });
  }
  if (isLive()) return request('/api/v1/lists/lookup', { q });
  const hit = q.replace(/\s+/g, '') === DEMO_COMPANY;
  const items = hit
    ? mock.lists.items.slice(0, 2).map((d, i) => Object.assign({}, d, {
      matched: { name: DEMO_COMPANY, category: '科技型中小企业', batch: `第${i + 4}批`, sequence: String(12 + i), creditCode: null, region: null, via: 'name', entryToken: DEMO_ENTRY },
    }))
    : [];
  return copy({ query: q, items, similar: [], ambiguous: false, truncated: false,
    coverage: { lists: mock.lists.week_total, since: '2026-07-01', unreadLists: 0, partialLists: 0 } });
}

// 原名单里的那一行（D-088）：查名单结果里的 entryToken 换这条记录在原文里的那一行和列名。
// 演示数据只认演示企业的编号
function listRecord(token) {
  if (isLive()) return request('/api/v1/lists/record', { entry: token });
  if (token !== DEMO_ENTRY) return Promise.reject(Object.assign(new Error('这条记录已更新或不存在'), { status: 404 }));
  return copy({
    entry: { name: DEMO_COMPANY, category: '科技型中小企业', batch: '第4批', region: null },
    document: { id: String(mock.lists.items[0].id), title: mock.lists.items[0].title, status: mock.lists.items[0].status, issuer: mock.lists.items[0].issuer, date: mock.lists.items[0].date, region: mock.lists.items[0].region, site: `${mock.lists.items[0].issuer}网站`, link_gone: null },
    evidence: { state: 'found', more: false, partial: false, pagesRead: null, reason: null,
      rows: [{ where: '工作表\u201c名单\u201d第 12 行', hidden: 2, cells: [{ h: '序号', t: '12', name: false }, { h: '企业名称', t: DEMO_COMPANY, name: true }, { h: '所在地区', t: '演示市', name: false }] }] },
  });
}

function advisorReading(id, params = {}) {
  if (!isLive()) return Promise.reject(new Error('连接真实服务后可查看结果'));
  return request(`/api/v1/advisor/tasks/${encodeURIComponent(id)}/reading`, params);
}

function exportPreview(ids) {
  if (!isLive()) return Promise.reject(new Error('连接真实服务后可查看结果'));
  return request('/api/v1/exports/preview', null, { method: 'POST', data: { ids: ids.map(String), excerpts: 1 } });
}

// 导出 Excel / Word：返回文件内容（ArrayBuffer）。文件由服务端生成，小于 1000 KiB（云托管返回上限）
const EXPORT_ERRORS = {
  413: '文件太大，请少选几份再导出',
  422: '有的文件已不存在或超过 200 份，请刷新后再试',
};
function exportFile(ids, format, revision) {
  // excerpts=1（D-061）：导出的截止列也按首发版规则写，机器摘录的另附原句
  const body = { ids: ids.map(String), format, excerpts: 1 };
  if (revision) body.revision = revision;
  // 先叫醒接口服务（等的时候仍显示导出自己的"正在生成…"）
  return afterWake(() => exportOnce(body), false);
}

function exportOnce(body) {
  return new Promise((resolve, reject) => {
    const state = availability(config.cloudService);
    let settled = false;
    const finish = (fn, value) => { if (!settled) { settled = true; clearTimeout(timer); fn(value); } };
    const fail = () => {
      if (!settled) { state.failed(); finish(reject, new Error('网络不太好，请稍后再试')); }
    };
    let call = null;
    const timer = setTimeout(() => { fail(); if (call) call.abort(); }, 30000);
    const done = (res) => {
      if (settled) return; // 忽略超时后的旧回调，不能改写新的暖态或同意记录
      state.answered(res.statusCode);
      if (res.statusCode === 200) finish(resolve, res.data);
      else finish(reject, Object.assign(new Error(res.statusCode === 409 ? '内容已更新，请重新查看结果后保存' : EXPORT_ERRORS[res.statusCode] || `导出失败（${res.statusCode}）`), { status: res.statusCode }));
    };
    if (HTTPS) {
      call = httpsRequest({
        url: '/api/v1/exports', method: 'POST', header: { 'content-type': 'application/json' }, data: body,
        dataType: 'other', responseType: 'arraybuffer', timeout: 30000, success: done, fail,
      });
    } else if (CLOUD) {
      wx.cloud.callContainer({
        config: { env: config.cloudEnv },
        path: '/api/v1/exports',
        method: 'POST',
        header: { 'X-WX-SERVICE': config.cloudService, 'content-type': 'application/json' },
        data: body,
        // 二进制内容：dataType 要设成 other，否则 SDK 会把内容当文字解析而报错（同附件下载）
        dataType: 'other',
        responseType: 'arraybuffer',
        timeout: 30000,
        success: done,
        fail,
      });
    } else {
      wx.request({
        url: `${config.devBaseUrl}/api/v1/exports`,
        method: 'POST',
        header: { 'content-type': 'application/json' },
        data: body,
        dataType: 'other',
        responseType: 'arraybuffer',
        timeout: 30000,
        success: done,
        fail,
      });
    }
  });
}

// 附件副本的一段（ArrayBuffer）：服务端存有副本的附件按段取（每段不超过云托管返回上限 1000 KiB），
// version 是详情接口给的版本，对不上（副本已更新）时服务端返回 409
function attachmentPart(id, version, part) {
  return withRetry((left) => attachmentPartOnce(id, version, part, attemptTimeout(TIMEOUT, left)), 'GET');
}

function attachmentPartOnce(id, version, part, timeout) {
  const path = `/api/v1/attachments/${encodeURIComponent(id)}/content${query({ v: version, part })}`;
  return binaryPartOnce(path, false, timeout);
}

function binaryPartOnce(path, advisor, timeout = TIMEOUT) {
  return new Promise((resolve, reject) => {
    const state = availability(config.cloudService);
    let settled = false;
    const finish = (fn, value) => { if (!settled) { settled = true; clearTimeout(timer); fn(value); } };
    const failWith = (err) => { if (!settled) { state.failed(); finish(reject, err); } };
    let call = null;
    const timer = setTimeout(() => { failWith(timeoutError()); if (call) call.abort(); }, timeout);
    const done = (res) => {
      if (settled) return; // 忽略超时后的旧回调，不能改写新的暖态或同意记录
      state.answered(res.statusCode);
      if (res.statusCode === 200) { finish(resolve, res.data); return; }
      const messages = { 401: '请重新登录后下载', 403: '请重新确认协议和任务权限', 404: '没有找到这份任务或结果', 410: '结果已过期、删除或包含下架文件，请重新生成', 503: '结果文件暂时取不到，请稍后重试' };
      const err = new Error(advisor ? messages[res.statusCode] || `结果下载失败（${res.statusCode}）` : `附件下载失败（${res.statusCode}）`);
      err.status = res.statusCode;
      if (GATEWAY_CODES.includes(res.statusCode)) err.retryable = true;
      finish(reject, err);
    };
    const fail = (res) => failWith(callFailure(res));
    if (HTTPS) {
      call = httpsRequest({ url: path, method: 'GET', header: {}, dataType: 'other', responseType: 'arraybuffer', timeout, success: done, fail });
    } else if (CLOUD) {
      wx.cloud.callContainer({
        config: { env: config.cloudEnv },
        path,
        method: 'GET',
        header: { 'X-WX-SERVICE': config.cloudService },
        // 二进制内容：dataType 要设成 other，否则 SDK 会把内容当文字解析而报错（10/7 开发者工具实测）
        dataType: 'other',
        responseType: 'arraybuffer',
        timeout,
        success: done,
        fail,
      });
    } else {
      wx.request({ url: config.devBaseUrl + path, method: 'GET', dataType: 'other', responseType: 'arraybuffer', timeout, success: done, fail });
    }
  });
}

// 纠错：只提交文字（最多 500 字）和文件编号，不收联系方式；服务端先做内容安全校验
function feedback(docId, content) {
  if (!isLive()) return Promise.reject(new Error('演示数据不能提交，连上接口后可用'));
  return request('/api/v1/feedback', null, { method: 'POST', data: { docId: docId || null, content } });
}

// ---- 用户（#30）：同意用户协议和隐私保护指引后，服务端才保存用户和其关注、订阅、纠错 ----

function me() {
  return request('/api/v1/me', null, { header: payHeader() });
}

function agree(version, scope) {
  return request('/api/v1/me/agreement', null, { method: 'POST', data: { version, ...(scope ? { scope } : {}) } });
}

// 注销：删除服务端的用户和关注、订阅、纠错、埋点
function deleteMe() {
  return request('/api/v1/me', null, { method: 'DELETE' }).then(forgetAgreed);
}

function myFollows() {
  return request('/api/v1/me/follows');
}

function createFollow(name, conditions) {
  return request('/api/v1/me/follows', null, { method: 'POST', data: { name, conditions } });
}

function deleteFollow(id) {
  return request(`/api/v1/me/follows/${id}`, null, { method: 'DELETE' });
}

function seenFollow(id) {
  return request(`/api/v1/me/follows/${id}/seen`, null, { method: 'POST', data: {} });
}

// 我的数据：我们保存的本人全部个人信息（查阅、复制）
function myData() {
  return request('/api/v1/me/data');
}

// 开卖按小程序版本放开（D-074）：商品、下单、能力、我的、提交任务这几个请求带上代码包里《付费服务协议》的版本号
// 和小程序环境（develop 开发版 / trial 体验版 / release 正式版）。服务端据此决定：测试名单只在开发版、体验版，
// 只对带定稿协议版本号的包卖——老版本永远看不到价格。读不到就不带，服务端按正式版、没有协议处理（看不到购买入口）。
// 协议没定稿（final 不是 true）的包不带版本号：付款一律现网、真扣钱（沙箱已去掉，创始人 10/29），
// 服务端版本号配错了也不会对草稿包卖
function payHeader() {
  const header = {};
  try {
    const terms = require('../content/pay-terms.js');
    // 和购买页的 pay.termsFinal 同一个判断（这里不引 pay.js：测试加载器要求每个依赖都有替身）：
    // 不一致的话入口还在、点进购买页却回首页（独立审阅 10/29）
    const final = !!(terms && terms.final === true && typeof terms.text === 'string' && terms.text.trim() && !/待.*定稿|占位/.test(terms.text));
    if (final && typeof terms.version === 'string' && terms.version) header['X-Youju-Pay-Terms'] = terms.version;
  } catch (e) { /* 读不到就不带 */ }
  try {
    const env = wx.getAccountInfoSync().miniProgram.envVersion;
    if (typeof env === 'string' && env) header['X-Youju-Env'] = env;
  } catch (e) { /* 读不到就不带，按正式版算 */ }
  return header;
}

// 工具能力分别授权：数据工具不依赖 AI 或支付开关，AI 仍按其独立准入条件开放。

const AI_DISABLED = { enabled: false, features: [], remaining: {}, disclosure: null };
const DATA_DISABLED = { enabled: false, features: [], remaining: {} };
// 收费入口（D-058）：服务端说在售（enabled）或有过订单（hasOrders）才显示；只认严格的 true
function payEntry(res) {
  const entry = (res && res.pay) || {};
  return { enabled: entry.enabled === true, hasOrders: entry.hasOrders === true };
}
let capabilitiesPromise;
let capabilitiesPending;
function advisorCapabilities(options = {}) {
  // 本次启动内共用一个请求；开启的结果一直缓存，关闭或失败的结果只缓存 15 秒；AI 页面进入时 refresh 重新取额度。
  if (capabilitiesPending) return capabilitiesPending;
  if (capabilitiesPromise && !options.refresh) return capabilitiesPromise;
  const source = isLive() ? request('/api/v1/advisor/capabilities', null, { header: payHeader() }) : Promise.resolve({});
  // reason 说明为什么用不了：consent 没同意协议（403）、offline 没连上或服务端出错、off 功能关着
  const result = source.then((res) => {
    const ai = (res && res.ai_advisor) || {};
    const data = (res && res.data_tools) || {};
    const data_tools = data.enabled === true ? { enabled: true, compareEnabled: data.compareEnabled === true, features: Array.isArray(data.features) ? data.features : [], remaining: data.remaining || {} } : Object.assign({}, DATA_DISABLED);
    // pay 原样带给工具表单：原来这里丢了 pay，收费开放后也不出现开通卡片（Codex 对接核对，10/16）
    const pay = payEntry(res);
    if (ai.enabled !== true) return { data_tools, pay, ai_advisor: Object.assign({}, AI_DISABLED), reason: ai.reason === 'consent' ? 'consent' : 'off' };
    return { data_tools, pay, ai_advisor: {
      enabled: true,
      features: Array.isArray(ai.features) ? ai.features : [],
      remaining: ai.remaining || {},
      disclosure: ai.disclosure == null ? null : ai.disclosure,
      // D-075：后台现在能不能处理（admin 的心跳；旧后台不带时当作能）、全站今天的用量满了没有
      available: ai.available !== false,
      siteFull: ai.siteFull === true,
    }, reason: '' };
  }).catch((err) => {
    const status = err && err.status;
    const reason = status === 403 ? 'consent' : (status && status < 500 && status !== 429 ? 'off' : 'offline');
    // 403 说"协议已更新"（同意过旧版本）时带上 consentUpdated，工具中心卡片直接写"已更新"（10/18 验收）
    const consentUpdated = reason === 'consent' && /已更新/.test((err && err.message) || '');
    return { data_tools: Object.assign({}, DATA_DISABLED), pay: payEntry(null), ai_advisor: Object.assign({}, AI_DISABLED), reason, consentUpdated };
  });
  capabilitiesPromise = result;
  capabilitiesPending = result;
  result.then((res) => {
    if (capabilitiesPending === result) capabilitiesPending = null;
    // “关闭”的结果只缓存 15 秒：登录前查到的关闭（403）不能一直记着，登录或加进白名单后回到页面要能重新查到
    if (!(res && res.ai_advisor && res.ai_advisor.enabled === true && res.data_tools && res.data_tools.enabled === true)) {
      setTimeout(() => { if (capabilitiesPromise === result) capabilitiesPromise = null; }, 15000);
    }
  });
  return result;
}

// 注销以后：在途的和缓存的能力答复都不再用（是注销以前的权限），下次重新问
function forgetCapabilities() {
  capabilitiesPromise = null;
  capabilitiesPending = null;
}

// 只发送后端要求的字段：interpret 只有 doc_id；clause 再加结构化的 company。
function createAdvisorTask(data, key) {
  if (!isLive() || !['compare', 'track', 'interpret', 'clause'].includes(data.kind)) {
    return Promise.reject(Object.assign(new Error('暂时没有可用工具'), { status: 404 }));
  }
  // 解读、对照带上同意过的使用须知版本（D-098）；数据工具不带
  const notice = typeof data.notice === 'string' && data.notice ? { notice: data.notice } : {};
  const body = ['compare', 'track'].includes(data.kind)
    ? { kind: data.kind, ...(data.file ? { file: data.file } : { rows: data.rows }) }
    : data.kind === 'clause'
    ? { kind: 'clause', doc_id: Number(data.doc_id), company: data.company || {}, ...notice }
    : { kind: 'interpret', doc_id: Number(data.doc_id), ...notice };
  return request('/api/v1/advisor/tasks', null, { method: 'POST', data: body, header: Object.assign(payHeader(), { 'Idempotency-Key': key }) }).catch((err) => {
    // 带代码的拒绝（D-075：AI_NOT_ELIGIBLE 带原因代码、AI_UNAVAILABLE）保留后台写的说明，另记原因代码；
    // 其余 422（输入校验）把逐项说明拼起来
    const coded = err.detail && typeof err.detail === 'object' && !Array.isArray(err.detail) && typeof err.detail.message === 'string';
    if (coded && typeof err.detail.reason === 'string') err.reason = err.detail.reason;
    if (err.status === 422 && err.detail != null && typeof err.detail !== 'string' && !coded) {
      err.message = Array.isArray(err.detail)
        ? err.detail.map((item) => (item && item.msg) || JSON.stringify(item)).join('\n') : JSON.stringify(err.detail);
    }
    throw err;
  });
}

// AI 对不对所有人开放（D-075，不需要身份）：底栏第 5 格、列表上的"AI 解读"据此决定给不给所有人看。
// 只问接口服务（不走 admin，两个服务设置不一样时以 api 为准）；在后台问，不显示"正在连接"
function advisorMode() {
  if (!isLive()) return Promise.resolve({ open: false, available: false });
  return withRetry((left) => requestOnce('/api/v1/advisor/mode', 'GET', undefined, {}, undefined, attemptTimeout(TIMEOUT, left)), 'GET', null, { quiet: true });
}

function advisorStatus() {
  return isLive() ? request('/api/v1/advisor/status') : Promise.reject(new Error('连接真实服务后才能使用工具'));
}

// 首页提前公布申报季加量的起止日期（D-070 ⑤）：日期只在 /advisor/status 的 season 里（开关关着或过了结束日为 null，
// 批量工具没开时这个接口 404；不用先同意协议）。首页每次显示都刷新，这一项正在取的、取到（或取不到）后 1 分钟内的都共用
// 一份：开关改了、日期过了，首页最多晚 1 分钟跟上。options.refresh 不用共用的（首页停着跨过 0 点时）。
// 取不到（没连真实服务、网络出错、冷启动等太久）当作没有这项活动。只返回 season 或 null，不报错；
// 不显示"正在连接"：首页其余内容不等它，慢了只是这一行晚点出来
const SEASON_REUSE = 60000;
let seasonMemo = null;
function advisorSeason(options = {}) {
  if (seasonMemo && !options.refresh && Date.now() < seasonMemo.until) return seasonMemo.promise;
  if (!isLive()) return Promise.resolve(null);
  const memo = { until: Infinity };
  memo.promise = withRetry((left) => requestOnce('/api/v1/advisor/status', 'GET', undefined, {}, undefined, attemptTimeout(TIMEOUT, left)), 'GET', null, { quiet: true })
    .then((res) => (res && res.season) || null, () => null)
    .then((season) => {
      memo.until = Date.now() + SEASON_REUSE;
      return season;
    });
  seasonMemo = memo;
  return memo.promise;
}

// 开始加量体验（D-070 ③）：只在确认页点"开始体验"时调用。服务端重复调用返回同一段体验，不会重新起算
function startBoostTrial() {
  if (!isLive()) return Promise.reject(new Error('连接真实服务后才能开始体验'));
  return request('/api/v1/advisor/trial', null, { method: 'POST', data: {} });
}

function advisorPreview(data) {
  if (!isLive() || !['compare', 'track'].includes(data.kind)) return Promise.reject(new Error('暂时没有可用工具'));
  return request('/api/v1/advisor/preview', null, { method: 'POST', data: { kind: data.kind, ...(data.file ? { file: data.file } : { rows: data.rows }) } });
}

function downloadAdvisorTask(id) {
  return request(`/api/v1/advisor/tasks/${encodeURIComponent(id)}/download`);
}

function advisorTaskPart(id, part) {
  return withRetry((left) => binaryPartOnce(`/api/v1/advisor/tasks/${encodeURIComponent(id)}/file${query({ part })}`, true, attemptTimeout(TIMEOUT, left)), 'GET');
}

function advisorTasks() {
  return isLive() ? request('/api/v1/advisor/tasks') : Promise.resolve({ items: [] });
}

function advisorTask(id) {
  return request(`/api/v1/advisor/tasks/${encodeURIComponent(id)}`);
}

function cancelAdvisorTask(id) {
  return request(`/api/v1/advisor/tasks/${encodeURIComponent(id)}/cancel`, null, { method: 'POST', data: {} });
}

function deleteAdvisorTask(id) {
  return request(`/api/v1/advisor/tasks/${encodeURIComponent(id)}`, null, { method: 'DELETE' });
}

// 改关注名称（小程序的 wx.request 不支持 PATCH，用 PUT）
function renameFollow(id, name) {
  return request(`/api/v1/me/follows/${id}`, null, { method: 'PUT', data: { name } });
}

function deleteFeedback(id) {
  return request(`/api/v1/me/feedback/${id}`, null, { method: 'DELETE' });
}

// 取消还没发出的提醒授权
function deleteSubscription(id) {
  return request(`/api/v1/me/subscriptions/${id}`, null, { method: 'DELETE' });
}

// 未用的订阅授权（还没发出的提醒）
function mySubscriptions() {
  return request('/api/v1/me/subscriptions');
}

function followNew(id, params) {
  return request(`/api/v1/me/follows/${id}/new`, params);
}

// 关注页的演示数据（没连接口时）
function follow() {
  return copy(mock.follow);
}

function files() {
  return copy(mock.files);
}

// 保存一次性订阅授权：newDocs 对应某个关注，deadline 对应某份文件的截止
function saveSubscription(kind, target) {
  if (!isLive()) return Promise.reject(new Error('演示数据不能订阅'));
  const data = { kind, templateId: config.templates[kind] };
  if (kind === 'newDocs') data.followId = target.followId;
  else data.docId = Number(target.docId);
  return request('/api/v1/me/subscriptions', null, { method: 'POST', data });
}

// ---- 批量工具 30 天、90 天（D-058、D-070；服务端开关关着时商品接口返回 404，小程序不显示购买入口） ----
function payProducts() {
  return isLive() ? request('/api/v1/pay/products', null, { header: payHeader() }) : Promise.resolve({ items: [] });
}
// 下单是写操作：不自动重试（重复下单由服务端"10 分钟内待支付最多 3 单"兜住，页面也会先查上一笔）
function createPayOrder(data) {
  if (!isLive()) return Promise.reject(new Error('付费服务暂未开放'));
  return request('/api/v1/pay/orders', null, { method: 'POST', data, header: payHeader() });
}
function payOrder(id) {
  if (!isLive()) return Promise.reject(new Error('付费服务暂未开放'));
  return request(`/api/v1/pay/orders/${encodeURIComponent(id)}`);
}
function payOrders() {
  return isLive() ? request('/api/v1/pay/orders') : Promise.resolve({ items: [] });
}
// 核对一张待确认的订单（付款后、打开订单页时）：服务端当场向微信查单，付了款就开通，不等推送和每分钟的补单。
// 返回订单，加上 check（这次核对的结果：paid / unpaid / closed / refunded / manual / unavailable；没查时为 null）。
// 服务端还没有这个接口（404）时退回只读订单，不把订单当成查不到
function checkPayOrder(id) {
  if (!isLive()) return Promise.reject(new Error('付费服务暂未开放'));
  return request(`/api/v1/pay/orders/${encodeURIComponent(id)}/check`, null, { method: 'POST' })
    .catch((err) => (err && err.status === 404 ? payOrder(id).then((order) => Object.assign({}, order, { check: null })) : Promise.reject(err)));
}
function refundPayOrder(id) {
  if (!isLive()) return Promise.reject(new Error('付费服务暂未开放'));
  return request(`/api/v1/pay/orders/${encodeURIComponent(id)}/refund`, null, { method: 'POST' });
}
// 申请或修改发票（同一订单待开时可改，幂等）
function requestInvoice(id, data) {
  if (!isLive()) return Promise.reject(new Error('付费服务暂未开放'));
  return request(`/api/v1/pay/orders/${encodeURIComponent(id)}/invoice`, null, { method: 'PUT', data });
}

module.exports = {
  watchStartup, stopStartup, prewarm, isLive, ensureSession, forgetSession, request, snapshotOnce, coverage, home, search, deadlineReport, listBoard, detail, calendar, lists, lookup, listRecord, exportFile, feedback,
  digest, latestDigest,
  attachmentPart, reading, exportPreview, advisorReading,
  AGREED_KEY, forgetAgreed, me, agree, deleteMe, myFollows, createFollow, deleteFollow, seenFollow, followNew, mySubscriptions,
  myData, renameFollow, deleteFeedback, deleteSubscription,
  follow, files, saveSubscription,
  advisorCapabilities, forgetCapabilities, advisorMode, advisorStatus, advisorSeason, advisorPreview, startBoostTrial, createAdvisorTask, advisorTasks, advisorTask, cancelAdvisorTask, deleteAdvisorTask, downloadAdvisorTask, advisorTaskPart,
  payProducts, createPayOrder, payOrder, payOrders, checkPayOrder, refundPayOrder, requestInvoice, payHeader,
};
