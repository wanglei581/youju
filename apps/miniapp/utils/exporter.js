// 导出 Excel / Word：请求导出接口，把文件存到本机后用微信打开；打开后右上角菜单可转发给朋友或电脑版微信
const api = require('./api.js');
const { todayISO } = require('./format.js');
const exportsLog = require('./exports.js');

const MAX = 200;

function chooseFormat() {
  return new Promise((resolve) => {
    wx.showActionSheet({
      itemList: ['导出 Excel', '导出 Word'],
      success: (res) => resolve(res.tapIndex === 0 ? 'xlsx' : 'docx'),
      fail: () => resolve(null), // 用户取消
    });
  });
}

// 本机只保留最近一次导出的文件：新文件写好、记录存好之后再删旧的，免得占用手机空间（keep 为空时全部删除）。
// 返回没删掉的文件数
function clearOld(fs, keep) {
  let failed = 0;
  try {
    fs.readdirSync(wx.env.USER_DATA_PATH)
      .filter((name) => name.indexOf('有据导出_') === 0 && `${wx.env.USER_DATA_PATH}/${name}` !== keep)
      .forEach((name) => { try { fs.unlinkSync(`${wx.env.USER_DATA_PATH}/${name}`); } catch (e) { failed += 1; } });
  } catch (e) {
    failed += 1;
  }
  return failed;
}

function write(fs, filePath, buffer) {
  return new Promise((resolve, reject) => {
    fs.writeFile({ filePath, data: buffer, success: () => resolve(filePath), fail: reject });
  });
}

// 同一毫秒的并行保存也必须使用不同路径，取消旧下载时不能误删新文件。
let saveSequence = 0;
function save(buffer, format) {
  const fs = wx.getFileSystemManager();
  const filePath = `${wx.env.USER_DATA_PATH}/有据导出_${todayISO()}_${Date.now()}_${++saveSequence}.${format}`;
  // 写入失败就提示，不动旧文件
  return write(fs, filePath, buffer).catch(() => { throw new Error('保存文件失败，请稍后再试'); });
}

// 仅删除本次保存返回的应用导出路径，不接受任意文件路径或目录穿越。
function remove(filePath) {
  const prefix = `${wx.env.USER_DATA_PATH}/有据导出_`;
  if (typeof filePath !== 'string' || !filePath.startsWith(prefix) || !/^[^/\\]+\.(xlsx|docx)$/.test(filePath.slice(prefix.length))) return false;
  try { wx.getFileSystemManager().unlinkSync(filePath); return true; }
  catch (err) { return !exists(filePath); }
}

// 清空导出记录时，把本机的导出文件也删掉；返回没删掉的文件数
function removeFiles() {
  return clearOld(wx.getFileSystemManager(), null);
}

function exists(filePath) {
  try {
    wx.getFileSystemManager().accessSync(filePath);
    return true;
  } catch (e) {
    return false;
  }
}

function open(filePath, format) {
  return new Promise((resolve, reject) => {
    wx.openDocument({
      filePath,
      fileType: format,
      showMenu: true,
      success: () => resolve(true),
      fail: () => reject(new Error('打开文件失败，请稍后再试')),
    });
  });
}

// 返回 true 表示已打开导出文件。options.label：导出记录里显示的名称；options.format：重新导出时沿用原格式；
// options.replaces：重新导出时被替代的旧记录编号（新文件和记录存好就删掉旧记录，不管打开是否成功）
function exportDocs(ids, options) {
  const opts = options || {};
  const current = opts.current || (() => true);
  const check = () => { if (!current()) throw Object.assign(new Error('保存已取消'), { cancelled: true }); };
  if (!ids.length) {
    wx.showToast({ title: '请先选择文件', icon: 'none' });
    return Promise.resolve(false);
  }
  if (ids.length > MAX) {
    wx.showToast({ title: `一次最多导出 ${MAX} 份`, icon: 'none' });
    return Promise.resolve(false);
  }
  if (!api.isLive()) {
    wx.showToast({ title: '演示数据不能导出，连上接口后可用', icon: 'none' });
    return Promise.resolve(false);
  }
  const pick = opts.format ? Promise.resolve(opts.format) : chooseFormat();
  return pick.then((format) => {
    if (!format || !current()) return false;
    wx.showLoading({ title: '正在生成…', mask: true });
    let size = 0;
    return api.exportFile(ids, format, opts.revision)
      .then((buffer) => { check(); size = buffer.byteLength || 0; return save(buffer, format); })
      .then((filePath) => {
        if (!current()) { remove(filePath); check(); }
        const record = {
          id: Date.now(),
          label: opts.label || `${ids.length} 份文件`,
          count: ids.length,
          format,
          size,
          at: new Date().toISOString(),
          path: filePath,
          ids,
        };
        const recorded = exportsLog.add(record, opts.replaces);
        // 记录存好了（旧记录也在同一次写入里替换掉了）才删旧文件；没存上就保留旧文件，旧记录仍能打开。
        // opts.onSaved：告诉调用方新记录的编号（结果页再保存时替代它）
        if (recorded) {
          clearOld(wx.getFileSystemManager(), filePath);
          if (typeof opts.onSaved === 'function') opts.onSaved(record.id);
        }
        wx.hideLoading();
        return open(filePath, format);
      })
      .catch((err) => {
        wx.hideLoading();
        if (err.cancelled) return false;
        if (err.status === 409 && opts.onStale) opts.onStale();
        wx.showToast({ title: err.message || '导出失败', icon: 'none' });
        return false;
      });
  });
}

// 导出记录名称最多 80 个字。按字符截，不把表情等拆成半个；别处截出来的半个也去掉
const LABEL_MAX = 80;
const HALF = /^[\uD800-\uDFFF]$/;
function shortLabel(value) {
  const chars = Array.from(String(value || '').trim()).filter((c) => !HALF.test(c));
  return chars.length > LABEL_MAX ? `${chars.slice(0, LABEL_MAX - 1).join('')}…` : chars.join('');
}

// 目录结果先在小程序内查看；文件保存由结果页另行选择。
// options.label：结果页保存时导出记录里的名称；options.replaces：从导出记录打开时那条记录的编号，结果页保存后
// 新记录替代它，不再多出一条（12/08 走查：两项原来都没带到结果页，记录全叫"本次所选文件目录"，查看一次多一条）。
// 这两项不放进网址（名称可能是客户名称，网址会跟着"收藏"存走），用页面间的事件通道交给结果页
const RECORD_EVENT = 'exportRecord';
function previewDocs(ids, options = {}) {
  if (!Array.isArray(ids) || !ids.length || ids.length > MAX) {
    wx.showToast({ title: `请选择 1 至 ${MAX} 份文件`, icon: 'none' }); return Promise.resolve(false);
  }
  const label = shortLabel(options.label);
  const replaces = Number.isSafeInteger(options.replaces) && options.replaces > 0 ? options.replaces : undefined;
  return new Promise((resolve) => wx.navigateTo({
    url: `/pages/results/index?ids=${encodeURIComponent(ids.map(String).join(','))}&current=${options.current ? '1' : '0'}`,
    success: (res) => {
      // 交不过去（没有事件通道或出错）时结果页照旧用结果标题、不替代，不影响打开
      try {
        if ((label || replaces) && res && res.eventChannel && typeof res.eventChannel.emit === 'function') res.eventChannel.emit(RECORD_EVENT, { label, replaces });
      } catch (e) { /* 同上 */ }
      resolve(true);
    },
    fail: () => { wx.showToast({ title: '结果页未打开，请重试', icon: 'none' }); resolve(false); },
  }));
}

module.exports = { exportDocs, previewDocs, MAX, RECORD_EVENT, open, exists, removeFiles, save, clearOld, remove };
