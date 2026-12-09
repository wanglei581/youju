"""文字名单：没有附件的名单公示，正文里一行一个单位名、没有表格（12/09 线上读不出的名单里约一成）。
只在这份文件的详情里没有附件、网页上的表格一条也没读出时才读（见 lists/service.py 的 _text_list）。
宁可少读：落款、主送、抄送、联系/受理单位、附件名、标题、分组标题、句子里点名的、个人名单都不读。
规则由 agy（gemini-4-neon-xhigh）按打码的线上正文起草，Claude 在线上 502 份读不出的名单上核过。"""

from __future__ import annotations

import re
from collections.abc import Callable

from lxml import html as lxml_html

from youju.crawler.detail import parse_detail
from youju.lists.parser import ParsedEntry, _org_name
from youju.lists.rules import normalize_name

# 正文里数据表格的字当断开：抽正文（parse_detail）时表格一行会连成一句、格和格之间不留空
# （"1张某某示例甲大学"），格里分段的又一格一行（"张某某""示例甲大学"），按行读会把人名和单位连成
# 一个"单位名"、或把个人名单里的单位读进来；表格归 parse_html_tables 读。最里层、每格不超过
# _MAX_TABLE_CELL 字的才算数据表格，只装整篇文章的排版表格不算（正文就在它里面）
_TABLE_MARK = "〓"
_MAX_TABLE_CELL = 200
# 字里每个有字的行的开头（格里换了行的字抽正文时会各成一行，每行都要标上）
_MARK_LINES = re.compile(r"(?m)^(?=[^\S\n]*\S)")


def parse_text_list(page: str, url: str) -> list[ParsedEntry]:
    """正文里逐行列出的单位；读不出返回 []。序号和表格里的一样只记阿拉伯数字（"一、"这种不记）。"""
    return [
        ParsedEntry(
            name=name,
            normalized_name=normalize_name(name),
            credit_code=None,
            sequence=sequence if sequence and re.fullmatch(r"\d{1,8}", sequence) else None,
            region=region,
        )
        for name, sequence, region in text_list_entries(
            _body_lines(page, url), lambda name: _org_name(name, None)
        )
    ]


def _body_lines(page: str, url: str) -> list[str]:
    """正文各行（去掉首尾空白），数据表格里的字换成 "" 当断开。做法：数据表格里每段字前面加一个
    标记再抽正文，带标记的行就是表格里的。表格不拿掉：拿掉以后正文有时认不出来（剩下的字太少）。
    另外只认原来的正文里也有的行，万一加了标记以后正文认到了别处（侧栏、导航），那些行都当断开。"""
    original = parse_detail(page, url).raw_body or ""
    allowed = {line.strip() for line in original.splitlines() if line.strip()}
    if not allowed:
        return []
    root = lxml_html.fromstring(page)
    for table in root.xpath("//table[not(.//table)]"):
        if not _data_table(table):
            continue
        for element in table.iter():
            # 注释后面的字（tail）也要标：<td><!-- … -->示例甲大学</td>（agy 审阅 12/09）
            if isinstance(element.tag, str):
                element.text = _marked(element.text)
            if element is not table:
                element.tail = _marked(element.tail)
    marked = parse_detail(lxml_html.tostring(root, encoding="unicode"), url).raw_body or ""
    lines = []
    for line in marked.splitlines():
        line = line.strip()
        if line:
            lines.append("" if _TABLE_MARK in line or line not in allowed else line)
    return lines


def _data_table(table: lxml_html.HtmlElement) -> bool:
    """要当断开的数据表格：每格都不超过 _MAX_TABLE_CELL 字，或者至少两行各有两格以上有字（个人名单
    里写着长段事迹的也是数据表格）。只装整篇文章的排版表格（一列，格里是整篇正文）不算。"""
    rows = [
        [cell.text_content().strip() for cell in tr.xpath("./td|./th")]
        for tr in table.xpath(".//tr")
    ]
    cells = [cell for row in rows for cell in row]
    if not cells:
        return False
    wide = sum(1 for row in rows if sum(map(bool, row)) >= 2)
    return max(map(len, cells)) <= _MAX_TABLE_CELL or wide >= 2


def _marked(text: str | None) -> str | None:
    return _MARK_LINES.sub(_TABLE_MARK, text) if text else text


_PAREN_TRANS = str.maketrans({"（": "(", "）": ")"})
# 成文日期行（"2026年11月2日""2026-11-02""二〇二六年十一月二日"）：结束名单块，并配合落款后缀
# 拦截日期上方的发文机关。
_DATE_RE = re.compile(
    r"^(?:\d{4}\s*[年./-]\s*\d{1,2}\s*[月./-]\s*\d{1,2}\s*日?"
    r"|[〇○零一二三四五六七八九]{4}年[一二三四五六七八九十]{1,3}月[一二三四五六七八九十]{1,3}日)$"
)
# 附件行：冒号后带文字是正文附件索引（跳过后续编号），否则开启附件名单区。
_ATTACH_RE = re.compile(r"^附件\s*[\d一二三四五六七八九十]*\s*(?:[：:]\s*(\S.*)|[：:]?)$")
# 句末标点与公示/联系/导航/页尾前缀：退出名单区，防正文、联系单位、导航链接、页尾的主办单位误读。
# 以前缀开头、冒号结尾的（"受理单位：""抄送：""主办单位："）：下面几行是这些单位，到新的附件、名单
# 标题以前都不读（closed，agy 审阅 12/09）
_CLOSE_RE = re.compile(
    r"[。！？]|^[(（]?(?:公示期|公示时间|如有异议|特此(?:公示|公告|通知)|抄送|主送|邮编|电子邮箱|"
    r"联系(?:方式|人|电话|地址|邮箱|单位)|受理单位|异议受理|监督电话|咨询电话|网站导航|友情链接|"
    r"发布单位|主办单位|承办单位|来源)"
)
# 个人/人才标题与姓名、获奖人这类列：进入个人区抑制提取，防把人员所在单位当机构名单。这一行本身是
# 单位名（"示例人员培训中心"）、或"先进集体和个人"这种合在一起的标题（_MIXED_RE）不算
_PERSONAL_RE = re.compile(
    r"个人|人员|人选|候选人|获奖者|获奖人|申报人|完成人|主持人|作者|选手|同志|姓名|性别|职称|职务"
    r"|人才(?:名单|拟认定|入选)|专家(?:名单|人选|库)"
)
_MIXED_RE = re.compile(
    r"(?:集体|单位|企业|组织|机构)[和及与、]|[和及与、](?:先进)?(?:集体|单位|企业|组织|机构)"
)
# 名单类标题：无"附件"头或"名单如下："写法用它开启名单区。
_LIST_RE = re.compile(r"(?:名单|名录|目录|清单|一览表)(?:[(（][^()（）]*[)）]|如下)?[：:]?$")
# 末尾计数括号如"（12家）"：既识别分组标题，也拦下带数量的标题防当机构名。
_COUNT_PAREN_RE = re.compile(r"[(（]\s*共?\s*\d+\s*[家个项批所户处]\s*[)）]\s*[：:]?$")
# 阿拉伯序号行：排除四位年份防误切标题，支持 1. / 2． / 3、 / （4） / 5 写法。
_ARABIC_RE = re.compile(r"^[(（]?(?!(?:19|20)\d{2}\b)(\d{1,4})(?:\s*[.．、)）]|\s+)\s*(.+)$")
# 中文序号行：用于识别"一、某某公司"编号名单或"一、某某分类"分组标题。
_CN_RE = re.compile(r"^[(（]?([一二三四五六七八九十百]+)[)）、.．]\s*(.+)$")
# 末尾括号附注：剥离"（示例县）""（递补）"等非法人尾注并提取括号内地区。
_TRAIL_PAREN_RE = re.compile(r"^(.+?)\s*[(（]([^()（）]{1,40})[)）]$")
# 非机构名特征：拦引导词、年份、人名连字符、中文空格及句子/附件标点扩展名。
_BAD_ORG_RE = re.compile(
    r"^(?:\d|第[一二三四五六七八九十百\d]+[批期届类部组节章篇]|关于|根据|按照|依据|现将|特此|"
    r"拟(?:认定|入选|公布|推荐|命名|评定|设立)|(?:[省市区县]|国家|自治区)级|各[区市县]|各有关|"
    r"异议|联系|受理|公示|[\u4e00-\u9fff]{2,4}[-—–·/])|[\u4e00-\u9fff]\s|\s[\u4e00-\u9fff]"
    r"|[<>@；;：:，。、！？!?《》]|(?i:\.(?:pdf|docx?|xlsx?|wps|zip|rar))$"
)
# 行政区划与园区名：排除泛指词与机构/标题词，识别地区分组头与行尾地区。
_REGION_RE = re.compile(
    r"^(?=.{2,12}$)(?!.*(?:企业|单位|机构|名单|认定|推荐|重点|优秀|先进|有关|所[属在]))"
    r"(?!(?:[地市省县区城辖全各本我该][省市区县州]|自治区|(?:园|新|开发|高新|示范)区)$)"
    r"(?!.*(?:[省市区县]|自治区)级)[\u4e00-\u9fff]{1,10}(?:[省市区县州盟旗镇乡]|街道)$"
)
# 短中文人名特征（排除店铺/机构/表头/地名尾字）：防无表头"序号/人名/单位"多行个人名单误提。
_PERSON_RE = re.compile(
    r"^[\u4e00-\u9fff]{1,3}(?![店馆坊堂铺行站园社处部局厅院办委队会所室场矿港网厂校企"
    r"单录名号类表项称别份地注位件型省市区县州体])[\u4e00-\u9fff]$"
)
# 机构分段词（个人那一段后面带这些字的分组标题切回读单位："二、先进集体"）与常见落款后缀（仅拦
# 临近日期的落款）。
_ORG_HINTS = (
    "集体", "单位", "企业", "机构", "组织", "基地", "站", "中心", "工作室", "学校", "学院", "医院",
)  # fmt: skip
_SIG_ENDS = (
    "局", "厅", "委", "委员会", "办公室", "政府", "部", "院", "会", "处", "中心", "站", "队",
)  # fmt: skip
# 单位名最长的字数（和 valid_org_name 一样）；比 _MAX_LINE 长的行是段落，不当名单行
_MAX_NAME = 100
_MAX_LINE = 200


def _clean_org(text: str, is_org: Callable[[str], bool]) -> tuple[str, str | None] | None:
    """校验机构名；先验原名保住法人括号，未过再剥末尾附注并提地区。"""
    s = text.strip()
    if len(s) > _MAX_NAME or _COUNT_PAREN_RE.search(s):  # 含计数括号的是分组标题，不当机构名
        return None
    m = _TRAIL_PAREN_RE.match(s)
    cands = [(s, None), (m[1].strip(), m[2].strip())] if m else [(s, None)]
    for name, note in cands:
        if name and not _BAD_ORG_RE.search(name) and not _REGION_RE.match(name) and is_org(name):
            return name, note if note and _REGION_RE.match(note) else None
    return None


def text_list_entries(
    lines: list[str],
    is_org: Callable[[str], bool],
) -> list[tuple[str, str | None, str | None]]:
    """从去表后的正文行提取文字名单，返回 (名称, 序号, 地区)，同一名称只留首次。"""
    rows = [s.strip() for s in lines]
    out: list[tuple[str, str | None, str | None]] = []
    seen: set[str] = set()
    in_list = in_attach_ref = personal = closed = False
    region: str | None = None
    for i, line in enumerate(rows):
        prev, nxt = rows[i - 1] if i else "", rows[i + 1] if i + 1 < len(rows) else None
        item: tuple[str, str | None, str | None] | None = None
        if not line or len(line) > _MAX_LINE or _DATE_RE.match(line):
            # 空行（含表格断开）、很长的段落、日期行：结束名单块
            in_list, in_attach_ref, personal, region = False, False, False, None
            continue
        if m := _ATTACH_RE.match(line):  # 附件索引跳过后续编号，附件头开启名单区
            in_list, in_attach_ref, personal, region = not m[1], bool(m[1]), False, None
            closed = closed and bool(m[1])
            continue
        if in_attach_ref and _ARABIC_RE.match(line):  # 跳过紧跟附件索引的多行编号附件名
            continue
        in_attach_ref = False
        arabic = _ARABIC_RE.match(line)
        cn = None if arabic else _CN_RE.match(line)
        num = arabic or cn
        org = _clean_org(num[2] if num else line, is_org)  # 这一行（去掉序号）本身像单位名
        if _CLOSE_RE.search(line):  # 句末标点或公示/联系/导航/页尾收尾行：退出名单区
            in_list, personal, region = False, False, None
            closed = closed or bool(_CLOSE_RE.match(line) and line.endswith(("：", ":")))
        elif org is None and _PERSONAL_RE.search(line) and not _MIXED_RE.search(line):
            personal, region = True, None  # 个人/人才分段或姓名、获奖人这类列：抑制提取
        elif _LIST_RE.search(line) and not line.startswith("关于"):  # 名单标题开启名单区
            in_list, personal, region, closed = True, False, None, False
        elif line.endswith(("：", ":")) or _COUNT_PAREN_RE.search(line):
            # 地区/计数分组头开启名单区并继承地区，其他冒号小节仅清空地区。个人那一段里不带机构
            # 分段词的分组头（"示例市："）下面仍是个人
            core = _COUNT_PAREN_RE.sub("", line).rstrip("：:").strip()
            core = m[2].strip() if (m := _CN_RE.match(core) or _ARABIC_RE.match(core)) else core
            region = core if _REGION_RE.match(core) else None
            if region or _COUNT_PAREN_RE.search(line):
                in_list = True
                personal = personal and not any(w in line for w in _ORG_HINTS)
        elif closed:  # 联系、抄送、页尾这些块里的行都不读
            pass
        elif arabic:  # 阿拉伯序号：名单区内或相邻序号行即尝试提取
            adj = any(s and _ARABIC_RE.match(s) and not _CLOSE_RE.search(s) for s in (prev, nxt))
            if not personal and (in_list or adj) and org:
                item = (org[0], arabic[1], org[1] or region)
        elif cn:  # 中文序号：后接空行/编号作分组头，否则相邻机构才提取
            is_hdr = nxt == "" or bool(nxt and _ARABIC_RE.match(nxt))
            if is_hdr or org is None:
                personal = personal and not any(w in cn[2] for w in _ORG_HINTS)
                in_list, region = in_list or (is_hdr and not personal), None
            elif not personal and any(
                s and (cm := _CN_RE.match(s)) and _clean_org(cm[2], is_org) for s in (prev, nxt)
            ):
                item = (org[0], cn[1], org[1] or region)
        elif in_list and not personal and org:
            # 无序号行：拦前一行人名与临近日期落款；前为纯数字则取作序号并看后行地区。
            is_per = _PERSON_RE.match(prev) and not _REGION_RE.match(prev) and not is_org(prev)
            is_sig = org[0].endswith(_SIG_ENDS) and any(map(_DATE_RE.match, rows[i + 1 : i + 4]))
            if not is_per and not is_sig:
                seq = prev if prev.isascii() and prev.isdigit() and len(prev) <= 4 else None
                reg = org[1] or region or (nxt if seq and nxt and _REGION_RE.match(nxt) else None)
                item = (org[0], seq, reg)
        if item and (key := "".join(item[0].translate(_PAREN_TRANS).split())) not in seen:
            seen.add(key)
            out.append(item)
    return out
