const api = require('../../utils/api.js');
const { PROVINCES, ALL, regionSelection, regionValue, areaLabel, uncoveredDistricts } = require('../../utils/regions.js');
const { previewDocs } = require('../../utils/exporter.js');
const { todayISO, dueView, monthDay, weekday } = require('../../utils/format.js');
const { watchDay, stopDay } = require('../../utils/daywatch.js');
const { readCache, writeCache, cachedLabel } = require('../../utils/cache.js');
const { flags } = require('../../utils/pages.js');

// 日历能翻到的月份：近 30 天所在的月到一年后所在的月（年×12+月，便于比较）
function monthRange(today) {
  const day = new Date(`${today}T00:00:00Z`).getTime();
  const at = (ms) => { const d = new Date(ms); return d.getUTCFullYear() * 12 + d.getUTCMonth() + 1; };
  return [at(day - 30 * 86400000), at(day + 365 * 86400000)];
}

// 截止（D-061）：原截止雷达和申报日历合成一页。7/14/30 天按列表看，也可以按月看。
// 日期只给人工核对过的，和 8 天以后到期、带原句的机器摘录；7 天内到期还没核对的只列标题，不写日期。
// "只看已核对"打开时列表不请求机器摘录（接口不带 excerpts，和以前的截止雷达一样），按月看在本机去掉摘录。
const PAGE_SIZE = 20;
const MONTH = 0;
const TABS = [
  { key: 7, label: '7 天内' },
  { key: 14, label: '14 天内' },
  { key: 30, label: '30 天内' },
  { key: MONTH, label: '按月看' },
];
const DEPTS = ['不限部门', '科技部门', '工信部门', '其他部门'];
const NO_SOON = { total: 0, items: [] };
// 默认视图（7 天内、不筛省份部门、没开"只看已核对"）存一份到本机，下次打开先显示（utils/cache.js）
const DEADLINE_CACHE = 'youjuDeadlineCacheV1';
const isDefaultView = ({ tab, province, city, district, dept, verifiedOnly }) => tab === 7 && !province && !city && !district && !dept && !verifiedOnly;
// 省市区参数：区县是后加的，没选区县时不带这一项，请求和以前一样
const areaParams = ({ province, city, district }) => (district ? { province, city, district } : { province, city });
// 选择器那一格显示的城市、区县：直辖市只写区县（省份已在左边）
const areaText = ({ province, city, district }) => [city !== province ? city : '', district].filter(Boolean).join(' · ');

// 转发（D-070）：路径带上正在看的视图（天数或月份、省市区、部门、只看已核对），接收人打开是同样的筛选条件，
// 结果按打开时的数据。参数逐个编码；微信把路径里的参数原样（没解码）交给 onLoad，接收端逐个解码一次，
// 坏的编码不报错，不认识的值不用
const pad = (n) => (n < 10 ? `0${n}` : `${n}`);
const decode = (value) => { try { return decodeURIComponent(value || ''); } catch (e) { return String(value || ''); } };

function sharePath(d) {
  const params = d.tab === MONTH ? [`month=${d.year}-${pad(d.month)}`] : [`days=${d.tab}`];
  [['province', d.province], ['city', d.city], ['district', d.district], ['dept', d.dept]].forEach(([key, value]) => {
    if (value) params.push(`${key}=${encodeURIComponent(value)}`);
  });
  if (d.verifiedOnly) params.push('verified=1');
  return `/pages/report/index?${params.join('&')}`;
}

// 卡片标题，如"山东·济南 7 天内截止的申报通知（科技部门）""2026年11月截止的申报通知"。按月看不筛部门，标题里不写部门
function shareTitle(d) {
  const area = [d.province, d.city !== d.province ? d.city : '', d.district].filter(Boolean).join('·');
  const when = d.tab === MONTH ? `${d.year}年${d.month}月` : `${d.tab} 天内`;
  const dept = d.tab !== MONTH && d.dept ? `（${d.dept}）` : '';
  return `${area ? `${area} ` : ''}${when}截止的申报通知${dept}${d.verifiedOnly ? '，只看已核对' : ''}`;
}

// 转发路径里的参数 → 页面的视图。天数只认 7/14/30；月份超出能翻到的范围就看本月；省份要在列表里，
// 城市区县按省市区选择器同样的规则整理（不合法就只按省份）；部门只认三个选项
function viewFromQuery(query, today) {
  const q = {};
  ['days', 'month', 'province', 'city', 'district', 'dept', 'verified'].forEach((key) => { q[key] = decode(query && query[key]).trim(); });
  const [thisYear, thisMonth] = today.split('-').map(Number);
  const view = { tab: 7, year: thisYear, month: thisMonth, province: '', city: '', district: '', dept: '', verifiedOnly: q.verified === '1' };
  if (q.month) {
    view.tab = MONTH;
    const ym = /^(\d{4})-(\d{2})$/.exec(q.month);
    const [year, month] = ym ? [Number(ym[1]), Number(ym[2])] : [0, 0];
    const [first, last] = monthRange(today);
    if (month >= 1 && month <= 12 && year * 12 + month >= first && year * 12 + month <= last) Object.assign(view, { year, month });
  } else if ([7, 14, 30].includes(Number(q.days)) && /^\d+$/.test(q.days)) {
    view.tab = Number(q.days);
  }
  if (q.province === '国家部委') view.province = q.province;
  else if (PROVINCES.includes(q.province)) {
    view.province = q.province;
    if (q.city) {
      try {
        const area = regionSelection([q.province, q.city, q.district || ALL]);
        if (area.province === q.province) Object.assign(view, { city: area.city, district: area.district });
      } catch (e) { /* 城市区县不合法：只按省份 */ }
    }
  }
  if (DEPTS.slice(1).includes(q.dept)) view.dept = q.dept;
  return view;
}

// 从转发卡片打开时页面栈里只有这一页：左上角显示"首页"（点了回首页），不显示返回箭头
const firstPage = () => typeof getCurrentPages === 'function' && getCurrentPages().length <= 1;

// 一条截止怎么显示。机器摘录按手机日期已进了 7 天内、或者没带原句的，不写日期（dueView 再拦一次）
function row(base, due) {
  const view = dueView(due);
  const dated = view.source !== 'unverified';
  return Object.assign(base, {
    kindText: due.kind || '申报截止',
    source: view.source,
    srcLabel: view.label,
    quote: dated ? view.quote : '',
    days: dated ? view.days : null,
    tone: dated && view.days < 0 ? 'past' : (dated && view.source === 'verified' ? (view.tone || 'normal') : 'normal'),
    dateText: dated ? monthDay(due.date) : '',
    week: dated ? `${weekday(due.date)}${due.time ? ` ${due.time}` : ''}` : '',
  });
}

// 列表（/reports/deadlines）的一条：带 excerpts 时有 source、quote；旧接口只有核对过的
function reportRow(d) {
  const due = d.due && typeof d.due === 'object'
    ? d.due
    : { kind: d.label, source: d.source || 'verified', date: d.date, time: d.time, quote: d.quote };
  return row({
    key: `r${d.id}`, docId: String(d.id), hasDetail: true, title: d.title,
    meta: [d.issuer, d.province, d.city, d.district].filter(Boolean).join(' · '), fileNumber: d.file_number || '',
    // 能不能解读（D-075，接口每行带）：行上的解读按钮据此显示；已截止的那组不放按钮
    ai: d.ai || null,
  }, due);
}

// 按月看（/calendar）的一条，what 是截止类型。旧接口的 due 是这一条的日期；带 excerpts 时日期在 date，
// due 换成整份通知的主截止（对象），机器摘录的 verified 为 false、带 source 和 quote
function calendarRow(d) {
  const iso = typeof d.due === 'string' ? d.due : d.date;
  const source = d.source || (d.verified ? 'verified' : 'unverified');
  // 地区文字照录服务端；来源是区县而文字里没写区县名时补上，不丢区县
  const region = d.region || '';
  return row({
    key: d.id, docId: String(d.docId || d.id), hasDetail: d.hasDetail !== false, title: d.title,
    meta: d.district && !region.includes(d.district) ? [region, d.district].filter(Boolean).join(' · ') : region, fileNumber: '', iso,
    ai: d.ai || null,
  }, { kind: d.what, source, date: iso, time: d.time, quote: d.quote });
}

const prefixOf = (year, month) => `${year}-${month < 10 ? `0${month}` : month}-`;

// 某年某月的日历格子，周一开头。due：有核对过的截止；ex：只有机器摘录；past：已截止
function monthCells(year, month, marks, today) {
  const first = new Date(year, month - 1, 1).getDay(); // 0=周日
  const lead = (first + 6) % 7;
  const total = new Date(year, month, 0).getDate();
  const cells = [];
  for (let i = 0; i < lead; i += 1) cells.push({ blank: true, key: `b${i}` });
  for (let day = 1; day <= total; day += 1) {
    const dow = new Date(year, month - 1, day).getDay();
    const mark = marks[day] || '';
    cells.push({
      key: `d${day}`, day, due: mark === 'due', ex: mark === 'ex', past: mark === 'past', has: mark === 'due' || mark === 'ex',
      weekend: dow === 0 || dow === 6, today: `${prefixOf(year, month)}${day < 10 ? `0${day}` : day}` === today,
    });
  }
  return cells;
}

// 没有带日期的截止时第一行写什么。7 天内只会有核对过的（机器摘录只给 8 天以后的）
function emptyTitle({ tab, month, verifiedOnly, province, dept }) {
  if (tab === MONTH) return verifiedOnly ? `${month}月没有核对过的截止日期` : `${month}月没有核对过或原文摘录的截止日期`;
  if (province || dept) return '暂无符合条件的项目';
  if (tab === 7 || verifiedOnly) return `${tab} 天内暂无核对过的截止日期`;
  return `${tab} 天内暂无核对过或原文摘录的截止日期`;
}

Page({
  data: {
    statusBarHeight: 20,
    navHeight: 44,
    // 页面栈里只有这一页（从转发卡片打开）：左上角显示"首页"
    firstPage: false,
    tabs: TABS,
    tab: 7,
    verifiedOnly: false,
    province: '', city: '', district: '', areaText: '', cityRegion: [], cityError: '',
    // 选的省份还没收录时写省份名（空结果下面写一句，10/29 审阅）；包里有没有使用帮助（页底的"截止日期怎么看 ›"）
    uncovered: '', has: flags(),
    dept: '',
    provinces: ['不限省份', '国家部委'].concat(PROVINCES),
    depts: DEPTS,
    summary: { 7: 0, 14: 0, 30: 0 },
    rows: [],
    total: 0,
    page: 1,
    // 7 天内有候选、还没核对的通知：只列标题，不写日期
    soon: NO_SOON,
    // 没有内容时的说明：截止日期正在人工核对，目前已核对几条（服务端给的数字）
    emptyTitle: '',
    // 显示的是本机存的上次数据时写明（取到新数据后清空）
    cachedText: '',
    // 显示的是本机存的或快照的数据、实时数据还没回来：份数照常写，不写"—"
    prefilled: false,
    loading: false,
    error: '',
    // 按月看
    year: 0,
    month: 0,
    cells: [],
    sel: '',
    selDay: 0,
    selLabel: '',
    past: [],
    pastOpen: false,
    truncated: false,
  },

  onLoad(query) {
    const { statusBarHeight, navHeight } = getApp().globalData;
    // 从转发卡片打开时按卡片上的视图显示；平常打开是 7 天内、不筛选
    const view = viewFromQuery(query, todayISO());
    this.setData({ statusBarHeight, navHeight, firstPage: firstPage(), ...view, areaText: areaText(view), cityRegion: regionValue(view.province) });
    if (view.tab === MONTH) this.loadMonth(); else this.load(true);
    this.checkUncovered();
  },
  // 转发给好友和群（D-070）：不开朋友圈，不带任何奖励
  onShareAppMessage() {
    return { title: shareTitle(this.data), path: sharePath(this.data) };
  },
  onShow() {
    if (this.loadedDay && this.loadedDay !== todayISO()) this.reload();
    watchDay(this, () => this.reload());
  },
  onHide() { stopDay(this); },
  onUnload() { stopDay(this); },
  // 从转发卡片打开（左上角是"首页"）时直接回首页；平常返回上一页，返回不了也回首页
  goBack() {
    if (this.data.firstPage) { wx.switchTab({ url: '/pages/home/index' }); return; }
    wx.navigateBack({ fail: () => wx.switchTab({ url: '/pages/home/index' }) });
  },

  reload() {
    this.cal = null;
    if (this.data.tab === MONTH) this.loadMonth(); else this.load(true);
  },
  retry() { this.reload(); },

  load(reset) {
    if (!reset && this.data.loading) return;
    const page = reset ? 1 : this.data.page + 1;
    const requestSeq = (this.requestSeq || 0) + 1;
    this.requestSeq = requestSeq;
    this.calSeq = (this.calSeq || 0) + 1; // 丢掉还没回来的按月看请求
    this.loadedDay = todayISO();
    const { tab, province, city, district, dept, verifiedOnly } = this.data;
    const unfiltered = tab === 30 && !province && !city && !district && !dept;
    if (!this.optionsLoading && !this.filterOptionsLoaded && !unfiltered) this.loadOptions();
    const cacheable = reset && isDefaultView(this.data);
    const cached = cacheable && !this.data.rows.length ? readCache(DEADLINE_CACHE) : null;
    if (cached) {
      this.show(cached.data, { reset: true, page: 1, cachedText: cachedLabel(cached.at), prefilled: true });
      this.setData({ loading: true, error: '' });
    } else {
      this.setData(reset ? { loading: true, error: '', rows: [], cachedText: '', prefilled: false } : { loading: true, error: '' });
    }
    const save = (res) => writeCache(DEADLINE_CACHE, {
      summary: res.summary, items: res.items, total: res.total, unverifiedSoon: res.unverifiedSoon,
      verified_total: res.verified_total,
    });
    // 默认视图另向常驻的 admin 要首屏快照（不等接口服务冷启动）；实时的回来了就以实时的为准
    let live = false;
    let fresh = false;
    if (cacheable && api.snapshotOnce) {
      api.snapshotOnce().then((snap) => {
        if (!snap || !snap.deadlines || live || requestSeq !== this.requestSeq) return;
        fresh = true;
        this.show(snap.deadlines, { reset: true, page: 1, cachedText: '', prefilled: true });
        this.setData({ loading: true });
        save(snap.deadlines);
      });
    }
    const request = () => api.deadlineReport(Object.assign({ days: tab }, areaParams(this.data), { dept, page, size: PAGE_SIZE }), { verifiedOnly });
    (district ? this.districtGate().then(request) : request())
      .then((res) => {
        if (requestSeq !== this.requestSeq) return;
        live = true;
        if (unfiltered && !this.filterOptionsLoaded) this.setOptions(res);
        this.show(res, { reset, page, cachedText: '', prefilled: false });
        if (cacheable) save(res);
      })
      .catch((err) => {
        if (requestSeq !== this.requestSeq) return;
        // 显示着快照（一分钟内的数据）就不报错；显示着本机存的上次数据就留着，只在上面写明没更新
        if (fresh) this.setData({ loading: false, prefilled: false });
        else this.setData({ loading: false, error: err.message });
      });
  },

  // 显示一页结果（接口刚返回的，或本机存的上次的）；截止日期按手机当天重新算
  show(res, { reset, page, cachedText, prefilled }) {
    const rows = (res.items || []).map(reportRow);
    this.setData({
      summary: res.summary || { 7: 0, 14: 0, 30: 0 },
      rows: reset ? rows : this.data.rows.concat(rows),
      total: res.total, page, loading: false, cachedText, prefilled: !!prefilled,
      soon: this.data.verifiedOnly ? NO_SOON : (res.unverifiedSoon || NO_SOON),
      emptyTitle: emptyTitle(this.data),
    });
  },

  setOptions(res) {
    this.filterOptionsLoaded = true;
    this.setData({ provinces: ['不限省份', '国家部委'].concat(PROVINCES) });
  },

  loadOptions() {
    this.optionsLoading = true;
    api.deadlineReport({ days: 30, province: '', dept: '', page: 1, size: 1 })
      .then((res) => this.setOptions(res))
      .catch(() => {})
      .then(() => { this.optionsLoading = false; });
  },

  // 按月看：一次取全部（接口分页取到 1000 条为止），换月、点日子、切"只看已核对"都在本机算
  loadMonth() {
    if (this.data.cachedText) this.setData({ cachedText: '' });
    const seq = (this.calSeq || 0) + 1;
    this.calSeq = seq;
    this.requestSeq = (this.requestSeq || 0) + 1; // 丢掉还没回来的列表请求
    this.loadedDay = todayISO();
    if (this.cal) { this.setData({ loading: false, error: '' }); this.showMonth(); return; }
    this.setData({ loading: true, error: '', rows: [] });
    const request = () => api.calendar(areaParams(this.data));
    (this.data.district ? this.districtGate().then(request) : request()).then((res) => {
      if (seq !== this.calSeq) return;
      this.cal = res;
      this.setData({ loading: false, truncated: !!res.truncated });
      this.showMonth();
    }).catch((err) => {
      if (seq !== this.calSeq) return;
      this.setData({ loading: false, error: err.unqueried ? err.message : `加载失败：${err.message}` });
    });
  },

  // 选了区县：先确认收录范围里有这个省、市、区县再查。旧服务会忽略区县参数，不能先查成全市或全省；
  // 收录范围没取到也不查。只有选了区县才按需加载收录范围，平时截止页不多发请求
  districtGate() {
    const { province, city, district } = this.data;
    const key = `${province}/${city}/${district}`;
    const stop = (message) => { throw Object.assign(new Error(`${message}没有查询，不会改为全市或全省；未查询不代表没有相关通知。`), { unqueried: true }); };
    return require('../../utils/coverage.js').loadCoverage().catch(() => null).then((c) => {
      if (!uncoveredDistricts([key], c).length) return;
      if (c && Array.isArray(c.districts)) stop(`${areaLabel(key)}暂未收录区县来源，`);
      stop('区县收录范围没有取到，暂不能确认该区县是否已收录，');
    });
  },

  showMonth() {
    if (!this.cal) return;
    const { year, month, sel, verifiedOnly } = this.data;
    const prefix = prefixOf(year, month);
    const all = (this.cal.items || []).concat(this.cal.past || []).map(calendarRow);
    const upcoming = all.filter((d) => d.source !== 'unverified' && d.days >= 0 && (!verifiedOnly || d.source === 'verified'));
    // 已截止的只放核对过的（含按截止时刻刚过去、接口还算作未截止的）
    const past = all.filter((d) => d.source === 'verified' && d.days < 0 && d.days >= -30)
      .sort((a, b) => (a.iso < b.iso ? 1 : a.iso > b.iso ? -1 : 0));
    const marks = {};
    upcoming.filter((d) => d.iso.startsWith(prefix)).forEach((d) => {
      const day = Number(d.iso.slice(8));
      if (d.source === 'verified') marks[day] = 'due'; else if (marks[day] !== 'due') marks[day] = 'ex';
    });
    past.filter((d) => d.iso.startsWith(prefix)).forEach((d) => {
      const day = Number(d.iso.slice(8));
      if (!marks[day]) marks[day] = 'past';
    });
    const inMonth = upcoming.filter((d) => d.iso.startsWith(prefix));
    const shown = sel ? inMonth.filter((d) => d.iso === sel) : inMonth;
    const [first, last] = monthRange(todayISO());
    this.setData({
      canPrev: year * 12 + month > first,
      canNext: year * 12 + month < last,
      cells: monthCells(year, month, marks, todayISO()),
      rows: shown,
      total: shown.length,
      past: sel ? [] : past.filter((d) => d.iso.startsWith(prefix)),
      selDay: sel ? Number(sel.slice(8)) : 0,
      selLabel: sel && shown.length ? shown[0].dateText : '',
      soon: verifiedOnly ? NO_SOON : (this.cal.unverifiedSoon || NO_SOON),
      emptyTitle: emptyTitle(this.data),
    });
  },

  pickTab(e) {
    const tab = Number(e.currentTarget.dataset.key);
    if (tab === this.data.tab) return;
    this.setData({ tab, sel: '', pastOpen: false });
    if (tab === MONTH) this.loadMonth(); else this.load(true);
  },
  toggleVerified(e) {
    this.setData({ verifiedOnly: !!e.detail.value, sel: '' });
    if (this.data.tab === MONTH) { if (this.cal) this.showMonth(); else this.loadMonth(); } else this.load(true);
  },
  // 换省份清掉城市和区县；省市区选择器重新打开时停在这个省
  pickProvince(e) {
    const index = Number(e.detail.value);
    const province = index === 0 ? '' : this.data.provinces[index];
    this.setData({ province, city: '', district: '', areaText: '', cityRegion: regionValue(province), cityError: '' }); this.reloadArea();
  },
  // 单选：省份一栏选“全部”是不限省份，城市一栏“全部”是全省，区县一栏“全部”是全市
  chooseCity(e) {
    try {
      const selected = regionSelection(e.detail.value);
      const area = { province: selected.province, city: selected.city, district: selected.district };
      this.setData({ ...area, areaText: areaText(area), cityRegion: e.detail.value, cityError: selected.note });
      this.reloadArea();
    } catch (err) { this.setData({ cityError: err.message }); }
  },
  clearCity() { this.setData({ city: '', district: '', areaText: '', cityRegion: regionValue(this.data.province), cityError: '' }); this.reloadArea(); },
  reloadArea() { this.cal = null; this.setData({ sel: '', rows: [], past: [], soon: NO_SOON }); if (this.data.tab === MONTH) this.loadMonth(); else this.load(true); this.checkUncovered(); },
  // 选的省份整个还没收录（网站不让程序访问等）：空结果时写明，免得以为这个省近期没有截止（10/29 审阅）。
  // 只在选了省份时才取收录范围（缓存 10 分钟），平时截止页不多发请求
  checkUncovered() {
    const { province } = this.data;
    if (this.data.uncovered) this.setData({ uncovered: '' });
    if (!province || province === '国家部委') return;
    require('../../utils/coverage.js').loadCoverage().catch(() => null).then((c) => {
      if (province !== this.data.province) return;
      const missing = !!(c && Array.isArray(c.notCovered) && c.notCovered.some((r) => r && r.name === province));
      this.setData({ uncovered: missing ? province : '' });
    });
  },
  // 页底"截止日期怎么看 ›"：显示规则写在使用帮助里（包里有帮助页才显示）
  help() {
    if (this.data.has.help) wx.navigateTo({ url: '/pages/help/index?topic=deadline' });
  },
  pickDept(e) {
    const index = Number(e.detail.value);
    this.setData({ dept: index === 0 ? '' : this.data.depts[index] }); this.load(true);
  },
  more() { if (this.data.tab !== MONTH && this.data.rows.length < this.data.total) this.load(false); },

  shiftMonth(e) {
    let { year, month } = this.data;
    month += Number(e.currentTarget.dataset.step);
    if (month === 0) { month = 12; year -= 1; }
    if (month === 13) { month = 1; year += 1; }
    // 日历数据只有近 30 天到未来一年（后台接口的范围），翻出去会误显示"没有截止日期"
    const [first, last] = monthRange(todayISO());
    const key = year * 12 + month;
    if (key < first || key > last) return;
    this.setData({ year, month, sel: '', pastOpen: false });
    this.showMonth();
  },
  pickDay(e) {
    const { day, has } = e.currentTarget.dataset;
    if (!has) return;
    const iso = `${prefixOf(this.data.year, this.data.month)}${day < 10 ? `0${day}` : day}`;
    this.setData({ sel: this.data.sel === iso ? '' : iso });
    this.showMonth();
  },
  clearSel() { this.setData({ sel: '' }); this.showMonth(); },
  togglePast() { this.setData({ pastOpen: !this.data.pastOpen }); },

  open(e) {
    const { id, has } = e.currentTarget.dataset;
    if (!has) return;
    wx.navigateTo({ url: `/pages/detail/index?id=${id}` });
  },
  // 没有内容时去搜索申报通知；选了省份、部门的带过去（取值和搜索筛选一致）。
  // 国家部委在搜索里是"层级"（UI 第二轮起不在地区里），服务端两处是同一个条件，结果相同
  goSearch() {
    const params = [`kind=${encodeURIComponent('申报通知')}`];
    const { province, city, district } = this.data;
    if (province === '国家部委') params.push(`levels=${encodeURIComponent(province)}`);
    else if (district) params.push(`districts=${encodeURIComponent(`${province}/${city}/${district}`)}`);
    else if (city) params.push(`cities=${encodeURIComponent(`${province}/${city}`)}`);
    else if (province) params.push(`regions=${encodeURIComponent(province)}`);
    if (this.data.dept) params.push(`depts=${encodeURIComponent(this.data.dept)}`);
    wx.navigateTo({ url: `/pages/search/index?${params.join('&')}` });
  },
  // 导出记录用这份文件的标题（和详情页一样，超过 30 个字截短）；没有标题时写"截止"
  exportOne(e) {
    const { id, title } = e.currentTarget.dataset;
    const chars = Array.from(String(title || '').trim());
    previewDocs([id], { label: chars.length ? (chars.length > 30 ? `${chars.slice(0, 30).join('')}…` : chars.join('')) : '截止' });
  },
});
