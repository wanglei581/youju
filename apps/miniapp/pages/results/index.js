const api = require('../../utils/api.js');
const { exportDocs, RECORD_EVENT } = require('../../utils/exporter.js');
// 包里有使用帮助时，页底放"数据说明 ›"：截止日期的几种写法写在帮助里（agy 第 3 轮）
const { flags } = require('../../utils/pages.js');
const { daysUntil } = require('../../utils/format.js');
// 统一按北京时间显示生成时间，不随设备时区改变，也不把原始 ISO 时区串呈现给用户。
function generatedTime(value) {
  if (!value) return '生成时间未提供';
  const dateOnly = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  if (dateOnly) return `${dateOnly[1]}年${Number(dateOnly[2])}月${Number(dateOnly[3])}日`;
  const stamp = Date.parse(value);
  if (!Number.isFinite(stamp)) return '生成时间未提供';
  const date = new Date(stamp + 8 * 60 * 60 * 1000);
  const pad = n => String(n).padStart(2, '0');
  return `${date.getUTCFullYear()}年${date.getUTCMonth() + 1}月${date.getUTCDate()}日 ${pad(date.getUTCHours())}:${pad(date.getUTCMinutes())}（北京时间）`;
}
// 11/4 完整测试 F7：新导出和页面都写"原文摘录"，旧接口的"机器摘录"仍兼容；没有能显示的日期只写"截止时间见原文"。
// 批量工具结果每页的条数，和接口一致（后台 api/advisor.py read_result 每页 20 条）：只用来算“跳到明细”翻到第几页
const PAGE_SIZE = 20;
const SEE_ORIGINAL = '截止时间见原文';
const SOON = '可能 7 天内截止';
const EXCERPT_MARK = '（原文摘录）';
// 文件里"截止日期"一格按"；"连着写：核对过的写成"企业申报截止 2026-11-06 18:00"（自带类型），已变更的写成
// "原定 企业申报截止 2026-11-01 已延期，见新通知《…》"；原文摘录只写日期，类型在"日期角色"里。
const DATE_AT = /(\d{4}-\d{2}-\d{2})(?: (\d{1,2}:\d{2}))?/;
// 没核对的那一类截止可能 7 天内到期（接口给 due_soon，和列表、详情同一口径，10/29 独立审阅）：
// 没有日期时写"可能 7 天内截止"；还有效的日期（不算"原定……"那几条）都不在 7 天内时，后面补一句，免得以为还早
function deadlineText(item, now) {
  const value = String(item.deadline || '').replace(/（机器摘录）/g, EXCERPT_MARK);
  // 一个日期都没写的（没核对、没写明）只写一句；原文链接已失效的（接口给 link_gone）不写"截止时间见原文"
  // （原文已打不开），出处后面标一句。只有"原定……已延期"的照写，不丢变更（Codex 第 8 轮）
  if (!DATE_AT.test(value)) return item.due_soon === true ? SOON : (item.link_gone === true ? '' : SEE_ORIGINAL);
  // 核对过的、已变更的自带类型，照写，不再接"日期角色"（原来写成"企业申报截止 2026-11-10 企业申报截止"，Codex 第 9 轮）；
  // 原文摘录的补上类型，末尾标一次"（原文摘录）"：企业申报截止 2026-11-06（原文摘录）
  const excerpt = value.includes(EXCERPT_MARK);
  const kind = String(item.date_role || '').replace(/（机器摘录）/g, EXCERPT_MARK).split(EXCERPT_MARK).join('');
  const text = excerpt ? `${kind ? `${kind} ` : ''}${value.split(EXCERPT_MARK).join('')}（原文摘录）` : value;
  if (item.due_soon !== true) return text;
  // 带时刻的按时刻算（当天过了点就算已截止）
  const near = value.split('；').some((part) => {
    const at = part.trim().startsWith('原定') ? null : DATE_AT.exec(part);
    if (!at) return false;
    const days = daysUntil(at[1], now, at[2]);
    return days >= 0 && days <= 7;
  });
  return near ? text : `${text}；另有一类${SOON}`;
}
// 文件里的写法搬到页面上要收一收（10/29 独立审阅按真实数据看到的）：空的发布状态不留两个"·"；支持方式没核对时文件里写
// "见原文"、不是申报通知写"—"，页面上都不写这一行；出处只写网站名称，去掉括号里的网址（D-097，文件里照旧带）
const NO_SUPPORT = ['', '见原文', '—'];
const HOST_IN_BRACKETS = /（[^（）\u4e00-\u9fff]*\.[^（）\u4e00-\u9fff]*）/g;
function catalogueItem(item, now) {
  const support = String(item.support || '').trim();
  return {
    ...item,
    deadlineText: deadlineText(item, now),
    metaText: [item.kind, item.status, item.region].filter(Boolean).join(' · '),
    supportText: NO_SUPPORT.includes(support) ? '' : support,
    siteText: String(item.sites || '').replace(HOST_IN_BRACKETS, ''),
  };
}
Page({
  data: { loading: false, error: '', result: null, current: false, saving: false, advisor: false, page: 1, nextCursor: null, detailPage: 0, changed: false, has: flags() },
  onLoad(q) {
    let value = q.ids || '';
    try { value = decodeURIComponent(value); } catch (e) { value = ''; }
    this.ids = value.split(',').filter(Boolean);
    this.taskId = String(q.taskId || '');
    // 保存时导出记录用的名称、要替代的旧记录编号：exporter.previewDocs 用页面间的事件通道交过来（不放网址）；
    // 没交过来（或事件通道出错）就照旧用结果标题、新增一条，页面照常打开
    this.label = '';
    this.replaces = undefined;
    try {
      const channel = typeof this.getOpenerEventChannel === 'function' ? this.getOpenerEventChannel() : null;
      if (channel && typeof channel.on === 'function') {
        channel.on(RECORD_EVENT, (info) => {
          this.label = info && typeof info.label === 'string' ? info.label.trim() : '';
          this.replaces = info && Number.isSafeInteger(info.replaces) && info.replaces > 0 ? info.replaces : undefined;
        });
      }
    } catch (e) { /* 同上：拿不到就不用 */ }
    this.setData({ current: q.current === '1', advisor: q.mode === 'advisor' });
  },
  onShow() { this.visible = true; return this.restart(); },
  onHide() { this.visible = false; this.seq = (this.seq || 0) + 1; this.setData({ result: null, loading: false, saving: false }); },
  onUnload() { this.onHide(); },
  restart() { this.cursors = ['']; this.cursorIndex = 0; this.revision = ''; return this.load(); },
  load() {
    const seq = this.seq = (this.seq || 0) + 1;
    const current = () => this.visible && seq === this.seq;
    this.setData({ loading: true, error: '', result: null, changed: false, permanentError: false });
    if (this.data.advisor ? !/^\d+$/.test(this.taskId) : !this.ids.length || this.ids.length > 200 || this.ids.some((id) => !/^\d+$/.test(id))) {
      this.setData({ loading: false, error: '结果地址无效，请返回重新选择。' }); return Promise.resolve();
    }
    const request = this.data.advisor ? api.advisorReading(this.taskId, { cursor: this.cursors[this.cursorIndex], revision: this.revision }) : api.exportPreview(this.ids);
    return request.then((res) => {
      if (!current()) return;
      const kindOk = this.data.advisor ? ['compare', 'track'].includes(res && res.kind) : res && res.kind === 'catalogue';
      if (!res || !kindOk || !res.revision || !Array.isArray(res.items) || res.items.length > 200) throw new Error('结果信息不完整，请重试');
      if (this.revision && res.revision !== this.revision) throw Object.assign(new Error('内容版本已变化'), { status: 409 });
      const next = res.nextCursor == null ? null : String(res.nextCursor);
      if (next !== null && (!next || this.cursors.slice(0, this.cursorIndex + 1).includes(next))) throw new Error('结果分页信息有误，请重试');
      this.revision = res.revision;
      const now = new Date();
      const items = this.data.advisor ? res.items : res.items.map((item) => catalogueItem(item, now));
      // 接口给的汇总条数（旧接口没有：不拆，照旧写“共 N 行”；agy 审阅 #441：用 rowCount 推会把明细和汇总算反）
      const summaryCount = Number.isInteger(res.summaryCount) && res.summaryCount > 0 && res.summaryCount <= res.total ? res.summaryCount : 0;
      // 明细从第几页开始（汇总在前、明细在后）：汇总超过一页时，标题下给“跳到明细”（11/5 500 家实测：500 家要先翻 25 页汇总）
      const detailPage = this.data.advisor && summaryCount && summaryCount < res.total ? Math.floor(summaryCount / PAGE_SIZE) + 1 : 0;
      this.setData({ result: { ...res, items, summaryCount, generatedAtText: generatedTime(res.generatedAt) }, page: this.cursorIndex + 1, nextCursor: next, detailPage });
    }).catch((err) => {
      if (!current()) return;
      if ([403, 404, 409, 410].includes(err.status)) { this.revision = ''; this.cursors = ['']; this.cursorIndex = 0; }
      this.setData({ result: null, nextCursor: null, changed: err.status === 409, permanentError: [404, 410].includes(err.status), error: err.message || '结果未加载，请重试' });
    }).then(() => { if (current()) this.setData({ loading: false }); });
  },
  retry() { if (this.data.saving) return; return this.data.changed ? this.restart() : this.load(); },
  back() { wx.navigateBack({ fail: () => wx.switchTab({ url: '/pages/me/index' }) }); },
  next() {
    if (this.data.loading || this.data.saving || this.data.nextCursor === null) return;
    this.cursors = this.cursors.slice(0, this.cursorIndex + 1); this.cursors.push(this.data.nextCursor); this.cursorIndex += 1;
    return this.load();
  },
  previous() { if (this.data.loading || this.data.saving || this.cursorIndex < 1) return; this.cursorIndex -= 1; return this.load(); },
  // 直接翻到明细开始的那一页；中间各页的位置照每页条数补上，“上一页”照常一页页往回翻
  jumpDetail() {
    const target = this.data.detailPage - 1;
    if (this.data.loading || this.data.saving || !this.revision || target <= this.cursorIndex) return;
    this.cursors = Array.from({ length: target + 1 }, (_, i) => (i ? String(i * PAGE_SIZE) : ''));
    this.cursorIndex = target;
    return this.load();
  },
  detail(e) { wx.navigateTo({ url: `/pages/detail/index?id=${encodeURIComponent(e.currentTarget.dataset.id)}` }); },
  help() { if (this.data.has.help) wx.navigateTo({ url: '/pages/help/index?topic=deadline' }); },
  read(e) { wx.navigateTo({ url: `/pages/reader/index?id=${encodeURIComponent(e.currentTarget.dataset.id)}` }); },
  save() {
    if (!this.data.result || this.data.saving) return;
    const seq = this.seq; const result = this.data.result;
    this.setData({ saving: true, error: '' });
    const stale = () => { if (this.visible && seq === this.seq) this.setData({ result: null, error: '内容已更新，请重新查看结果后保存。', changed: true }); };
    const job = this.data.advisor ? require('../../utils/data-tools.js').openResult(this.taskId, {
      task: { kind: result.kind, rowCount: result.rowCount }, current: () => this.visible && seq === this.seq,
    }) : exportDocs(this.ids, {
      revision: result.revision, label: this.label || result.title, replaces: this.replaces, onStale: stale, current: () => this.visible && seq === this.seq,
      // 在这一页再保存（如再存一份 Word）时替代刚存的那条，不再多出一条同名记录
      onSaved: (id) => { this.replaces = id; },
    });
    return job.catch((err) => { if (this.visible && seq === this.seq && !err.cancelled) this.setData({ error: err.message }); })
      .then(() => { if (this.visible && seq === this.seq) this.setData({ saving: false }); });
  },
});
