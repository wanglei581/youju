"""从表格的企业名称列读取最少必要字段，丢弃所有其他列。"""

import io
import re
import zipfile
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field

import xlrd
from docx import Document as DocxDocument
from docx.table import Table as DocxTable
from lxml import html
from openpyxl import load_workbook

from youju import pdf_sandbox, zip_limits
from youju.lists import doc97
from youju.lists.rules import normalize_credit_code, normalize_name, valid_org_name

_NAME_HEADERS = (
    "企业名称",
    "单位名称",
    "机构名称",
    "主体名称",
    "公司名称",
    "申报单位",
    "企业全称",
    "工厂名称",
)
# 整格就写这几个字的也是名称列（10/16：福建水效领跑者名单表头是"企业"）。只认整格相等：
# "企业类型""企业规模"之类不算；不收单写"单位"的：获奖名单里常是获奖人所在单位，不是上榜的机构
_NAME_HEADERS_EXACT = (
    "企业",
    "企业(单位)",
    "单位(企业)",
    "申报企业",
    "推荐企业",
    "获奖企业",
    "入选企业",
)
# 第二遍才认的名称列表头（12/08 线上读不出的名单里看到的写法）：平台、基地、项目类名单写的是
# 依托、牵头、建设、承担的单位，比赛、评选类写的是参赛的单位。整份文件按原来的读法（原有表头，
# 配了 AI 时再请 AI 认列）一条也没读出时才用（_second_pass），原来读得出的文件结果一字不变；
# 抽出来的同样要过机构名称规则。
# 不收"推荐单位""主管部门""所在单位"：推荐的、主管的是政府部门，所在单位是个人名单里人的单位
_NAME_HEADERS_MORE = (
    "依托单位",
    "牵头单位",
    "建设单位",
    "承担单位",
    "项目单位",
    "业主单位",
    "运营单位",
    "申请单位",
    "发榜单位",
    "揭榜单位",
    "中榜单位",
    "申报主体",
    "运营主体",
    "实施主体",
    "建设主体",
    "参赛单位",
    "参赛企业",
    "参赛机构",
    "申请人名称",
    "法人名称",
    "服务商名称",
    "事务所名称",
    "社会组织名称",
    "养殖场名称",
    "个体户名称",
    "商户名称",
)
# 第二遍整格相等才认的：别的列名里也常有这几个字（"开户银行名称"是企业的开户行）。不收单写
# "机构"的：网页排版用的表格里导航常有一格"机构"；也不收"保险机构"：类别一列常写着它（"保险机构"
# "银行机构"），会把类别列当成名称列。12/08 线上读不出的名单里都没有靠它们读出的
_NAME_HEADERS_MORE_EXACT = ("银行名称",)
# 第二遍认作表头的格，去掉括号里的说明以后最多这么多字：数据格里也常有第二遍的词（"……项目建设
# 单位为……"），表头格都很短
_SECOND_HEADER_CHARS = 15
# 第二遍：一张新表开头像表头、又拿不准的行，看下面这么多行有字的（见 _supported）
_SUPPORT_ROWS = 3
# 第二遍认作名称列的表头格要以这些结尾：第二遍的词，或词后面加"名称""全称"（"承担单位名称"）；
# 用"/"写了几种的（"参赛企业/团队名称""参赛单位/团队"）有一段这样结尾就算。只认结尾："申报主体
# 类别""参赛企业组别"是类别列，常排在名称列前面
_SECOND_ENDINGS = tuple(
    f"{term}{tail}" for term in _NAME_HEADERS_MORE for tail in ("", "名称", "全称")
)
# 词后面加"名单"的（"建设单位名单"）也算，但这一行要有两种以上的字：只有一格（或合并成一格）的
# "2026年建设单位名单"是表格的标题，下面的列不一定是这些单位
_SECOND_LIST_ENDINGS = tuple(f"{term}名单" for term in _NAME_HEADERS_MORE) + ("商户名单",)
# 第二遍：合在一起的名称列表头（"项目及承担单位""平台和依托单位名称"）——前一段、"及""和""与"、
# 第二遍的词（_SECOND_ENDINGS），见 _combined_unit
_COMBINED_HEADER = re.compile(
    "(.+?)(?:及其|及|和|与)(" + "|".join(map(re.escape, _SECOND_ENDINGS)) + ")"
)
# 合在一起的表头的前一段要以这些说东西的字结尾（"示范项目及承担单位""创新平台和依托单位"）：
# "参与建设单位""建设与运营单位""牵头及承担单位"整个是一种单位（agy 审阅 12/09 第十七、十八轮）
_COMBINED_FRONTS = (
    "项目", "课题", "任务", "平台", "基地", "中心", "实验室",
    "工程", "产品", "成果", "作品", "案例", "名称",
)  # fmt: skip
# 第二遍：整格是这些字、又没有第二遍名称列的行，也是别的表的表头（个人名单、专家名单、推荐汇总表、
# 节目和作品名单等）；以"姓名"结尾的格（"专家姓名""负责人姓名"）也算（_foreign_word）。类别一列
# 也可能整格写着"推荐单位""主管部门"，所以当前表头下的数据行（_data_row）不算
_FOREIGN_HEADERS = (
    "姓名",
    "所在单位",
    "工作单位",
    "推荐单位",
    "主管部门",
    "报送单位",
    "演出单位",
    "作品名称",
    "节目名称",
    "职称",
    "职务",
    "专家",
)
# 第二遍兜底表头（整行没有第二遍名称列时才用，见 _fallback_index）：先认整格的"个体工商户"
# "单位"（不去括号），再认名称兜底（整行不能另有单位/机构类表头格，_has_unit_header）
_SECOND_FALLBACK_EXACT = ("个体工商户", "单位")
_SECOND_FALLBACK_NAME_EXACT = ("名称",)
_SECOND_FALLBACK_NAME_ENDINGS = ("平台名称", "车间名称")
_UNIT_COLUMN_ENDINGS = (
    "单位", "企业", "机构", "主体", "公司", "高校", "院校", "学校", "医院", "大学", "院所",
)  # fmt: skip
# 兜底表头那一行有这些字的不用：个人名单（"获奖人""先进个人""职称/职务""先进工作者"）、招聘和考试
# 名单（"岗位""职位""准考证号""笔试""成绩"）、作品和节目名单、"单位"是计量单位的指标表等。照字面
# 找（"职称/职务"也算），宁可少读
_FALLBACK_STOP_WORDS = (
    "姓名", "性别", "民族", "出生", "年龄", "学历", "职称", "职务", "人选", "人员", "个人", "同志",
    "人才", "候选人", "获奖人", "获奖者", "申报人", "主持人", "完成人", "作者", "选手", "专家",
    "教师", "学生", "导师", "评委", "名师", "工匠", "劳模", "劳动模范", "带头人", "特派员",
    "岗位", "职位", "准考证", "考号", "考生", "笔试", "面试", "成绩", "报考", "聘用", "录用",
    "拟聘", "报名号", "报名序号", "体检", "作品", "节目", "指标", "数值",
)  # fmt: skip
# 第二遍：表头字的结尾（见 _header_word）
_HEADER_WORD_ENDINGS = ("单位", "企业", "机构", "名称", "高校", "院校")
# 第二遍：两行表头的第二行在名称列上写的、只说名称的字（"承担单位"跨两列，下面分"名称""地址"；
# "申报主体"下面分"主体名称""地址"），见 _header_second_row。前面是"项目""产品"这类的不算：
# "项目及承担单位"下面的"项目名称"说的是项目
_NAME_SUBHEADERS = tuple(
    f"{word}{tail}"
    for word in (
        "",
        "单位",
        "企业",
        "机构",
        "主体",
        "公司",
        "高校",
        "院校",
        "学校",
        "医院",
        "组织",
        "中文",
    )
    for tail in ("名称", "全称")
)
# 第二遍：类别一列常写的泛称（"国有企业""民营企业""金融机构""高新技术企业"）过得了机构名称规则，
# 但不是哪一家，不当机构名称（_org_name）。有信用代码的也不当：类别一列被认成名称列时，同一行的
# 信用代码是那一行企业的，"民营企业"会带着它记成上榜。12/08 线上读不出的名单里，读出的名称没有
# 以"企业""机构"结尾的
_GENERIC_NAME = re.compile(r"[\u4e00-\u9fff]{1,6}(?:企业|机构)")
# 第二遍：分节行里名称格以外只能有的分节编号（"一、""（二）""3.""第一批"），见 _section_row
_SECTION_MARK = re.compile(
    r"[（(]?(?:[一二三四五六七八九十]{1,3}|\d{1,2})[）)、.．]?"
    r"|第[一二三四五六七八九十\d]{1,3}(?:类|批|部分|组)"
)
# 第二遍：分节行里写的家数（"共2家""（3家）""合计：12家"），见 _section_row
_SECTION_COUNT = re.compile(r"[（(]?(?:共计|共|合计|小计)?[:：]?\d{1,4}(?:家|个|项|户|所)[）)]?")
_CODE_HEADERS = ("统一社会信用代码", "统一信用代码", "社会信用代码")
_REGION_HEADERS = ("所在地", "注册地", "所属地区", "所属区市", "地区", "地市", "区县", "所属区县")
_PERSON_HEADERS = ("联系人", "法定代表人", "负责人", "姓名", "电话", "身份证", "手机号", "银行账号")
_MAX_ROWS = 100_000
_MAX_COLUMNS = 256
_MAX_CELLS = 1_000_000
_MAX_TEXT_CHARS = 8 * 1024 * 1024
# .xlsx 一份文件最多看这么多格（含每行末尾的空白格）。WPS 导出的表常给每行末尾的空白格也带上格式，
# 读出来一行一万多格、只有前几格有字；有的还带着一百多万个空行（12/08 线上读不出的名单里，福建
# 工信厅两份中试平台名单每行 16367 格、有字的 4 格；单项冠军名单 104 万行、有字的 85 行、原始格
# 137 万个、0.6 秒读完）。这种表按去掉末尾空白格、空行以后的样子算预算（_TableBudget trim）；
# 原始格数另有这个上限，免得每行都很宽的文件拖住整批解析（2000 万格本机约 2 秒）
_MAX_RAW_CELLS = 20_000_000
# 原始行数（含空行）的上限，整份文件合计：行号跳着写的文件，中间缺的行读出来都是空行、一个格子
# 也没有，只限格数拦不住（几 KB 的文件把行号写到二十亿，要空转几分钟）。一张表最多 1048576 行，
# WPS 常把每张表都带格式拉到最后一行，按 8 张这样的表留（本机空转 800 多万行 1 秒多）
_MAX_RAW_ROWS = 8 * 1_048_576
# 以前按原始格数算预算、因此没读的 .xlsx 记的是这句（service 按它重读一次）；去掉空白格以后
# 仍超的记下面两句，和它不一样
OVER_BUDGET = "暂不支持超过安全解析预算的表格（行列或单元格过多）"
_OVER_BUDGET_TRIMMED = "暂不支持超过安全解析预算的表格（去掉空白格后行列或单元格仍过多）"
_OVER_RAW = "暂不支持超过安全解析预算的表格（空白格或空行过多）"
_TOO_MUCH_TEXT = "暂不支持超过安全解析预算的表格（文字过多）"


def _blank(value: object) -> bool:
    """空白格：没有值，或只有空白字符（和 _cell 读成空字符串的一样）。"""
    return value is None or (isinstance(value, str) and not value.strip())


@dataclass
class _TableBudget:
    # 整份文件共用预算；稀疏 Excel 的声明范围也可能展开成巨大的空矩阵。
    rows: int = 0
    cells: int = 0
    text_chars: int = 0
    raw_cells: int = 0
    raw_rows: int = 0
    # 按原来的读法看过的表（_main_entries 记下），整份文件一条也没读出时第二遍再看（_second_pass；
    # 网页表格换成展开了合并的格的行，见 _expanded_tables）；连在一起读的（PDF 各页的表）带着每张表
    # 第一行的行号
    tables: list[tuple[list[list[object]], frozenset[int]]] = field(default_factory=list)

    def read(
        self, rows: Iterable[list[object] | tuple[object, ...]], *, trim: bool = False
    ) -> list[list[object]]:
        """trim（只给 .xlsx 用）：每行去掉末尾的空白格、整行空白的不要，再按剩下的算预算；
        原始格数、行数另按 _MAX_RAW_CELLS、_MAX_RAW_ROWS 限。空白格和空行不影响抽取
        （_rule_entries、_picked_entries 本来就跳过），所以读得出的结果不变，只是不再因为它们
        整份不读。PDF 不用：pdf_sandbox 里按原始格数先算一遍预算、超了就截在那一行，这里要用同样的
        数法才能照样报错。"""
        result = []
        for row in rows:
            if trim:
                self.raw_cells += len(row)
                self.raw_rows += 1
                if self.raw_cells > _MAX_RAW_CELLS or self.raw_rows > _MAX_RAW_ROWS:
                    raise ValueError(_OVER_RAW)
                end = len(row)
                while end and _blank(row[end - 1]):
                    end -= 1
                    # 去掉的空白字也算进文字预算（不去空白格时本来就算）：一个很长的空白字被很多格
                    # 引用的文件，不然要一格一格查很久
                    if isinstance(row[end], str):
                        self.text_chars += len(row[end])
                        if self.text_chars > _MAX_TEXT_CHARS:
                            raise ValueError(_TOO_MUCH_TEXT)
                if not end:
                    continue
                row = row[:end]
            self.rows += 1
            self.cells += len(row)
            if len(row) > _MAX_COLUMNS or self.rows > _MAX_ROWS or self.cells > _MAX_CELLS:
                raise ValueError(_OVER_BUDGET_TRIMMED if trim else OVER_BUDGET)
            self.text_chars += sum(len(str(value)) for value in row if value is not None)
            if self.text_chars > _MAX_TEXT_CHARS:
                raise ValueError(_TOO_MUCH_TEXT)
            result.append(list(row))
        return result


# 单个超长 PDF 的逐页表格识别很耗时；最多处理前 300 页，避免阻塞整批回填。
# PDF 最多读几页（10/17 创始人批准由 300 调到 1000）。300 是 9/28 定的，
# 为的是不让一份超长附件拖慢整批解析；逐页释放缓存后内存不随页数涨。
# 河南 567 页的入库名单本机实测：300 页读出 6298 家，全读 11903 家、13 秒、83 MB。
# 以前被截断的，service._should_attempt 按原因里的页数重读一次
MAX_PDF_PAGES = 1000
# 读一份 PDF 最多用这么多秒 CPU 时间（pdf_sandbox 到时停掉子进程），和查名单定位名单附件
# （attachment_text 的 LIST_LIMITS）一样。11/8 实测 341 份真实文件最慢 163 秒（Linux 虚拟机）
PDF_SECONDS = 600
_MAX_ZIP_UNCOMPRESSED = 100 * 1024 * 1024
_MAX_ZIP_MEMBERS = 1_000
_REGION = re.compile(r"[\u4e00-\u9fffA-Za-z0-9（）()·\-/ ]{2,64}")
_REGION_SUFFIX = ("省", "市", "区", "县", "州", "盟", "旗", "地区", "新区", "开发区", "园区")
_REGION_EXACT = {"北京", "上海", "天津", "重庆", "新疆", "西藏", "宁夏", "内蒙古", "香港", "澳门"}


@dataclass(frozen=True)
class ParsedEntry:
    name: str
    normalized_name: str
    credit_code: str | None
    sequence: str | None
    region: str | None


# 规则按表头找不到名称列时，请 AI 认列：传入（表头, 数据行），返回名称列的列号或 None
NameColumnPicker = Callable[[list[str], list[list[str]]], int | None]


@dataclass(frozen=True)
class AttachmentParse:
    entries: list[ParsedEntry]
    failure_reason: str | None = None


# 两个汉字之间的空白：表格格子里名称折行（"……有限\n公司"）读出来的，中文名称里本来没有
_HAN_GAP = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")


def _cell(value: object) -> str:
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if value is None:
        return ""
    return _HAN_GAP.sub("", " ".join(str(value).replace("\xa0", " ").split()))


# 表头里括号中的补充说明（"企业（团队）名称""单位名称（盖章）"）比对名称列时去掉；
# 表头已经过 normalize_name，全角括号换成了半角
_HEADER_NOTE = re.compile(r"\([^()]*\)")


def _header_index(
    headers: list[str], terms: tuple[str, ...], exact: tuple[str, ...] = ()
) -> int | None:
    for i, header in enumerate(headers):
        bare = _HEADER_NOTE.sub("", header)
        named = any(term in header or term in bare for term in terms) or header in exact
        if named and not any(term in header for term in _PERSON_HEADERS):
            return i
    return None


def parse_table_rows(
    rows: Iterable[list[object] | tuple[object, ...]],
    pick_name_column: NameColumnPicker | None = None,
    *,
    _budget: _TableBudget | None = None,
    _trim: bool = False,
) -> list[ParsedEntry]:
    """仅在明确的企业/机构名称表头之下抽取，避免把人员名单误收。

    规则一条也没抽到、又传了 pick_name_column 时，请 AI 认出名称列再抽（见 youju.ai.tables）；
    抽出的名称同样要通过机构名称规则。不传 _budget（单独读一张表）时这张表就是整份文件：
    这样还一条也没有，再按 _NAME_HEADERS_MORE 找一遍（_second_pass）；传了 _budget 的由读整份
    文件的地方最后统一找。
    _trim：按去掉空白格以后的样子算预算（只给 .xlsx 用，见 _TableBudget.read）。
    """
    budget = _budget or _TableBudget()
    entries = _main_entries(budget.read(rows, trim=_trim), pick_name_column, budget)
    if entries or _budget is not None:
        return entries
    return _second_pass(budget)


def _main_entries(
    materialized: list[list[object]],
    pick_name_column: NameColumnPicker | None,
    budget: _TableBudget,
    starts: frozenset[int] = frozenset(),
) -> list[ParsedEntry]:
    """原来的读法：原有表头；一条也没抽到、又传了 pick_name_column 时请 AI 认列。读过的表记在
    budget.tables，整份文件一条也没读出时第二遍再看。starts：几张表连在一起读时（PDF 各页的表），
    每张表第一行的行号，第二遍用（见 _rule_entries）。"""
    budget.tables.append((materialized, starts))
    output = _rule_entries(materialized)
    if output or pick_name_column is None:
        return output
    return _picked_entries(materialized, pick_name_column)


def _second_pass(budget: _TableBudget) -> list[ParsedEntry]:
    """第二遍：整份文件按原来的读法一条也没读出时，按 _NAME_HEADERS_MORE 把读过的表再找一遍。
    只在这时用：原来读得出的文件（哪怕只读出其中一张表）结果不变，别的表里专家的机构、另一类
    名单的单位不会因为第二遍记成上榜。"""
    return [
        entry
        for rows, starts in budget.tables
        for entry in _rule_entries(rows, second=True, starts=starts)
    ]


def _strip_marks(text: str) -> str:
    """去掉表头格末尾的标记（必填的"*"、冒号等，不是汉字、英文字母、数字的字），比对结尾时用。从后
    往前数：用"[^…]+$"这种正则，很长一串标记后面跟一个字的格要试很久（agy 审阅 12/08 第七轮）。"""
    end = len(text)
    while end and not _word_char(text[end - 1]):
        end -= 1
    return text[:end]


def _word_char(char: str) -> bool:
    """汉字（基本区）、英文字母、数字。"""
    return "\u4e00" <= char <= "\u9fff" or (char.isascii() and char.isalnum())


def _bare_header(cell: str) -> str:
    """表头格去掉括号里的说明、末尾的标记。"""
    return _strip_marks(_HEADER_NOTE.sub("", cell))


def _second_header_index(headers: list[str]) -> int | None:
    """第二遍的名称列表头：第一个这样的格（_second_header_cells）。"""
    return next(_second_header_cells(headers), None)


def _second_header_cells(headers: list[str]) -> Iterator[int]:
    """第二遍的名称列表头可以是这一行的哪几格：去掉括号里的说明以后不超过 _SECOND_HEADER_CHARS 字
    （数据格里也常有第二遍的词，"……项目建设单位为……"这种长句不算），按"/"分开的某一段去掉末尾的
    标记以后以 _SECOND_ENDINGS 结尾（"申报主体类别"这种类别列不算；以 _SECOND_LIST_ENDINGS 结尾
    的要这一行有两种以上的字），或整格等于 _NAME_HEADERS_MORE_EXACT；不带人员字样（"依托单位
    联系人"）。"""
    endings = (
        _SECOND_ENDINGS + _SECOND_LIST_ENDINGS if len(set(headers) - {""}) > 1 else _SECOND_ENDINGS
    )
    for i, header in enumerate(headers):
        bare = _HEADER_NOTE.sub("", header)
        if (
            len(_strip_marks(bare)) <= _SECOND_HEADER_CHARS
            and (
                header in _NAME_HEADERS_MORE_EXACT
                or any(_strip_marks(part).endswith(endings) for part in bare.split("/"))
            )
            and not any(term in header for term in _PERSON_HEADERS)
        ):
            yield i


def _fallback_index(headers: list[str], following: list[list[object]]) -> int | None:
    """第二遍兜底表头（_SECOND_FALLBACK_EXACT、名称兜底）：整行没有第二遍名称列时，带"序号"格、
    没有别的表的表头字（_foreign_word）和人员字样（_PERSON_HEADERS、_FALLBACK_STOP_WORDS）的行，
    依次按整格的"个体工商户""单位"、名称兜底找第一格。只在紧跟着的是带序号的数据行（中间的分节行
    "一、企业工业设计中心"跳过，_section_cells）、这几行带序号的数据行里这一列上有机构名称
    （_supported，遇到不带序号的行就不往下看）时用：两行的表头（"专家信息"下面分"姓名""职称"，
    "单位"下面分"主管单位""名称"）、"单位"是计量单位的指标表都不用（agy 审阅 12/09 两轮）。
    following：同 _supported。"""
    if not _sequence_header(headers) or any(_fallback_stop(cell) for cell in headers):
        return None
    index = next(
        (i for i, h in enumerate(headers) if _trim_marks(h) in _SECOND_FALLBACK_EXACT), None
    )
    if index is None and not _has_unit_header(headers):
        index = next((i for i, header in enumerate(headers) if _name_fallback(header)), None)
    if index is None:
        return None
    sequence = _sequence_column(headers)
    block: list[list[object]] = []
    for row in following:
        cells = [_cell(value) for value in row]
        if not any(cells) or (not block and _section_cells(cells)):
            continue
        if not _numbered(cells, sequence):
            break
        block.append(row)
    if not block or not _supported(block, _columns(headers, index)):
        return None
    return index


def _section_cells(cells: list[str]) -> bool:
    """兜底表头和数据之间的分节行：第一格有字、有字的格都是同一句（合并的格可能每格都给那几个
    字）、不是人员字样、不是带"序号"的表头。"""
    filled = [cell for cell in cells if cell]
    return (
        bool(cells and cells[0])
        and len(set(filled)) == 1
        and not _fallback_stop(filled[0])
        and not _sequence_header(cells)
    )


def _fallback_stop(cell: str) -> bool:
    """有这一格的行不用兜底表头：别的表的表头字（_foreign_word）、人员字样（_PERSON_HEADERS、
    _FALLBACK_STOP_WORDS，照字面找）。"""
    return _foreign_word(cell) or any(
        word in cell for word in _PERSON_HEADERS + _FALLBACK_STOP_WORDS
    )


def _name_fallback(header: str) -> bool:
    """名称兜底：整格是"名称"，或去掉括号里的说明以后不超过 _SECOND_HEADER_CHARS 字、按"/"分开的
    某一段以"平台名称""车间名称"结尾。"""
    bare = _HEADER_NOTE.sub("", header)
    return _trim_marks(header) in _SECOND_FALLBACK_NAME_EXACT or (
        len(_strip_marks(bare)) <= _SECOND_HEADER_CHARS
        and any(
            _strip_marks(part).endswith(_SECOND_FALLBACK_NAME_ENDINGS) for part in bare.split("/")
        )
    )


def _has_unit_header(headers: list[str]) -> bool:
    """第二遍：这一行有没有单位/机构类表头格（去掉括号说明后不超过 _SECOND_HEADER_CHARS 字、
    按"/"分开的某一段去掉末尾的"名单""名称""全称"后以 _UNIT_COLUMN_ENDINGS 结尾："出品单位全称"
    "依托高校名称""依托学校"都算）。"""
    for cell in headers:
        bare = _HEADER_NOTE.sub("", cell)
        if len(_strip_marks(bare)) <= _SECOND_HEADER_CHARS and any(
            _strip_marks(part)
            .removesuffix("名单")
            .removesuffix("名称")
            .removesuffix("全称")
            .endswith(_UNIT_COLUMN_ENDINGS)
            for part in bare.split("/")
        ):
            return True
    return False


def _data_row(cells: list[str], indices: tuple[int, int | None, int | None, int | None]) -> bool:
    """第二遍：已经认了表头时，这一行是数据行（不当新表头）——名称列上是机构名称（有信用代码的
    按代码算，和抽名称时一样；本身像第二遍表头的"参赛企业"不算，那是新表头），或者序号列上是
    数字。"""
    name_i, code_i, _, sequence_i = indices
    code = (
        normalize_credit_code(cells[code_i]) if code_i is not None and code_i < len(cells) else None
    )
    name = cells[name_i].strip() if name_i < len(cells) else ""
    if _org_name(name, code):
        return True
    return _numbered(cells, sequence_i)


def _org_name(name: str, code: str | None) -> bool:
    """第二遍的机构名称：过得了机构名称规则，本身不像第二遍的表头（"参赛企业"），也不是类别一列
    常写的泛称（"国有企业""金融机构"，_GENERIC_NAME；有信用代码的也不算，见 _GENERIC_NAME）。"""
    normalized = normalize_name(name)
    return (
        valid_org_name(name, code)
        and _second_header_index([normalized]) is None
        and _GENERIC_NAME.fullmatch(normalized) is None
    )


def _section_row(
    cells: list[str],
    indices: tuple[int, int | None, int | None, int | None],
    following: list[list[object]],
) -> bool:
    """第二遍：分节行——整行只有一段字（"参赛企业""一、参赛企业"），别的格空着、只是分节编号
    （"一、"）或家数（"共2家"），或者和这段字一样（合并成一格的，Word 里读出来每格都是这几个字）。
    这段字在当前名称列上的就是；不在的（xlsx、PDF 和展开了的网页表格，合并的格字只在第一格；名称
    列上写的是家数），下面几行在当前名称列上还有机构名称（_supported）才是，不然可能是只有一格表头
    的新表。不是表头：原来的表头（信用代码、地区、序号列）照旧用，"读出过企业"也不变。cells 是
    规范化以后的各格（normalize_name：去掉空格，"共 2 家""一 、"才认得出）。"""
    texts = {
        cell
        for cell in cells
        if cell and _SECTION_MARK.fullmatch(cell) is None and _SECTION_COUNT.fullmatch(cell) is None
    }
    if len(texts) > 1:
        return False
    name = cells[indices[0]] if indices[0] < len(cells) else ""
    return not texts or name in texts or _supported(following, indices)


def _header_word(cell: str) -> bool:
    """第二遍：这一格是表头字——去掉末尾的"名单"以后不超过 8 个字、以 _HEADER_WORD_ENDINGS 结尾
    （"配合单位""合作企业""合作院校""主要参与单位名称""协同配合单位名单"），或是别的表才有的
    表头字（_foreign_word），或是第二遍的名称列表头。cell 要先规范化（normalize_name：去掉空格、
    全角括号改半角）。数据行的名称格是机构全称或人名，不会是这么短的一格（这么短、以"企业""机构"
    结尾的本来就算泛称，_GENERIC_NAME）。"""
    bare = _bare_header(cell).removesuffix("名单")
    return (
        (len(bare) <= 8 and bare.endswith(_HEADER_WORD_ENDINGS))
        or _foreign_word(cell)
        or _second_header_index([cell]) is not None
    )


def _inherit(
    new: tuple[int, int | None, int | None, int | None],
    old: tuple[int, int | None, int | None, int | None],
    cells: list[str],
) -> tuple[int, int | None, int | None, int | None]:
    """第二遍：两行的表头（第一行是有"序号"格、没有名称列的那行，或者当前表头；紧跟着的第二行 cells
    另起名称列）：第二行没写的信用代码、地区、序号列用第一行的，不然后面序号是数字的数据行认不出、
    靠信用代码才算机构的"……经营部"读不出。第二行在那一列上写了字的不用：第一行那一格是下面几列合
    起来的标题（"单位及所在地"下面是"承担单位"，"项目及所在地"下面分"项目名称""承担单位"），免得
    把名称、项目名记成地区。"""

    def pick(k: int) -> int | None:
        if new[k] is not None:
            return new[k]
        column = old[k]
        if column is None or (column < len(cells) and cells[column]):
            return None
        return column

    return (new[0], pick(1), pick(2), pick(3))


def _restart_columns(
    current: list[str],
    name_index: int,
    first: tuple[int, int | None, int | None, int | None] | None,
) -> tuple[int, int | None, int | None, int | None]:
    """第二遍：当新表头的行的各列。first 是两行的表头的第一行的各列（这一行紧跟在让后面先不读的那行
    或当前表头下面时），这一行没写的列用它的（_inherit）。看下面几行（_supported）和接着读都用这个，
    两边认的列一样。"""
    columns = _columns(current, name_index)
    return columns if first is None else _inherit(columns, first, current)


def _name(cells: list[str], indices: tuple[int, int | None, int | None, int | None]) -> str:
    """第二遍：这一行名称列上的字（去掉前后空格），名称列超出这一行的是空的。"""
    return cells[indices[0]].strip() if indices[0] < len(cells) else ""


def _header_second_row(
    headers: list[str],
    current: list[str],
    indices: tuple[int, int | None, int | None, int | None],
) -> bool:
    """第二遍：紧跟在当前表头 headers 下面的这一行（像表头）是两行的表头的第二行：
    - 名称列上空着（"项目负责人"下面分"姓名""职称"），或只写着"名称""中文名称"这种只说名称的字
      （_NAME_SUBHEADERS；去掉括号里的说明和前后的标记，"/"分开的有一段是就算："承担单位"跨两列，
      下面分"名称""地址"）；
    - "姓名""职称""推荐单位"这类格（_foreign_word）上面的那一格（_left_cell）不是名称列上面那一格，
      跨两列以上（_spans："法人代表""推荐信息"跨两列，下面分"姓名""电话"）或是"负责人""联系人"这类
      说人的格（_PERSON_HEADERS）。"承担单位"或标题一格跨满整张表、下面"名称|姓名|职称"（"姓名"和
      名称列同在一格下面）、不跨列的"类别"下面"推荐单位"不算；
    - 名称列上写着字、名称列的表头又不跨列时（_name_spans 不成立），"建设单位""运营单位"这类第二遍
      的词的格（_second_header_cells，按这一行认："建设单位名单"这种要这一行有两种以上的字）上面
      那一格也要不是名称列上面那一格、跨两列以上："牵头单位"单独一列下面"名称"、跨两列的"成员"
      下面分"建设单位""运营单位"是第二行；"承担单位"单独一列下面"名称"、不跨列的"项目"下面
      "建设单位"是另一张表的表头（agy 审阅 12/09 第十九、二十轮）；
    - 别的格不管（"金额"下面的"万元"，上下两行一样的"地区"）。
    名称列上是别的表头字的不算（个人名单里的"所在单位""毕业院校"，说项目的"项目名称"；agy 审阅 12/08
    第十三、十四轮）。agy 审阅第十六轮：只认说人的格太死；12/09 第十七轮：每一格都要在跨列的格下面
    又太严；第十九轮：第二遍的词的格不看跨列；第二十轮：一格一格认漏了"建设单位名单"。current 是
    规范化以后的各格（normalize_name）。"""
    name_i = indices[0]
    name = current[name_i] if name_i < len(current) else ""
    if name and not any(
        _trim_marks(part) in _NAME_SUBHEADERS for part in _HEADER_NOTE.sub("", name).split("/")
    ):
        return False
    name_cell = _left_cell(headers, name_i)
    second = (
        set(_second_header_cells(current)) if not _name_spans(headers, current, name_i) else set()
    )
    for column, cell in enumerate(current):
        foreign = _foreign_word(cell)
        if not foreign and column not in second:
            continue
        above = _left_cell(headers, column)
        if above is None or above == name_cell:
            return False
        if not _spans(headers, above, len(current)) and not (
            foreign and any(word in headers[above] for word in _PERSON_HEADERS)
        ):
            return False
    return True


def _name_spans(headers: list[str], current: list[str], name_i: int) -> bool:
    """第二遍：没有第二遍的词的第二行（只有"名称""姓名"这类字）名称列上写着字的，名称列的表头要跨
    两列以上：单独一列的"承担单位"下面写"名称"，和"一、|承担单位|负责人"下面"|学校名称|专家姓名|
    职称"分不清，宁可少读。带"建设单位"这类词的第二行不要求（"牵头单位"下面"名称"、"成员"下面
    "建设单位|运营单位"，agy 审阅 12/09 第十八轮）。"""
    name = current[name_i] if name_i < len(current) else ""
    cell = _left_cell(headers, name_i)
    return not name or (cell is not None and _spans(headers, cell, len(current)))


def _left_cell(headers: list[str], column: int) -> int | None:
    """第二遍：表头第一行里 column 这一列上面的那一格的列号——往左找第一个有字的格（xlsx、PDF 和展开
    了的网页表格合并的格字只在最左边一格，pdfplumber 按线认表时字写在合并的格中间也一样），Word 里
    合并的格每格都是这几个字、几格算一格，取最左边一格；左边都空着的是 None。"""
    start = min(column, len(headers) - 1)
    while start >= 0 and not headers[start]:
        start -= 1
    while start > 0 and headers[start - 1] == headers[start]:
        start -= 1
    return start if start >= 0 else None


def _spans(headers: list[str], start: int, width: int) -> bool:
    """第二遍：表头第一行 start 这一格跨两列以上——右边一格空着或字一样（Word）。到了第一行行尾的，
    下面这一行（width 格）比第一行长（xlsx 截掉了第一行行尾的空格）才算（agy 审阅 12/09 第十七轮：
    "承担单位|类别"下面"|推荐单位"，两行一样长，"类别"不跨列）。"""
    if start + 1 < len(headers):
        return headers[start + 1] in ("", headers[start])
    return width > len(headers)


def _trim_marks(text: str) -> str:
    """去掉前后的标记（必填的"*"等，不是汉字、英文字母、数字的字）。"""
    start = 0
    while start < len(text) and not _word_char(text[start]):
        start += 1
    return _strip_marks(text[start:])


def _unit_column(headers: list[str], current: list[str], name_i: int) -> int | None:
    """第二遍：表头第一行的名称列是"项目及承担单位""平台及依托单位"这种合在一起的表头
    （_combined_unit），紧跟着的第二行在它合并的格下面（名称列右边，到这一列为止第一行空着或者和名称
    列一样——Word 里合并的格每格都是这几个字）分出说单位的那一列（"承担单位""承担单位名称"，
    "/"分开的有一段 _name_core 和第一行后一段的一样）：这一列才是名称列（agy 审阅 12/08 第十四到
    十六轮）。没有的是 None。"牵头单位""承担单位名称"不是合在一起的，下面的"名称""名称(英)"
    "建设单位"不换；"项目及承担单位"合并的格以外、另一组下面的"承担单位"也不是。"""
    unit = _combined_unit(headers[name_i])
    if unit is None:
        return None
    for column in range(name_i + 1, len(current)):
        if any(cell and cell != headers[name_i] for cell in headers[name_i + 1 : column + 1]):
            return None
        if unit in {_name_core(part) for part in _HEADER_NOTE.sub("", current[column]).split("/")}:
            return column
    return None


def _combined_unit(title: str) -> str | None:
    """第二遍：名称列表头 title 是"项目及承担单位""平台和依托单位名称"这种合在一起的
    （_COMBINED_HEADER：去掉括号里的说明，"/"分开的每一段去掉前后的标记以后，前一段用"及""和""与"
    连着第二遍的词，前一段以"项目""平台"这类说东西的字结尾，_COMBINED_FRONTS）：后面这段的
    _name_core（"承担单位""依托单位"）。两段都是单位的（"牵头单位及建设单位"，下面第一列就是牵头
    单位；前一段本身是第二遍的词的"申报主体名称及运营主体"也是）、整个是一种单位的（"参与建设单位"
    "建设与运营单位"）、没有连接字的（"承担单位名称"
    "牵头单位/参与单位"）是 None。"""
    for part in _HEADER_NOTE.sub("", title).split("/"):
        match = _COMBINED_HEADER.fullmatch(_trim_marks(part))
        if (
            match is not None
            and match[1].endswith(_COMBINED_FRONTS)
            and _second_header_index([match[1]]) is None
        ):
            return _name_core(match[2])
    return None


def _name_core(cell: str) -> str:
    """表头格（括号里的说明调用的地方已经去掉）去掉前后的标记和末尾的"名称""全称"："*承担单位名称"
    "承担单位全称"都是"承担单位"，只写着"名称"的是空的。"""
    return _trim_marks(cell).removesuffix("名称").removesuffix("全称")


def _numbered(cells: list[str], column: int | None) -> bool:
    """第二遍：这一行在这一列（序号列）上是数字。"""
    return (
        column is not None
        and column < len(cells)
        and re.fullmatch(r"\d{1,8}", cells[column]) is not None
    )


def _columns(headers: list[str], name_index: int) -> tuple[int, int | None, int | None, int | None]:
    """表头下各列：(名称, 信用代码, 地区, 序号)。"""
    return (
        name_index,
        _header_index(headers, _CODE_HEADERS),
        _header_index(headers, _REGION_HEADERS),
        _header_index(headers, ("序号",)),
    )


def _sequence_column(headers: list[str]) -> int | None:
    """第二遍：这一行里就是"序号"的那一格（去掉括号里的说明、末尾的标记），没有的是 None。有这一格
    的是拿得准的表头行，数据行的序号格是数字。"""
    for i, cell in enumerate(headers):
        if _bare_header(cell) == "序号":
            return i
    return None


def _sequence_header(headers: list[str]) -> bool:
    return _sequence_column(headers) is not None


def _foreign_word(cell: str) -> bool:
    """第二遍：别的表才有的表头字——去掉括号里的说明、末尾的标记以后在 _FOREIGN_HEADERS 里，或是以
    "姓名"结尾的表头格（"专家姓名""企业法定代表人姓名"：和第二遍的表头格一样不超过
    _SECOND_HEADER_CHARS 个字，中间没有标点；备注"注：核对负责人姓名。"这种句子不算）。"""
    bare = _bare_header(cell)
    return bare in _FOREIGN_HEADERS or (
        len(bare) <= _SECOND_HEADER_CHARS
        and bare.endswith("姓名")
        and all(_word_char(char) for char in bare)
    )


def _foreign_header(headers: list[str]) -> bool:
    """第二遍：这一行有一格是"姓名""所在单位"这类别的表才有的表头字（_foreign_word）。"""
    return any(_foreign_word(cell) for cell in headers)


def _fragment(cells: list[str]) -> bool:
    """第二遍：只有一格有字、前面还有空格子的行——上一页（上一行）没完的一行，续页上只剩一个类别
    字（"参赛企业"），不是表头。只有第一格有字的（一列的表的表头）不算。"""
    filled = [i for i, cell in enumerate(cells) if cell]
    return len(filled) == 1 and filled[0] > 0


def _same_header(row: list[str], headers: list[str]) -> bool:
    """第二遍：和当前表头一模一样的行（分页、分批的表每段重复的表头），末尾的空格不算。"""

    def trimmed(cells: list[str]) -> list[str]:
        end = len(cells)
        while end and not cells[end - 1]:
            end -= 1
        return cells[:end]

    return trimmed(row) == trimmed(headers)


def _supported(
    following: list[list[object]], indices: tuple[int, int | None, int | None, int | None]
) -> bool:
    """第二遍：像表头的一行下面最多 _SUPPORT_ROWS 行有字的里面，有一行在它的名称列上是机构名称
    （有信用代码的按代码算，见 _data_row）。序号列上的数字不算：上一页没完的一行下面也是带序号的
    数据行，名称不在这一列。following 只用前 _SUPPORT_ROWS * 4 行，调用的地方只切这么多。"""
    name_i, code_i = indices[0], indices[1]
    seen = 0
    for row in following[: _SUPPORT_ROWS * 4]:
        cells = [_cell(value) for value in row]
        if not any(cells):
            continue
        if _data_row(cells, (name_i, code_i, None, None)):
            return True
        seen += 1
        if seen == _SUPPORT_ROWS:
            break
    return False


def _picked_entries(rows: list[list[object]], pick: NameColumnPicker) -> list[ParsedEntry]:
    cells = [[_cell(value) for value in row] for row in rows]
    non_empty = [row for row in cells if any(row)]
    if len(non_empty) < 3:  # 至少一行表头（可能缺）和两行数据
        return []
    headers = non_empty[0]
    index = pick(headers, non_empty[1:51])
    if index is None:
        return []
    names = [normalize_name(value) for value in headers]
    code_i = _header_index(names, _CODE_HEADERS)
    output: list[ParsedEntry] = []
    # 第一行可能不是表头而是数据（表头缺失时），照样检查；真表头过不了机构名称规则
    for row in non_empty:
        if index >= len(row):
            continue
        raw_name = row[index].strip()
        code = (
            normalize_credit_code(row[code_i]) if code_i is not None and code_i < len(row) else None
        )
        if valid_org_name(raw_name, code):
            output.append(
                ParsedEntry(
                    name=raw_name,
                    normalized_name=normalize_name(raw_name),
                    credit_code=code,
                    sequence=None,
                    region=None,
                )
            )
    return output


def _rule_entries(
    rows: list[list[object]], *, second: bool = False, starts: frozenset[int] = frozenset()
) -> list[ParsedEntry]:
    """second：第二遍（_second_pass），认表头比原来的严，因为数据格里也常有第二遍的词（类别一列
    写"建设单位""参赛企业"，项目名里带"承担单位"）：表头格要短、以第二遍的词结尾
    （_second_header_index；没有时整格的"单位""名称"等兜底，要紧跟着带序号的数据行，见
    _fallback_index）。有第二遍名称列、又有一格就是"序号"的行是拿得准的表头，直接当新表头。
    没有第二遍名称列、带"序号"格的行是别的表的表头（个人名单、推荐汇总表等，第一张表也一样），
    后面先不读（stopped）；带"姓名""所在单位""专家姓名"这类格（_foreign_word）的也是，当前表头下
    的数据行（_data_row，类别一列写着"主管部门"）和紧跟在当前表头下面的两行表头的第二行
    （_header_second_row："项目负责人"下面分"姓名""职称"，"承担单位"下面分"名称""地址"；网页
    表格合并的格先展开了，见 _expanded_rows）除外；几张表连在一起读时新一张表的第一行不算紧跟。
    别的像表头的行：
    - 和当前表头一模一样（分页、分批的表重复的表头）：照旧按当前的各列读（换过的名称列、用第一行的
      序号等列都不变）；先不读的时候中间隔着别的表，当新表头重新认各列；
    - 只有一格有字、前面空着（_fragment，上一页没完的一行）：不是表头。紧跟在让后面先不读的那行
      表头下面的（两行的表头，第二行只有一格）、还没有表头时下面几行在它这一列上有机构名称的
      （序号一列没写表头的两列表）、紧跟在"项目及承担单位"这种合在一起的表头下面只写着"承担单位"
      的（_unit_column，"项目"那格空着）除外；
    - 先不读的时候：那张表序号列上是数字的是它的数据行；不是的、下面几行在它的名称列上有机构
      名称（_supported）的当新表头，接着读（两行的表头——紧跟在第一行下面的，没写的序号、信用代码、
      地区列用第一行的再看、再读，_inherit；个人名单后面接着的名单）；
    - 正在读的时候：当前表头下的数据行（_data_row）、分节行（_section_row："一、参赛企业"，合并成
      一格的也是）和带"序号"的表头紧跟着的两行表头的第二行（_header_second_row，名称列上空着或只写
      着"名称"："联合体成员"下面分"建设单位""运营单位"）不当新表头；第一行名称列是"项目及承担单位"
      这种合在一起的、紧跟着的这一行在它下面分出"承担单位"一列的（_unit_column），按这一列当新表头
      （下面几行这一列上要有机构名称；只有这一格有字的也不当分节行）；名称列
      和当前一样的当新表头（读的还是这一列）；下面几行在它的名称列上有机构名称的当新表头（紧跟在
      当前表头下面、自己不带"序号"格的，没写的序号、信用代码、地区列用当前表头的再看、再读，
      _inherit）；没有的不当
      表头——这张表里已经读出企业的照旧往下读（多半是类别一列恰好写着第二遍词的数据行），还没读出的
      （新表的开头）原来的名称列上有字、或者原来的名称列上是"配合单位""合作企业""项目名称"这种
      表头字（_header_word）的，分不清或就是另一张表，后面先不读（读错列会把别的名称记成上榜）。
    还没有表头时，像表头的行（只剩一格的除外）就当表头。机构名称在第二遍不收"国有企业"这类泛称
    （_org_name）；名称列是"项目及承担单位"这种合在一起的表头、下面没分出"承担单位"一列的不读
    （_combined_unit：分不清写的是项目还是单位）。
    starts：几张表连在一起读时（PDF 各页的表）每张表第一行的行号，到了就重新算"读出过企业"：
    后面一张表换了表头（前面可能还有空行、标题行）时按新表头读，没有表头的续页接着用前面的表头。
    抽出来的名称本身像第二遍的表头（"参赛企业"，多页表格每页重复的表头）或是泛称的不要。"""
    output: list[ParsedEntry] = []
    headers: list[str] | None = None
    indices: tuple[int, int | None, int | None, int | None] | None = None
    found = False  # 第二遍：当前表头下、这张表里读出过企业
    stopped = False  # 第二遍：后面先不读（见上）
    stop_sequence: int | None = None  # 第二遍：先不读的那张表的序号列
    # 第二遍：让后面先不读的那行别的表的表头（行号、各列）。紧跟在它下面的像表头的行是两行的表头
    # 的第二行（只剩一格的也算，没写的列用它的，见 _inherit）
    stop_row: int | None = None
    stop_columns: tuple[int, int | None, int | None, int | None] | None = None
    header_row: int | None = None  # 当前表头的行号
    last_filled: int | None = None  # 上一行有字的行号
    for number, row in enumerate(rows):
        if number in starts:
            found = False
            last_filled = None
        cells = [_cell(value) for value in row]
        current = [normalize_name(value) for value in cells]
        previous = last_filled
        if any(cells):
            last_filled = number
        # 紧跟在当前表头下面、让后面先不读的那行下面（几张表连在一起读时新一张表重新算上一行，第一
        # 行都不算；没有下面几行支撑而先不读的不记那一行，stop_row 可能是空的；agy 审阅 12/09 第十九
        # 轮）
        below = previous == header_row
        after_stop = stopped and previous is not None and previous == stop_row
        # 第二遍：两行的表头的第一行的各列——这一行紧跟在让后面先不读的那行（先不读时）或当前表头
        # 下面，当新表头时没写的列用那一行的（_restart_columns）。自己带"序号"格的是完整的表头，
        # 不用；几张表连在一起读时新一张表重新算上一行（见上），第一行也不用（agy 审阅 12/08
        # 第十六轮）
        if not second or _sequence_header(current):
            first = None
        elif stopped:
            first = stop_columns if after_stop else None
        else:
            first = indices if below else None
        if not second:
            name_index = _header_index(current, _NAME_HEADERS, _NAME_HEADERS_EXACT)
        else:
            name_index = _second_header_index(current)
            if name_index is None:
                name_index = _fallback_index(
                    current, rows[number + 1 : number + 1 + _SUPPORT_ROWS * 4]
                )
            same = name_index is not None and headers is not None and _same_header(current, headers)
            if same and not stopped:
                # 和当前表头一模一样（分页、分批的表重复的表头）：照旧按当前的各列读——换过的名称列
                # （_unit_column）、用第一行的序号等列（_inherit）都不变。先不读的时候中间隔着别的
                # 表的表头，当新表头重新认各列（agy 审阅 12/09 第十七轮：原来接着用前一张表的列；
                # 第十八、十九轮：残行、序号列上是数字的照样不算，只有一格有字的还要下面几行支撑）
                header_row = number
                found = False
                continue
            if name_index is None:
                if _sequence_header(current) or (
                    _foreign_header(current)
                    and not stopped
                    and not (indices is not None and _data_row(cells, indices))
                    and not (
                        indices is not None
                        and below
                        and _header_second_row(headers or [], current, indices)
                        and _name_spans(headers or [], current, indices[0])
                    )
                ):
                    # 别的表的表头：后面先不读，不能接着用前面的表头读
                    stopped = True
                    stop_sequence = _sequence_column(current)
                    stop_row = number
                    stop_columns = _columns(current, 0)
            elif not _sequence_header(current):
                following = rows[number + 1 : number + 1 + _SUPPORT_ROWS * 4]
                # 第一行名称列是"项目及承担单位"这种合在一起的表头、紧跟着的这一行在它合并的格下面
                # 分出"承担单位"一列的，按这一列当新表头（这一行只有这一格有字的也是，不当残行、
                # 分节行）
                unit = (
                    _unit_column(headers or [], current, indices[0])
                    if indices is not None and below
                    else None
                )
                if (
                    unit is None
                    and _fragment(cells)
                    and not (
                        after_stop
                        or (
                            indices is None
                            and not stopped
                            and _supported(following, _columns(current, name_index))
                        )
                    )
                ):
                    name_index = None
                elif stopped:
                    # 先不读的地方：那张表的数据行不算；下面几行在它的名称列上有机构名称的才当新
                    # 表头。两行的表头按用了第一行的列以后看（靠信用代码才算机构的也认得出）。和当前
                    # 表头一模一样、两格以上有字的（分页或中间插着个人名单的同一张表）不用看下面
                    # 几行；只有一格有字的（"参赛企业"）照样要看（agy 审阅 12/09 第十八、十九轮）
                    columns = _restart_columns(current, name_index, first)
                    if _numbered(cells, stop_sequence) or (
                        not (same and sum(map(bool, current)) > 1)
                        and not _supported(following, columns)
                    ):
                        name_index = None
                elif indices is not None:
                    if unit is not None:
                        name_index = unit
                    if (
                        _data_row(cells, indices)
                        or (unit is None and _section_row(current, indices, following))
                        # 两行表头的第二行；不带"序号"的第一行可能是"参赛企业"这种标题行，下面几行在
                        # 原来的名称列上还有机构名称才算（agy 审阅 12/09 第十九轮）
                        or (
                            unit is None
                            and below
                            and _header_second_row(headers or [], current, indices)
                            and (_sequence_header(headers or []) or _supported(following, indices))
                        )
                    ):
                        name_index = None
                    elif name_index != indices[0] and not _supported(
                        following, _restart_columns(current, name_index, first)
                    ):
                        # 不当新表头。这张表里已经读出企业的照旧往下读；还没读出的、原来的名称列上
                        # 有字的分不清是新表的表头还是数据行，原来的名称列上是表头字的就是另一张表，
                        # 后面先不读
                        if _name(cells, indices) and (
                            not found or _header_word(current[indices[0]])
                        ):
                            stopped = True
                            stop_sequence = indices[3]
                        name_index = None
        if name_index is not None:
            indices = _restart_columns(current, name_index, first)
            headers = current
            header_row = number
            found = stopped = False
            continue
        if indices is None or headers is None or stopped:
            continue
        name_i, code_i, region_i, sequence_i = indices
        if name_i >= len(cells):
            continue
        if second and _combined_unit(headers[name_i]) is not None:
            # "项目及承担单位"这种合在一起的表头下面没分出"承担单位"一列（只有一行表头，或第二行只
            # 写着"名称""单位"）：分不清这一列写的是项目还是单位，不读
            continue
        raw_name = cells[name_i].strip()
        code = (
            normalize_credit_code(cells[code_i])
            if code_i is not None and code_i < len(cells)
            else None
        )
        if not valid_org_name(raw_name, code):
            continue
        if second and not _org_name(raw_name, code):
            continue
        found = True
        sequence = cells[sequence_i] if sequence_i is not None and sequence_i < len(cells) else ""
        sequence = sequence if re.fullmatch(r"\d{1,8}", sequence) else None
        region = cells[region_i].strip() if region_i is not None and region_i < len(cells) else ""
        region = (
            region
            if _REGION.fullmatch(region)
            and all(
                part.endswith(_REGION_SUFFIX) or part in _REGION_EXACT for part in region.split("/")
            )
            else None
        )
        output.append(
            ParsedEntry(
                name=raw_name,
                normalized_name=normalize_name(raw_name),
                credit_code=code,
                sequence=sequence,
                region=region,
            )
        )
    return output


def _unique(entries: list[ParsedEntry]) -> list[ParsedEntry]:
    seen: set[tuple[str, str | None]] = set()
    result: list[ParsedEntry] = []
    for entry in entries:
        key = (entry.normalized_name, entry.sequence)
        if key not in seen:
            seen.add(key)
            result.append(entry)
    return result


def parse_html_tables(
    text: str, pick_name_column: NameColumnPicker | None = None
) -> list[ParsedEntry]:
    root = html.fromstring(text)
    entries: list[ParsedEntry] = []
    budget = _TableBudget()
    tables = root.xpath("//table[not(ancestor::table)]")
    for table in tables:
        rows = (
            [cell.text_content() for cell in tr.xpath("./th|./td")] for tr in table.xpath(".//tr")
        )
        entries.extend(parse_table_rows(rows, pick_name_column, _budget=budget))
    if entries:
        return _unique(entries)
    budget.tables = _expanded_tables(tables, budget.tables)
    return _unique(_second_pass(budget))


def _expanded_tables(
    tables: list[html.HtmlElement], read: list[tuple[list[list[object]], frozenset[int]]]
) -> list[tuple[list[list[object]], frozenset[int]]]:
    """第二遍读网页用的表：合并的格展开了（_expanded_rows），和 xlsx、PDF 读出来的一样，各列才对得
    上表头——不展开时，表头跨两行的第二行、跨几行的"地市"格下面那几行整行往前挪，会把右边一列的
    合作单位记成上榜。原来的读法照旧用没展开的行，原来读得出的一字不差。展开以后整份文件的格数
    超了预算的（很多行都补得很宽），整份都用原来读的。"""
    pairs = list(zip(tables, read, strict=True))
    budget = _TableBudget()
    try:
        return [(budget.read(_expanded_rows(table)), starts) for table, (_, starts) in pairs]
    except ValueError:
        return read


def _expanded_rows(table: html.HtmlElement) -> Iterator[list[str]]:
    """网页表格的各行（和 _main_entries 读的行一样多、先后一样），合并的格展开，和浏览器里看到的
    一样：
    - 跨几列（colspan）的格右边补空格，跨几行（rowspan）的格在下面几行的同一列补空格；跨行的格只跨
      到这一组（thead、tbody、tfoot）的最后，rowspan="0" 跨到这一组的最后；
    - 不显示的格（style 里写了 display:none，有的网页把合并掉的格这样留着）不占列；
    - 表里套着表的（正文排在排版用的表里），各张表各自展开；
    - 一行最多展开到 _MAX_COLUMNS 列，再往右的不要（跨很多列的格才撑得这么宽）。"""
    # 每张表（套着的也算）：这一组（行的上一级）和"列号 → 上面跨行的格还要往下占几行"
    spans: dict[html.HtmlElement, tuple[html.HtmlElement | None, dict[int, int]]] = {}
    for tr in table.xpath(".//tr"):
        owner = next(tr.iterancestors("table"))
        group, below = spans.get(owner, (None, {}))
        if tr.getparent() is not group:
            group, below = tr.getparent(), {}
            spans[owner] = (group, below)
        row: list[str] = []
        for cell in tr.xpath("./th|./td"):
            if _HIDDEN.search(cell.get("style") or ""):
                continue
            _pad(row, below, len(row))
            down = _span(cell.get("rowspan")) or _MAX_ROWS
            for k in range(_span(cell.get("colspan")) or 1):
                if len(row) >= _MAX_COLUMNS:
                    break
                # 跨到了上面跨行的格占着的列（乱写的表，两格叠在一起）：那一格这一行也算占过了，
                # 这一列再往下占几行按两格里长的算
                rest = max(down, below.pop(len(row), 0)) - 1
                if rest:
                    below[len(row)] = rest
                row.append("" if k else cell.text_content())
        _pad(row, below, max(below, default=-1) + 1)
        yield row


_HIDDEN = re.compile(r"display\s*:\s*none", re.IGNORECASE)


def _pad(row: list[str], below: dict[int, int], end: int) -> None:
    """row 后面补空格：补到 end 列，再接着补上面跨行的格占着的列（补一格，那个格就少占一行）。"""
    while len(row) < end or len(row) in below:
        left = below.pop(len(row), 0)
        if left > 1:
            below[len(row)] = left - 1
        row.append("")


_SPAN = re.compile(r"\s*([0-9]{1,6})")


def _span(value: str | None) -> int:
    """合并的格跨几行、几列（rowspan、colspan）：和浏览器一样取开头的数字（"2abc"按 2）；没写、不是
    数字的按 1。0 由调用的地方处理。"""
    match = _SPAN.match(value or "")
    return int(match.group(1)) if match else 1


def _check_zip(data: bytes) -> None:
    """DOCX、XLSX 交给 python-docx、openpyxl 之前按实际解出的大小检查（不信 zip 目录里写的，
    见 zip_limits）。压缩方式不支持、超过上限记"暂不支持"（文件不会变，和别的超预算一样不再重试；
    超上限以前记"解析失败：ValueError"，每 6 小时白读一遍）；解出的和目录不符、数据坏了按坏文件
    （和以前读取库报 CRC 错时一样记 BadZipFile，过后重试）。"""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        try:
            zip_limits.check(archive, max_bytes=_MAX_ZIP_UNCOMPRESSED, max_members=_MAX_ZIP_MEMBERS)
        except zip_limits.ZipLimitError as exc:
            if exc.kind == "method":
                what = "加密的文件" if exc.detail == "加密" else f"此压缩方式（{exc.detail}）"
                raise ValueError(f"暂不支持{what}") from exc
            if exc.kind == "broken":
                raise zipfile.BadZipFile(str(exc)) from exc
            over = (
                f"内部文件超过 {_MAX_ZIP_MEMBERS} 个"
                if exc.kind == "members"
                else f"解压后超过 {_MAX_ZIP_UNCOMPRESSED >> 20}MB"
            )
            raise ValueError(f"暂不支持超过安全解析预算的文件（{over}）") from exc


def _docx_entries(
    data: bytes, pick_name_column: NameColumnPicker | None, budget: _TableBudget
) -> list[ParsedEntry]:
    _check_zip(data)
    document = DocxDocument(io.BytesIO(data))
    entries: list[ParsedEntry] = []
    for table in document.tables:
        # python-docx 的 row.cells 会按 gridSpan 展开引用；先检查原始 XML，
        # 避免一格声明超大横向合并就在预算生效前制造巨型 tuple。
        for row in table.rows:
            spans = [cell.grid_span for cell in row._tr.tc_lst]
            if any(span < 1 for span in spans) or sum(spans) > _MAX_COLUMNS:
                raise ValueError("暂不支持超过安全解析预算的表格（合并列过多）")
        entries.extend(
            parse_table_rows(
                ([cell.text for cell in row.cells] for row in table.rows),
                pick_name_column,
                _budget=budget,
            )
        )
    if not entries:
        # 整份文件按原来的读法一条也没读出：第二遍用合并的格只在最左上一格有字的各行
        # （_docx_rows），格数和原来一样，另算预算
        fresh = _TableBudget()
        budget.tables = [
            (fresh.read(_docx_rows(table)), starts)
            for table, (_, starts) in zip(document.tables, budget.tables, strict=True)
        ]
    return entries


def _docx_rows(table: DocxTable) -> Iterator[list[str]]:
    """第二遍读 Word 用的各行：和第一遍用的 row.cells 一格一格对应，合并的格只有最左上一格有字、
    别的是空格子，和 xlsx、PDF、展开的网页一样。row.cells 给合并进去的每一格都是那几个字：两行表头
    里上下合并的"序号""承担单位"在第二行又出现一遍，会当成另一张表自己的表头；跨两列的"参赛企业"
    看着像两格有字（agy 审阅 12/09 第十八到二十轮；按字猜会把 xlsx 里真的另一张表的"序号"也清掉）。
    上下合并的下面几格里文件中另外写着的字（Word 不显示）也不读。格数和 row.cells 一样、字只少不多，
    第一遍没超预算这里也不会超。"""
    for row in table.rows:
        texts: list[str] = []
        previous = None
        for cell in row.cells:
            # row.cells 里同一格接连出现是横着合并的，格在上面的行里是竖着合并的
            first = cell._tc is not previous and cell._tc.getparent() is row._tr
            texts.append(cell.text if first else "")
            previous = cell._tc
        yield texts


_META_CHARSET = re.compile(rb"charset\s*=\s*[\"']?\s*([A-Za-z0-9_-]+)", re.I)


def _decode_html(data: bytes) -> str:
    """存成 .doc 的网页：按 meta 声明的编码解码（政府网站常见 GBK/GB2312）；
    没声明就先试 UTF-8，再按 GB18030。"""
    match = _META_CHARSET.search(data[:4096])
    if match:
        name = match.group(1).decode("ascii").lower()
        if name in {"gbk", "gb2312", "gb18030", "x-gbk"}:
            return data.decode("gb18030", "replace")
        try:
            return data.decode(name, "replace")
        except LookupError:
            pass
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("gb18030", "replace")


def _word97_entries(
    data: bytes, pick_name_column: NameColumnPicker | None, budget: _TableBudget
) -> list[ParsedEntry]:
    """.doc / .wps：按文件内容判断。实际是 DOCX（改了扩展名）就按 DOCX 读，是网页就读网页表格，
    RTF 不支持；Word 97 二进制按 doc97 还原表格（10/16 起）。"""
    head = data[:512].lstrip().lower()
    if data.startswith(b"PK"):
        return _docx_entries(data, pick_name_column, budget)
    if head.startswith(b"{\\rtf"):
        raise ValueError("暂不支持 RTF 格式")
    if head.startswith((b"<!doctype html", b"<html")):
        return parse_html_tables(_decode_html(data), pick_name_column)
    if not doc97.is_ole(data):
        # 带括号说明：和以前代码记的原话区分开，补解析一次以后不再重试（service.LEGACY_UNSUPPORTED）
        raise ValueError("暂不支持旧版或专有格式（不是 Word 97 文档）")
    entries: list[ParsedEntry] = []
    for rows in doc97.doc_tables(doc97.doc_text(data)):
        entries.extend(parse_table_rows(rows, pick_name_column, _budget=budget))
    return entries


def _sheet_entries(
    data: bytes, extension: str, pick_name_column: NameColumnPicker | None, budget: _TableBudget
) -> list[ParsedEntry]:
    """.xlsx、.xls、.et 按文件内容读：zip 包按 .xlsx 读（openpyxl），OLE 复合文档按 Excel 97
    二进制读（xlrd；金山 WPS 表格的 .et 也是这种，12/08 起读）。扩展名和内容对不上的（.xls 其实是
    .xlsx，或反过来）照内容读。都不是的：.et 记"暂不支持"（不再重试），.xlsx、.xls 和以前一样交给
    扩展名对应的读法报错。"""
    if data.startswith(b"PK"):
        return _xlsx_entries(data, pick_name_column, budget)
    if doc97.is_ole(data):
        return _xls_entries(data, extension, pick_name_column, budget)
    if extension == "et":
        # 带括号说明：和以前记的原话（service.LEGACY_UNSUPPORTED）区分开，补读一次以后不再重试
        raise ValueError("暂不支持旧版或专有格式（不是 Excel 表格）")
    if extension == "xlsx":
        return _xlsx_entries(data, pick_name_column, budget)
    return _xls_entries(data, extension, pick_name_column, budget)


def _xlsx_entries(
    data: bytes, pick_name_column: NameColumnPicker | None, budget: _TableBudget
) -> list[ParsedEntry]:
    _check_zip(data)
    entries: list[ParsedEntry] = []
    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        for sheet in workbook.worksheets:
            # dimension 可缺失或不准确。重置后缺失行为空，不按声明宽度补齐矩阵，
            # 也不因过小声明漏掉真实数据；实际行、列仍由共享预算拒绝（去掉空白格以后算，
            # 见 _TableBudget.read）。
            sheet.reset_dimensions()
            entries.extend(
                parse_table_rows(
                    sheet.iter_rows(values_only=True),
                    pick_name_column,
                    _budget=budget,
                    _trim=True,
                )
            )
    finally:
        workbook.close()
    return entries


def _xls_entries(
    data: bytes, extension: str, pick_name_column: NameColumnPicker | None, budget: _TableBudget
) -> list[ParsedEntry]:
    try:
        workbook = xlrd.open_workbook(file_contents=data, on_demand=True, ragged_rows=True)
    except xlrd.XLRDError as exc:
        if extension == "et" and doc97.is_ole(data):
            # OLE 文件里没有 Excel 97 的工作簿（更早的 WPS 表格格式等）：文件不会变，不再重试
            raise ValueError("暂不支持旧版或专有格式（不是 Excel 97 表格）") from exc
        raise
    entries: list[ParsedEntry] = []
    try:
        # sheets() 会同时加载全部工作表；ragged_rows 防止稀疏短行补齐到最宽列。
        for index in range(workbook.nsheets):
            sheet = workbook.sheet_by_index(index)
            try:
                if sheet.ncols > _MAX_COLUMNS or sheet.nrows > _MAX_ROWS:
                    raise ValueError("暂不支持超过安全解析预算的表格（声明行列过多）")
                entries.extend(
                    parse_table_rows(
                        (sheet.row_values(i) for i in range(sheet.nrows)),
                        pick_name_column,
                        _budget=budget,
                    )
                )
            finally:
                workbook.unload_sheet(index)
    finally:
        workbook.release_resources()
    return entries


def _read_pdf(data: bytes) -> dict:
    """在限内存、限时的子进程里读 PDF 的表格（pdf_sandbox）：前 MAX_PDF_PAGES 页的表格、有没有字。
    解压后太大、压缩方式不支持、超时、超内存、读出的太多，记"暂不支持这份 PDF（原因）"，不再重试；
    打不开、读的时候出错的照旧按出错记（解析失败：异常类名，过 6 小时再试），和当时的环境有关的
    （容器忙、内存不够被系统停掉、子进程崩了等）也一样过 6 小时再试。"""
    try:
        return pdf_sandbox.read(
            "list",
            data,
            seconds=PDF_SECONDS,
            pages=MAX_PDF_PAGES,
            rows=_MAX_ROWS,
            cells=_MAX_CELLS,
            columns=_MAX_COLUMNS,
            chars=_MAX_TEXT_CHARS,
        )
    except pdf_sandbox.Failed as exc:
        if exc.kind in ("open", "error") or exc.retry:
            raise
        raise ValueError(f"暂不支持这份 PDF（{exc.detail}）") from exc


def parse_attachment(data: bytes, extension: str) -> list[ParsedEntry]:
    """支持可读取表格的 PDF/XLSX/XLS/ET/DOCX/DOC/WPS（Word 97 二进制）；OFD 和扫描件留失败原因。"""
    return parse_attachment_result(data, extension).entries


def parse_attachment_result(
    data: bytes, extension: str, pick_name_column: NameColumnPicker | None = None
) -> AttachmentParse:
    """返回条目及 PDF 截断原因，供每份附件的解析记录保存。"""
    extension = extension.lower().lstrip(".")
    entries: list[ParsedEntry] = []
    failure_reason = None
    budget = _TableBudget()
    if extension == "pdf":
        if not data.startswith(b"%PDF-"):
            raise ValueError("不是 PDF 文件")
        found = _read_pdf(data)
        rows: list[list[object]] = []
        starts: set[int] = set()
        page_count = found["pages"]
        if page_count > MAX_PDF_PAGES:
            failure_reason = f"PDF 共{page_count}页，仅解析前{MAX_PDF_PAGES}页"
        for table in found["tables"]:
            starts.add(len(rows))
            rows.extend(budget.read(table))
        if not found["has_text"]:
            reason = f"；{failure_reason}" if failure_reason else ""
            raise ValueError(f"暂不支持扫描件{reason}")
        entries.extend(_main_entries(rows, pick_name_column, budget, frozenset(starts)))
    elif extension in {"xlsx", "xls", "et"}:
        entries.extend(_sheet_entries(data, extension, pick_name_column, budget))
    elif extension == "docx":
        # 存成 .docx 的 Word 97 二进制（12/08 线上有）按 .doc 读
        reader = _word97_entries if doc97.is_ole(data) else _docx_entries
        entries.extend(reader(data, pick_name_column, budget))
    elif extension in {"doc", "wps"}:
        entries.extend(_word97_entries(data, pick_name_column, budget))
    elif extension == "ofd":
        raise ValueError("暂不支持旧版或专有格式")
    else:
        raise ValueError("暂不支持此附件格式")
    return AttachmentParse(_unique(entries or _second_pass(budget)), failure_reason)
