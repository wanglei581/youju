// 12/08 连线上走查的几处说法：搜索结果行两个数一样时只写份数；AI 结果"已核对"按实际核对到的项写、
// 时间只写到分；去掉了摘录时把后台那句换成说清楚的话。依赖都用替身，不读本机配置。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { render, textOf } = require('./wxml-render.js');
const html = require('./helpers/wxml.js');
const interpret = require('../utils/ai-interpret.js');
const clause = require('../utils/ai-clause.js');

const read = (file) => fs.readFileSync(path.join(__dirname, '..', file), 'utf8');
// 只取页面里的一段来渲染：从 start 那行起，到同一缩进的 </view> 为止（一行写完的就取那一行）
function piece(file, start) {
  const source = read(file);
  const i = source.indexOf(start);
  assert.ok(i >= 0, `${file} 里没有 ${start}`);
  const line = source.slice(i, source.indexOf('\n', i));
  if (line.endsWith('</view>')) return line;
  const indent = source.slice(source.lastIndexOf('\n', i) + 1, i);
  const end = source.indexOf(`\n${indent}</view>`, i);
  return source.slice(i, end + indent.length + 8);
}
const VERIFIED_CARD = '<view wx:if="{{result.verified.length}}" class="card advisor-card">';
const WARNING_CARD = '<view wx:if="{{result.warning}}" class="card advisor-card">';
const summary = (data) => {
  const root = render('pages/search/index.wxml', { loading: false, error: '', items: [], activeChips: [], picked: { open: [] }, fold: { text: '' }, entries: {}, groups: [], ...data });
  const lines = [];
  const visit = (node) => { if ((node.attrs && node.attrs.class) === 'summary-left') lines.push(textOf(node)); (node.children || []).forEach(visit); };
  visit(root);
  return lines[0].replace(/\s+/g, '');
};

test('搜索结果行：近 30 天和全部的份数一样时只写份数，不写"近 30 天 1 份 · 共 1 份"；不一样照旧两个都写', () => {
  // 比较时去掉空白
  assert.equal(summary({ chipTime: '近 30 天', total: 1, totalAll: 1 }), '近30天1份');
  assert.equal(summary({ chipTime: '近 30 天', total: 3, totalAll: 9 }), '近30天3份·共9份');
  assert.equal(summary({ chipTime: '近 7 天', total: 0, totalAll: 0 }), '近7天0份');
  assert.equal(summary({ chipTime: '近 30 天', total: 0, totalAll: 5 }), '近30天0份·共5份');
  assert.equal(summary({ chipTime: '不限', total: 9, totalAll: 9 }), '9份');
  // 全部份数还没拿到（旧接口没给）时也不写"共  份"
  assert.equal(summary({ chipTime: '近 30 天', total: 3, totalAll: undefined }), '近30天3份');
});

const DEADLINE = { type: '时间', kind: '企业申报截止', value: '2026-12-08', time: '16:00:00', quote: '截止原句' };
const SUPPORT = { type: '支持', value: '资金补助', quote: '支持原句' };

test('"已核对"一栏的说明按实际核对到的项写：只有截止日期就只写截止日期', () => {
  assert.equal(interpret.resultView({ verified: [DEADLINE] }).verifiedNote, '截止日期已对照原文核对。');
  assert.equal(interpret.resultView({ verified: [SUPPORT] }).verifiedNote, '支持方式已对照原文核对。');
  assert.equal(interpret.resultView({ verified: [SUPPORT, DEADLINE, DEADLINE] }).verifiedNote, '截止日期、支持方式已对照原文核对。');
  // 有认不出的核对项（没写 type、以后加了别的 type）就用总的说法，不硬套名字、也不漏说
  assert.equal(interpret.resultView({ verified: [{ value: '核对值', quote: '核对原句' }] }).verifiedNote, '这一栏的内容已对照原文核对。');
  assert.equal(interpret.resultView({ verified: [DEADLINE, { type: '新类', value: '核对值', quote: '核对原句' }] }).verifiedNote, '这一栏的内容已对照原文核对。');
  // 没有核对项时这一栏本来就不显示；说明也不会是空的
  assert.equal(interpret.resultView({ verified: [] }).verifiedNote, '这一栏的内容已对照原文核对。');
  // 条款对照用同一个说明
  assert.equal(clause.resultView({ rows: [], verified: [DEADLINE] }).verifiedNote, '截止日期已对照原文核对。');
});

test('解读页、条款对照页都显示算出来的说明，不再写死"截止日期、支持方式已对照原文核对"', () => {
  for (const file of ['pages/advisor-interpret/index.wxml', 'pages/advisor-clause/index.wxml']) {
    const source = read(file);
    assert.doesNotMatch(source, /截止日期、支持方式已对照原文核对/, file);
    assert.match(source, /<view class="interpret-meta">\{\{result\.verifiedNote\}\}<\/view>/, file);
  }
  for (const [file, view] of [['pages/advisor-interpret/index.wxml', interpret], ['pages/advisor-clause/index.wxml', clause]]) {
    const output = html.render(piece(file, VERIFIED_CARD), { result: view.resultView({ rows: [], items: [], verified: [DEADLINE] }) });
    assert.match(output, /已核对/, file);
    assert.ok(output.includes('截止日期已对照原文核对。'), file);
    assert.ok(!output.includes('支持方式已对照原文核对'), file);
    assert.ok(output.includes('企业申报截止 2026-12-08 16:00'), file);
    assert.ok(!output.includes('16:00:00'), file);
  }
});

test('核对过的时间只写到分；没有时间、别的写法照原样', () => {
  const shown = (time) => interpret.resultView({ verified: [{ ...DEADLINE, time }] }).verified[0].displayValue;
  assert.equal(shown('16:00:00'), '企业申报截止 2026-12-08 16:00');
  assert.equal(shown('09:30:00.000000'), '企业申报截止 2026-12-08 09:30');
  assert.equal(shown('17:00'), '企业申报截止 2026-12-08 17:00');
  assert.equal(shown(null), '企业申报截止 2026-12-08');
  assert.equal(shown('下午五点'), '企业申报截止 2026-12-08 下午五点');
});

test('去掉了摘录时：后台那句"部分内容未通过校验"换成说清楚的话、写去掉了几句；后台别的提示照原样；整份拒答时不显示', () => {
  const said = (result) => interpret.resultView(result).warning;
  const text = (count) => `另有${count}句 AI 摘录没通过原文逐字核对，或和别的摘录重复，已去掉。`;
  assert.equal(said({ warning: '部分内容未通过校验', dropped: 3 }), text(' 3 '));
  assert.equal(said({ warning: '部分内容未通过校验', dropped: 1 }), text(' 1 '));
  assert.equal(said({ warning: ' 部分内容未通过校验 ', dropped: 2 }), text(' 2 '));
  // 条数没给或不对时不写数
  for (const dropped of [undefined, null, 0, -1, 1.5, '3']) assert.equal(said({ warning: '部分内容未通过校验', dropped }), text('几'), String(dropped));
  // 后台别的提示照原样显示
  assert.equal(said({ warning: '别的提示原文' }), '别的提示原文');
  // 没有提示、只有空白、不是文字：不显示
  for (const warning of [null, undefined, '', '  ', 1, {}]) assert.equal(said({ warning }), '', String(warning));
  // 整份拒答（一条有效摘录都没有）时页面已经说了，不再显示
  assert.equal(said({ warning: '部分内容未通过校验', dropped: 5, refusal: '拒答原文' }), '');
  assert.equal(clause.resultView({ rows: [], warning: '部分内容未通过校验', dropped: 2 }).warning, text(' 2 '));
  for (const [file, view] of [['pages/advisor-interpret/index.wxml', interpret], ['pages/advisor-clause/index.wxml', clause]]) {
    const output = html.render(piece(file, WARNING_CARD), { result: view.resultView({ rows: [], items: [], warning: '部分内容未通过校验', dropped: 2 }) });
    assert.ok(output.includes(text(' 2 ')), file);
    assert.ok(!output.includes('部分内容未通过校验'), file);
    const refused = html.render(piece(file, WARNING_CARD), { result: view.resultView({ rows: [], items: [], warning: '部分内容未通过校验', dropped: 5, refusal: '拒答原文' }) });
    assert.equal(refused.trim(), '', file);
  }
});

test('后台给的那句和小程序认的是同一句：后台改了字这里会失败，免得小程序悄悄显示原句', () => {
  const backend = read('../../backend/src/youju/ai/interpret.py');
  assert.match(backend, /"warning": "部分内容未通过校验" if result\["dropped"\] else None,/);
  assert.match(backend, /"dropped": sum\(reasons\.values\(\)\),/);
  assert.match(read('utils/ai-interpret.js'), /const DROPPED_WARNING = '部分内容未通过校验';/);
});
