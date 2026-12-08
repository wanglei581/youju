"""12/08 线上读不出的名单：第二遍表头、.et 表格、WPS 表格的空白格、按内容认表格和 Word 97、
下载太快被挡、按现在的规则重读一次。只用合成文件和仓库里原有的样例文件。"""

import zipfile
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from pathlib import Path

import pytest
from openpyxl import Workbook
from openpyxl.styles import Font

from tests.timing import fastest
from youju.crawler.fetcher import FetchResult, PoliteFetcher
from youju.lists import parser
from youju.lists import service as list_service
from youju.lists.parser import parse_attachment, parse_attachment_result, parse_table_rows
from youju.lists.service import (
    LEGACY_NO_TABLE,
    LEGACY_PROTECTED,
    LEGACY_UNSUPPORTED,
    NO_TABLE,
    PROTECTED,
    THROTTLED_REASON,
    _rereadable,
    _should_attempt,
    parse_lists,
)
from youju.models import (
    Document,
    DocumentAttachment,
    DocumentDetail,
    ListEntry,
    ListParse,
    Source,
)

FIXTURES = Path(__file__).parent / "fixtures" / "lists"


def _names(rows) -> list[str]:
    return [entry.name for entry in parse_table_rows(rows)]


def test_second_pass_headers_only_when_main_headers_find_nothing() -> None:
    rows = [["序号", "项目名称", "承担单位"], ["1", "示例攻关项目", "示例智能科技有限公司"]]
    assert _names(rows) == ["示例智能科技有限公司"]
    # 表头里括号说明照旧去掉（"牵头（建设）单位"）
    assert _names([["牵头（建设）单位"], ["示例研究院"], ["示例材料有限公司"]]) == [
        "示例研究院",
        "示例材料有限公司",
    ]
    # 原有表头读得出的照旧（先按原来的读），不改用第二遍的列
    both = [["企业名称", "建设单位"], ["示例甲科技有限公司", "示例乙建设有限公司"]]
    assert _names(both) == ["示例甲科技有限公司"]
    # 人员列不认；推荐单位、主管部门不收；第二遍的整格表头别的列名里带着也不算
    assert _names([["依托单位联系人"], ["示例科技有限公司"]]) == []
    assert _names([["推荐单位"], ["示例科技有限公司"]]) == []
    assert _names([["开户银行名称"], ["示例农村商业银行"]]) == []
    assert _names([["序号", "银行名称"], ["1", "示例农村商业银行"]]) == ["示例农村商业银行"]
    # 名称照样要过机构名称规则
    assert _names([["承担单位"], ["张三"], ["示例市某某局"]]) == []


def _sheets(*tables: list[list[object]]) -> bytes:
    workbook = Workbook()
    workbook.remove(workbook.active)
    for index, rows in enumerate(tables):
        sheet = workbook.create_sheet(f"表{index + 1}")
        for row in rows:
            sheet.append(row)
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def test_second_pass_only_when_the_whole_file_finds_nothing() -> None:
    """第二遍按整份文件算：原来的读法读出了一家（哪怕只在其中一张表里），别的表就不再按第二遍的
    表头找，原来读得出的文件结果不变（独立审阅 12/08：专家名单里的机构、另一类名单的申请单位
    不能记成上榜）。整份一条也没读出时，每张表都按第二遍找。"""
    main_sheet = [["企业名称"], ["示例甲科技有限公司"]]
    other_sheet = [["项目名称", "申请单位"], ["示例项目", "示例乙材料有限公司"]]
    assert [e.name for e in parse_attachment(_sheets(main_sheet, other_sheet), "xlsx")] == [
        "示例甲科技有限公司"
    ]
    nothing = [["备注"], ["示例说明"]]
    assert [e.name for e in parse_attachment(_sheets(nothing, other_sheet), "xlsx")] == [
        "示例乙材料有限公司"
    ]
    two_tables = (
        "<table><tr><td>企业名称</td></tr><tr><td>示例甲科技有限公司</td></tr></table>"
        "<table><tr><td>申请单位</td></tr><tr><td>示例乙材料有限公司</td></tr></table>"
    )
    assert [e.name for e in parser.parse_html_tables(two_tables)] == ["示例甲科技有限公司"]
    # 配了 AI 时 AI 认出的也算原来的读法：读出了就不用第二遍
    picked = [
        ["单位", "承担单位"],
        ["示例丙科技有限公司", "示例丁科技有限公司"],
        ["示例戊科技有限公司", "示例己科技有限公司"],
    ]
    assert [e.name for e in parse_table_rows(picked, lambda headers, rows: 0)] == [
        "示例丙科技有限公司",
        "示例戊科技有限公司",
    ]
    assert _names(picked) == ["示例丁科技有限公司", "示例己科技有限公司"]


def test_second_pass_headers_are_stricter() -> None:
    """第二遍的词也常出现在数据格里（agy 审阅 12/08），认表头比原来的严。"""
    # 类别一列写着"参赛企业"：第一行数据在原来的名称列上是机构名称，不当新表头；读出第一家以后
    # 表头定下来，名称空着的行也不当新表头
    categories = [
        ["序号", "承担单位", "类别"],
        ["1", "示例研究院", "参赛企业"],
        ["2", "示例大学", "高校"],
        ["3", "示例材料有限公司", "参赛企业"],
        ["4", "", "参赛企业"],
        ["5", "示例电子有限公司", "企业"],
    ]
    assert _names(categories) == ["示例研究院", "示例大学", "示例材料有限公司", "示例电子有限公司"]
    # 名称是空的数据行，备注里带"建设单位"的长句：不算表头
    note = [
        ["序号", "承担单位", "备注"],
        ["1", "", "该项目由示例公司牵头，建设单位另行确定"],
        ["2", "示例科技有限公司", ""],
    ]
    assert _names(note) == ["示例科技有限公司"]
    # 多页表格每页重复的表头不记成企业（"参赛企业"本身过得了机构名称规则）
    pages = [
        ["序号", "参赛企业"],
        ["1", "示例科技有限公司"],
        ["序号", "参赛企业"],
        ["2", "示例材料有限公司"],
    ]
    assert _names(pages) == ["示例科技有限公司", "示例材料有限公司"]
    # 没有表头、只是类别一列写着"保险机构""银行机构"这类泛称的："保险机构"不是第二遍的表头字
    # （类别列常写着它），不把类别列当名称列、不收这些泛称（独立审阅 12/08 第五轮）；写着"参赛
    # 企业"（是表头字）的也不收
    assert (
        _names(
            [
                ["1", "示例保险股份有限公司", "保险机构"],
                ["2", "示例银行股份有限公司", "银行机构"],
                ["3", "示例信托有限公司", "金融机构"],
            ]
        )
        == []
    )
    assert (
        _names([["1", "示例甲科技有限公司", "参赛企业"], ["2", "示例乙材料有限公司", "参赛企业"]])
        == []
    )
    # 第一行数据是人名、类别写着"保险机构"：它不是第二遍的表头字，这一行不当拿不准的新表头停读
    insurer_row = [
        ["承担单位", "类别"],
        ["示例人员", "保险机构"],
        ["示例甲研究院", "高校"],
        ["示例乙有限公司", "企业"],
    ]
    assert _names(insurer_row) == ["示例甲研究院", "示例乙有限公司"]
    # 单写"机构"的不认（网页排版表格的导航里常有）
    assert _names([["首页", "机构", "新闻"], ["", "示例科技有限公司", ""]]) == []
    # 没有序号列的表：读出企业以后，名称空着、类别写着"参赛企业"的行也不当新表头（不带"序号"格）
    no_sequence = [
        ["承担单位", "类别"],
        ["示例研究院", "高校"],
        ["", "参赛企业"],
        ["示例大学", "高校"],
    ]
    assert _names(no_sequence) == ["示例研究院", "示例大学"]


def test_second_pass_header_must_end_with_the_words() -> None:
    """第二遍的表头格要以第二遍的词（或词加"名称""全称"）结尾："申报主体类别""参赛企业组别"是类别
    列，排在名称列前面也不当名称列（agy 审阅 12/08 第三轮）。括号里的说明、末尾的"*"不算。"""
    rows = [["序号", "申报主体类别", "申报主体"], ["1", "企业", "示例科技有限公司"]]
    assert _names(rows) == ["示例科技有限公司"]
    rows = [["序号", "参赛企业组别", "参赛企业"], ["1", "成长组", "示例材料有限公司"]]
    assert _names(rows) == ["示例材料有限公司"]
    assert _names([["项目承担单位*"], ["示例研究院"]]) == ["示例研究院"]
    assert _names([["申报主体名称（盖章）"], ["示例电子有限公司"]]) == ["示例电子有限公司"]
    # 用"/"写了几种的、"名单"结尾的（12/08 线上名单里的写法）
    rows = [["序号", "项目名称", "参赛企业/团队名称"], ["1", "示例项目", "示例智能科技有限公司"]]
    assert _names(rows) == ["示例智能科技有限公司"]
    rows = [["序号", "项目名称", "参赛单位/团队"], ["1", "示例项目", "示例材料有限公司"]]
    assert _names(rows) == ["示例材料有限公司"]
    assert _names([["序号", "建设单位名单"], ["1", "示例研究院"]]) == ["示例研究院"]
    # 只有一格（或合并成一格）的"……单位名单"是表格的标题，下面的列不一定是这些单位（agy 第四轮）
    titled = [["2026年建设单位名单"], ["所在单位", "姓名"], ["示例大学", "示例人员"]]
    assert _names(titled) == []
    merged = [["2026年建设单位名单"] * 2, ["所在单位", "姓名"], ["示例大学", "示例人员"]]
    assert _names(merged) == []
    assert _names([["序号", "申报主体类别/组别", "申报主体"], ["1", "企业", "示例研究院"]]) == [
        "示例研究院"
    ]


def test_second_pass_data_rows_are_not_headers() -> None:
    """已经认了表头时，序号列上是数字、或者名称列上是机构名称（有信用代码的按代码算，和抽名称时
    一样）的是数据行，不当新表头——哪怕还没读出一家（agy 审阅 12/08 第三轮）。"""
    rows = [["序号", "承担单位", "类别"], ["1", "", "参赛企业"], ["2", "示例研究院", "高校"]]
    assert _names(rows) == ["示例研究院"]
    # 第一行的承担单位不是机构名称（政府部门）、类别写着"建设单位"：序号是数字，还是数据行，不当
    # 拿不准的新表头停读
    first_row = [
        ["序号", "承担单位", "类别"],
        ["1", "示例市某某局", "建设单位"],
        ["2", "示例甲研究院", "高校"],
        ["3", "示例乙有限公司", "企业"],
    ]
    assert _names(first_row) == ["示例甲研究院", "示例乙有限公司"]
    with_code = [
        ["承担单位", "统一社会信用代码", "类别"],
        ["示例甲方经营部", "91330ABCDEFGHJKLMD", "参赛企业"],
        ["示例研究院", "", "高校"],
    ]
    assert _names(with_code) == ["示例甲方经营部", "示例研究院"]


def test_second_pass_new_table_header(monkeypatch) -> None:
    """读出企业以后又换了表头：PDF 各页的表连在一起读，后面一张表第一行是新表头的（不带"序号"
    也算）按新表头读，没有表头的续页接着用前面的表头；同一张表里另起的小表，带"序号"格的表头行
    算新表头（agy 审阅 12/08 第三轮）。"""
    tables = [
        [["序号", "项目名称", "承担单位"], ["1", "示例攻关项目", "示例甲科技有限公司"]],
        [["类别", "依托单位", "推荐单位"], ["平台", "示例乙研究院", "示例市某某局"]],
        [["基地", "示例丙材料有限公司", "示例市某某局"]],
        # 新的一页先是标题行、再是表头（agy 第四轮）
        [["示例平台名单（第二批）"], ["申报主体", "所在地"], ["示例丁研究院", "示例市"]],
    ]
    monkeypatch.setattr(
        parser, "_read_pdf", lambda data: {"pages": 2, "tables": tables, "has_text": True}
    )
    assert [e.name for e in parse_attachment(b"%PDF-1.7 sample", "pdf")] == [
        "示例甲科技有限公司",
        "示例乙研究院",
        "示例丙材料有限公司",
        "示例丁研究院",
    ]
    sub_tables = [
        ["序号", "项目名称", "承担单位"],
        ["1", "示例攻关项目", "示例甲科技有限公司"],
        ["序号", "依托单位", "推荐单位"],
        ["1", "示例乙研究院", "示例市某某局"],
    ]
    assert _names(sub_tables) == ["示例甲科技有限公司", "示例乙研究院"]
    # 新表头在原来的名称列上恰好是"参赛企业"这种过得了机构名称规则的表头字：照样是新表头，不当
    # 数据行（agy 第四轮）
    insurers = [
        ["序号", "项目", "承担单位"],
        ["1", "示例项目", "示例甲研究院"],
        ["序号", "依托单位", "参赛企业"],
        ["1", "示例乙研究院", "示例财产保险有限公司"],
    ]
    assert _names(insurers) == ["示例甲研究院", "示例乙研究院"]
    with_code = [
        ["项目", "参赛企业"],
        ["示例项目", "示例甲科技有限公司"],
        ["序号", "参赛企业", "统一社会信用代码", "所在地"],
        ["1", "示例乙经营部", "91330ABCDEFGHJKLMD", "示例市"],
    ]
    found = parse_table_rows(with_code)
    assert [(e.name, e.credit_code, e.region) for e in found] == [
        ("示例甲科技有限公司", None, None),
        ("示例乙经营部", "91330ABCDEFGHJKLMD", "示例市"),
    ]
    # 同一张表里另起的表头（不带"序号"）、下面几行在它的名称列上有机构名称的，按新表头读：读的是
    # 承担单位，不会接着按原来的列把平台名记成上榜（独立审阅 12/08；第五轮起看下面几行）
    sections = [
        ["项目名称", "承担单位"],
        ["示例项目", "示例甲科技有限公司"],
        ["承担单位", "平台名称"],
        ["示例乙研究院", "示例产业创新中心"],
        ["序号", "承担单位"],
        ["1", "示例丙材料有限公司"],
    ]
    assert _names(sections) == ["示例甲科技有限公司", "示例乙研究院", "示例丙材料有限公司"]


def test_second_pass_repeated_header_and_page_fragments(monkeypatch) -> None:
    """和当前表头一模一样的行（分批的表每段重复的表头，不带"序号"）照旧按它读；PDF 续页开头只剩
    "参赛企业"这种类别字的一行（只有一格有字、前面空着：上一页没完的一行）不当新表头；带"序号"
    格的行总是表头，哪怕原来的名称列上恰好是过得了机构名称规则的"推荐机构"（agy 审阅 12/08
    第五轮）。"""
    repeated = [
        ["项目", "承担单位"],
        ["示例项目", "示例甲研究院"],
        ["项目", "承担单位"],
        ["示例项目", "示例乙大学"],
    ]
    assert _names(repeated) == ["示例甲研究院", "示例乙大学"]
    for fragment in (["", "参赛企业"], ["", "", "参赛企业"]):
        tables = [
            [["承担单位", "类别"], ["示例甲研究院", "高校"]],
            [fragment, ["示例乙大学", "高校"]],
        ]
        monkeypatch.setattr(
            parser,
            "_read_pdf",
            lambda data, tables=tables: {"pages": 2, "tables": tables, "has_text": True},
        )
        assert [e.name for e in parse_attachment(b"%PDF-1.7 sample", "pdf")] == [
            "示例甲研究院",
            "示例乙大学",
        ]
    # 续页开头没完的一行在"序号"列上写着别的字：下面几行序号列上的数字不算（名称列上得有机构
    # 名称），照旧接着用前面的表头读（agy 第六轮）
    tables = [
        [["序号", "承担单位", "类别"], ["1", "示例甲研究院", "高校"]],
        [["原序号2", "", "参赛企业"], ["3", "示例乙大学", "高校"], ["4", "示例丙有限公司", "高校"]],
    ]
    monkeypatch.setattr(
        parser, "_read_pdf", lambda data: {"pages": 2, "tables": tables, "has_text": True}
    )
    assert [e.name for e in parse_attachment(b"%PDF-1.7 sample", "pdf")] == [
        "示例甲研究院",
        "示例乙大学",
        "示例丙有限公司",
    ]
    sub_header = [
        ["序号", "项目", "承担单位"],
        ["1", "示例项目", "示例甲研究院"],
        ["序号", "依托单位", "推荐机构"],
        ["1", "示例乙大学", "示例丙研究院"],
    ]
    assert _names(sub_header) == ["示例甲研究院", "示例乙大学"]
    # 读出企业以后，像表头的行下面几行在它的名称列上没有机构名称：是类别一列恰好写着第二遍词的
    # 数据行，照旧往下读（agy 第五轮建议、合规审阅第五轮）
    ambiguous = [
        ["承担单位", "类别"],
        ["示例甲研究院", "高校"],
        ["示例市某某局", "参赛企业"],
        ["示例乙大学", "高校"],
    ]
    assert _names(ambiguous) == ["示例甲研究院", "示例乙大学"]


def test_second_pass_looks_only_a_few_rows_ahead(monkeypatch) -> None:
    """像表头的行只往下看几行（_SUPPORT_ROWS），不把后面整张表复制一遍：十万行这样的行不能越读
    越慢（agy 审阅 12/08 第六轮）。"""
    seen: list[int] = []
    real = parser._supported

    def spy(following, indices):
        seen.append(len(following))
        return real(following, indices)

    monkeypatch.setattr(parser, "_supported", spy)
    rows = [["承担单位", "类别"], ["示例甲研究院", "高校"], *([["示例人员", "参赛企业"]] * 200)]
    assert _names(rows) == ["示例甲研究院"]
    assert len(seen) == 200
    assert max(seen) <= parser._SUPPORT_ROWS * 4
    # 看下面 3 行有字的：牵头的政府部门下面第 3 行才是企业的照样当表头，第 4 行才是的不当（独立
    # 审阅 12/08 第八轮补的例子）
    people = [
        ["序号", "姓名", "所在单位"],
        ["1", "示例人员", "示例丙大学"],
        ["承担单位", "项目名称"],
    ]
    offices = [["示例市某某局", "示例项目"], ["示例市某某委员会", "示例项目"]]
    company = [["示例甲科技有限公司", "示例项目"]]
    assert _names([*people, *offices, *company]) == ["示例甲科技有限公司"]
    assert _names([*people, *offices, ["示例市某某办公室", "示例项目"], *company]) == []


def test_second_pass_stops_at_another_tables_header(monkeypatch) -> None:
    """带"序号"格、没有第二遍名称列的行是别的表的表头：PDF 后面一张表的列是"所在单位"（个人名单
    里人的单位）时，不接着用前一张表的名称列读，到下一个拿得准的表头为止（独立审阅 12/08 第四轮：
    一份 PDF 读出的 21 条里 18 条是后两张表的"所在单位"）。"""
    tables = [
        [["序号", "基地名称", "依托单位"], ["1", "示例实训基地", "示例甲职业技术学院"]],
        [["序号", "工作室名称", "所在单位"], ["1", "示例某某工作室", "示例乙电器有限公司"]],
        [["2", "示例某某工作室", "示例丙技师学院"]],
        [["序号", "平台名称", "依托单位"], ["1", "示例平台", "示例丁研究院"]],
    ]
    monkeypatch.setattr(
        parser, "_read_pdf", lambda data: {"pages": 3, "tables": tables, "has_text": True}
    )
    assert [e.name for e in parse_attachment(b"%PDF-1.7 sample", "pdf")] == [
        "示例甲职业技术学院",
        "示例丁研究院",
    ]
    # 同一张表里另起的小表也一样
    sub_tables = [
        ["序号", "基地名称", "依托单位"],
        ["1", "示例实训基地", "示例甲职业技术学院"],
        ["序号", "工作室名称", "所在单位"],
        ["1", "示例某某工作室", "示例乙电器有限公司"],
    ]
    assert _names(sub_tables) == ["示例甲职业技术学院"]
    # 只有整格就是"序号"的才算表头行：备注里写着"原序号3"的数据行照常读
    remarks = [["承担单位", "备注"], ["示例甲研究院", "原序号3"], ["示例乙大学", ""]]
    assert _names(remarks) == ["示例甲研究院", "示例乙大学"]
    # 先不读的地方（别的表里）像表头的行：个人名单的续页开头只剩"参赛企业"一格的、序号列上是
    # 数字的（个人名单的数据行，"所在单位"恰好写着"参赛企业"），都不接着读；第一张表就是个人名单
    # 的也一样（agy 第六轮）
    tables = [
        [["承担单位", "类别"], ["示例甲研究院", "高校"]],
        [["序号", "姓名", "所在单位"], ["1", "示例人员", "示例乙有限公司"]],
        [["", "", "参赛企业"], ["2", "示例人员", "示例丙有限公司"]],
    ]
    monkeypatch.setattr(
        parser, "_read_pdf", lambda data: {"pages": 3, "tables": tables, "has_text": True}
    )
    assert [e.name for e in parse_attachment(b"%PDF-1.7 sample", "pdf")] == ["示例甲研究院"]
    people = [
        ["序号", "姓名", "所在单位"],
        ["1", "示例人员", "参赛企业"],
        ["2", "示例人员", "示例丙有限公司"],
    ]
    assert _names(people) == []
    # 后面拿得准的表头（带"序号"格）、有第二遍名称列的，接着读
    assert _names([*people, ["序号", "依托单位"], ["1", "示例丁研究院"]]) == ["示例丁研究院"]


def test_second_pass_two_row_headers_and_lists_after_other_tables(monkeypatch) -> None:
    """先不读的时候，不带"序号"的表头行下面几行在它的名称列上有机构名称的，当新表头接着读：两行的
    表头（"序号"上下合并、名称列在第二行）、个人名单或文件清单后面接着的名单（agy 审阅 12/08 第七轮、
    两位独立审阅第五轮：只认带"序号"的表头时这些都读不出）。"""
    two_rows = [
        ["序号", "项目信息", None],
        [None, "项目名称", "承担单位"],
        ["1", "示例项目", "示例甲科技有限公司"],
    ]
    assert _names(two_rows) == ["示例甲科技有限公司"]
    workbook = Workbook()
    sheet = workbook.active
    for row in (["序号", "项目信息", None], [None, "项目名称", "承担单位"]):
        sheet.append(row)
    sheet.append([1, "示例项目", "示例甲科技有限公司"])
    sheet.append([2, "示例项目二", "示例乙研究院"])
    sheet.merge_cells("A1:A2")
    sheet.merge_cells("B1:C1")
    output = BytesIO()
    workbook.save(output)
    assert [e.name for e in parse_attachment(output.getvalue(), "xlsx")] == [
        "示例甲科技有限公司",
        "示例乙研究院",
    ]
    after_people = [
        ["序号", "姓名", "所在单位"],
        ["1", "示例人员", "示例丙大学"],
        ["项目", "承担单位"],
        ["示例项目", "示例甲科技有限公司"],
    ]
    assert _names(after_people) == ["示例甲科技有限公司"]
    # 两行的表头第二行只有一格（"项目"下面只分出"承担单位"）：紧跟在让后面先不读的那行表头下面，
    # 不当上一页没完的一行（agy 审阅 12/08 第八轮）
    single = [
        ["序号", "项目名称", "项目"],
        ["", "", "承担单位"],
        ["1", "示例项目", "示例甲科技有限公司"],
        ["2", "示例项目二", "示例乙研究院"],
    ]
    assert _names(single) == ["示例甲科技有限公司", "示例乙研究院"]
    # 两行的表头第二行没写的序号列用第一行的：后面序号是数字、类别写着"主管部门"的是数据行，
    # 不当别的表的表头（agy 审阅 12/08 第九轮）
    with_category = [
        ["序号", "项目", "类别"],
        ["", "承担单位", ""],
        ["1", "示例市某某局", "主管部门"],
        ["2", "示例甲大学", "企业"],
    ]
    assert _fields(with_category) == [("示例甲大学", None, "2", None)]
    # 个人名单后面隔了几行才接着的名单不是两行的表头，不用个人名单的序号列（"批次"不当序号）
    later = [
        ["序号", "姓名", "所在单位"],
        ["1", "示例人员", "示例丙大学"],
        ["批次", "承担单位"],
        ["2026", "示例甲科技有限公司"],
    ]
    assert _fields(later) == [("示例甲科技有限公司", None, None, None)]
    # 第一格空着也一样：隔了几行的表头不用个人名单的序号列，"2026"不当序号
    later_blank = [
        ["序号", "姓名", "所在单位"],
        ["1", "示例人员", "示例丙大学"],
        ["", "承担单位", "项目"],
        ["2026", "示例甲科技有限公司", "示例项目"],
    ]
    assert _fields(later_blank) == [("示例甲科技有限公司", None, None, None)]
    tables = [
        [["序号", "文件名称", "文号"], ["1", "示例文件", "示例文号1号"]],
        [["依托单位", "平台名称"], ["示例乙研究院", "示例平台"]],
    ]
    monkeypatch.setattr(
        parser, "_read_pdf", lambda data: {"pages": 2, "tables": tables, "has_text": True}
    )
    assert [e.name for e in parse_attachment(b"%PDF-1.7 sample", "pdf")] == ["示例乙研究院"]


def test_second_pass_other_tables_without_sequence(monkeypatch) -> None:
    """不带"序号"、没有第二遍名称列，但有一格就是"姓名""所在单位"这类字的行，也是别的表的表头：
    PDF 后面一张专家名单、标题行下面的个人名单，不接着按前面的名称列读（独立审阅、agy 审阅 12/08
    第五、七轮）。"""
    tables = [
        [["序号", "牵头单位"], ["1", "示例甲科技有限公司"], ["2", "示例乙研究院"]],
        [["专家", "所在单位"], ["示例人员", "示例丙大学"], ["示例人员", "示例丁研究院"]],
    ]
    monkeypatch.setattr(
        parser, "_read_pdf", lambda data: {"pages": 2, "tables": tables, "has_text": True}
    )
    assert [e.name for e in parse_attachment(b"%PDF-1.7 sample", "pdf")] == [
        "示例甲科技有限公司",
        "示例乙研究院",
    ]
    titled = [["2026年建设单位"] * 2, ["所在单位", "姓名"], ["示例丙大学", "示例人员"]]
    assert _names(titled) == []


def test_second_pass_unsupported_header_at_a_table_start(monkeypatch) -> None:
    """新表的开头（这张表里还没读出企业）像表头、下面几行在它的名称列上又没有机构名称的行（牵头
    单位是政府部门）：分不清，原来的名称列上有字的后面先不读，不接着按前一张表的列把"配合单位"
    记成上榜（独立审阅 12/08 第五轮）。"""
    tables = [
        [
            ["序号", "推荐单位", "依托单位"],
            ["1", "示例市某某局", "示例甲科技有限公司"],
            ["2", "示例市某某局", "示例乙研究院"],
        ],
        [
            ["项目名称", "牵头单位", "配合单位"],
            ["示例任务", "示例市某某委员会", "示例丙科技有限公司"],
            ["示例任务", "示例市某某局", "示例丁科技有限公司"],
        ],
    ]
    monkeypatch.setattr(
        parser, "_read_pdf", lambda data: {"pages": 2, "tables": tables, "has_text": True}
    )
    assert [e.name for e in parse_attachment(b"%PDF-1.7 sample", "pdf")] == [
        "示例甲科技有限公司",
        "示例乙研究院",
    ]
    # 后一张表原来的名称列上不是表头字（"备注"）：每张表开头重新算"读出过企业"，这张表还没读出，
    # 照样后面先不读
    tables[1][0] = ["项目名称", "牵头单位", "备注"]
    assert [e.name for e in parse_attachment(b"%PDF-1.7 sample", "pdf")] == [
        "示例甲科技有限公司",
        "示例乙研究院",
    ]
    same_table = [
        ["备注", "项目名称", "项目单位"],
        ["续建", "示例攻关项目", "示例人员"],
        [],
        ["项目名称", "牵头单位", "配合单位"],
        ["示例任务", "示例市某某委员会", "示例丙科技有限公司"],
    ]
    assert _names(same_table) == []


def test_second_pass_category_words_and_same_column() -> None:
    """类别一列写着第二遍的词（"建设单位""参赛企业"）的数据行：这张表里已经读出企业的照旧往下读；
    只有一格有字、前面空着的行不当表头，不把类别列当成名称列（"国有企业"这类泛称不收）；名称列
    和当前一样的新表头照样读（两位独立审阅 12/08 第五轮）。"""
    person = [
        ["申报主体", "项目名称", "类别"],
        ["示例甲材料有限公司", "示例项目", "建设单位"],
        ["示例人员", "示例项目", "建设单位"],
        ["示例乙科技有限公司", "示例项目", "运营单位"],
    ]
    assert _names(person) == ["示例甲材料有限公司", "示例乙科技有限公司"]
    fragment = [
        ["申报主体", "类型"],
        ["", "参赛企业"],
        ["示例甲材料有限公司", "国有企业"],
        ["示例乙科技有限公司", "民营企业"],
    ]
    assert _names(fragment) == ["示例甲材料有限公司", "示例乙科技有限公司"]
    same_column = [
        ["项目承担单位", "联系人"],
        ["示例甲研究院", "示例人员"],
        ["示例乙大学", "示例人员"],
        ["附件2 示例名单"],
        ["牵头单位"],
        ["示例丙大学"],
        ["示例丁科技有限公司"],
    ]
    assert _names(same_column) == ["示例甲研究院", "示例乙大学", "示例丙大学", "示例丁科技有限公司"]
    # 表头下面又一行同一列的表头、再下面几行是说明：名称列没变，照样按它读，不当拿不准的行停读
    second_row = [
        ["承担单位", "类别"],
        ["牵头单位（盖章）", "备注"],
        ["（以下按笔画排序）", ""],
        ["（排名不分先后）", ""],
        ["", "示例说明"],
        ["示例甲研究院", "高校"],
        ["示例乙科技有限公司", "企业"],
    ]
    assert _names(second_row) == ["示例甲研究院", "示例乙科技有限公司"]


def test_second_pass_restarts_only_with_names_below() -> None:
    """先不读的时候（别的表里），像表头的行要下面几行在它的名称列上有机构名称才接着读：个人名单里
    序号空着的续行、备注写着"建设单位"的，下面几行备注是"无"，不解开（再往下备注里偶尔有企业名
    也不收）；和当前表头一模一样的行（原来那张表接着往下）照旧接着读，下面几行是政府部门也一样。"""
    people = [
        ["序号", "承担单位"],
        ["1", "示例甲研究院"],
        ["序号", "姓名", "所在单位", "备注"],
        ["2", "示例人员", "示例丙大学", "无"],
        ["", "示例人员", "示例丁大学", "建设单位"],
        ["3", "示例人员", "示例戊大学", "无"],
        ["4", "示例人员", "示例己大学", "无"],
        ["5", "示例人员", "示例庚大学", "无"],
        ["6", "示例人员", "示例辛大学", "示例壬科技有限公司"],
    ]
    assert _names(people) == ["示例甲研究院"]
    repeated = [
        ["承担单位", "类别"],
        ["示例甲研究院", "高校"],
        ["序号", "姓名", "所在单位"],
        ["1", "示例人员", "示例丙大学"],
        ["承担单位", "类别"],
        ["示例市某某局", "政府部门"],
        ["示例市某某委员会", "政府部门"],
        ["示例县某某局", "政府部门"],
        ["示例乙科技有限公司", "企业"],
    ]
    assert _names(repeated) == ["示例甲研究院", "示例乙科技有限公司"]


def test_second_pass_foreign_words_in_data_rows() -> None:
    """类别一列整格写着"主管部门""推荐单位"的数据行（序号是数字，或名称列上是机构名称）不是别的表
    的表头，照旧往下读；先不读的时候（个人名单里）这种行也不改那张表的序号列，序号是数字的行照旧
    不解开（agy 审阅 12/08 第八轮）。"""
    for word in ("主管部门", "推荐单位"):
        rows = [
            ["序号", "承担单位", "类别"],
            ["1", "示例甲有限公司", "企业"],
            ["2", "示例市某某局", word],
            ["3", "示例乙有限公司", word],
            ["4", "示例丙有限公司", "企业"],
        ]
        assert _names(rows) == ["示例甲有限公司", "示例乙有限公司", "示例丙有限公司"]
    people = [
        ["承担单位", "类别"],
        ["示例甲研究院", "高校"],
        ["序号", "姓名", "所在单位", "备注"],
        ["1", "示例人员", "示例丙大学", "推荐单位"],
        ["2", "示例人员", "参赛企业", ""],
        ["3", "示例人员", "示例丁大学", ""],
    ]
    assert _names(people) == ["示例甲研究院"]


def test_second_pass_generic_category_names() -> None:
    """类别一列常写的泛称（"国有企业""民营企业""金融机构"）过得了机构名称规则，第二遍不当机构名称：
    不让像表头的行（类别"参赛企业"）把类别列认成名称列，也不收（agy 审阅 12/08 第八轮）。"""
    for name in ("", "示例人员"):
        rows = [
            ["申报主体", "项目名称", "类型"],
            ["示例甲有限公司", "示例项目一", "国有企业"],
            [name, "示例项目二", "参赛企业"],
            ["示例乙有限公司", "示例项目三", "民营企业"],
        ]
        assert _names(rows) == ["示例甲有限公司", "示例乙有限公司"]
    no_header = [
        ["1", "示例甲科技有限公司", "参赛企业"],
        ["2", "示例乙材料有限公司", "国有企业"],
        ["3", "示例丙材料有限公司", "金融机构"],
    ]
    assert _names(no_header) == []
    # 8 个字以内、以"企业""机构"结尾的不收，有信用代码的也不收：类别一列（"申报主体"写着"民营企业"）
    # 被认成名称列时，同一行的信用代码是那一行企业的，会带着它记成上榜（合规审阅 12/08 第十轮；agy
    # 第九轮提过收有代码的"某某合伙企业"——合伙企业的名称后面都带"（有限合伙）"这类说明，不会这么短；
    # 线上读不出的名单里读出的名称也没有以"企业""机构"结尾的）
    partnership = [["序号", "承担单位", "统一社会信用代码"], ["1", "示例某某合伙企业", ""]]
    assert _names(partnership) == []
    partnership[1][2] = "91330ABCDEFGHJKLMD"
    assert _names(partnership) == []
    category = [
        ["序号", "申报主体", "承担单位", "统一社会信用代码"],
        ["1", "民营企业", "示例甲科技有限公司", "91330ABCDEFGHJKLMD"],
    ]
    assert _names(category) == []
    # 泛称只认 8 个字以内的，9 个字起以"企业""机构"结尾的照收（独立审阅 12/08 第八轮、合规审阅
    # 第十一轮补的例子）
    for name in ("示例市某某合伙企业", "示例市某某质量检验检测机构", "示例市某某贸易合伙企业"):
        assert _names([["序号", "承担单位"], ["1", name]]) == [name]


def _fields(rows) -> list[tuple[str, str | None, str | None, str | None]]:
    return [(e.name, e.credit_code, e.sequence, e.region) for e in parse_table_rows(rows)]


def test_second_pass_section_rows_with_spaces() -> None:
    """分节行里的家数、编号中间有空格（"共 2 家""一 、"）：去掉空格再认，照样是分节行——不把"合作
    院校"一列当成新的名称列，原来的信用代码列照用（agy 审阅 12/08 第十二轮）。"""
    code = "91330ABCDEFGHJKLMD"
    for section in (["一、参赛企业", "共 2 家", ""], ["一 、", "参赛企业", ""]):
        rows = [
            ["合作院校", "承担单位", "统一社会信用代码"],
            section,
            ["示例丙大学", "示例甲科技有限公司", code],
            ["示例丁大学", "示例乙有限公司", ""],
        ]
        assert _fields(rows) == [
            ("示例甲科技有限公司", code, None, None),
            ("示例乙有限公司", None, None, None),
        ]


def test_second_pass_section_rows_keep_columns() -> None:
    """分节行（名称列上写着"参赛企业"，别的格空着或只是"一、"这种编号）不是表头：原来的信用代码、
    地区、序号列照旧用，靠信用代码才算机构的"……经营部"照样读出；分节行出现几次都一样；"读出过
    企业"也不变，后面类别一列写着"建设单位"的数据行照旧往下读（agy 审阅 12/08 第八、九轮）。"""
    rows = [
        ["序号", "承担单位", "统一社会信用代码", "所在地"],
        ["1", "示例甲有限公司", "", "示例市"],
        ["一、", "参赛企业", "", ""],
        ["2", "示例乙经营部", "91330ABCDEFGHJKLMD", "示例市"],
    ]
    assert _fields(rows) == [
        ("示例甲有限公司", None, "1", "示例市"),
        ("示例乙经营部", "91330ABCDEFGHJKLMD", "2", "示例市"),
    ]
    again = [
        ["承担单位", "统一社会信用代码"],
        ["参赛企业", ""],
        ["示例甲大学", ""],
        ["参赛企业", ""],
        ["示例乙经营部", "91330ABCDEFGHJKLMD"],
    ]
    assert [name for name, *_ in _fields(again)] == ["示例甲大学", "示例乙经营部"]
    found = [
        ["承担单位", "类别"],
        ["示例甲大学", "企业"],
        ["参赛企业", ""],
        ["示例市某某局", "建设单位"],
        ["示例乙研究院", "企业"],
    ]
    assert _names(found) == ["示例甲大学", "示例乙研究院"]


def test_second_pass_same_column_header_uses_its_own_columns() -> None:
    """名称列和当前一样、但写了别的列名的新表头（同一张表里另起的表）用它自己的列，不沿用原来的：
    原来的序号列上这张表写的是"批次"，不能把"2026"记成序号（agy 审阅 12/08 第九轮）。"""
    rows = [
        ["序号", "依托单位", "所在地", "统一社会信用代码"],
        ["1", "示例甲大学", "示例市", ""],
        ["批次", "承担单位", "统一社会信用代码", "项目名称"],
        ["2026", "示例乙研究院", "91330ABCDEFGHJKLMD", "示例项目"],
    ]
    assert _fields(rows) == [
        ("示例甲大学", None, "1", "示例市"),
        ("示例乙研究院", "91330ABCDEFGHJKLMD", None, None),
    ]


def test_second_pass_header_words_after_entries() -> None:
    """这张表里已经读出企业以后，像表头、下面几行在它的名称列上没有机构名称的行：原来的名称列上是
    "配合单位"这种表头字的是另一张表的表头，后面先不读（不把配合单位记成上榜）；是很长的"……单位"
    （不是表头字）的照旧往下读（agy 审阅 12/08 第八轮）。"""
    rows = [
        ["序号", "推荐单位", "依托单位"],
        ["1", "示例市某某局", "示例甲科技有限公司"],
        ["项目", "牵头单位", "配合单位"],
        ["示例任务", "示例市某某委员会", "示例丙科技有限公司"],
        ["示例任务", "示例市某某局", "示例丁科技有限公司"],
    ]
    assert _names(rows) == ["示例甲科技有限公司"]
    long_value = [
        ["申报主体", "项目名称", "类别"],
        ["示例甲材料有限公司", "示例项目", "运营单位"],
        ["示例县某某工程管理单位", "示例项目", "建设单位"],
        ["示例乙科技有限公司", "示例项目", "运营单位"],
    ]
    assert _names(long_value) == ["示例甲材料有限公司", "示例乙科技有限公司"]


def test_second_pass_more_header_words() -> None:
    """原来的名称列上是表头字（_header_word）的是另一张表的表头，后面先不读：以"单位""企业""机构"
    "名称""高校"结尾的短格（"合作企业"）、别的表才有的表头字（"姓名"）、第二遍的名称列表头（"申报
    主体"）都算；先去掉空格、全角括号里的说明再看（两位独立审阅 12/08 第八轮）。"""
    words = (
        "配合单位",
        "合作企业",
        "合作机构",
        "项目名称",
        "合作高校",
        "配 合 单 位",
        "配合单位（盖章）",
    )
    for word in words:
        rows = [
            ["序号", "所在地", "申报主体"],
            ["1", "示例市", "示例甲科技有限公司"],
            ["任务", "牵头单位", word],
            ["示例任务", "示例市某某局", "示例丙科技有限公司"],
        ]
        assert _names(rows) == ["示例甲科技有限公司"], word
    person = [
        ["承担单位", "项目名称"],
        ["示例甲科技有限公司", "示例项目"],
        ["姓名", "参赛单位"],
        ["示例人员", "待定"],
        ["示例丙大学", "待定"],
    ]
    assert _names(person) == ["示例甲科技有限公司"]
    subject = [
        ["类别", "承担单位"],
        ["重点", "示例甲科技有限公司"],
        ["牵头单位", "申报主体"],
        ["一组", "示例乙科技有限公司"],
    ]
    assert _names(subject) == ["示例甲科技有限公司"]


def test_second_pass_other_tables_header_words() -> None:
    """名单后面接着别的表、表头里有"姓名""工作单位""职称"这类格（去掉括号里的说明以后；以"姓名"
    结尾的"专家姓名"也算）：后面先不读，不把人的单位记成上榜（独立审阅 12/08 第八轮）。"""
    words = (
        "姓名",
        "所在单位",
        "工作单位",
        "推荐单位",
        "主管部门",
        "职称",
        "职务",
        "推荐单位（盖章）",
        "专家姓名",
    )
    for word in words:
        rows = [
            ["承担单位", "项目名称"],
            ["示例甲科技有限公司", "示例项目"],
            [word, "人数"],
            ["示例丙大学", "3"],
        ]
        assert _names(rows) == ["示例甲科技有限公司"], word


def test_second_pass_header_word_length_and_endings() -> None:
    """表头字去掉末尾的"名单"以后 8 个字以内、以"单位""企业""机构""名称""高校""院校"结尾：任务表
    末列写"协同配合单位名单""合作院校""示例市合作企业"的，后面先不读，不把那一列记成上榜（正确性
    审阅 12/08 第十轮）；更长的不算（数据行的名称格是机构全称）。"""
    for word in ("合作的高校", "项目合作企业", "示例市合作企业", "合作院校", "协同配合单位名单"):
        rows = [
            ["序号", "所在地", "申报主体"],
            ["1", "示例市", "示例甲科技有限公司"],
            ["任务", "牵头单位", word],
            ["示例任务", "示例市某某局", "示例丙科技有限公司"],
        ]
        assert _names(rows) == ["示例甲科技有限公司"]
    assert parser._header_word("示例主要合作企业") and parser._header_word("示例主要合作企业名单")
    assert not parser._header_word("示例市主要合作企业")


def test_second_pass_expert_list_after_the_list() -> None:
    """名单后面接着"专家|单位"的专家名单：后面先不读，不把专家的单位记成上榜（正确性审阅 12/08
    第十轮）。"""
    rows = [
        ["序号", "牵头单位"],
        ["1", "示例甲科技有限公司"],
        ["2", "示例乙科技有限公司"],
        ["专家", "单位"],
        ["示例人员", "示例丙大学"],
    ]
    assert _names(rows) == ["示例甲科技有限公司", "示例乙科技有限公司"]


def test_second_pass_web_header_spanning_two_rows() -> None:
    """网页表头"序号""承担单位"跨两行、"联系人"下面分"姓名""电话"：第二遍读网页时先展开合并的格
    （_expanded_rows），第二行成了"||姓名|电话"、名称列上空着，是表头的第二行，照读（正确性审阅
    12/08 第十轮）。原来不展开、按格数认第二行，一组跨列的格在名称列前面时会把负责人的单位记成上榜，
    数据行末尾空着时整表不读（两位独立审阅第十一轮），改成展开。"""
    page = (
        '<table><tr><td rowspan="2">序号</td><td rowspan="2">承担单位</td>'
        '<td colspan="2">联系人</td></tr><tr><td>姓名</td><td>电话</td></tr>'
        "<tr><td>1</td><td>示例甲科技有限公司</td><td>示例人员</td><td>示例号码</td></tr>"
        "<tr><td>2</td><td>示例乙科技有限公司</td><td>示例人员</td><td>示例号码</td></tr></table>"
    )
    assert [e.name for e in parser.parse_html_tables(page)] == [
        "示例甲科技有限公司",
        "示例乙科技有限公司",
    ]
    # 表头下面先是合并成一格的"第一批"，或数据行末尾几格空着（agy 审阅 12/08 第十一轮、正确性审阅
    # 第十一轮）
    head = page.split("<tr><td>1</td>")[0]
    full = "<tr><td>{}</td><td>示例{}科技有限公司</td><td>示例人员</td><td>示例号码</td></tr>"
    blank = "<tr><td>{}</td><td>示例{}科技有限公司</td><td></td><td></td></tr>"
    for body, names in (
        (
            '<tr><td colspan="4">第一批</td></tr>' + full.format(1, "甲") + full.format(2, "乙"),
            ["示例甲科技有限公司", "示例乙科技有限公司"],
        ),
        (
            blank.format(1, "甲") + full.format(2, "乙"),
            ["示例甲科技有限公司", "示例乙科技有限公司"],
        ),
        (
            blank.format(1, "甲") + blank.format(2, "乙") + blank.format(3, "丙"),
            ["示例甲科技有限公司", "示例乙科技有限公司", "示例丙科技有限公司"],
        ),
    ):
        assert [e.name for e in parser.parse_html_tables(head + body + "</table>")] == names
    # 一组跨列的格在名称列前面（"负责人"下面分"姓名""所在单位""职称"）：展开以后名称列对得上，
    # 不把负责人的单位记成上榜，承担单位也不漏（两位独立审阅 12/08 第十一轮）
    group = (
        '<table><tr><td rowspan="2">序号</td><td colspan="3">负责人</td>'
        '<td rowspan="2">承担单位</td></tr><tr><td>姓名</td><td>所在单位</td><td>职称</td></tr>'
        "<tr><td>1</td><td>示例人员</td><td>示例丙大学</td><td>教授</td><td>示例甲科技有限公司</td></tr>"
        "<tr><td>2</td><td>示例人员</td><td>示例丁大学</td><td>教授</td><td>示例乙有限公司</td></tr>"
        "</table>"
    )
    assert [e.name for e in parser.parse_html_tables(group)] == [
        "示例甲科技有限公司",
        "示例乙有限公司",
    ]
    two_groups = (
        '<table><tr><td rowspan="2">序号</td><td colspan="2">负责人</td>'
        '<td rowspan="2">承担单位</td><td colspan="2">联系人</td></tr>'
        "<tr><td>姓名</td><td>工作单位</td><td>姓名</td><td>电话</td></tr>"
        "<tr><td>1</td><td>示例人员</td><td>示例丙大学</td><td>示例甲科技有限公司</td>"
        "<td>示例人员</td><td>示例号码</td></tr></table>"
    )
    assert [e.name for e in parser.parse_html_tables(two_groups)] == ["示例甲科技有限公司"]
    assert _names([["承担单位", "类别"], ["姓名", "职称"], ["示例甲科技有限公司", "企业"]]) == []
    # "承担单位"跨两列、下面分"名称""地址"，"项目负责人"下面分"姓名""电话"：第二行名称列上只写着
    # "名称"（中间有空格、带括号说明的也是），是表头的第二行，照读（正确性审阅 12/08 第十二轮）；是
    # "所在单位"这种别的表才有的表头字的（个人名单里人的单位）不读
    split = (
        '<table><tr><td rowspan="2">序号</td><td colspan="2">承担单位</td>'
        '<td colspan="2">项目负责人</td></tr>'
        "<tr><td>{}</td><td>地址</td><td>姓名</td><td>电话</td></tr>"
        "<tr><td>1</td><td>示例甲科技有限公司</td><td>示例地址</td><td>示例人员</td>"
        "<td>示例号码</td></tr></table>"
    )
    for word in ("名称", "名 称", "名称（全称）"):
        assert [e.name for e in parser.parse_html_tables(split.format(word))] == [
            "示例甲科技有限公司"
        ]
    assert [e.name for e in parser.parse_html_tables(split.format("所在单位"))] == []
    # 名称列上是"毕业院校"这种别的表头字的不是第二行：是个人名单的表头，后面先不读，不把专家的毕业
    # 院校记成上榜（agy 审阅 12/08 第十三轮）
    experts = [
        ["一、", "项目承担单位", ""],
        ["专家姓名", "毕业院校", "职称"],
        ["示例人员", "示例甲大学", "教授"],
    ]
    assert _names(experts) == []
    # 带"序号"的表头紧跟着、名称列上空着的行是两行的表头的第二行（"联合体成员"下面分"建设单位"
    # "运营单位"），不另起表头，照旧读"牵头单位"一列（合规审阅 12/08 第十二轮）
    consortium = [
        ["序号", "牵头单位", "联合体成员", ""],
        ["", "", "建设单位", "运营单位"],
        ["1", "示例甲科技有限公司", "示例乙建设有限公司", "示例丙运营有限公司"],
    ]
    assert _names(consortium) == ["示例甲科技有限公司"]
    # 名称列上有字的（"项目名称"）不是第二行：下面几行在它的第二遍名称列上有机构名称的，照旧另起表头
    restart = [
        ["序号", "承担单位", "备注"],
        ["", "项目名称", "建设单位"],
        ["1", "示例项目", "示例甲科技有限公司"],
    ]
    assert _names(restart) == ["示例甲科技有限公司"]
    # 名称列上只写着"名称"的也是第二行（"牵头单位"下面分"名称""地址"，"联合体成员"下面分"建设单位"
    # "运营单位"）：照旧读"牵头单位"一列、序号照用，不改读联合体成员（agy 审阅 12/08 第十三轮）
    named = [
        ["序号", "牵头单位", "", "联合体成员", ""],
        ["", "名称", "地址", "建设单位", "运营单位"],
        ["1", "示例甲科技有限公司", "示例地址", "示例乙建设有限公司", "示例丙运营有限公司"],
    ]
    assert _fields(named) == [("示例甲科技有限公司", None, "1", None)]
    # 第二行的名称列和原来的名称列是同一组合并的格（"项目及承担单位""平台及依托单位"跨两列，下面分
    # "名称"和"承担单位""依托单位"）：第二行的才是名称列，照常当新表头，不把项目、平台的名称记成上榜
    # （agy 审阅 12/08 第十四轮）
    for word, unit in (("项目及承担单位", "承担单位"), ("平台及依托单位", "依托单位")):
        combined = [
            ["序号", word, ""],
            ["", "名称", unit],
            ["1", "示例创新中心", "示例乙有限公司"],
        ]
        assert _names(combined) == ["示例乙有限公司"]
    # 第二行的名称列在原来的名称列左边的，不是同一组：照旧读原来的名称列
    left = [
        ["序号", "类别", "牵头单位", "备注"],
        ["", "建设单位", "", "说明"],
        ["1", "示例乙建设有限公司", "示例甲科技有限公司", ""],
    ]
    assert _names(left) == ["示例甲科技有限公司"]
    # 只说名称的字还有"主体全称""中文名称""高校名称"，带"*"、"/"分开的也算：是第二行，照读（agy 审阅
    # 12/08 第十四轮）。"主体名称""企业名称"这些 main 原有的表头本来就读得出，不用第二遍
    for word in ("主体全称", "中文名称", "高校名称", "单位全称", "中文名称/英文名称", "*名称"):
        subject = [
            ["序号", "申报主体", "", "负责人", ""],
            ["", word, "地址", "姓名", "职称"],
            ["1", "示例甲有限公司", "示例地址", "示例人员", "教授"],
        ]
        assert _names(subject) == ["示例甲有限公司"], word
    # 不带"序号"的"表头"可能是标题行（"参赛企业"），紧跟着的才是真表头：照旧另起表头
    title = [
        ["参赛企业", ""],
        ["", "建设单位", "运营单位"],
        ["1", "示例乙建设有限公司", "示例丙运营有限公司"],
    ]
    assert _names(title) == ["示例乙建设有限公司"]
    # 不带"序号"的第一行，第一行里不是同一组合并的格也一样：数据在新的名称列上，照旧另起表头
    note = [
        ["参赛企业", "说明"],
        ["", "建设单位", "运营单位"],
        ["", "示例乙建设有限公司", "示例丙运营有限公司"],
    ]
    assert _names(note) == ["示例乙建设有限公司"]
    # 不是网页的表照旧：紧跟着的"姓名|所在单位"名称列上有字，是别的表的表头，后面先不读，不把人的
    # 单位记成上榜（正确性审阅 12/08 第十一轮：按格数认第二行时这里读错）
    for person in (["示例人员", "示例丙大学", "教授"], ["示例人员", "示例丙大学", "", ""]):
        assert _names([["序号", "承担单位", "类别"], ["姓名", "所在单位"], person]) == []


def test_second_pass_web_merged_cells_in_data_rows(monkeypatch) -> None:
    """网页数据行里跨几行的格（"地市"一列合并）：第二遍展开以后每组第 2 行起名称列也对得上，不把
    右边一列的合作单位记成上榜（合规审阅 12/08 第十一轮）。原来的读法照旧用没展开的行，原来读得出的
    一字不差。"""
    # 合并的格字只在第一格，别的补空格（和 xlsx、PDF 读出来的一样，跨行的名称不会读成两条）
    table = parser.html.fromstring(
        '<table><tr><td colspan="2">甲</td><td rowspan="2">乙</td></tr><tr><td>丙</td></tr></table>'
    )
    assert list(parser._expanded_rows(table)) == [["甲", "", "乙"], ["丙", "", ""]]
    # 又跨行又跨列、跨三行的格：下面每行都补上它占的几列，跨完了的下一行不补
    table = parser.html.fromstring(
        '<table><tr><td colspan="2" rowspan="3">甲</td><td>乙</td></tr>'
        "<tr><td>丙</td></tr><tr><td>丁</td></tr><tr><td>戊</td></tr></table>"
    )
    assert list(parser._expanded_rows(table)) == [
        ["甲", "", "乙"],
        ["", "", "丙"],
        ["", "", "丁"],
        ["戊"],
    ]
    # 跨列的格压住了上面跨行的格（乱写的表，两格叠在一起）：那一格这一行也算占过了，再往下按两格里
    # 长的算（agy 审阅 12/08 第十二轮）
    table = parser.html.fromstring(
        '<table><tr><td>甲</td><td rowspan="3">乙</td></tr><tr><td colspan="2">丙</td></tr>'
        "<tr><td>丁</td></tr><tr><td>戊</td></tr></table>"
    )
    assert list(parser._expanded_rows(table)) == [["甲", "乙"], ["丙", ""], ["丁", ""], ["戊"]]
    overlap = (
        "<table><tr><td>序号</td><td>推荐单位</td><td>承担单位</td></tr>"
        '<tr><td>1</td><td rowspan="2">示例甲大学</td><td>示例甲科技有限公司</td></tr>'
        '<tr><td colspan="3">第二批</td></tr>'
        "<tr><td>2</td><td>示例乙大学</td><td>示例乙有限公司</td></tr></table>"
    )
    assert [e.name for e in parser.parse_html_tables(overlap)] == [
        "示例甲科技有限公司",
        "示例乙有限公司",
    ]
    # 表里套着表的：各张表各自展开，行的先后和原来读的一样（外面那行的格带着里面那张表的字）
    table = parser.html.fromstring(
        '<table><tr><td rowspan="2">甲</td><td><table><tr><td rowspan="2">乙</td><td>丙</td></tr>'
        "<tr><td>丁</td></tr></table></td></tr><tr><td>戊</td></tr></table>"
    )
    assert list(parser._expanded_rows(table)) == [
        ["甲", "乙丙丁"],
        ["乙", "丙"],
        ["", "丁"],
        ["", "戊"],
    ]
    # 一格跨很多列（1000 列）：一行最多展开到 _MAX_COLUMNS 列，再往右的不要；colspan="0" 和浏览器
    # 一样按 1 列
    table = parser.html.fromstring('<table><tr><td colspan="1000">甲</td><td>乙</td></tr></table>')
    assert list(parser._expanded_rows(table)) == [["甲"] + [""] * 255]
    table = parser.html.fromstring('<table><tr><td colspan="0">甲</td><td>乙</td></tr></table>')
    assert list(parser._expanded_rows(table)) == [["甲", "乙"]]
    merged = (
        "<table><tr><td>地市</td><td>序号</td><td>{}</td><td>合作单位</td></tr>"
        '<tr><td rowspan="2">示例市</td><td>1</td><td>示例甲科技有限公司</td><td>示例丙大学</td></tr>'
        "<tr><td>2</td><td>示例乙有限公司</td><td>示例丁大学</td></tr></table>"
    )
    assert [e.name for e in parser.parse_html_tables(merged.format("承担单位"))] == [
        "示例甲科技有限公司",
        "示例乙有限公司",
    ]
    # 原来的读法（"单位名称"是原有的表头）读出的和以前一样（第 2 行错了列是原来就有的，另开一件跟进）
    assert [e.name for e in parser.parse_html_tables(merged.format("单位名称"))] == [
        "示例甲科技有限公司",
        "示例丁大学",
    ]
    # 跨几行和浏览器一样取开头的数字；"0" 跨到最后；不是数字的按 1（下一行没展开，名称列上空着）
    short = (
        "<table><tr><td>地市</td><td>序号</td><td>承担单位</td></tr>"
        '<tr><td rowspan="{}">示例市</td><td>1</td><td>示例{}科技有限公司</td></tr>'
        "<tr><td>2</td><td>示例{}有限公司</td></tr></table>"
    )
    both = ["示例甲科技有限公司", "示例乙有限公司"]
    for value, names in ((" 2 ", both), ("2abc", both), ("0", both), ("abc", both[:1])):
        page = short.format(value, "甲", "乙")
        assert [e.name for e in parser.parse_html_tables(page)] == names
    # 末尾少写了格的行：跨行的格那一列照样补上、少占一行，下一行的地区才对得上
    region = (
        "<table><tr><td>序号</td><td>承担单位</td><td>备注</td><td>地市</td></tr>"
        '<tr><td>1</td><td>示例甲科技有限公司</td><td>重点</td><td rowspan="2">示例市</td></tr>'
        "<tr><td>2</td><td>示例乙有限公司</td></tr>"
        "<tr><td>3</td><td>示例丙有限公司</td><td>重点</td><td>示例县</td></tr></table>"
    )
    assert [(e.name, e.region) for e in parser.parse_html_tables(region)] == [
        ("示例甲科技有限公司", "示例市"),
        ("示例乙有限公司", None),
        ("示例丙有限公司", "示例县"),
    ]
    # 合并掉的格还留在网页里、只是不显示（display:none）的：不占列，和浏览器里看到的一样（合规审阅
    # 12/08 第十二轮：按占列算，第 2 行把右边一列的合作单位记成上榜）
    hidden = (
        "<table><tr><td>地市</td><td>合作单位</td><td>牵头单位</td></tr>"
        '<tr><td rowspan="2">示例市</td><td>示例丙大学</td><td>示例甲科技有限公司</td></tr>'
        '<tr><td style="{}"></td><td>示例丁大学</td><td>示例乙有限公司</td></tr></table>'
    )
    for style in ("display:none", "color: red; DISPLAY : None;"):
        assert [e.name for e in parser.parse_html_tables(hidden.format(style))] == [
            "示例甲科技有限公司",
            "示例乙有限公司",
        ]
    # 跨行的格只跨到这一组（thead、tbody、tfoot）的最后，下一组从头排（和浏览器一样）："序号"写了跨
    # 两行、下面的行却在 tbody 里的，tbody 的行不往右挪；rowspan="0" 也只跨到这一组的最后
    groups = parser.html.fromstring(
        '<table><thead><tr><th rowspan="2">序号</th><th>承担单位</th></tr></thead>'
        "<tbody><tr><td>1</td><td>示例甲科技有限公司</td></tr>"
        '<tr><td rowspan="0">示例市</td><td>乙</td></tr><tr><td>丙</td></tr><tr><td>己</td></tr>'
        "</tbody>"
        "<tbody><tr><td>丁</td><td>戊</td></tr></tbody></table>"
    )
    assert list(parser._expanded_rows(groups)) == [
        ["序号", "承担单位"],
        ["1", "示例甲科技有限公司"],
        ["示例市", "乙"],
        ["", "丙"],
        ["", "己"],
        ["丁", "戊"],
    ]
    thead = (
        '<table><thead><tr><th rowspan="2">序号</th><th>承担单位</th></tr></thead>'
        "<tbody><tr><td>1</td><td>示例甲科技有限公司</td></tr></tbody></table>"
    )
    assert [e.name for e in parser.parse_html_tables(thead)] == ["示例甲科技有限公司"]
    # 表里套着表的：各张表各自展开，外面跨行的格不补到里面的行上
    nested = (
        '<table><tr><td rowspan="2">示例栏目</td><td><table>'
        "<tr><td>序号</td><td>承担单位</td></tr><tr><td>1</td><td>示例甲科技有限公司</td></tr>"
        "</table></td></tr><tr><td>其他</td></tr></table>"
    )
    assert [e.name for e in parser.parse_html_tables(nested)] == ["示例甲科技有限公司"]
    # 正文排在排版用的表里：里面那张表的"类别"跨两行、表头跨两行的，照样展开（两位独立审阅 12/08
    # 第十二轮：以前套着表的不展开，第 2 行把参与单位记成上榜，两行的表头整表不读）
    layout = "<table><tr><td>示例栏目</td></tr><tr><td><table>{}</table></td></tr></table>"
    category = (
        "<tr><td>序号</td><td>类别</td><td>牵头单位</td><td>参与单位</td></tr>"
        '<tr><td>1</td><td rowspan="2">示例类</td>'
        "<td>示例甲科技有限公司</td><td>示例丙大学</td></tr>"
        "<tr><td>2</td><td>示例乙有限公司</td><td>示例丁大学</td></tr>"
    )
    two_rows = (
        '<tr><td rowspan="2">序号</td><td rowspan="2">承担单位</td><td colspan="2">联系人</td></tr>'
        "<tr><td>姓名</td><td>电话</td></tr>"
        "<tr><td>1</td><td>示例甲科技有限公司</td><td>示例人员</td><td>示例号码</td></tr>"
        "<tr><td>2</td><td>示例乙有限公司</td><td>示例人员</td><td>示例号码</td></tr>"
    )
    for inner in (category, two_rows):
        assert [e.name for e in parser.parse_html_tables(layout.format(inner))] == [
            "示例甲科技有限公司",
            "示例乙有限公司",
        ]
    # 一格跨 300 列（标题行）：展开到 _MAX_COLUMNS 列为止，别的格照样展开（以前整份不展开，"地市"
    # 下面那行错列）
    wide = '<table><tr><td colspan="300">示例名单</td></tr>' + merged.format("承担单位")[7:]
    assert [e.name for e in parser.parse_html_tables(wide)] == [
        "示例甲科技有限公司",
        "示例乙有限公司",
    ]
    # 展开的行另算预算，整份文件的表合起来算：超了整份用没展开的行
    two = short.format("2", "甲", "乙") + short.format("2", "丙", "丁")
    assert [e.name for e in parser.parse_html_tables(two)] == [
        "示例甲科技有限公司",
        "示例乙有限公司",
        "示例丙科技有限公司",
        "示例丁有限公司",
    ]
    monkeypatch.setattr(parser, "_MAX_CELLS", 17)
    assert [e.name for e in parser.parse_html_tables(two)] == [
        "示例甲科技有限公司",
        "示例丙科技有限公司",
    ]


def test_second_pass_person_columns_under_the_header() -> None:
    """两行的表头，第二行是"项目负责人""联系人"下面分的"姓名""职称""电话"（紧跟在表头下面、名称
    列上空着）：不是别的表的表头，照旧读（两位独立审阅 12/08 第八轮）。不紧跟在表头下面的、名称列
    上有字的，和以前一样是别的表的表头，后面先不读。"""
    rows = [
        ["序号", "承担单位", "项目负责人", ""],
        ["", "", "姓名", "职称"],
        ["1", "示例甲科技有限公司", "示例人员", "教授"],
        ["2", "示例乙有限公司", "示例人员", "研究员"],
    ]
    assert _fields(rows) == [
        ("示例甲科技有限公司", None, "1", None),
        ("示例乙有限公司", None, "2", None),
    ]
    contact = [
        ["序号", "承担单位", "联系人", ""],
        ["", "", "姓名", "电话"],
        ["1", "示例甲科技有限公司", "示例人员", "见附件"],
    ]
    assert _names(contact) == ["示例甲科技有限公司"]
    after_entries = [rows[0], rows[2], rows[1], rows[3]]
    assert _names(after_entries) == ["示例甲科技有限公司"]
    name_filled = [["承担单位", "类别"], ["姓名", "职称"], ["示例甲科技有限公司", "企业"]]
    assert _names(name_filled) == []


def test_second_pass_header_with_one_cell_at_the_start() -> None:
    """还没有表头时，只有一格有字、前面空着的行（序号一列没写表头的两列表）：下面几行在它这一列上
    有机构名称的当表头（独立审阅 12/08 第八轮）。下面没有的、先不读的时候（个人名单后面上一页没完
    的一行）照旧不当表头。"""
    rows = [["", "承担单位"], ["1", "示例甲科技有限公司"], ["2", "示例乙有限公司"]]
    assert _names(rows) == ["示例甲科技有限公司", "示例乙有限公司"]
    third = [["", "", "参赛企业"], ["2", "示例项目", "示例甲科技有限公司"]]
    assert _names(third) == ["示例甲科技有限公司"]
    unsupported = [
        ["", "参赛企业"],
        ["示例甲材料有限公司", "国有企业"],
        ["示例乙科技有限公司", "民营企业"],
        ["示例丙科技有限公司", "集体企业"],
        ["示例丁科技有限公司", "示例戊科技有限公司"],
    ]
    assert _names(unsupported) == []
    stopped = [
        ["序号", "姓名", "所在单位"],
        ["1", "示例人员", "示例丙大学"],
        ["", "承担单位", ""],
        ["示例甲科技有限公司", "示例乙科技有限公司", ""],
    ]
    assert _names(stopped) == []
    # 已经有表头、正在读的时候也照旧不当表头（续页上没完的一行），接着按原来的名称列读
    under_header = [
        ["申报主体", "类别", "合作单位"],
        ["示例甲材料有限公司", "企业", "示例丁大学"],
        ["", "", "参赛企业"],
        ["示例乙科技有限公司", "企业", "示例丙科技有限公司"],
    ]
    assert _names(under_header) == ["示例甲材料有限公司", "示例乙科技有限公司"]
    # 下面一行原来的名称列上空着、在它这一列上是机构名称的也不当表头，不把"合作单位"一列记成上榜
    under_blank = [*under_header[:3], ["", "企业", "示例丙科技有限公司"]]
    assert _names(under_blank) == ["示例甲材料有限公司"]


def test_second_pass_stop_keeps_the_sequence_column() -> None:
    """正在读的表里出现分不清的像表头的行、后面先不读以后：这张表序号列上是数字的行仍是它的数据行，
    不当新表头（类别一列写着"参赛企业"的那行不解开；独立审阅 12/08 第八轮补的例子）。"""
    rows = [
        ["序号", "承担单位", "类别"],
        ["", "有关单位", "建设单位"],
        ["1", "示例项目", "待定"],
        ["2", "示例项目", "待定"],
        ["3", "示例项目", "参赛企业"],
        ["4", "示例项目", "示例甲科技有限公司"],
    ]
    assert _names(rows) == []


def test_second_pass_merged_section_rows() -> None:
    """合并成一格的分节行（Word 里读出来每格都是"参赛企业"）和"一、参赛企业"一样不当表头：表头的
    信用代码、序号列照旧用，后面接着读；没有序号列的、在表格开头的也一样（agy 审阅 12/08 第十
    轮）。"""
    code = "91330ABCDEFGHJKLMD"
    assert _fields(
        [
            ["序号", "承担单位", "统一社会信用代码"],
            ["1", "示例甲科技有限公司", ""],
            ["参赛企业", "参赛企业", "参赛企业"],
            ["2", "示例乙经营部", code],
        ]
    ) == [("示例甲科技有限公司", None, "1", None), ("示例乙经营部", code, "2", None)]
    assert _fields(
        [
            ["承担单位", "统一社会信用代码"],
            ["示例甲经营部", code],
            ["参赛企业", "参赛企业"],
            ["示例乙经营部", code],
        ]
    ) == [("示例甲经营部", code, None, None), ("示例乙经营部", code, None, None)]
    assert _fields(
        [["承担单位", "统一社会信用代码"], ["参赛企业", "参赛企业"], ["示例乙经营部", code]]
    ) == [("示例乙经营部", code, None, None)]


def test_second_pass_merged_section_rows_in_other_columns() -> None:
    """xlsx、PDF 合并成一格的分节行字只在第一格，网页合并的格只剩一格，名称列上写的是家数（"一、
    参赛企业|共2家"）：下面几行在当前名称列上还有机构名称的也是分节行，照旧按原来的列读，不把第一列
    的"合作院校"记成上榜（agy 审阅 12/08 第十一轮）。下面当前名称列上没有机构名称的不算分节行，按
    原来的规则看（只有一格表头的新表）。"""
    code = "91330ABCDEFGHJKLMD"
    expected = [("示例乙经营部", code, None, None), ("示例丙经营部", code, None, None)]
    assert (
        _fields(
            [
                ["合作院校", "承担单位", "统一社会信用代码"],
                ["参赛企业", "", ""],
                ["示例乙大学", "示例乙经营部", code],
                ["示例丙大学", "示例丙经营部", code],
            ]
        )
        == expected
    )
    page = (
        "<table><tr><td>合作院校</td><td>承担单位</td><td>统一社会信用代码</td></tr>"
        '<tr><td colspan="3">参赛企业</td></tr>'
        f"<tr><td>示例乙大学</td><td>示例乙经营部</td><td>{code}</td></tr>"
        f"<tr><td>示例丙大学</td><td>示例丙经营部</td><td>{code}</td></tr></table>"
    )
    entries = parser.parse_html_tables(page)
    assert [(e.name, e.credit_code, e.sequence, e.region) for e in entries] == expected
    assert _fields(
        [
            ["序号", "承担单位", "统一社会信用代码"],
            ["一、参赛企业", "共2家", ""],
            ["1", "示例甲科技有限公司", code],
            ["2", "示例乙科技有限公司", code],
        ]
    ) == [("示例甲科技有限公司", code, "1", None), ("示例乙科技有限公司", code, "2", None)]
    assert _names(
        [
            ["序号", "承担单位", "类别"],
            ["1", "示例甲科技有限公司", "重点"],
            ["参赛企业", "", ""],
            ["示例乙科技有限公司", "", ""],
        ]
    ) == ["示例甲科技有限公司", "示例乙科技有限公司"]


def test_second_pass_section_row_marks_and_counts() -> None:
    """分节行名称格以外可以是编号（"第一批""3."）或家数（"共2家""（3家）"），照旧按原来的列读；
    编号、家数要占满一格（"2026年度示例项目"不是）。名称列换了的新表头（"二、||参赛单位"，下面在
    它的名称列上是企业）不是分节行，按它读（两位独立审阅 12/08 第十轮补的例子）。"""
    code = "91330ABCDEFGHJKLMD"
    for mark, other in (
        ("第一批", ""),
        ("3.", ""),
        ("", "共2家"),
        ("（3家）", ""),
        ("合计：12家", ""),
        ("", "共2个"),
        ("", "（3项）"),
        ("", "共5户"),
        ("", "共2所"),
    ):
        rows = [
            ["序号", "承担单位", "统一社会信用代码"],
            ["1", "示例甲经营部", code],
            [mark, "参赛企业", other],
            ["2", "示例乙经营部", code],
        ]
        assert _fields(rows) == [
            ("示例甲经营部", code, "1", None),
            ("示例乙经营部", code, "2", None),
        ]
    below = [["2", "示例乙经营部", code]]
    for first in ("2026年度示例项目", "一等奖", "3家以上"):
        assert not parser._section_row([first, "参赛企业", ""], (1, 2, None, 0), below)
    # 写在当前名称列上的分节行不看下面几行：下面一时没有机构名称（"待定"）也照旧按原来的列读
    assert _fields(
        [
            ["序号", "承担单位", "统一社会信用代码"],
            ["一、", "参赛企业", ""],
            ["1", "待定", ""],
            ["2", "待定", ""],
            ["3", "待定", ""],
            ["4", "示例乙经营部", code],
        ]
    ) == [("示例乙经营部", code, "4", None)]
    assert _fields(
        [
            ["序号", "承担单位", "类别"],
            ["1", "示例甲科技有限公司", "重点"],
            ["二、", "", "参赛单位"],
            ["1", "示例项目", "示例乙科技有限公司"],
        ]
    ) == [("示例甲科技有限公司", None, "1", None), ("示例乙科技有限公司", None, None, None)]


def test_second_pass_two_row_header_columns() -> None:
    """两行的表头：第二行没写的信用代码列用第一行的再看下面几行，靠信用代码才算机构的"……经营部"
    也认得出，整张表照读；第二行在那一列上写了字的（"单位及所在地"下面是"承担单位"，"项目及所在地"
    下面分"项目名称""承担单位"）不用第一行的，名称、项目名不会记成地区（agy 审阅 12/08 第十、
    十一轮）。"""
    code = "91330ABCDEFGHJKLMD"
    assert _fields(
        [
            ["序号", "", "社会信用代码"],
            ["", "承担单位", ""],
            ["1", "示例甲经营部", code],
            ["2", "示例乙经营部", code],
            ["3", "示例丙经营部", code],
            ["4", "示例丁科技有限公司", ""],
        ]
    ) == [
        ("示例甲经营部", code, "1", None),
        ("示例乙经营部", code, "2", None),
        ("示例丙经营部", code, "3", None),
        ("示例丁科技有限公司", None, "4", None),
    ]
    assert _fields(
        [
            ["序号", "单位及所在地", "统一社会信用代码"],
            ["", "承担单位", ""],
            ["1", "示例连锁超市", code],
        ]
    ) == [("示例连锁超市", code, "1", None)]
    # 第二行自己写了的列用它的，没写的才用第一行的（合规审阅 12/08 第十轮补的例子）
    assert _fields(
        [
            ["序号", "所在地", "项目"],
            ["", "承担单位", "所在地"],
            ["1", "示例甲科技有限公司", "示例市"],
            ["2", "示例乙有限公司", "示例县"],
        ]
    ) == [("示例甲科技有限公司", None, "1", "示例市"), ("示例乙有限公司", None, "2", "示例县")]
    # 第二行没写的地区列也用第一行的（合规审阅 12/08 第十一轮补的例子）
    assert _fields(
        [
            ["序号", "项目", "所在地"],
            ["", "承担单位", ""],
            ["1", "示例甲科技有限公司", "示例市"],
            ["2", "示例乙有限公司", "示例县"],
        ]
    ) == [("示例甲科技有限公司", None, "1", "示例市"), ("示例乙有限公司", None, "2", "示例县")]
    assert _fields(
        [
            ["序号", "统一社会信用代码", "项目"],
            ["", "", "承担单位"],
            ["1", code, "示例甲经营部"],
            ["2", "", "示例乙科技有限公司"],
        ]
    ) == [("示例甲经营部", code, "1", None), ("示例乙科技有限公司", None, "2", None)]
    assert _fields(
        [
            ["序号", "项目及所在地", ""],
            ["", "项目名称", "承担单位"],
            ["1", "示例智慧城市", "示例甲科技有限公司"],
            ["2", "示例智慧园区", "示例乙科技有限公司"],
        ]
    ) == [("示例甲科技有限公司", None, "1", None), ("示例乙科技有限公司", None, "2", None)]


def test_second_pass_first_row_columns_only_right_below() -> None:
    """只有紧跟在让后面先不读的那行下面的才是两行表头的第二行、用第一行的列：隔了几行的像表头的行
    看下面几行时不用第一行的信用代码列（靠信用代码才算机构的认不出就不当表头）；读的时候停下的那行
    没记各列，下面只剩一格的行也不当第二行（两位审阅 12/08 第十轮补的例子：宁可少读）。"""
    code = "91330ABCDEFGHJKLMD"
    rows = [
        ["序号", "姓名", "统一社会信用代码"],
        ["1", "示例人员", code],
        ["类别", "承担单位", ""],
        ["甲类", "示例甲经营部", code],
        ["乙类", "示例乙经营部", code],
        ["丙类", "示例丙经营部", code],
        ["丁类", "示例丁科技有限公司", ""],
    ]
    assert _names(rows) == []
    rows = [
        ["承担单位", "类别", "备注"],
        ["合计", "建设单位", ""],
        ["", "", "参赛单位"],
        ["示例项目", "待定", "示例乙科技有限公司"],
        ["示例项目", "待定", "示例丙大学"],
    ]
    assert _names(rows) == []


def test_second_pass_name_words_in_notes() -> None:
    """以"姓名"结尾的格，中间没有标点、不超过 _SECOND_HEADER_CHARS 个字的（和第二遍的表头格一样）
    是别的表的表头："企业法定代表人姓名"这种长一点的也是，后面先不读，不把人员的单位记成上榜（合规
    审阅 12/08 第十一轮；原来只认 8 个字以内的）。备注"注：负责人姓名。"、更长的句子不是，后面照读
    （agy 审阅第十轮）。"""
    for note in ("注：负责人姓名。", "请各单位核对并填写项目负责人姓名"):
        assert _names(
            [
                ["承担单位", "类别"],
                ["示例甲科技有限公司", "企业"],
                [note, ""],
                ["示例乙科技有限公司", "企业"],
            ]
        ) == ["示例甲科技有限公司", "示例乙科技有限公司"]
    for header in ("项目联系人员姓名", "企业法定代表人姓名", "请各单位核对填写项目负责人姓名"):
        assert _names(
            [
                ["序号", "牵头单位"],
                ["1", "示例甲科技有限公司"],
                [header, "单位"],
                ["示例人员", "示例丙大学"],
                ["2", "示例乙科技有限公司"],
            ]
        ) == ["示例甲科技有限公司"]


def test_header_marks_are_stripped_from_the_end() -> None:
    """表头格末尾的标记从后往前去掉：结果和以前的正则一样，很长一串标记后面跟一个字的格也很快
    （agy 审阅 12/08 第七轮：用"[^…]+$"正则要试很久）。"""
    assert parser._strip_marks("承担单位*：") == "承担单位"
    assert parser._strip_marks("序号") == "序号"
    assert parser._strip_marks("-*-") == ""
    assert parser._strip_marks("Ａ１*") == ""
    assert parser._strip_marks("A1*") == "A1"
    long_cell = "-" * 200_000 + "1"
    for check in (parser._second_header_index, parser._sequence_header, parser._foreign_header):
        _, seconds = fastest(check, [long_cell], limit=0.5)
        assert seconds < 0.5


def _wide_xlsx(rows: list[list[object]], width: int = 16_000, blank_rows: int = 0) -> bytes:
    """WPS 导出的样子：每行末尾很远处有一个带格式的空格子，后面还可以跟一串带格式的空行。"""
    workbook = Workbook()
    sheet = workbook.active
    for row in rows:
        sheet.append(row)
        sheet.cell(row=sheet.max_row, column=width).font = Font(bold=True)
    for i in range(blank_rows):
        sheet.cell(row=len(rows) + 1 + i, column=1).font = Font(bold=True)
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def test_wps_wide_rows_are_read_after_trimming_blank_cells() -> None:
    data = _wide_xlsx([["序号", "企业名称"], [1, "示例科技有限公司"], [2, "示例电子有限公司"]])
    assert [e.name for e in parse_attachment(data, "xlsx")] == [
        "示例科技有限公司",
        "示例电子有限公司",
    ]
    # 别的格式照旧按原始格数算：PDF 沙箱里也是这样数的，超了照旧报原来那句
    with pytest.raises(ValueError) as caught:
        parse_table_rows(iter([["企业名称", *([None] * 300)]]))
    assert str(caught.value) == parser.OVER_BUDGET


def test_trimmed_rows_still_have_a_budget(monkeypatch) -> None:
    # 去掉空白格以后仍超的，记另一句（和以前的原话不同，service 不会再重读）
    real = _wide_xlsx([["企业名称", *([None] * 298), "末尾"]], width=301)
    with pytest.raises(ValueError, match="去掉空白格后行列或单元格仍过多"):
        parse_attachment_result(real, "xlsx")
    # 原始格数（含空白格）另有上限
    monkeypatch.setattr(parser, "_MAX_RAW_CELLS", 1_000)
    with pytest.raises(ValueError, match="空白格或空行过多"):
        parse_attachment_result(_wide_xlsx([["企业名称"], ["示例科技有限公司"]]), "xlsx")


def test_blank_rows_do_not_count_after_trimming(monkeypatch) -> None:
    monkeypatch.setattr(parser, "_MAX_ROWS", 3)
    rows = [["企业名称"], *([[None, " "]] * 10), ["示例科技有限公司"]]
    assert [e.name for e in parse_table_rows(iter(rows), _trim=True)] == ["示例科技有限公司"]
    with pytest.raises(ValueError, match="安全解析预算"):
        parse_table_rows(iter(rows))
    data = _wide_xlsx([["企业名称"], ["示例科技有限公司"]], width=5, blank_rows=50)
    assert [e.name for e in parse_attachment(data, "xlsx")] == ["示例科技有限公司"]


def test_trimmed_blank_text_still_counts(monkeypatch) -> None:
    """去掉的空白格里的空白字也算进文字预算（不去空白格时本来就算）：一个很长的空白字被很多格
    引用的文件，不能一格一格查很久；超了和不去空白格时报一样的话（agy 审阅 12/08 第六轮）。"""
    monkeypatch.setattr(parser, "_MAX_TEXT_CHARS", 1_000)
    rows = [["企业名称", *([" " * 400] * 3)], ["示例科技有限公司"]]
    for trim in (True, False):
        with pytest.raises(ValueError, match="文字过多"):
            parse_table_rows(iter(rows), _trim=trim)
    short = [["企业名称", " ", " "], ["示例科技有限公司"]]
    assert [e.name for e in parse_table_rows(iter(short), _trim=True)] == ["示例科技有限公司"]


def _far_row_xlsx(row_number: int) -> bytes:
    """名单后面跳到很远的一行（行号直接写在文件里）：中间缺的行读出来都是一个格子也没有的空行。"""
    source = zipfile.ZipFile(BytesIO(_xlsx([["企业名称"], ["示例科技有限公司"]])))
    output = BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for item in source.infolist():
            data = source.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                far = f'<row r="{row_number}"><c r="A{row_number}" t="inlineStr"><is><t>备注</t>'
                data = data.replace(b"</sheetData>", f"{far}</is></c></row></sheetData>".encode())
            archive.writestr(item, data)
    return output.getvalue()


def test_far_rows_have_a_budget(monkeypatch) -> None:
    """空行不算进去掉空白格以后的预算，但原始行数另有上限（_MAX_RAW_ROWS）：几 KB 的文件把行号写到
    很远，不能让它空转很久（agy 审阅 12/08）。"""
    assert [e.name for e in parse_attachment(_far_row_xlsx(5_000), "xlsx")] == ["示例科技有限公司"]
    monkeypatch.setattr(parser, "_MAX_RAW_ROWS", 1_000)
    with pytest.raises(ValueError, match="空白格或空行过多"):
        parse_attachment_result(_far_row_xlsx(5_000), "xlsx")


def test_several_full_height_sheets_are_read() -> None:
    """WPS 常把每张表都带格式拉到最后一行（第 1048576 行）：4 张这样的表照样读（原始行数的上限
    整份合计，按 8 张这样的表留；独立审阅 12/08）。"""
    workbook = Workbook()
    workbook.active.append(["企业名称"])
    workbook.active.append(["示例科技有限公司"])
    for index in range(1, 4):
        workbook.create_sheet(f"表{index}").append(["备注"])
    output = BytesIO()
    workbook.save(output)
    source = zipfile.ZipFile(BytesIO(output.getvalue()))
    data = BytesIO()
    last = 1_048_576
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        for item in source.infolist():
            content = source.read(item.filename)
            if item.filename.startswith("xl/worksheets/sheet"):
                content = content.replace(
                    b"</sheetData>",
                    f'<row r="{last}"><c r="A{last}" t="inlineStr"><is><t>x</t></is></c></row>'
                    "</sheetData>".encode(),
                )
            archive.writestr(item, content)
    assert [e.name for e in parse_attachment(data.getvalue(), "xlsx")] == ["示例科技有限公司"]


def test_spreadsheets_are_read_by_content() -> None:
    xls = (FIXTURES / "heilongjiang_30.xls").read_bytes()
    xlsx = (FIXTURES / "heilongjiang_30.xlsx").read_bytes()
    # .et（WPS 表格）就是 Excel 97 二进制；扩展名和内容对不上的照内容读
    for data, extension in ((xls, "et"), (xls, "xlsx"), (xlsx, "xls"), (xlsx, "et")):
        assert len(parse_attachment(data, extension)) == 30
    with pytest.raises(ValueError, match="不是 Excel 表格"):
        parse_attachment(b"not a spreadsheet", "et")
    word = (FIXTURES / "shanxi_green_factories.doc").read_bytes()
    with pytest.raises(ValueError, match="不是 Excel 97 表格"):
        parse_attachment(word, "et")
    # .xls、.xlsx 内容都不对的和以前一样报读取库的错（解析失败，过 6 小时再试）
    with pytest.raises(Exception) as caught:
        parse_attachment(b"not a spreadsheet", "xls")
    assert not str(caught.value).startswith("暂不支持")


def test_word97_saved_as_docx_is_read() -> None:
    word = (FIXTURES / "shanxi_green_factories.doc").read_bytes()
    assert len(parse_attachment(word, "docx")) == 79


def _record(
    status: str, reason: str | None, url: str = "https://a.gov.cn/f/名单.xlsx"
) -> ListParse:
    return ListParse(
        document_id=1,
        source_url=url,
        source_kind="attachment",
        status=status,
        failure_reason=reason,
        attempted_at=datetime.now(UTC) - timedelta(days=1),
    )


def test_which_records_are_reread() -> None:
    assert NO_TABLE != LEGACY_NO_TABLE
    assert _rereadable(_record("empty", LEGACY_NO_TABLE))
    assert not _rereadable(_record("empty", NO_TABLE))
    assert not _rereadable(_record("empty", f"{LEGACY_NO_TABLE}；重读失败：解析失败：BadZipFile"))
    assert _rereadable(_record("unsupported", parser.OVER_BUDGET))
    assert not _rereadable(_record("unsupported", parser.OVER_BUDGET, "https://a.gov.cn/f/1.pdf"))
    assert _rereadable(_record("unsupported", parser.OVER_BUDGET, "https://a.gov.cn/f/1"), "xlsx")
    assert _rereadable(_record("unsupported", "暂不支持防护页或验证码"))
    assert not _rereadable(_record("unsupported", "暂不支持扫描件"))
    assert not _rereadable(None)
    # 平常的重试规则不变：empty 照旧是永久状态；.et 和 .doc/.wps 一样按原话补读一次
    assert not _should_attempt(_record("empty", LEGACY_NO_TABLE))
    assert _should_attempt(_record("unsupported", LEGACY_UNSUPPORTED, "https://a.gov.cn/f/1.et"))
    assert not _should_attempt(
        _record(
            "unsupported", f"{LEGACY_UNSUPPORTED}（不是 Excel 表格）", "https://a.gov.cn/f/1.et"
        )
    )


class FakeFetcher:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def fetch(self, url):
        self.calls.append(url)
        return self.responses[url]


def _source(session) -> Source:
    source = Source(
        level="省级",
        province="浙江",
        dept="科技",
        dept_full_name="示例省科学技术厅",
        column_name="通知公告",
        url="https://kjt.example.gov.cn/list/",
        fetch_mode="static",
        enabled=True,
        parser_config={},
        rights_level=1,
    )
    session.add(source)
    session.flush()
    return source


def _direct_list(
    session, url: str, published: date, status: str | None = None, reason: str | None = None
) -> Document:
    """文件本身就是名单附件的通知（网址直接是 .xlsx 等），可带一条以前的解析记录。"""
    source = session.query(Source).first() or _source(session)
    now = datetime.now(UTC)
    document = Document(
        source_id=source.id,
        url=url,
        url_key=url.split("://", 1)[1],
        title="2026年示例科技项目立项名单公示",
        publish_date=published,
        first_seen_at=now,
        last_seen_at=now,
        is_baseline=False,
    )
    session.add(document)
    session.flush()
    if status:
        session.add(
            ListParse(
                document_id=document.id,
                source_url=url,
                source_kind="detail",
                status=status,
                failure_reason=reason,
                entry_count=0,
                attempted_at=now - timedelta(days=3),
            )
        )
    session.commit()
    return document


def _xlsx(rows: list[list[object]]) -> bytes:
    workbook = Workbook()
    for row in rows:
        workbook.active.append(row)
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


_PROJECTS = _xlsx([["序号", "项目名称", "承担单位"], [1, "示例攻关项目", "示例智能科技有限公司"]])


def _ok(url: str, content: bytes) -> FetchResult:
    return FetchResult(url, "ok", final_url=url, content=content)


def test_legacy_empty_record_is_reread_once(session) -> None:
    url = "https://kjt.example.gov.cn/files/2026-projects.xlsx"
    document = _direct_list(session, url, date(2026, 11, 2), "empty", LEGACY_NO_TABLE)
    fake = FakeFetcher({url: _ok(url, _PROJECTS)})

    report = parse_lists(session, fetcher=fake)
    record = session.query(ListParse).filter_by(document_id=document.id).one()
    assert (record.status, record.failure_reason, record.entry_count) == ("ok", None, 1)
    assert [e.name for e in session.query(ListEntry)] == ["示例智能科技有限公司"]
    assert (report.rereads, report.rereads_pending) == (1, 0)
    parse_lists(session, fetcher=fake)
    assert fake.calls == [url]


def test_reread_that_still_finds_nothing_gets_the_new_text(session) -> None:
    url = "https://kjt.example.gov.cn/files/2026-other.xlsx"
    document = _direct_list(session, url, date(2026, 11, 2), "empty", LEGACY_NO_TABLE)
    fake = FakeFetcher({url: _ok(url, _xlsx([["序号", "示范区名称"], [1, "示例示范区"]]))})

    parse_lists(session, fetcher=fake)
    record = session.query(ListParse).filter_by(document_id=document.id).one()
    assert (record.status, record.failure_reason) == ("empty", NO_TABLE)
    parse_lists(session, fetcher=fake)
    assert fake.calls == [url]


def test_reread_that_cannot_be_parsed_stops(session) -> None:
    """重读读到了、但解析出错（文件坏了）：原状态照旧、原因后面记上，以后不再重读（不占每轮的
    重读名额）。"""
    url = "https://kjt.example.gov.cn/files/2026-broken.xlsx"
    document = _direct_list(session, url, date(2026, 11, 2), "empty", LEGACY_NO_TABLE)
    fake = FakeFetcher({url: _ok(url, b"damaged spreadsheet")})

    parse_lists(session, fetcher=fake)
    record = session.query(ListParse).filter_by(document_id=document.id).one()
    assert record.status == "empty"
    assert record.failure_reason == f"{LEGACY_NO_TABLE}；重读失败：解析失败：BadZipFile"
    record.attempted_at = datetime.now(UTC) - timedelta(days=1)
    session.commit()
    parse_lists(session, fetcher=fake)
    assert fake.calls == [url]


def test_reread_fetch_failure_is_retried_later(session) -> None:
    """重读时抓取失败（断网、网站维护、打不开）：按平常的抓取失败记、6 小时后再试，不记"重读失败"
    （那样就再也不读了；独立审阅 12/08）。"""
    url = "https://kjt.example.gov.cn/files/2026-down.xlsx"
    document = _direct_list(session, url, date(2026, 11, 2), "empty", LEGACY_NO_TABLE)
    fake = FakeFetcher({url: FetchResult(url, "network_error", error="连接超时")})

    report = parse_lists(session, fetcher=fake)
    assert report.rereads == 1
    record = session.query(ListParse).filter_by(document_id=document.id).one()
    assert (record.status, record.failure_reason) == ("failed", "抓取失败：network_error")
    parse_lists(session, fetcher=fake)
    assert fake.calls == [url]  # 6 小时内不再试
    record.attempted_at = datetime.now(UTC) - timedelta(hours=7)
    session.commit()
    fake.responses[url] = _ok(url, _PROJECTS)
    parse_lists(session, fetcher=fake)
    record = session.query(ListParse).filter_by(document_id=document.id).one()
    assert (record.status, record.entry_count) == ("ok", 1)


@pytest.mark.parametrize(
    ("response", "retried"),
    [
        (FetchResult("", "http_error", http_status=503, error="HTTP 503"), True),
        (FetchResult("", "http_error", http_status=429, error="HTTP 429"), True),
        (FetchResult("", "http_error", http_status=404, error="HTTP 404"), False),
        (FetchResult("", "http_error", http_status=410, error="HTTP 410"), False),
        (FetchResult("", "robots_disallowed", error="robots.txt 不允许抓取该页面"), False),
    ],
)
def test_reread_gone_link_is_not_retried(session, response, retried) -> None:
    """重读时只有临时的抓取失败（网站出错、限流）按平常的抓取失败记、6 小时后再试；链接已经
    没了（404、410）、robots 不让抓的，原状态照旧、原因后面记上，不再重读——不然以前读不出的旧
    链接都会变成每 6 小时试一次（agy 审阅 12/08 第三轮）。"""
    url = "https://kjt.example.gov.cn/files/2026-gone.xlsx"
    document = _direct_list(session, url, date(2026, 11, 2), "empty", LEGACY_NO_TABLE)
    response.url = response.final_url = url
    fake = FakeFetcher({url: response})

    parse_lists(session, fetcher=fake)
    record = session.query(ListParse).filter_by(document_id=document.id).one()
    # 429 和"访问过于频繁"一样记（独立审阅 12/08 第八轮）
    reason = THROTTLED_REASON if response.http_status == 429 else f"抓取失败：{response.status}"
    if retried:
        assert (record.status, record.failure_reason) == ("failed", reason)
    else:
        assert (record.status, record.failure_reason) == (
            "empty",
            f"{LEGACY_NO_TABLE}；重读失败：{reason}",
        )
    record.attempted_at = datetime.now(UTC) - timedelta(hours=7)
    session.commit()
    parse_lists(session, fetcher=fake)
    assert fake.calls == ([url, url] if retried else [url])


def test_reread_at_the_deadline_is_left_for_next_round(session) -> None:
    """重读时到了这一轮的期限（取页器设了期限时）：不写库、不算读了，留在重读的队里下一轮再读，
    不变成平常的抓取失败（那样 6 小时后就不受每轮重读份数的限制了；agy 审阅 12/08 第七轮）。"""
    url = "https://kjt.example.gov.cn/files/2026-round-end.xlsx"
    document = _direct_list(session, url, date(2026, 11, 2), "empty", LEGACY_NO_TABLE)
    fake = FakeFetcher({url: FetchResult(url, "deadline", final_url=url, error="到了这一轮的期限")})

    report = parse_lists(session, fetcher=fake)
    assert (report.rereads, report.rereads_pending) == (0, 1)
    record = session.query(ListParse).filter_by(document_id=document.id).one()
    assert (record.status, record.failure_reason) == ("empty", LEGACY_NO_TABLE)
    fake.responses[url] = _ok(url, _PROJECTS)
    report = parse_lists(session, fetcher=fake)
    assert (report.rereads, report.rereads_pending) == (1, 0)
    record = session.query(ListParse).filter_by(document_id=document.id).one()
    assert (record.status, record.entry_count) == ("ok", 1)
    assert fake.calls == [url, url]


def test_rereads_are_newest_first_and_limited(session, monkeypatch) -> None:
    monkeypatch.setattr(list_service, "REREAD_LIMIT", 1)
    old = "https://kjt.example.gov.cn/files/2026-old.xlsx"
    new = "https://kjt.example.gov.cn/files/2026-new.xlsx"
    _direct_list(session, old, date(2026, 8, 1), "empty", LEGACY_NO_TABLE)
    _direct_list(session, new, date(2026, 11, 20), "empty", LEGACY_NO_TABLE)
    fake = FakeFetcher({old: _ok(old, _PROJECTS), new: _ok(new, _PROJECTS)})

    report = parse_lists(session, fetcher=fake)
    assert fake.calls == [new]
    assert (report.rereads, report.rereads_pending) == (1, 1)
    report = parse_lists(session, fetcher=fake)
    assert fake.calls == [new, old]
    assert (report.rereads, report.rereads_pending) == (1, 0)


def test_reread_order_survives_missing_publish_date(session) -> None:
    """发布日期是空的（平常选不进来）也不让整轮重读出错，排在最后（agy 审阅 12/08 第四轮）。"""
    dated = "https://kjt.example.gov.cn/files/2026-dated.xlsx"
    undated = "https://kjt.example.gov.cn/files/2026-undated.xlsx"
    first = _direct_list(session, undated, None, "empty", LEGACY_NO_TABLE)
    second = _direct_list(session, dated, date(2026, 11, 2), "empty", LEGACY_NO_TABLE)
    info = list_service.classify_title(first.title, None)
    fake = FakeFetcher({dated: _ok(dated, _PROJECTS), undated: _ok(undated, _PROJECTS)})
    rereads = [(first, info, undated, "xlsx", "detail"), (second, info, dated, "xlsx", "detail")]
    result = list_service._reread(session, rereads, fake, None, list_service._AIStats())
    assert (result, fake.calls) == ((2, 0), [dated, undated])


def test_over_budget_xlsx_is_reread(session) -> None:
    url = "https://kjt.example.gov.cn/files/2026-wps.xlsx"
    document = _direct_list(session, url, date(2026, 11, 2), "unsupported", parser.OVER_BUDGET)
    content = _wide_xlsx([["序号", "企业名称"], [1, "示例科技有限公司"]])
    fake = FakeFetcher({url: _ok(url, content)})

    parse_lists(session, fetcher=fake)
    record = session.query(ListParse).filter_by(document_id=document.id).one()
    assert (record.status, record.entry_count) == ("ok", 1)


def test_throttled_download_is_retried_later(session) -> None:
    """ "访问过于频繁，请稍后再试"按抓取失败记、过 6 小时再试；以前记成"暂不支持防护页或验证码"
    （不再重试）的重读一次。真的验证码页照旧不读。"""
    url = "https://kjt.example.gov.cn/files/2026-a.xlsx"
    document = _direct_list(session, url, date(2026, 11, 2))
    throttled = FetchResult(url, "ok", final_url=url, text="<div>访问过于频繁，请稍后再试</div>")
    fake = FakeFetcher({url: throttled})

    parse_lists(session, fetcher=fake)
    record = session.query(ListParse).filter_by(document_id=document.id).one()
    assert (record.status, record.failure_reason) == ("failed", "抓取失败：访问过于频繁")
    record.attempted_at = datetime.now(UTC) - timedelta(hours=7)
    session.commit()
    fake.responses[url] = _ok(url, _PROJECTS)
    parse_lists(session, fetcher=fake)
    assert session.query(ListParse).filter_by(document_id=document.id).one().status == "ok"

    legacy = "https://kjt.example.gov.cn/files/2026-b.xlsx"
    document = _direct_list(
        session, legacy, date(2026, 11, 3), "unsupported", "暂不支持防护页或验证码"
    )
    fake.responses[legacy] = _ok(legacy, _PROJECTS)
    parse_lists(session, fetcher=fake)
    assert session.query(ListParse).filter_by(document_id=document.id).one().status == "ok"

    captcha = "https://kjt.example.gov.cn/files/2026-c.xlsx"
    document = _direct_list(session, captcha, date(2026, 11, 4))
    fake.responses[captcha] = FetchResult(
        captcha, "ok", final_url=captcha, text="<title>访问过于频繁</title>请输入验证码"
    )
    parse_lists(session, fetcher=fake)
    record = session.query(ListParse).filter_by(document_id=document.id).one()
    # 新记下的防护页换了说法（PROTECTED），不会被当成以前的记录再重读
    assert (record.status, record.failure_reason) == ("unsupported", PROTECTED)
    calls = list(fake.calls)
    parse_lists(session, fetcher=fake)
    assert fake.calls == calls


def test_only_short_throttle_replies_count(session) -> None:
    """只认很短的"访问过于频繁"回复；长网页里带这几个字的和以前一样按防护页记，只写"请稍后再试"
    的照常读。"""
    long_page = "https://kjt.example.gov.cn/files/2026-d.xlsx"
    document = _direct_list(session, long_page, date(2026, 11, 2))
    text = "<html><script>var tip='访问过于频繁';</script>" + "<p>示例</p>" * 400 + "</html>"
    fake = FakeFetcher({long_page: FetchResult(long_page, "ok", final_url=long_page, text=text)})
    parse_lists(session, fetcher=fake)
    record = session.query(ListParse).filter_by(document_id=document.id).one()
    assert (record.status, record.failure_reason) == ("unsupported", PROTECTED)

    # 很短，但后半段有"验证码"：按防护页记（验证码这类字在整个回复里找，不只看前 1000 字）
    captcha_late = "https://kjt.example.gov.cn/files/2026-g.xlsx"
    document = _direct_list(session, captcha_late, date(2026, 11, 4))
    text = "<div>访问过于频繁</div>" + "<p>示例</p>" * 120 + "<p>请输入验证码</p>"
    assert 1000 < len(text) <= 2000
    fake.responses[captcha_late] = FetchResult(
        captcha_late, "ok", final_url=captcha_late, text=text
    )
    parse_lists(session, fetcher=fake)
    record = session.query(ListParse).filter_by(document_id=document.id).one()
    assert (record.status, record.failure_reason) == ("unsupported", PROTECTED)

    retry_tip = "https://kjt.example.gov.cn/files/2026-e.xlsx"
    document = _direct_list(session, retry_tip, date(2026, 11, 3))
    fake.responses[retry_tip] = FetchResult(
        retry_tip, "ok", final_url=retry_tip, content=_PROJECTS, text="网络异常，请稍后再试"
    )
    parse_lists(session, fetcher=fake)
    record = session.query(ListParse).filter_by(document_id=document.id).one()
    assert (record.status, record.entry_count) == ("ok", 1)

    # 很短，"访问过于频繁"在后半段、一条也没读出：也按被限流记、这一轮停站（很短的回复读不出时
    # 整段都看；agy 审阅 12/08）
    throttle_late = "https://kjt.example.gov.cn/files/2026-j.xlsx"
    document = _direct_list(session, throttle_late, date(2026, 11, 5))
    after = "https://kjt.example.gov.cn/files/2026-k.xlsx"
    _direct_list(session, after, date(2026, 11, 5))
    text = "<p>示例</p>" * 120 + "<div>访问过于频繁，请稍后再试</div>"
    assert 1000 < len(text) <= 2000
    fake.responses[throttle_late] = FetchResult(
        throttle_late, "ok", final_url=throttle_late, text=text
    )
    fake.responses[after] = _ok(after, _PROJECTS)
    parse_lists(session, fetcher=fake)
    record = session.query(ListParse).filter_by(document_id=document.id).one()
    assert (record.status, record.failure_reason) == ("failed", THROTTLED_REASON)
    assert fake.calls[-1] == throttle_late
    assert after not in fake.calls


def test_late_block_words_in_a_short_page_are_read_like_main(session) -> None:
    """很短的回复里验证码、"访问过于频繁"这类字在 1000 字以后才有的：先照常读（main 只看前 1000
    字），读得出的照旧读出、也不停站（独立审阅 12/08 第四轮）。"""
    table = (
        "<table><tr><td>序号</td><td>单位名称</td></tr>"
        "<tr><td>1</td><td>示例乙材料有限公司</td></tr></table>"
    )
    pages = {}
    for number, words in enumerate(("请输入验证码", "访问过于频繁，请稍后再试")):
        page = f"https://kjt.example.gov.cn/art/2026/11/2/art_late{number}.html"
        text = f"<html><body>{table}{'<p>示例</p>' * 110}<p>{words}</p></body></html>"
        assert text.index(words) > 1000 and len(text) <= 2000
        attachment = f"https://kjt.example.gov.cn/files/2026-late{number}.xlsx"
        _notice(session, page, attachment, attachment_record=("ok", None))
        pages[page] = FetchResult(page, "ok", final_url=page, text=text)
    after = "https://kjt.example.gov.cn/files/2026-late-after.xlsx"
    _direct_list(session, after, date(2026, 11, 2))
    fake = FakeFetcher({**pages, after: _ok(after, _PROJECTS)})

    parse_lists(session, fetcher=fake)
    assert fake.calls == [*pages, after]
    for page in pages:
        record = session.query(ListParse).filter_by(source_url=page).one()
        assert (record.status, record.entry_count) == ("ok", 1)


def test_late_block_words_in_a_long_page_are_ignored_like_main(session) -> None:
    """长网页里验证码这类字在 1000 字以后才有的：和 main 一样不看，读不出就记读不出（独立审阅 12/08
    第八轮补的例子）。"""
    page = "https://kjt.example.gov.cn/art/2026/11/2/art_longlate.html"
    attachment = "https://kjt.example.gov.cn/files/2026-longlate.xlsx"
    text = f"<html><body>{'<p>示例</p>' * 280}<p>请输入验证码</p></body></html>"
    assert text.index("验证码") > 2000
    _notice(session, page, attachment, attachment_record=("ok", None))
    fake = FakeFetcher({page: FetchResult(page, "ok", final_url=page, text=text)})

    parse_lists(session, fetcher=fake)
    record = session.query(ListParse).filter_by(source_url=page).one()
    assert (record.status, record.failure_reason) == ("empty", NO_TABLE)


def test_late_block_words_keep_a_parse_failure(session) -> None:
    """附件网址回了一个很短的网页、验证码这类字在 1000 字以后：读的时候出错的照旧记出错（和 main
    一样，"解析失败"的 6 小时后再试），不改成不再读的验证页（合规审阅 12/08 第五轮）。"""
    page = "https://kjt.example.gov.cn/art/2026/11/2/art_lateerr.html"
    attachment = "https://kjt.example.gov.cn/files/2026-lateerr.xlsx"
    text = f"<html><body>{'<p>示例</p>' * 110}<p>请输入验证码</p></body></html>"
    assert text.index("验证码") > 1000 and len(text) <= 2000
    _notice(session, page, attachment)
    fake = FakeFetcher(
        {
            page: FetchResult(page, "ok", final_url=page, text="<p>名单见附件</p>"),
            attachment: FetchResult(
                attachment, "ok", final_url=attachment, text=text, content=text.encode()
            ),
        }
    )

    parse_lists(session, fetcher=fake)
    record = session.query(ListParse).filter_by(source_url=attachment).one()
    assert record.status == "failed"
    assert record.failure_reason.startswith("解析失败")


def test_reread_throttled_again_is_retried_later(session) -> None:
    """以前记成防护页的，重读时又被"访问过于频繁"挡回来：按平常的抓取失败记、6 小时后再试，
    不记"重读失败"（那样就再也不试了）。"""
    url = "https://kjt.example.gov.cn/files/2026-f.xlsx"
    document = _direct_list(session, url, date(2026, 11, 2), "unsupported", LEGACY_PROTECTED)
    throttled = FetchResult(url, "ok", final_url=url, text="<div>访问过于频繁，请稍后再试</div>")
    fake = FakeFetcher({url: throttled})

    report = parse_lists(session, fetcher=fake)
    assert report.rereads == 1
    record = session.query(ListParse).filter_by(document_id=document.id).one()
    assert (record.status, record.failure_reason) == ("failed", "抓取失败：访问过于频繁")
    parse_lists(session, fetcher=fake)
    assert fake.calls == [url]  # 6 小时内不再试
    record.attempted_at = datetime.now(UTC) - timedelta(hours=7)
    session.commit()
    fake.responses[url] = _ok(url, _PROJECTS)
    report = parse_lists(session, fetcher=fake)
    assert report.rereads == 0
    record = session.query(ListParse).filter_by(document_id=document.id).one()
    assert (record.status, record.entry_count) == ("ok", 1)


def test_same_source_is_reread_once_per_round(session) -> None:
    """要重读的列表里同一个网址出现两次（附件题录重复等）：只读一次；读之前记录已经不是要重读的
    那几种了，就不读（agy 审阅 12/08）。"""
    url = "https://kjt.example.gov.cn/files/2026-h.xlsx"
    document = _direct_list(session, url, date(2026, 11, 2), "empty", LEGACY_NO_TABLE)
    fake = FakeFetcher({url: _ok(url, _PROJECTS)})
    info = list_service.classify_title(document.title, None)
    item = (document, info, url, "xlsx", "detail")
    done = list_service._reread(session, [item, item], fake, None, list_service._AIStats())
    assert done == (1, 0)
    assert fake.calls == [url]
    record = session.query(ListParse).filter_by(document_id=document.id).one()
    assert (record.status, record.entry_count) == ("ok", 1)


def test_throttled_reread_keeps_entries_already_read(session) -> None:
    """重读时被"访问过于频繁"挡回来，只对没有名单的记录改成抓取失败；已经读出名单的照旧。"""
    url = "https://kjt.example.gov.cn/files/2026-i.xlsx"
    document = _direct_list(session, url, date(2026, 11, 2))
    parse_lists(session, fetcher=FakeFetcher({url: _ok(url, _PROJECTS)}))
    info = list_service.classify_title(document.title, None)
    list_service._save(
        session, document, url, "detail", info, None, THROTTLED_REASON, reread=True, transient=True
    )
    record = session.query(ListParse).filter_by(document_id=document.id).one()
    assert (record.status, record.entry_count) == ("ok", 1)
    assert [e.name for e in session.query(ListEntry)] == ["示例智能科技有限公司"]


def test_direct_et_list_is_read(session) -> None:
    url = "https://kjt.example.gov.cn/files/2026-list.et"
    _direct_list(session, url, date(2026, 11, 2))
    content = (FIXTURES / "heilongjiang_30.xls").read_bytes()
    fake = FakeFetcher({url: _ok(url, content)})
    report = parse_lists(session, fetcher=fake)
    assert fake.calls == [url]
    assert report.failures == {}
    assert session.query(ListEntry).count() == 30


def test_direct_attachment_document_uses_ai_column_picker(session, monkeypatch) -> None:
    """网址直接是附件的通知，规则找不到名称列时也请 AI 认列（以前只有详情页和附件请）。"""
    url = "https://kjt.example.gov.cn/files/2026-ai.xlsx"
    _direct_list(session, url, date(2026, 11, 2))
    content = _xlsx(
        [
            ["序", "单位", "所在区"],
            [1, "示例智能科技有限公司", "示例区"],
            [2, "示例电子股份有限公司", "示例区"],
        ]
    )
    picked = []

    def pick(client, title, headers, rows):
        picked.append(headers)
        return 1

    monkeypatch.setattr("youju.ai.tables.pick_name_column", pick)
    parse_lists(session, fetcher=FakeFetcher({url: _ok(url, content)}), ai_client=object())
    assert picked == [["序", "单位", "所在区"]]
    assert [e.name for e in session.query(ListEntry)] == [
        "示例智能科技有限公司",
        "示例电子股份有限公司",
    ]


def test_throttled_site_is_paused_for_the_round(session) -> None:
    """网站回了"访问过于频繁"：这一轮不再向它下载（平常的、重读的都不下），别的网站照常；没下的
    不写库，下一轮再下（独立审阅 12/08）。"""
    first = "https://kjt.example.gov.cn/files/2026-p1.xlsx"
    second = "https://kjt.example.gov.cn/files/2026-p2.xlsx"
    other = "https://jxt.example.gov.cn/files/2026-p3.xlsx"
    legacy = "https://kjt.example.gov.cn/files/2026-p4.xlsx"
    _direct_list(session, first, date(2026, 11, 2))
    blocked = _direct_list(session, second, date(2026, 11, 2))
    _direct_list(session, other, date(2026, 11, 2))
    _direct_list(session, legacy, date(2026, 11, 2), "empty", LEGACY_NO_TABLE)
    throttled = FetchResult(first, "ok", final_url=first, text="访问过于频繁，请稍后再试")
    fake = FakeFetcher(
        {
            first: throttled,
            second: _ok(second, _PROJECTS),
            other: _ok(other, _PROJECTS),
            legacy: _ok(legacy, _PROJECTS),
        }
    )

    report = parse_lists(session, fetcher=fake)
    assert fake.calls == [first, other]
    assert (report.attachments_fetched, report.attachments_deferred) == (2, 1)
    assert (report.rereads, report.rereads_pending) == (0, 1)
    assert session.query(ListParse).filter_by(document_id=blocked.id).count() == 0

    report = parse_lists(session, fetcher=fake)
    assert fake.calls == [first, other, second, legacy]
    assert (report.rereads, report.rereads_pending) == (1, 0)


@pytest.mark.parametrize("http_429", [False, True])
def test_throttle_after_a_redirect_pauses_both_sites(session, http_429) -> None:
    """跳转到别的网站以后才回"访问过于频繁"（或 429）：网址本身的网站和跳转后的网站这一轮都不再去，
    没读的算在"待下次"里（独立审阅 12/08 第四轮；429 是第八轮补的例子）。"""
    start = "https://jxt.example.gov.cn/files/2026-r1.xlsx"
    landed = "https://kjt.example.gov.cn/files/real.xlsx"
    same_start = "https://jxt.example.gov.cn/files/2026-r2.xlsx"
    same_landed = "https://kjt.example.gov.cn/files/2026-r3.xlsx"
    other = "https://fgw.example.gov.cn/files/2026-r4.xlsx"
    for url in (start, same_start, same_landed, other):
        _direct_list(session, url, date(2026, 11, 2))
    fake = FakeFetcher(
        {
            start: (
                FetchResult(
                    start, "http_error", final_url=landed, http_status=429, error="HTTP 429"
                )
                if http_429
                else FetchResult(start, "ok", final_url=landed, text="访问过于频繁，请稍后再试")
            ),
            same_start: _ok(same_start, _PROJECTS),
            same_landed: _ok(same_landed, _PROJECTS),
            other: _ok(other, _PROJECTS),
        }
    )

    report = parse_lists(session, fetcher=fake)
    assert fake.calls == [start, other]
    assert (report.attachments_fetched, report.attachments_deferred) == (2, 2)


def test_reread_blocked_by_a_check_page_pauses_the_site(session) -> None:
    """重读时网站回验证页（可能是嫌太快才要验证）：这一轮不再向这个网站重读，没读的留到下一轮；
    平常读的回验证页不停站（有的网站页面模板里就带这几个字）（独立审阅 12/08 第四轮）。"""
    newer = "https://kjt.example.gov.cn/files/2026-v1.xlsx"
    older = "https://kjt.example.gov.cn/files/2026-v2.xlsx"
    _direct_list(session, newer, date(2026, 11, 3), "unsupported", LEGACY_PROTECTED)
    waiting = _direct_list(session, older, date(2026, 11, 2), "unsupported", LEGACY_PROTECTED)
    check = "<title>安全验证</title>请输入验证码"
    fake = FakeFetcher(
        {newer: FetchResult(newer, "ok", final_url=newer, text=check), older: _ok(older, _PROJECTS)}
    )

    report = parse_lists(session, fetcher=fake)
    assert fake.calls == [newer]
    assert (report.rereads, report.rereads_pending) == (1, 1)
    record = session.query(ListParse).filter_by(document_id=waiting.id).one()
    assert (record.status, record.failure_reason) == ("unsupported", LEGACY_PROTECTED)
    report = parse_lists(session, fetcher=fake)
    assert fake.calls == [newer, older]
    assert (report.rereads, report.rereads_pending) == (1, 0)

    first = "https://jxt.example.gov.cn/files/2026-v3.xlsx"
    second = "https://jxt.example.gov.cn/files/2026-v4.xlsx"
    _direct_list(session, first, date(2026, 11, 2))
    _direct_list(session, second, date(2026, 11, 2))
    fake.responses[first] = FetchResult(first, "ok", final_url=first, text=check)
    fake.responses[second] = _ok(second, _PROJECTS)
    parse_lists(session, fetcher=fake)
    assert fake.calls[2:] == [first, second]


def test_reread_check_page_does_not_hold_back_files_tried_last(session) -> None:
    """重读时回验证页只停这个网站的重读：放到最后再试的是平常读的，照常去（有的网站页面模板里就带
    这几个字；agy 审阅 12/08 第十一轮）。"""
    check_url = "https://kjt.example.gov.cn/files/2026-c1.xlsx"
    waiting = "https://kjt.example.gov.cn/files/2026-c2.xlsx"
    stuck = "https://kjt.example.gov.cn/files/2026-c3.xlsx"
    _direct_list(session, check_url, date(2026, 11, 3), "unsupported", LEGACY_PROTECTED)
    _direct_list(session, waiting, date(2026, 11, 2), "unsupported", LEGACY_PROTECTED)
    _direct_list(session, stuck, date(2026, 11, 2), "failed", THROTTLED_REASON)
    check = "<title>安全验证</title>请输入验证码"
    fake = FakeFetcher(
        {
            check_url: FetchResult(check_url, "ok", final_url=check_url, text=check),
            waiting: _ok(waiting, _PROJECTS),
            stuck: _ok(stuck, _PROJECTS),
        }
    )

    report = parse_lists(session, fetcher=fake)
    assert fake.calls == [check_url, stuck]
    assert (report.rereads, report.rereads_pending) == (1, 1)
    assert (report.attachments_fetched, report.attachments_deferred) == (1, 0)
    assert session.query(ListParse).filter_by(source_url=stuck).one().status == "ok"


def test_reread_skips_sites_paused_by_normal_reads_after_a_check_page(session) -> None:
    """重读时有网站回了验证页以后，平常读时这一轮回过"访问过于频繁"的网站照样不去重读：两种停合起来
    看（合规审阅 12/08 第十二轮）。"""
    throttled = "https://jxt.example.gov.cn/files/2026-t1.xlsx"
    check_url = "https://kjt.example.gov.cn/files/2026-t2.xlsx"
    later = "https://jxt.example.gov.cn/files/2026-t3.xlsx"
    _direct_list(session, throttled, date(2026, 11, 4))
    _direct_list(session, check_url, date(2026, 11, 3), "unsupported", LEGACY_PROTECTED)
    _direct_list(session, later, date(2026, 11, 2), "unsupported", LEGACY_PROTECTED)
    fake = FakeFetcher(
        {
            throttled: FetchResult(
                throttled, "ok", final_url=throttled, text="访问过于频繁，请稍后再试"
            ),
            check_url: FetchResult(
                check_url, "ok", final_url=check_url, text="<title>安全验证</title>请输入验证码"
            ),
            later: _ok(later, _PROJECTS),
        }
    )

    report = parse_lists(session, fetcher=fake)
    assert fake.calls == [throttled, check_url]
    assert (report.rereads, report.rereads_pending) == (1, 1)


def test_reread_check_page_after_a_redirect_pauses_both_sites(session) -> None:
    """重读时跳转到别的网站才回验证页：开头网址的网站和跳转以后的网站，这一轮都不再重读（合规审阅
    12/08 第十二轮）。"""
    start = "https://jxt.example.gov.cn/files/2026-r1.xlsx"
    landing = "https://kjt.example.gov.cn/files/2026-r1.xlsx"
    on_start = "https://jxt.example.gov.cn/files/2026-r2.xlsx"
    on_landing = "https://kjt.example.gov.cn/files/2026-r3.xlsx"
    _direct_list(session, start, date(2026, 11, 4), "unsupported", LEGACY_PROTECTED)
    _direct_list(session, on_start, date(2026, 11, 3), "unsupported", LEGACY_PROTECTED)
    _direct_list(session, on_landing, date(2026, 11, 2), "unsupported", LEGACY_PROTECTED)
    check = "<title>安全验证</title>请输入验证码"
    fake = FakeFetcher(
        {
            start: FetchResult(start, "ok", final_url=landing, text=check),
            on_start: _ok(on_start, _PROJECTS),
            on_landing: _ok(on_landing, _PROJECTS),
        }
    )

    report = parse_lists(session, fetcher=fake)
    assert fake.calls == [start]
    assert (report.rereads, report.rereads_pending) == (1, 2)


def test_paused_site_is_not_reached_through_a_redirect() -> None:
    """跳转到这一轮已停的网站也不去：每一跳都问（PoliteFetcher 的 hop_allowed）。"""

    class Redirecting(PoliteFetcher):
        def __init__(self) -> None:  # 不建真的连接
            self.asked: list[str] = []

        def fetch(self, url, same_address_only=False, hop_allowed=None):
            for hop in (url, "https://kjt.example.gov.cn/files/real.xlsx"):
                self.asked.append(hop)
                if hop_allowed is not None and not hop_allowed(hop, record=True):
                    return FetchResult(url, "site_paused", final_url=hop)
            return _ok(url, _PROJECTS)

    fetcher = Redirecting()
    result = list_service._fetch(
        fetcher, "https://jxt.example.gov.cn/a.xlsx", {"kjt.example.gov.cn"}
    )
    assert result.status == "site_paused"
    assert list_service._fetch(fetcher, "https://jxt.example.gov.cn/a.xlsx", set()).status == "ok"
    # 网址本身就在停取的网站上：不交给取页器（不排队等限速、不查 robots；agy 审阅 12/08 第三轮）
    fetcher.asked.clear()
    result = list_service._fetch(
        fetcher, "https://kjt.example.gov.cn/b.xlsx", {"kjt.example.gov.cn"}
    )
    assert (result.status, fetcher.asked) == ("site_paused", [])


def _notice(
    session,
    page: str,
    attachment: str,
    page_record: tuple[str, str | None] | None = None,
    attachment_record: tuple[str, str | None] | None = None,
    more: tuple[str, ...] = (),
) -> Document:
    """有详情页、带一个 .xlsx 附件的通知，可带以前的解析记录（状态, 原因）；more：再带几个
    没有记录的 .xlsx 附件。"""
    source = session.query(Source).first() or _source(session)
    now = datetime.now(UTC)
    document = Document(
        source_id=source.id,
        url=page,
        url_key=page.split("://", 1)[1],
        title="2026年示例科技项目立项名单公示",
        publish_date=date(2026, 11, 2),
        first_seen_at=now,
        last_seen_at=now,
        is_baseline=False,
    )
    session.add(document)
    session.flush()
    session.add(
        DocumentDetail(
            document_id=document.id,
            body_text="名单见附件",
            fetched_at=now,
            status="ok",
            final_url=page,
            attachments=[
                DocumentAttachment(position=position, name="名单", url=url, extension="xlsx")
                for position, url in enumerate((attachment, *more))
            ],
        )
    )
    for url, kind, record in (
        (page, "detail", page_record),
        (attachment, "attachment", attachment_record),
    ):
        if record:
            session.add(
                ListParse(
                    document_id=document.id,
                    source_url=url,
                    source_kind=kind,
                    status=record[0],
                    failure_reason=record[1],
                    entry_count=1 if record[0] == "ok" else 0,
                    attempted_at=now - timedelta(days=3),
                )
            )
    session.commit()
    return document


_PAGE_TABLE = (
    "<html><body><table><tr><td>序号</td><td>承担单位</td></tr>"
    "<tr><td>1</td><td>示例乙材料有限公司</td></tr></table></body></html>"
)


def test_attachment_and_detail_page_are_reread(session) -> None:
    """详情页、附件以前都没读出的：都按现在的规则重读一次（独立审阅 12/08 补的用例）。"""
    page = "https://kjt.example.gov.cn/art/2026/11/2/art_1.html"
    attachment = "https://kjt.example.gov.cn/files/2026-att.xlsx"
    document = _notice(
        session, page, attachment, ("empty", LEGACY_NO_TABLE), ("empty", LEGACY_NO_TABLE)
    )
    fake = FakeFetcher(
        {
            page: FetchResult(page, "ok", final_url=page, text=_PAGE_TABLE),
            attachment: _ok(attachment, _PROJECTS),
        }
    )

    report = parse_lists(session, fetcher=fake)
    assert sorted(fake.calls) == sorted([page, attachment])
    assert report.rereads == 2
    records = session.query(ListParse).filter_by(document_id=document.id).all()
    assert {(r.source_kind, r.status) for r in records} == {("detail", "ok"), ("attachment", "ok")}
    assert sorted(e.name for e in session.query(ListEntry)) == sorted(
        ["示例乙材料有限公司", "示例智能科技有限公司"]
    )


@pytest.mark.parametrize("http_429", [False, True])
def test_throttled_attachment_pauses_the_site(session, http_429) -> None:
    """附件被"访问过于频繁"挡回（12/08 浙江就是附件这条路）、或者回 HTTP 429：同一网站的下一个附件
    这一轮不下、不写库、算在"待下次"里，后面通知的详情页在这个网站上的也不去；别的网站照常，下一轮
    再读（独立审阅 12/08 第四轮；429 是两位审阅第五、七轮提的）。"""
    page = "https://www.example.gov.cn/art/2026/11/2/art_3.html"
    first = "https://kjt.example.gov.cn/files/2026-q1.xlsx"
    second = "https://kjt.example.gov.cn/files/2026-q2.xlsx"
    blocked_page = "https://kjt.example.gov.cn/art/2026/11/2/art_4.html"
    other = "https://www.example.gov.cn/files/2026-q3.xlsx"
    _notice(session, page, first, more=(second,))
    _notice(session, blocked_page, other)
    fake = FakeFetcher(
        {
            page: FetchResult(page, "ok", final_url=page, text="<p>名单见附件</p>"),
            first: (
                FetchResult(first, "http_error", final_url=first, http_status=429, error="HTTP 429")
                if http_429
                else FetchResult(first, "ok", final_url=first, text="访问过于频繁，请稍后再试")
            ),
            second: _ok(second, _PROJECTS),
            blocked_page: FetchResult(blocked_page, "ok", final_url=blocked_page, text=_PAGE_TABLE),
            other: _ok(other, _PROJECTS),
        }
    )

    report = parse_lists(session, fetcher=fake)
    assert fake.calls == [page, first, other]
    assert (report.attachments_fetched, report.attachments_deferred) == (2, 1)
    written = {record.source_url for record in session.query(ListParse)}
    assert written == {page, first, other}

    report = parse_lists(session, fetcher=fake)
    assert fake.calls == [page, first, other, second, blocked_page]
    assert (report.attachments_fetched, report.attachments_deferred) == (1, 0)
    assert sorted(e.name for e in session.query(ListEntry)) == sorted(
        ["示例智能科技有限公司", "示例智能科技有限公司", "示例乙材料有限公司"]
    )


@pytest.mark.parametrize("http_429", [False, True])
def test_throttled_before_is_tried_last(session, http_429) -> None:
    """上一次被"访问过于频繁"挡回（或回 429）的网址：这一轮放到最后再试，同一网站上没被挡过的先读——
    不会每一轮都先试它、一挡回就停站，让这个网站后面的一直读不到（独立审阅 12/08 第八轮）。再被挡回
    照样停这个网站：网站一直嫌快时每轮只被挡回一次，不会越试越多（agy 审阅 12/08 第十轮）。几个都被
    挡过的，上次试得早的先试，轮流来；附件题录里重复列了的只试一次。"""
    page = "https://www.example.gov.cn/art/2026/11/2/art_5.html"
    newer = "https://kjt.example.gov.cn/files/2026-s1.xlsx"
    older = "https://kjt.example.gov.cn/files/2026-s2.xlsx"
    fresh = "https://kjt.example.gov.cn/files/2026-s3.xlsx"
    document = _notice(
        session,
        page,
        newer,
        attachment_record=("failed", THROTTLED_REASON),
        more=(older, fresh, newer),
    )
    session.add(
        ListParse(
            document_id=document.id,
            source_url=older,
            source_kind="attachment",
            status="failed",
            failure_reason=THROTTLED_REASON,
            entry_count=0,
            attempted_at=datetime.now(UTC) - timedelta(days=5),
        )
    )
    session.commit()

    def throttled(url: str) -> FetchResult:
        if http_429:
            return FetchResult(url, "http_error", final_url=url, http_status=429, error="HTTP 429")
        return FetchResult(url, "ok", final_url=url, text="访问过于频繁，请稍后再试")

    fake = FakeFetcher(
        {
            page: FetchResult(page, "ok", final_url=page, text="<p>名单见附件</p>"),
            newer: throttled(newer),
            older: throttled(older),
            fresh: _ok(fresh, _PROJECTS),
        }
    )

    report = parse_lists(session, fetcher=fake)
    assert fake.calls == [page, fresh, older]
    assert (report.attachments_fetched, report.attachments_deferred) == (2, 1)
    records = {record.source_url: record for record in session.query(ListParse)}
    assert records[fresh].status == "ok"
    assert records[older].failure_reason == records[newer].failure_reason == THROTTLED_REASON

    # 下一轮（过了 6 小时）：这一轮没轮到的先试（上次试得早），读成了；接着试另一个
    records[older].attempted_at = datetime.now(UTC) - timedelta(hours=7)
    session.commit()
    fake.responses[newer] = _ok(newer, _PROJECTS)
    report = parse_lists(session, fetcher=fake)
    assert fake.calls[3:] == [newer, older]
    assert (report.attachments_fetched, report.attachments_deferred) == (2, 0)
    assert session.query(ListParse).filter_by(source_url=newer).one().status == "ok"


def test_other_failures_are_tried_in_the_usual_order(session) -> None:
    """只有上一次被挡回的放到最后：别的原因没读成的（"抓取失败：http_error"）照原来的顺序先试，不会
    排到同一网站这一轮回 429 的附件后面、被停站耽误（合规审阅 12/08 第十一轮补的例子）。"""
    first_page = "https://www.example.gov.cn/art/2026/11/2/art_21.html"
    first = "https://kjt.example.gov.cn/files/2026-o1.xlsx"
    second_page = "https://www.example.gov.cn/art/2026/11/2/art_22.html"
    second = "https://kjt.example.gov.cn/files/2026-o2.xlsx"
    _notice(session, first_page, first, attachment_record=("failed", "抓取失败：http_error"))
    _notice(session, second_page, second)
    fake = FakeFetcher(
        {
            first_page: FetchResult(first_page, "ok", final_url=first_page, text="<p>见附件</p>"),
            first: _ok(first, _PROJECTS),
            second_page: FetchResult(
                second_page, "ok", final_url=second_page, text="<p>见附件</p>"
            ),
            second: FetchResult(
                second, "http_error", final_url=second, http_status=429, error="HTTP 429"
            ),
        }
    )

    report = parse_lists(session, fetcher=fake)
    assert fake.calls == [first_page, first, second_page, second]
    assert (report.attachments_fetched, report.attachments_deferred) == (2, 0)
    assert session.query(ListParse).filter_by(source_url=first).one().status == "ok"


def test_same_file_in_two_notices_is_tried_for_both(session) -> None:
    """两份通知挂着同一个附件网址、上一次都被挡回：放到最后再试时两份通知各试一次（记录是各自的），
    不会只试第一份（合规审阅 12/08 第十一轮补的例子）。"""
    first_page = "https://www.example.gov.cn/art/2026/11/2/art_23.html"
    second_page = "https://www.example.gov.cn/art/2026/11/2/art_24.html"
    same = "https://kjt.example.gov.cn/files/2026-o3.xlsx"
    for page in (first_page, second_page):
        _notice(session, page, same, attachment_record=("failed", THROTTLED_REASON))
    fake = FakeFetcher(
        {
            first_page: FetchResult(first_page, "ok", final_url=first_page, text="<p>见附件</p>"),
            second_page: FetchResult(
                second_page, "ok", final_url=second_page, text="<p>见附件</p>"
            ),
            same: _ok(same, _PROJECTS),
        }
    )

    report = parse_lists(session, fetcher=fake)
    assert fake.calls == [first_page, second_page, same, same]
    assert (report.attachments_fetched, report.attachments_deferred) == (2, 0)
    records = session.query(ListParse).filter_by(source_url=same).all()
    assert [record.status for record in records] == ["ok", "ok"]


def test_throttled_file_and_cut_pdf_are_tried_last(session) -> None:
    """网址直接是文件的通知也一样：上一次被挡回的放到最后；以前被截断、还没重读成的 PDF 也放到最后
    （被挡回时原来的状态和原因照旧，认不出是被挡回的；agy 审阅 12/08 第十轮）。"""
    stuck = "https://kjt.example.gov.cn/files/2026-t1.xlsx"
    cut = "https://kjt.example.gov.cn/files/2026-t2.pdf"
    fresh = "https://kjt.example.gov.cn/files/2026-t3.xlsx"
    _direct_list(session, stuck, date(2026, 11, 2), "failed", THROTTLED_REASON)
    cut_document = _direct_list(
        session, cut, date(2026, 11, 2), "ok", "PDF 共1500页，仅解析前500页"
    )
    _direct_list(session, fresh, date(2026, 11, 2))
    throttled = {
        url: FetchResult(url, "ok", final_url=url, text="访问过于频繁，请稍后再试")
        for url in (stuck, cut)
    }
    fake = FakeFetcher({**throttled, fresh: _ok(fresh, _PROJECTS)})

    report = parse_lists(session, fetcher=fake)
    assert fake.calls == [fresh, stuck]
    assert (report.attachments_fetched, report.attachments_deferred) == (2, 1)

    report = parse_lists(session, fetcher=fake)
    assert fake.calls == [fresh, stuck, cut]
    assert (report.attachments_fetched, report.attachments_deferred) == (1, 0)
    record = session.query(ListParse).filter_by(document_id=cut_document.id).one()
    assert (record.status, record.failure_reason) == ("ok", "PDF 共1500页，仅解析前500页")
    # 6 小时内不再试
    parse_lists(session, fetcher=fake)
    assert fake.calls == [fresh, stuck, cut]


def test_throttled_detail_page_is_tried_last(session) -> None:
    """详情页上一次被挡回的也放到最后，同一网站上的附件先读；详情页不算下载名额（agy 审阅 12/08
    第十轮）。"""
    page = "https://kjt.example.gov.cn/art/2026/11/2/art_7.html"
    attachment = "https://kjt.example.gov.cn/files/2026-t4.xlsx"
    _notice(session, page, attachment, page_record=("failed", THROTTLED_REASON))
    fake = FakeFetcher(
        {
            page: FetchResult(page, "ok", final_url=page, text="访问过于频繁，请稍后再试"),
            attachment: _ok(attachment, _PROJECTS),
        }
    )

    report = parse_lists(session, fetcher=fake)
    assert fake.calls == [attachment, page]
    assert (report.attachments_fetched, report.attachments_deferred) == (1, 0)


def test_tried_last_counts_toward_the_attachment_limit(session) -> None:
    """放到最后再试的文件也占下载名额：名额用完的留到下一轮，算在"待下次"里。"""
    stuck = "https://kjt.example.gov.cn/files/2026-t5.xlsx"
    fresh = "https://kjt.example.gov.cn/files/2026-t6.xlsx"
    _direct_list(session, stuck, date(2026, 11, 2), "failed", THROTTLED_REASON)
    _direct_list(session, fresh, date(2026, 11, 2))
    fake = FakeFetcher({stuck: _ok(stuck, _PROJECTS), fresh: _ok(fresh, _PROJECTS)})

    report = parse_lists(session, fetcher=fake, attachment_limit=1)
    assert fake.calls == [fresh]
    assert (report.attachments_fetched, report.attachments_deferred) == (1, 1)
    report = parse_lists(session, fetcher=fake, attachment_limit=1)
    assert fake.calls == [fresh, stuck]
    assert (report.attachments_fetched, report.attachments_deferred) == (1, 0)


@pytest.mark.parametrize("status", [404, 503])
def test_other_http_errors_do_not_pause_the_site(session, status) -> None:
    """附件回 404、503 这类别的 HTTP 错误：只记这个附件抓取失败，不停这个网站，同一网站的下一个
    附件照常下（独立审阅 12/08 第八轮补的例子）。"""
    page = "https://www.example.gov.cn/art/2026/11/2/art_6.html"
    first = "https://kjt.example.gov.cn/files/2026-e1.xlsx"
    second = "https://kjt.example.gov.cn/files/2026-e2.xlsx"
    _notice(session, page, first, more=(second,))
    error = FetchResult(first, "http_error", final_url=first, http_status=status, error="HTTP")
    fake = FakeFetcher(
        {
            page: FetchResult(page, "ok", final_url=page, text="<p>名单见附件</p>"),
            first: error,
            second: _ok(second, _PROJECTS),
        }
    )

    report = parse_lists(session, fetcher=fake)
    assert fake.calls == [page, first, second]
    assert (report.attachments_fetched, report.attachments_deferred) == (2, 0)
    record = session.query(ListParse).filter_by(source_url=first).one()
    assert (record.status, record.failure_reason) == ("failed", "抓取失败：http_error")


def test_deadline_on_a_normal_read_is_saved_like_main(session) -> None:
    """平常读（不是重读）时到了这一轮的期限：和 main 一样记抓取失败、6 小时后再试，算下载过（独立
    审阅 12/08 第八轮补的例子；线上读名单的取页器不设期限）。"""
    url = "https://kjt.example.gov.cn/files/2026-late.xlsx"
    document = _direct_list(session, url, date(2026, 11, 2))
    fake = FakeFetcher({url: FetchResult(url, "deadline", final_url=url, error="到了这一轮的期限")})

    report = parse_lists(session, fetcher=fake)
    assert (report.attachments_fetched, report.attachments_deferred) == (1, 0)
    record = session.query(ListParse).filter_by(document_id=document.id).one()
    assert (record.status, record.failure_reason) == ("failed", "抓取失败：deadline")


def test_reread_skips_a_record_that_changed(session) -> None:
    """要重读的清单里那条记录在读之前已经变了（这一轮别处读过，不再是要重读的那几种）：不读、不占
    名额（独立审阅 12/08 第八轮补的例子）。"""
    url = "https://kjt.example.gov.cn/files/2026-changed.xlsx"
    document = _direct_list(session, url, date(2026, 11, 2), "ok", None)
    info = list_service.classify_title(document.title, None)
    fake = FakeFetcher({url: _ok(url, _PROJECTS)})
    item = (document, info, url, "xlsx", "detail")
    assert list_service._reread(session, [item], fake, None, list_service._AIStats()) == (0, 0)
    assert fake.calls == []


def test_detail_page_is_not_reread_when_names_are_in_attachments(session) -> None:
    """附件里已经读出企业名的通知，详情页本身不重读（页面上的表格多半是排版用的）。"""
    page = "https://kjt.example.gov.cn/art/2026/11/2/art_2.html"
    attachment = "https://kjt.example.gov.cn/files/2026-att2.xlsx"
    document = _notice(session, page, attachment, ("empty", LEGACY_NO_TABLE), ("ok", None))
    session.add(
        ListEntry(
            document_id=document.id,
            source_url=attachment,
            name="示例智能科技有限公司",
            normalized_name="示例智能科技有限公司",
            credit_code=None,
            sequence="1",
            category="科技项目",
            batch=None,
            region=None,
        )
    )
    session.commit()
    fake = FakeFetcher({page: FetchResult(page, "ok", final_url=page, text=_PAGE_TABLE)})

    report = parse_lists(session, fetcher=fake)
    assert fake.calls == []
    assert (report.rereads, report.rereads_pending) == (0, 0)
    record = session.query(ListParse).filter_by(document_id=document.id, source_url=page).one()
    assert (record.status, record.failure_reason) == ("empty", LEGACY_NO_TABLE)
