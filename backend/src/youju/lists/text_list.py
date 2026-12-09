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
# XHTML 开头的 XML 声明：开头就是带编码声明的字符串 lxml 不收（ValueError），先去掉
_XML_DECL_RE = re.compile(r"^\s*<\?xml[^>]*\?>")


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
    page = _XML_DECL_RE.sub("", page, count=1)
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
    """要当断开的数据表格：至少两行各有两格以上有字（个人名单里写着长段事迹的也算），或者有一行两格
    以上有字、每格都不超过 _MAX_TABLE_CELL 字。只有一列的表格不算：排版表格（格里是整篇正文，短公示
    也可能不到 _MAX_TABLE_CELL 字）、一格一个单位的名单照正文读（agy 审阅 12/09）。"""
    rows = [
        [cell.text_content().strip() for cell in tr.xpath("./td|./th")]
        for tr in table.xpath(".//tr")
    ]
    cells = [cell for row in rows for cell in row]
    wide = sum(1 for row in rows if sum(map(bool, row)) >= 2)
    return wide >= 2 or (wide == 1 and max(map(len, cells)) <= _MAX_TABLE_CELL)


def _marked(text: str | None) -> str | None:
    return _MARK_LINES.sub(_TABLE_MARK, text) if text else text


_PAREN_TRANS = str.maketrans({"（": "(", "）": ")"})
# 成文日期行（"2026年11月2日""2026-11-02""二〇二六年十一月二日""二O二六年……"）：结束名单块，并配合
# 落款后缀拦截日期上方的发文机关。
_DATE_RE = re.compile(
    r"^(?:\d{4}\s*[年./-]\s*\d{1,2}\s*[月./-]\s*\d{1,2}\s*日?"
    r"|[〇○零OＯ0一二三四五六七八九]{4}年"
    r"[一二三四五六七八九十]{1,3}月[一二三四五六七八九十]{1,3}日)$"
)
# 附件行：后面带文字的是附件名（正文附件索引、带名字的附件头），否则开启附件名单区。附件名前面可以
# 是冒号，也可以是"附件1.""附件1、""附件1 "（编号不能省）；这几种写法后面是句子的不算：括号外
# 带逗号、句号、冒号这类标点的，"附件1、2中……""附件 1、2中……""附件1、附件2……"（agy 审阅 12/09）。
# 分组 1 是附件编号，附件名在分组 2 或 3
_NAME_PART = r"(?:[^，,。；;：:！？!?()（）]|[(（][^()（）]*[)）])"  # 一个字或一对括号
_ATTACH_RE = re.compile(
    r"^附件\s*([\d一二三四五六七八九十]*)(?:\s*[：:]\s*(\S.*)"
    r"|(?<=[\d一二三四五六七八九十])"
    r"(?:\s*[.．]|、(?!(?:\d{1,2}|[一二三四五六七八九十]{1,2})(?!\d)|附件)|\s+)"
    rf"\s*((?!\s){_NAME_PART}+)|\s*[：:]?)$"
)
# 附件编号里的中文数字（"附件一""附件十二"）
_CN_NUMBER = {c: i for i, c in enumerate("零一二三四五六七八九")}
# 句末标点与公示/联系/导航/页尾这类收尾词：退出名单区，防正文、联系单位、导航链接、页尾的主办单位
# 误读。收尾词在行首（去掉序号以后，"（一）联系方式""1. 受理部门"也算）才算，免得句子里提一句就
# 挡掉。_BLOCK_WORDS 是联系、受理、抄送、页尾这些块的块头词，块头下面几行是这些单位
_BLOCK_WORDS = (
    r"抄送|主送|联系(?:方式|人|电话|地址|邮箱|单位|部门)|受理(?:单位|部门|机构|投诉|举报|方式)|"
    r"异议(?:受理|反映|处理|申诉)|监督(?:举报|电话|单位|部门|方式)"
    r"|举报(?:受理|投诉|电话|单位|部门|方式)|投诉|咨询(?:电话|单位|部门)|网站导航|友情链接"
    r"|主办单位|承办单位|协办单位|技术支持"
)
# 页面顶上的发布信息（"发布单位：""发布时间：""信息来源：""作者："）和公示期这类：只结束名单区、
# 不当块头（页顶的"发布单位："下面接着就是正文，agy 审阅 12/09）
_OTHER_CLOSE_WORDS = (
    r"公示期|公示时间|如有异议|特此(?:公示|公告|通知)|邮编|电子邮箱|发布(?:单位|机构|时间|日期)|"
    r"发文机关|"
    r"(?:信息|文章)?来源|作者[：:]"
)
_CLOSE_RE = re.compile(rf"[。！？]|^[(（]?(?:{_BLOCK_WORDS}|{_OTHER_CLOSE_WORDS})")
# 块头（closed：到新的附件、名单标题或日期行以前都不读，agy 审阅 12/09）：冒号结尾、块头词就在冒号
# 前面几个字（"受理单位：""请向以下受理单位反映：""一、联系单位："），块头词和冒号之间有逗号、括号、
# 冒号的不算（"经联系单位推荐，拟认定以下企业："）；或者去掉序号以后以块头词开头的短行（"（三）联系
# 方式""二、异议受理单位及联系方式""受理单位（部门）："，_BLOCK_HEAD_RE；前面可以带"各市""各地"
# "各设区市""各县（市、区）"，整行可以包在括号里："二、各市联系方式""各市受理单位名单"
# "（联系方式）"）。块头词在句子中间的不算（"经各市受理单位审核推荐的企业名单如下："下面照读）。
# 块头词后面的几个字（_BLOCK_TAIL）不带企业、推荐、审核这类字："经各市受理单位推荐的企业名单如下："
# "附件1：各市受理单位推荐企业名单"不是块头（agy 审阅 12/09）
_BLOCK_TAIL = (
    r"(?:(?!企业|公司|集体|推荐|审核|审查|评审|评选|认定|入选|表彰)[^，,。；;：:()（）]){0,10}"
)
_CLOSE_HEAD_RE = re.compile(rf"(?:{_BLOCK_WORDS}){_BLOCK_TAIL}[：:]$")
_BLOCK_HEAD_RE = re.compile(
    r"^[(（]?(?:公示(?:期限?|时间)[及与和、])?"
    r"(?:各(?:地市?|设区市|省辖市|[省市区县州]{1,3}(?:[(（][省市区县州、]{1,5}[)）])?))?"
    rf"(?:{_BLOCK_WORDS}){_BLOCK_TAIL}(?:[(（][^()（）]*[)）])?[)）]?[：:]?$"
)
# 个人/人才标题与姓名、获奖人、准考证号这类列：进入个人区抑制提取，防把人员所在单位当机构名单。
# 这一行本身是单位名（"示例人员培训中心"）、或"先进集体和个人"这种合在一起的标题（_MIXED_RE）
# 不算。名师、教师、工作者这类称号只在标题末尾才算，后面可以跟"公示名单""名单（排名不分先后）"
# "名单公示如下：""名单的公示"（"（第一批）名单"这种归 _PERSONAL_INTRO_RE；"名师工作室名单""工匠
# 培育基地名单""教师发展中心名单""科技工作者之家名单"是单位）。人才、专家后面可以带括号（"高层次
# 人才（第一批）的公示""优秀教师（第一批）的公示"）。称号、人才后面可以跟人数（"二、先进工作者，
# 共2名（排名不分先后）""拟表彰优秀教师20名，现将名单公示如下："，agy 审阅 12/09）。"作者"后面跟着
# 冒号的是页面顶上的发布信息（"作者：办公室""浏览次数：100 作者："），不算
_PAREN = r"(?:[(（][^()（）]*[)）])?"  # 括号附注，可以没有
# 人数（"，共2名""20名""，排名不分先后"），后面是标点或行尾
_HEADCOUNT = r"[，,]?\s*(?:共?\s*\d+\s*[名人位]|排名不分先后)(?=[，,。；;：:()（）]|$)"
_PERSONAL_RE = re.compile(
    r"个人|人员|人选|候选人|获奖者|获奖人|申报人|完成人|主持人|(?<!工)作者(?![：:])|选手|同志"
    r"|姓名|性别|职称|职务"
    r"|拟聘|拟录用|准考证|考号|考生|笔试|面试|报考|体检"
    rf"|(?:人才|专家){_PAREN}"
    r"(?:(?:拟?(?:认定|入选|推荐|公布|命名|表彰|资助|聘任|录用|入库|评定)|公示|表彰|评选|获奖)?"
    rf"(?:名单|名录|人选|对象|库)|的?公示|{_HEADCOUNT})|人才拟?(?:认定|入选)"
    rf"|(?:劳动模范|劳模|名师|工匠|带头人|特派员|教师|学生|导师|评委|工作者){_PAREN}"
    r"(?:(?:拟?(?:认定|入选|推荐|公布|命名|表彰|聘任|评定)|公示|评选|获奖)?(?:名单|名录|人选|对象)?"
    rf"{_PAREN}(?:的?公示)?(?:如下)?[：:]?$|的?公示|{_HEADCOUNT})"
)
# 单位和个人并列的标题（"先进集体和先进个人""先进集体和劳动模范"）：不算个人标题（agy 审阅 12/09：
# 只看"单位、""企业和"会把"单位、姓名""企业和事业单位高层次人才名单"放过去）。"企业名单和个人名单"
# 这种点名了单位名单的由 _ORG_LIST_RE 管
_MIXED_PERSON = r"(?:个人|工作者|劳动模范|劳模|教师|名师|工匠)"
_MIXED_ORG = r"(?:集体|单位|企业|组织|机构)"
_MIXED_RE = re.compile(
    rf"{_MIXED_ORG}[和及与、](?:先进|优秀|模范|教学)?{_MIXED_PERSON}"
    rf"|{_MIXED_PERSON}[和及与、](?:先进|优秀|示范)?{_MIXED_ORG}"
)
# 整份个人名单的标题（不带序号、写着"名单""人选""公示"这类字的个人标题，"2026年示例省先进个人
# 名单""关于2026年示例省先进个人的公示"）：下面按"省直单位""省属企业"分组也还是个人，带单位字样
# 的名单标题、日期行才换回来；正文点名的整份个人名单还接着管头一个附件（落款日期后面的也算，附件里
# 的名单常常不再写标题），第二个起的附件重新看；附件索引、带名字的附件头写着个人名单还是单位名单的
# 按它（记下是第几个附件）。"一、先进个人"这种小节的个人，带单位字样的分组头（"二、先进集体"）、
# 日期行、附件头就换回来（agy 审阅 12/09）
_WHOLE_RE = re.compile(r"名单|名录|目录|清单|一览表|库|人选|对象|公示")
# 导语里点名的个人名单（"现将2026年示例省先进个人名单予以公示。""……优秀教师名单予以公示：""现将
# ……先进个人予以公示。""……面试名单予以公示。""……体检合格名单予以公示。""……综合成绩予以公示。"
# "……拟录用公务员名单予以公示。""拟表彰……优秀教师20名，"）：一句一句看（括号里的逗号不算断开），
# 某一句里个人这类词后面直接是"名单""人选""予以公示"（中间只许括号和"拟认定""公示""资格复审合格"
# 这类词）或人数，这一句不是单位和个人合在一起的（_MIXED_RE），整行也没点名单位的名单
# （_ORG_LIST_RE，"先进集体拟表彰名单（附件1）和先进个人拟表彰名单（附件2）""先进集体名单见附件1，
# 先进个人名单见附件2"）才算。"任何个人如有异议……""经个人申报、专家评审，现将拟认定名单公示。"
# "科技工作者之家名单"不算；同一段里另一句"任何单位和个人如有异议"不碍事
_PERSONAL_INTRO_RE = re.compile(
    r"(?:个人|人员|人选|人才|专家|工作者|名师|教师|学生|劳模|劳动模范|工匠|带头人|特派员|导师|评委"
    r"|候选人|获奖人|获奖者|笔试|面试|考生|体检|公务员|选调生)(?:[(（][^()（）]*[)）])?"
    r"(?:拟?(?:认定|入选|推荐|公布|命名|表彰|聘任|聘用|录用|评定|资助|入库)|公示|表彰|评选|获奖"
    r"|(?:(?:资格)?(?:审查|初审|复审)|考察|考核)?(?:合格|通过))?"
    r"(?:公示)?(?:名单|名录|人选|对象|予以公示|公示如下)"
    r"|(?:(?:笔试|面试|考生|体检)(?:成绩|结果|结论)|(?:考试|综合|总)成绩)(?:合格|通过)?"
    r"(?:公示)?(?:名单|名录|予以公示|公示如下)"
    rf"|拟(?:聘用?|录用)(?:人员|公务员|选调生)?{_PAREN}"
    r"(?:公示)?(?:名单|名录|人选|对象|予以公示|公示如下)"
    r"|(?:人才|专家|劳动模范|劳模|名师|工匠|带头人|特派员|教师|学生|导师|评委|工作者|公务员|选调生)"
    rf"{_PAREN}{_HEADCOUNT}"
)
# 单位的名单："先进集体名单""企业拟认定名单""先进集体拟表彰名单"（不含"拟聘用"："事业单位拟聘用
# 名单"是个人）
_ORG_LIST_RE = re.compile(
    r"(?:集体|单位|企业|组织|机构)(?:[(（][^()（）]*[)）])?"
    r"(?:拟?(?:认定|入选|推荐|公布|命名|表彰|评定)|公示|表彰|评选|获奖)?(?:公示)?(?:名单|名录)"
)
# 导语里交代经过的"经企业申报、工作人员审核"不算个人（_personal_title）；"招聘工作人员初审合格名单"
# 照样算
_STAFF_RE = re.compile(r"(?<=[，,、；;经由])工作人员(?=审核|复核|核查|核实|初审|审查|评审)")
# 一句一句（括号里的逗号不算断开，_personal_title、_personal_intro）
_CLAUSE_PART_RE = re.compile(r"(?:[^，,。；;！？!?()（）]|[(（][^()（）]*[)）])+")
# 名单类标题：无"附件"头或"名单如下："写法用它开启名单区；"……名单公示""……名单的公示"这种标题也算
_LIST_RE = re.compile(
    r"(?:名单|名录|目录|清单|一览表)(?:[(（][^()（）]*[)）]|如下|的?公示)?[：:]?$"
)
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


def _closing(line: str) -> bool:
    """收尾行：有句末标点，或去掉序号以后以收尾词开头（_CLOSE_RE）。"""
    num = _ARABIC_RE.match(line) or _CN_RE.match(line)
    return bool(_CLOSE_RE.search(num[2] if num else line))


def _personal_intro(line: str) -> bool:
    """导语里点名整份个人名单（_PERSONAL_INTRO_RE，一句一句看，括号里的逗号不算断开）。"""
    return not _ORG_LIST_RE.search(line) and any(
        _PERSONAL_INTRO_RE.search(part[0]) and not _MIXED_RE.search(part[0])
        for part in _CLAUSE_PART_RE.finditer(line)
    )


def _personal_title(line: str) -> bool:
    """个人标题、个人这类列（_PERSONAL_RE）或点名个人名单的导语，整行没点名单位的名单。个人这类词
    所在的那一句（括号里的逗号不算断开）是单位和个人合在一起的说法（_MIXED_RE）不算。"经企业申报、
    工作人员审核、专家评审"里的"工作人员审核"不算；"经个人申报""根据《……人才认定办法》"照样算
    （agy 审阅 12/09）。"""
    if _ORG_LIST_RE.search(line):
        return False
    text = _STAFF_RE.sub("", line)
    parts = [m.span() for m in _CLAUSE_PART_RE.finditer(text)]
    for m in _PERSONAL_RE.finditer(text):
        part = next((text[a:b] for a, b in parts if a <= m.start() < b), text)
        if not _MIXED_RE.search(part):
            return True
    return _personal_intro(line)


def _attach_kind(title: str) -> bool | None:
    """附件名写着个人名单（True）、单位名单（False），还是看不出来（None）。"""
    if _personal_title(title):
        return True
    return False if any(w in title for w in _ORG_HINTS) else None


def _attach_number(number: str) -> int:
    """附件编号："" 算 1，"１""01" 是 1，"十二" 是 12；认不出的给 0（不算头一个）。"""
    if not number:
        return 1
    if number.isdecimal():
        return int(number)
    tens, ten, ones = number.partition("十")
    if not ten:
        return _CN_NUMBER.get(number, 0)
    return (_CN_NUMBER.get(tens, 0) if tens else 1) * 10 + _CN_NUMBER.get(ones, 0)


def _numbered_org(line: str | None, is_org: Callable[[str], bool]) -> bool:
    """带阿拉伯序号、去掉序号是单位名的行。"""
    num = _ARABIC_RE.match(line) if line else None
    return bool(num and _clean_org(num[2], is_org))


def text_list_entries(
    lines: list[str],
    is_org: Callable[[str], bool],
) -> list[tuple[str, str | None, str | None]]:
    """从去表后的正文行提取文字名单，返回 (名称, 序号, 地区)，同一名称只留首次。"""
    rows = [s.strip() for s in lines]
    out: list[tuple[str, str | None, str | None]] = []
    seen: set[str] = set()
    in_list = personal = whole = body_whole = closed = False
    attach_index = 0  # 一行一个的附件索引读到第几项（0：不在附件索引里）
    attach_kinds: dict[int, bool] = {}  # 附件索引里写着的：第几个附件是个人名单还是单位名单
    contact_attach: set[int] = set()  # 附件名是联系、受理这类块头的附件（附件索引里写着的也算）
    region: str | None = None
    for i, line in enumerate(rows):
        prev, nxt = rows[i - 1] if i else "", rows[i + 1] if i + 1 < len(rows) else None
        item: tuple[str, str | None, str | None] | None = None
        if not line or len(line) > _MAX_LINE:
            # 空行（含表格断开）、很长的段落：结束名单块。个人那一段不结束：下面带序号的单位照样
            # 不读，到附件头、日期行或带单位字样的标题才换回来（agy 审阅 12/09）
            in_list, attach_index, region = False, 0, None
            # 很长的段落里点名整份个人名单的、末尾是块头的也算（agy 审阅 12/09）
            if line and _personal_intro(line):
                personal = whole = True
            closed = closed or bool(line and _CLOSE_HEAD_RE.search(line))
            continue
        if _DATE_RE.match(line):
            # 日期行：正文到头了，联系、抄送这些块、个人名单都到此为止；正文点名的整份个人名单记在
            # body_whole 里，接着管头一个附件（见 _WHOLE_RE）
            body_whole = body_whole or whole
            in_list, personal, whole, closed, region = (False,) * 4 + (None,)
            attach_index = 0
            continue
        if m := _ATTACH_RE.match(line):  # 附件头开启名单区
            number, ref = _attach_number(m[1]), m[2] or m[3]
            in_list, region = not ref, None
            index = _ARABIC_RE.match(ref) if ref else None
            # 一行一个的附件索引："附件：1. ……"，"附件1：……""附件 1. ……"下面接着"2. ……"的也算
            attach_index = _attach_number(index[1]) if index else (1 if ref and number == 1 else 0)
            # 这个附件是不是个人名单：附件名写着的按附件名（"附件2：先进个人名单"）；没写的按附件
            # 索引里记下的；都没有的，头一个附件接着正文点名的整份个人名单（日期行前面的也算），第二
            # 个起不算。带名字的（附件索引、带名字的附件头）马上算数，也记下来给后面光写"附件2"的
            # 附件头用；"一、先进个人"这种小节到附件为止（agy 审阅 12/09）
            kind = _attach_kind(ref) if ref else None
            if kind is None:
                kind = attach_kinds.get(number) if ref else attach_kinds.pop(number, None)
            if kind is None:
                kind = (whole or body_whole) if number == 1 else False
            if ref:
                attach_kinds[number] = kind
            personal = whole = kind
            body_whole = False
            # 附件名是联系、受理这类块头的（"附件2：各市受理单位名单""附件2：受理单位及联系方式"，
            # 附件索引里这么写的也算）下面不读；别的附件结束联系、抄送这些块：光写"附件1"的、
            # 带名字的名单附件头（"附件1：示例省重点企业名单"下面就是名单）；附件索引、别的附件名
            # 照旧（agy 审阅 12/09）
            if index:
                if _BLOCK_HEAD_RE.match(index[2]):
                    contact_attach.add(_attach_number(index[1]))
            elif ref and _BLOCK_HEAD_RE.match(ref):
                contact_attach.add(number)
                closed = True
            elif ref:  # 附件索引里记下是联系、受理这类附件的，附件头写了别的名字也不读
                opens = bool(_LIST_RE.search(ref) and not _CLOSE_RE.search(ref))
                closed = number in contact_attach or (closed and not opens)
            else:
                closed = number in contact_attach
            continue
        index = _ARABIC_RE.match(line) if attach_index else None
        if index and _attach_number(index[1]) == attach_index + 1:  # 附件索引的下一项
            attach_index += 1
            if (kind := _attach_kind(index[2])) is not None:
                attach_kinds[_attach_number(index[1])] = kind
            if _BLOCK_HEAD_RE.match(index[2]):
                contact_attach.add(_attach_number(index[1]))
            continue
        attach_index = 0
        arabic = _ARABIC_RE.match(line)
        cn = None if arabic else _CN_RE.match(line)
        num = arabic or cn
        body = num[2] if num else line  # 去掉序号
        org = _clean_org(body, is_org)  # 这一行（去掉序号）本身像单位名
        head = bool(_CLOSE_HEAD_RE.search(line) or _BLOCK_HEAD_RE.match(body))
        if head or _CLOSE_RE.search(body):  # 句末标点或公示/联系/导航/页尾收尾行：退出名单区
            in_list, region, closed = False, None, closed or head
            if _personal_intro(line):
                personal = whole = True  # 句号导语点名整份个人名单（agy 审阅 12/09）
        elif org is None and _personal_title(line):
            personal, region = True, None  # 个人/人才分段或姓名、获奖人这类列：抑制提取
            whole = whole or (num is None and bool(_WHOLE_RE.search(line)))
        elif _LIST_RE.search(line) and not line.startswith("关于"):  # 名单标题开启名单区
            in_list, region, closed = True, None, False
            if any(w in line for w in _ORG_HINTS):
                personal = whole = False
        elif line.endswith(("：", ":")) or _COUNT_PAREN_RE.search(line):
            # 地区/计数分组头、带序号又带机构分段词的分组头（"二、先进集体："）开启名单区并继承
            # 地区，其他冒号小节仅清空地区。个人那一段里不带机构分段词的分组头（"示例市："）下面
            # 仍是个人
            core = _COUNT_PAREN_RE.sub("", line).rstrip("：:").strip()
            core = m[2].strip() if (m := _CN_RE.match(core) or _ARABIC_RE.match(core)) else core
            region = core if _REGION_RE.match(core) else None
            hint = any(w in line for w in _ORG_HINTS)
            if region or _COUNT_PAREN_RE.search(line) or (num and hint):
                in_list = True
                personal = personal and (whole or not hint)
        elif closed:  # 联系、抄送、页尾这些块里的行都不读
            pass
        elif arabic:  # 阿拉伯序号：名单区内或相邻序号行即尝试提取
            adj = any(s and _ARABIC_RE.match(s) and not _closing(s) for s in (prev, nxt))
            if not personal and (in_list or adj) and org:
                item = (org[0], arabic[1], org[1] or region)
        elif cn:  # 中文序号：后接空行/编号作分组头，否则相邻机构才提取
            is_hdr = nxt == "" or bool(nxt and _ARABIC_RE.match(nxt))
            if is_hdr or org is None:
                hint = any(w in cn[2] for w in _ORG_HINTS)
                personal = personal and (whole or not hint)
                # 分组头下面是带序号的单位、或分组头带单位字样才开始读（"一、异议反映途径"下面的
                # "1. 受理部门"不算，agy 审阅 12/09）
                opens = is_hdr and not personal and (hint or _numbered_org(nxt, is_org))
                in_list, region = in_list or opens, None
            elif not personal and any(
                s and (cm := _CN_RE.match(s)) and _clean_org(cm[2], is_org) for s in (prev, nxt)
            ):
                item = (org[0], cn[1], org[1] or region)
        elif in_list and not personal and org:
            # 无序号行：拦前一行人名（"1. 张某某"去掉序号也算）与临近日期落款；前为纯数字则取作
            # 序号并看后行地区。
            pn = _ARABIC_RE.match(prev) or _CN_RE.match(prev)
            pv = pn[2] if pn else prev
            is_per = _PERSON_RE.match(pv) and not _REGION_RE.match(pv) and not is_org(pv)
            is_sig = org[0].endswith(_SIG_ENDS) and any(map(_DATE_RE.match, rows[i + 1 : i + 4]))
            if not is_per and not is_sig:
                seq = prev if prev.isascii() and prev.isdigit() and len(prev) <= 4 else None
                reg = org[1] or region or (nxt if seq and nxt and _REGION_RE.match(nxt) else None)
                item = (org[0], seq, reg)
        if item and (key := "".join(item[0].translate(_PAREN_TRANS).split())) not in seen:
            seen.add(key)
            out.append(item)
    return out
