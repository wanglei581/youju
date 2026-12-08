const api = require('../../utils/api.js');
const exportsLog = require('../../utils/exports.js');
const { previewDocs, exists, removeFiles } = require('../../utils/exporter.js');
const { shortTime } = require('../../utils/format.js');

const FORMAT_NAME = { xlsx: 'Excel', docx: 'Word' };

// 转发时的文件名：去掉文件名里不能用的字符；最多 40 个字，按字符截，不把表情拆成半个，旧记录里的半个字也去掉（12/08 审阅）
function fileName(record) {
  const chars = Array.from((record.label || '有据导出').replace(/[\\/:*?"<>|\s]+/g, '_')).filter((c) => !/^[\uD800-\uDFFF]$/.test(c));
  return `${chars.slice(0, 40).join('') || '有据导出'}.${record.format}`;
}

// 导出记录只存在这台手机上（utils/exports.js）；演示模式显示演示数据
Page({
  data: { demo: true, files: [] },

  onShow() {
    this.dead = false;
    this.visible = true;
    this.epoch = (this.epoch || 0) + 1;
    if (typeof this.getTabBar === 'function' && this.getTabBar()) this.getTabBar().setData({ selected: 2 });
    this.load();
  },

  onHide() { this.visible = false; this.epoch = (this.epoch || 0) + 1; },
  onUnload() { this.dead = true; this.onHide(); },

  load() {
    if (!api.isLive()) {
      api.files().then((files) => this.setData({ demo: true, files: files.map((f, i) => Object.assign({ id: `demo${i}` }, f)) }));
      return;
    }
    this.records = exportsLog.list();
    this.setData({
      demo: false,
      files: this.records.map((r) => ({
        id: r.id,
        badge: r.format.toUpperCase(),
        name: r.label,
        meta: `${r.count} ${r.source === 'advisor' ? '家' : '份'} · ${FORMAT_NAME[r.format] || r.format} · ${Math.max(1, Math.round((r.size || 0) / 1024))} KB · ${shortTime(r.at)}`,
        expired: !exists(r.path),
      })),
    });
  },

  record(e) {
    return this.data.demo ? null : this.records[e.currentTarget.dataset.index];
  },

  open(e) {
    const r = this.record(e);
    if (!r) { wx.showToast({ title: '演示数据，导出后可以打开', icon: 'none' }); return; }
    if (r.source === 'advisor') { wx.navigateTo({ url: `/pages/results/index?mode=advisor&taskId=${encodeURIComponent(r.taskId)}` }); return; }
    // 名称照旧；在结果页再保存时，新记录替代这一条
    if (Array.isArray(r.ids)) { previewDocs(r.ids, { current: true, label: r.label, replaces: r.id }); return; }
    wx.showToast({ title: '旧记录缺少来源编号，请重新查询', icon: 'none' });
  },

  // 转发到聊天；要在电脑上保存，发给"文件传输助手"
  forward(e) {
    const r = this.record(e);
    if (!r) { wx.showToast({ title: '演示数据，导出后可以转发', icon: 'none' }); return; }
    if (!wx.shareFileMessage) {
      wx.showToast({ title: '当前微信暂不支持文件转发，请升级后再试', icon: 'none' });
      return;
    }
    wx.shareFileMessage({
      filePath: r.path,
      fileName: fileName(r),
      fail: (err) => {
        if (err && /cancel/.test(err.errMsg || '')) return;
        wx.showToast({ title: '没能转发，请稍后再试', icon: 'none' });
      },
    });
  },

  // 本机只保留最近一次导出的文件：更早的按原来的文件和格式重新导出
  reexport(e) {
    const r = this.record(e);
    if (!r) { wx.showToast({ title: '演示数据不能导出', icon: 'none' }); return; }
    if (r.source === 'advisor') {
      wx.navigateTo({ url: `/pages/results/index?mode=advisor&taskId=${encodeURIComponent(r.taskId)}` });
      return;
    }
    // 在结果页保存后，新文件和记录替代这一条（打开失败也替代）；名称照旧
    previewDocs(r.ids, { current: true, label: r.label, replaces: r.id }).then(() => this.load());
  },

  clearAll() {
    wx.showModal({
      title: '清空导出记录',
      content: '清空这台手机上的导出记录和导出的文件？',
      confirmText: '清空',
      confirmColor: '#E5484D',
      success: (res) => {
        if (!res.confirm) return;
        // 清空确认立即使下载失效；在途写文件完成后只删除那次下载的独立路径。
        this.epoch = (this.epoch || 0) + 1;
        // 记录和文件都要删，删完再看结果
        const cleared = exportsLog.clear();
        const filesLeft = removeFiles();
        this.load();
        wx.showToast({ title: cleared && filesLeft === 0 ? '已清空' : '有的记录或文件没删掉，请稍后再试', icon: 'none' });
      },
    });
  },
});
