"""文字名单（lists/text_list.py）：没有附件的名单公示，正文里一行一个单位名。读法本身和接进读名单的
流程（只读没附件的详情页、表格读不出才读、以前按表格读不出的重读一次、不会一直重读）。单位名都是
编的。"""

from datetime import UTC, date, datetime, timedelta

import pytest

from youju.crawler.fetcher import FetchResult
from youju.lists import service as list_service
from youju.lists.parser import AttachmentParse, _org_name
from youju.lists.service import (
    LEGACY_NO_TABLE,
    NO_TABLE,
    NO_TABLE_OR_TEXT,
    PROTECTED,
    THROTTLED_REASON,
    parse_lists,
)
from youju.lists.text_list import _body_lines, parse_text_list, text_list_entries
from youju.models import (
    Document,
    DocumentAttachment,
    DocumentDetail,
    ListEntry,
    ListParse,
    Source,
)

PAGE_URL = "https://kjt.example.gov.cn/art/2026/11/2/art_1.html"
ATTACHMENT_URL = "https://kjt.example.gov.cn/files/2026-list.xlsx"


def _page(*paragraphs: str, table: str = "") -> str:
    body = "".join(f"<p>{text}</p>" for text in paragraphs)
    return (
        "<html><head><title>2026年示例科技企业名单公示</title></head><body>"
        '<div class="nav"><a href="/">首页</a><a href="/a">示例省科技评估中心</a></div>'
        f'<div class="article"><h1>2026年示例科技企业名单公示</h1>{body}{table}'
        "<p>公示时间：2026年11月2日至11月8日。</p><p>联系单位：示例省科技评估中心</p>"
        "<p>示例省科学技术厅</p><p>2026年11月2日</p></div>"
        '<div class="footer">主办单位：示例省科学技术厅</div></body></html>'
    )


TEXT_PAGE = _page(
    "经企业申报、专家评审，现将拟认定名单公示如下：",
    "1．示例甲科技有限公司",
    "2．示例乙材料有限公司（示例市）",
    "3．示例丙研究院",
)
PLAIN_PAGE = _page("经企业申报、专家评审，拟认定的企业名单另行公布。")


def test_text_list_reads_numbered_lines() -> None:
    entries = parse_text_list(TEXT_PAGE, PAGE_URL)
    assert [(e.name, e.sequence, e.region) for e in entries] == [
        ("示例甲科技有限公司", "1", None),
        ("示例乙材料有限公司", "2", "示例市"),
        ("示例丙研究院", "3", None),
    ]


def test_text_list_skips_page_chrome_contacts_and_signature() -> None:
    """导航、页尾的主办单位、联系单位、落款都不读；没有逐行列出的单位就是空的。"""
    assert parse_text_list(PLAIN_PAGE, PAGE_URL) == []


def test_text_list_does_not_read_table_text() -> None:
    """表格归 parse_html_tables 读：抽正文时表格一行连成一句、格里分段的一格一行（"1张某某"
    "示例甲大学"），按行读会把个人名单里的单位读进来。"""
    table = (
        "<table><tr><td>序号</td><td>姓名</td><td>单位</td></tr>"
        "<tr><td>1</td><td><p>张某某</p></td><td><p>示例甲大学</p></td></tr>"
        "<tr><td>2</td><td><p>李某某</p></td><td><p>示例乙科技有限公司</p></td></tr></table>"
    )
    page = _page("经个人申报、单位推荐，现将拟入选人员名单公示如下：", table=table)
    assert parse_text_list(page, PAGE_URL) == []


def test_text_list_empty_page() -> None:
    assert parse_text_list("", PAGE_URL) == []
    assert parse_text_list("<html><body></body></html>", PAGE_URL) == []


def test_body_lines_mark_table_text_after_comments_and_line_breaks() -> None:
    """表格里注释后面的字、格里换了行的字也当表格里的字（agy 审阅 12/09）。"""
    table = (
        "<table><tr><td>1</td><td><p>张某某</p></td><td><p><!-- 注 -->示例甲大学</p></td></tr>"
        "<tr><td>2</td><td>李某某</td><td>\n示例乙有限公司\n</td></tr></table>"
    )
    lines = _body_lines(_page("名单如下：", table=table), PAGE_URL)
    assert "示例甲大学" not in lines
    assert "示例乙有限公司" not in lines


def test_body_lines_read_one_column_tables_as_text() -> None:
    """只有一列的表格不当数据表格：一格一个单位的名单、装着整篇短公示的排版表格都照正文读（agy 审阅
    12/09）。"""
    names = "<table><tr><td>示例甲有限公司</td></tr><tr><td>示例乙有限公司</td></tr></table>"
    page = _page("经企业申报、专家评审，现将有关情况公示。", "拟认定名单如下：", table=names)
    assert [entry.name for entry in parse_text_list(page, PAGE_URL)] == [
        "示例甲有限公司",
        "示例乙有限公司",
    ]
    layout = (
        "<table><tr><td><p>现将拟认定名单公示如下：</p><p>1．示例丙有限公司</p>"
        "<p>2．示例丁有限公司</p></td></tr></table>"
    )
    lines = _body_lines(_page(table=layout), PAGE_URL)
    assert "1．示例丙有限公司" in lines
    assert "2．示例丁有限公司" in lines


def test_text_list_reads_xhtml_with_encoding_declaration() -> None:
    """带 XML 编码声明的 XHTML：先去掉声明再读（lxml 不收带声明的字符串）。"""
    for prefix in ("", "\ufeff"):
        page = prefix + '<?xml version="1.0" encoding="utf-8"?>' + TEXT_PAGE
        assert [entry.name for entry in parse_text_list(page, PAGE_URL)] == [
            "示例甲科技有限公司",
            "示例乙材料有限公司",
            "示例丙研究院",
        ]


def test_body_lines_mark_tables_with_long_cells() -> None:
    """格里写着长段事迹的个人名单也是数据表格。"""
    story = "示例事迹" * 60
    table = (
        "<table><tr><td>序号</td><td>姓名</td><td>单位</td><td>事迹</td></tr>"
        f"<tr><td>1</td><td><p>张某某</p></td><td><p>示例甲大学</p></td><td>{story}</td></tr>"
        f"<tr><td>2</td><td><p>李某某</p></td><td><p>示例乙有限公司</p></td><td>{story}</td></tr>"
        "</table>"
    )
    lines = _body_lines(_page("名单如下：", table=table), PAGE_URL)
    assert "示例甲大学" not in lines
    assert "示例乙有限公司" not in lines


# 按行的规则（text_list_entries）："" 是断开（网页上的表格换成了断开）。单位名用和流程一样的校验
# （_org_name）。用例由 agy 起草
# 超过 200 字（_MAX_LINE）的导语，里面点名整份个人名单
_LONG_INTRO = (
    "根据《关于开展2026年示例省评选表彰工作的通知》要求，经各地各部门逐级推荐、资格审查、专家"
    "评审、征求有关部门意见和领导小组审议，现将2026年示例省先进个人名单予以公示。公示期为2026"
    "年11月2日至11月8日。公示期间如有异议，请以书面形式向评选表彰工作领导小组办公室反映，反映"
    "情况须客观真实，以单位名义反映的材料需加盖单位公章，以个人名义反映的材料应署实名并提供有"
    "效联系方式，以便核实和反馈有关情况。"
)

# 超过 200 字的异议说明，末尾是块头
_LONG_HEAD = (
    "公示期间，任何单位和个人如对公示对象有异议，可以书面形式反映，反映情况须客观真实，以单位"
    "名义反映的材料需加盖单位公章，以个人名义反映的材料应署实名并提供有效联系方式，匿名反映的"
    "不予受理。反映情况应实事求是，不得借机诬告陷害，经核实确有问题的将按规定处理，公示结果将"
    "在适当范围内予以通报，反映材料请注明联系方式以便回复，逾期或不符合要求的反映不予受理，对"
    "反映人和反映内容将严格保密，如需当面反映的请提前预约，请向以下受理单位反映："
)

# 导语和"任何单位和个人如有异议"在同一段
_SAME_PARA = (
    "现将2026年示例省先进个人名单予以公示，公示期为2026年11月2日至11月8日。公示期间，任何单位"
    "和个人如有异议，请以书面形式反映。"
)

_READ = [
    pytest.param(
        [
            "附件",
            "示例市重点企业名单",
            "（排名不分先后）",
            "示例甲有限公司",
            "示例乙中心（示例乙科技有限公司）",
            "示例丙有限公司（示例市示范批复）",
            "示例丁创新基地",
        ],
        [
            ("示例甲有限公司", None, None),
            ("示例乙中心", None, None),
            ("示例丙有限公司", None, None),
            ("示例丁创新基地", None, None),
        ],
        id="附件下不带序号的单位，去掉末尾的说明",
    ),
    pytest.param(
        [
            "根据有关规定，现公示如下。",
            "1.示例市甲基金会",
            "2．示例乙协会",
            "3、示例丙科技有限公司",
            "（4）示例丁研究所",
            "公示期为五个工作日。",
        ],
        [
            ("示例市甲基金会", "1", None),
            ("示例乙协会", "2", None),
            ("示例丙科技有限公司", "3", None),
            ("示例丁研究所", "4", None),
        ],
        id="正文里几种阿拉伯序号的写法",
    ),
    pytest.param(
        [
            "附件：",
            "拟认定名单",
            "1. 示例甲有限公司（示例县）",
            "2. 示例乙有限公司（递补）",
            "3. 示例丙学校有限公司（初级/中级）",
        ],
        [
            ("示例甲有限公司", "1", "示例县"),
            ("示例乙有限公司", "2", None),
            ("示例丙学校有限公司", "3", None),
        ],
        id="末尾括号里是地区的记地区，别的说明去掉",
    ),
    pytest.param(
        [
            "一、市级示范中心（1家）",
            "示例甲有限公司",
            "二、示范门店（3家）",
            "示例甲便利店",
            "示例乙百货有限公司示例分公司",
            "示例丙小卖店",
        ],
        [
            ("示例甲有限公司", None, None),
            ("示例乙百货有限公司示例分公司", None, None),
        ],
        id="带家数的分组标题，店不读",
    ),
    pytest.param(
        [
            "附件:",
            "重点企业名单",
            "一、新增认定（共3家）：",
            "示例市（2家）：",
            "示例甲有限公司",
            "示例乙有限公司",
            "示例示范区（1家）：",
            "示例丙科技有限公司",
        ],
        [
            ("示例甲有限公司", None, "示例市"),
            ("示例乙有限公司", None, "示例市"),
            ("示例丙科技有限公司", None, "示例示范区"),
        ],
        id="地区分组标题，下面的单位记这个地区",
    ),
    pytest.param(
        [
            "附件",
            "省级示范厂名单",
            "序号",
            "企业名称",
            "地区",
            "1",
            "示例甲（集团）有限公司",
            "示例市",
            "2",
            "示例乙有限责任公司",
            "示例州",
        ],
        [
            ("示例甲（集团）有限公司", "1", "示例市"),
            ("示例乙有限责任公司", "2", "示例州"),
        ],
        id="一格一行：单独一行的序号、后面一行的地区",
    ),
    pytest.param(
        [
            "为做好年度核查，现公布结果。",
            "一、示例甲股份有限公司",
            "二、示例乙合伙企业（有限合伙）",
            "三、示例丙合伙企业（有限合伙）及管理公司",
            "请按规定办理。",
        ],
        [
            ("示例甲股份有限公司", "一", None),
            ("示例乙合伙企业（有限合伙）", "二", None),
            ("示例丙合伙企业（有限合伙）及管理公司", "三", None),
        ],
        id="中文序号的单位，留着（有限合伙）",
    ),
    pytest.param(
        [
            "附件1",
            "年检名单",
            "1.示例甲学校有限公司",
            "2.示例乙学院",
            "附件2",
            "复核名单",
            "1.示例甲学校有限公司（复核）",
            "2.示例丙学校有限公司（优秀）",
        ],
        [
            ("示例甲学校有限公司", "1", None),
            ("示例乙学院", "2", None),
            ("示例丙学校有限公司", "2", None),
        ],
        id="几个附件，同一单位只记一次",
    ),
    pytest.param(
        [
            "一、2025年认定单位",
            "1.示例甲学会",
            "二、2026年认定单位",
            "1.示例乙促进会",
            "2.示例丙协会",
        ],
        [
            ("示例甲学会", "1", None),
            ("示例丙协会", "2", None),
        ],
        id="中文序号的分组下只有一条也读，促进会不读",
    ),
    pytest.param(
        [
            "附件",
            "先进集体和个人名单",
            "一、先进个人",
            "1.示例甲医院",
            "二、先进集体",
            "1.示例乙有限公司",
            "2.示例丙研究中心",
        ],
        [
            ("示例乙有限公司", "1", None),
            ("示例丙研究中心", "2", None),
        ],
        id="先个人后集体，个人那一段不读",
    ),
    pytest.param(
        ["附件", "拟认定企业名单", "1. 示例甲科技有限公司", "主办单位：", "示例省科技评估中心"],
        [("示例甲科技有限公司", "1", None)],
        id="页尾 主办单位：下一行的单位不读",
    ),
    pytest.param(
        [
            "拟认定名单",
            "示例甲有限公司",
            "示例乙有限公司",
            "示例省科技评估中心",
            "二〇二六年十一月二日",
        ],
        [("示例甲有限公司", None, None), ("示例乙有限公司", None, None)],
        id="中文日期上面的落款不读",
    ),
    pytest.param(
        ["附件", "拟认定名单", "1.示例人员培训中心", "2.示例乙有限公司"],
        [("示例人员培训中心", "1", None), ("示例乙有限公司", "2", None)],
        id="单位名里带 人员 两个字照读",
    ),
    pytest.param(
        ["附件", "拟认定名单", "示例甲有限公司", "信息来源：", "示例省科技评估中心"],
        [("示例甲有限公司", None, None)],
        id="信息来源：下一行的单位不读",
    ),
    pytest.param(
        ["附件", "拟认定名单", "示例甲有限公司", "发布机构：", "示例省科技评估中心"],
        [("示例甲有限公司", None, None)],
        id="发布机构：下一行的单位不读",
    ),
    pytest.param(
        [
            "附件",
            "先进集体和先进个人名单",
            "一、先进集体",
            "1. 示例甲有限公司",
            "2. 示例乙研究院",
            "二、先进个人",
            "1. 示例丙医院",
        ],
        [("示例甲有限公司", "1", None), ("示例乙研究院", "2", None)],
        id="先进集体和先进个人名单，只读先进集体那一段",
    ),
    pytest.param(
        ["附件", "示例省工匠培育基地名单", "1. 示例甲有限公司", "2. 示例乙学院"],
        [("示例甲有限公司", "1", None), ("示例乙学院", "2", None)],
        id="工匠培育基地名单是单位",
    ),
    pytest.param(
        ["经企业申报、联系单位推荐，拟认定以下企业：", "1. 示例甲有限公司", "2. 示例乙有限公司"],
        [("示例甲有限公司", "1", None), ("示例乙有限公司", "2", None)],
        id="导语里提到联系单位照读",
    ),
    pytest.param(
        [
            "现将拟认定企业名单公示如下（公示期：5个工作日）：",
            "1. 示例甲有限公司",
            "2. 示例乙有限公司",
        ],
        [("示例甲有限公司", "1", None), ("示例乙有限公司", "2", None)],
        id="导语括号里写着公示期照读",
    ),
    pytest.param(
        [
            "附件",
            "一、示例市",
            "1. 示例甲有限公司",
            "2. 示例乙有限公司",
            "二、示例县",
            "1. 示例丙有限公司",
        ],
        [
            ("示例甲有限公司", "1", None),
            ("示例乙有限公司", "2", None),
            ("示例丙有限公司", "1", None),
        ],
        id="中文序号的分组下面是带序号的单位",
    ),
    pytest.param(
        ["拟认定名单", "示例甲有限公司", "示例乙有限公司", "示例省科技厅", "二O二六年十一月二日"],
        [("示例甲有限公司", None, None), ("示例乙有限公司", None, None)],
        id="中文日期写成二O二六年，上面的落款不读",
    ),
    pytest.param(
        ["附件", "拟认定名单", "1. 示例甲有限公司", "（三）联系方式", "示例省科技评估中心"],
        [("示例甲有限公司", "1", None)],
        id="带序号的 联系方式 下面的单位不读",
    ),
    pytest.param(
        [
            "2026年示例省先进个人名单",
            "1. 张某某",
            "示例省人力资源和社会保障厅",
            "2026年11月2日",
            "拟认定名单",
            "1. 示例乙有限公司",
            "2. 示例丙有限公司",
        ],
        [("示例乙有限公司", "1", None), ("示例丙有限公司", "2", None)],
        id="日期行以后个人那一段结束",
    ),
    pytest.param(
        [
            "附件",
            "拟认定名单",
            "1. 示例甲有限公司",
            "（三）联系方式",
            "1. 示例市人才服务中心",
            "2. 示例市科技评估中心",
        ],
        [("示例甲有限公司", "1", None)],
        id="联系方式这一节下面带序号的单位不读",
    ),
    pytest.param(
        [
            "附件",
            "拟认定名单",
            "1. 示例甲有限公司",
            "二、受理单位",
            "1. 示例市人才服务中心",
            "2. 示例市科技评估中心",
        ],
        [("示例甲有限公司", "1", None)],
        id="受理单位这一节下面带序号的单位不读",
    ),
    pytest.param(
        [
            "经评审，现将拟认定企业名单特此公示如下：",
            "1. 示例甲科技有限公司",
            "2. 示例乙材料有限公司",
        ],
        [("示例甲科技有限公司", "1", None), ("示例乙材料有限公司", "2", None)],
        id="导语写着特此公示如下照读",
    ),
    pytest.param(
        [
            "经评审，拟认定以下企业，公示期5个工作日：",
            "1. 示例甲科技有限公司",
            "2. 示例乙材料有限公司",
        ],
        [("示例甲科技有限公司", "1", None), ("示例乙材料有限公司", "2", None)],
        id="导语末尾写着公示期照读",
    ),
    pytest.param(
        [
            "发布单位：",
            "示例省科学技术厅",
            "根据有关规定，现公示如下。",
            "1. 示例甲科技有限公司",
            "2. 示例乙材料有限公司",
        ],
        [("示例甲科技有限公司", "1", None), ("示例乙材料有限公司", "2", None)],
        id="页面顶上的 发布单位：不挡后面的名单",
    ),
    pytest.param(
        ["作者：办公室", "拟认定名单", "1. 示例甲有限公司", "2. 示例乙有限公司"],
        [("示例甲有限公司", "1", None), ("示例乙有限公司", "2", None)],
        id="页面顶上的 作者：不当个人名单",
    ),
    pytest.param(
        [
            "附件",
            "先进个人和先进集体名单",
            "一、先进个人：",
            "1. 张某某",
            "二、先进集体：",
            "1. 示例甲有限公司",
            "2. 示例乙有限公司",
        ],
        [("示例甲有限公司", "1", None), ("示例乙有限公司", "2", None)],
        id="带冒号的 二、先进集体：切回读单位",
    ),
    pytest.param(
        ["附件", "示例省教师发展中心名单", "1. 示例甲学院", "2. 示例乙学院"],
        [("示例甲学院", "1", None), ("示例乙学院", "2", None)],
        id="教师发展中心名单是单位",
    ),
    pytest.param(
        [
            "附件",
            "先进集体和先进工作者名单",
            "一、先进集体",
            "1. 示例甲有限公司",
            "二、先进工作者",
            "1. 示例乙医院",
            "2. 示例丙大学",
        ],
        [("示例甲有限公司", "1", None)],
        id="先进工作者那一段不读",
    ),
    pytest.param(
        ["附件", "示例省科技工作者之家名单", "1. 示例甲有限公司", "2. 示例乙研究院"],
        [("示例甲有限公司", "1", None), ("示例乙研究院", "2", None)],
        id="科技工作者之家名单是单位",
    ),
    pytest.param(
        [
            "发布时间：2026-11-02  来源：厅办公室  作者：办公室",
            "拟认定名单",
            "1. 示例甲科技有限公司",
            "2. 示例乙材料有限公司",
        ],
        [("示例甲科技有限公司", "1", None), ("示例乙材料有限公司", "2", None)],
        id="页面顶上一行发布信息带作者",
    ),
    pytest.param(
        [
            "浏览次数：100 作者：办公室",
            "拟认定名单",
            "1. 示例甲科技有限公司",
            "2. 示例乙材料有限公司",
        ],
        [("示例甲科技有限公司", "1", None), ("示例乙材料有限公司", "2", None)],
        id="作者：后面跟着字的不当个人名单",
    ),
    pytest.param(
        ["附件", "拟认定名单", "示例甲有限公司", "发布日期：2026-11-02", "示例乙有限公司"],
        [("示例甲有限公司", None, None)],
        id="发布日期这行结束名单",
    ),
    pytest.param(
        [
            "附件",
            "拟认定名单",
            "1. 示例甲有限公司",
            "二、异议受理单位及联系方式",
            "1. 示例市人才服务中心",
            "2. 示例市科技评估中心",
        ],
        [("示例甲有限公司", "1", None)],
        id="异议受理单位及联系方式这一节不读",
    ),
    pytest.param(
        [
            "附件",
            "拟认定名单",
            "1. 示例甲有限公司",
            "二、监督举报",
            "1. 示例市人才服务中心",
            "2. 示例市科技评估中心",
        ],
        [("示例甲有限公司", "1", None)],
        id="监督举报这一节不读",
    ),
    pytest.param(
        [
            "附件",
            "拟认定名单",
            "1. 示例甲有限公司",
            "受理单位（部门）：",
            "1. 示例市人才服务中心",
            "2. 示例市科技评估中心",
        ],
        [("示例甲有限公司", "1", None)],
        id="受理单位（部门）：下面不读",
    ),
    pytest.param(
        [
            "二、联系方式",
            "联系单位：示例省科技评估中心",
            "示例省科学技术厅",
            "2026年11月2日",
            "附件：2026年示例省重点企业名单",
            "示例市（2家）：",
            "示例甲科技有限公司",
            "示例乙材料有限公司",
        ],
        [("示例甲科技有限公司", None, "示例市"), ("示例乙材料有限公司", None, "示例市")],
        id="联系方式那一节到日期行为止",
    ),
    pytest.param(
        [
            "附件1",
            "先进个人名单",
            "1. 张某某",
            "示例甲医院",
            "附件2",
            "先进集体名单",
            "1. 示例乙有限公司",
            "2. 示例丙研究中心",
        ],
        [("示例乙有限公司", "1", None), ("示例丙研究中心", "2", None)],
        id="附件1个人名单、附件2集体名单",
    ),
    pytest.param(
        ["经个人申报、专家评审，现将拟认定名单公示。", "1. 示例甲有限公司", "2. 示例乙有限公司"],
        [("示例甲有限公司", "1", None), ("示例乙有限公司", "2", None)],
        id="句号导语只提到个人申报照读",
    ),
    pytest.param(
        ["现将示例省科技工作者之家名单公示如下。", "1. 示例甲有限公司", "2. 示例乙研究院"],
        [("示例甲有限公司", "1", None), ("示例乙研究院", "2", None)],
        id="句号导语点名科技工作者之家名单照读",
    ),
    pytest.param(
        [
            "现将先进集体和先进个人名单予以公示。",
            "一、先进集体",
            "1. 示例甲有限公司",
            "2. 示例乙研究院",
            "二、先进个人",
            "1. 示例丙医院",
        ],
        [("示例甲有限公司", "1", None), ("示例乙研究院", "2", None)],
        id="句号导语点名先进集体和先进个人名单",
    ),
    pytest.param(
        [
            "2026年示例省先进集体和劳动模范名单",
            "一、先进集体",
            "1. 示例甲有限公司",
            "2. 示例乙研究院",
            "二、劳动模范",
            "1. 示例丙医院（张三）",
        ],
        [("示例甲有限公司", "1", None), ("示例乙研究院", "2", None)],
        id="先进集体和劳动模范名单",
    ),
    pytest.param(
        [
            "拟认定名单",
            "1. 示例甲有限公司",
            "2. 示例乙有限公司",
            _LONG_HEAD,
            "1. 示例市人才服务中心",
            "2. 示例省科技评估中心",
        ],
        [("示例甲有限公司", "1", None), ("示例乙有限公司", "2", None)],
        id="很长的段落末尾是块头，下面不读",
    ),
    pytest.param(
        [
            "现将先进集体名单（附件1）和先进个人名单（附件2）予以公示。",
            "附件1",
            "1. 示例甲有限公司",
            "2. 示例乙研究院",
            "附件2",
            "先进个人名单",
            "1. 示例丙医院（张三）",
        ],
        [("示例甲有限公司", "1", None), ("示例乙研究院", "2", None)],
        id="导语点名先进集体名单（附件1）和先进个人名单（附件2）",
    ),
    pytest.param(
        [
            "附件：1. 先进集体名单",
            "2. 先进个人名单",
            "示例省总工会",
            "2026年11月2日",
            "附件1",
            "1. 示例甲有限公司",
            "2. 示例乙研究院",
        ],
        [("示例甲有限公司", "1", None), ("示例乙研究院", "2", None)],
        id="附件索引第二个是个人名单，附件1不带标题照读",
    ),
    pytest.param(
        [
            "附件1：先进集体名单",
            "附件2：先进个人名单",
            "示例省总工会",
            "2026年11月2日",
            "附件1",
            "1. 示例甲有限公司",
            "2. 示例乙研究院",
        ],
        [("示例甲有限公司", "1", None), ("示例乙研究院", "2", None)],
        id="附件索引附件2写着个人名单，附件1照读",
    ),
    pytest.param(
        [
            "附件1：先进个人名单",
            "附件2：先进集体名单",
            "示例省总工会",
            "2026年11月2日",
            "附件1",
            "1. 示例甲医院（张三）",
            "2. 示例乙大学（李四）",
            "附件2",
            "1. 示例丙有限公司",
            "2. 示例丁研究院",
        ],
        [("示例丙有限公司", "1", None), ("示例丁研究院", "2", None)],
        id="附件索引附件1写着个人名单，附件1不读、附件2读",
    ),
    pytest.param(
        [
            "2026年示例省先进个人名单",
            "1. 示例甲医院（张三）",
            "2026年示例省先进集体名单",
            "1. 示例乙有限公司",
            "2. 示例丙研究院",
        ],
        [("示例乙有限公司", "1", None), ("示例丙研究院", "2", None)],
        id="整份个人名单以后由先进集体名单标题换回来",
    ),
    pytest.param(
        [
            "2026年示例省先进个人名单",
            "1. 示例甲医院（张三）",
            "2026年示例省先进集体名单公示",
            "1. 示例乙有限公司",
            "2. 示例丙研究院",
        ],
        [("示例乙有限公司", "1", None), ("示例丙研究院", "2", None)],
        id="换回来的标题写着名单公示",
    ),
    pytest.param(
        [
            "拟认定名单",
            "1. 示例甲有限公司",
            "2. 示例乙有限公司",
            "二、受理投诉举报部门",
            "1. 示例市人才服务中心",
            "2. 示例省科技评估中心",
        ],
        [("示例甲有限公司", "1", None), ("示例乙有限公司", "2", None)],
        id="受理投诉举报部门这一节不读",
    ),
    pytest.param(
        [
            "经单位推荐、专家评审，现将拟认定的企业名单和个人名单予以公示。",
            "一、企业",
            "1. 示例甲有限公司",
            "2. 示例乙有限公司",
        ],
        [("示例甲有限公司", "1", None), ("示例乙有限公司", "2", None)],
        id="导语点名企业名单和个人名单",
    ),
    pytest.param(
        ["一、先进个人", "1. 示例甲医院（张三）", "附件", "1. 示例乙有限公司", "2. 示例丙有限公司"],
        [("示例乙有限公司", "1", None), ("示例丙有限公司", "2", None)],
        id="个人小节到附件头为止",
    ),
    pytest.param(
        [
            "一、先进个人",
            "1. 示例甲医院（张三）",
            "2026年11月2日",
            "拟认定名单",
            "1. 示例乙有限公司",
            "2. 示例丙有限公司",
        ],
        [("示例乙有限公司", "1", None), ("示例丙有限公司", "2", None)],
        id="个人小节到日期行为止",
    ),
    pytest.param(
        ["示例省教学名师工作室名单公示", "1. 示例甲学校", "2. 示例乙学院"],
        [("示例甲学校", "1", None), ("示例乙学院", "2", None)],
        id="名师工作室名单公示照读",
    ),
    pytest.param(
        ["2026年第一批高新技术企业拟认定名单公示", "示例甲有限公司", "示例乙有限公司"],
        [("示例甲有限公司", None, None), ("示例乙有限公司", None, None)],
        id="企业拟认定名单公示下面不带序号的单位",
    ),
    pytest.param(
        [
            "现将2026年示例省科技特派员拟入选人员名单予以公示。",
            "附件：派驻单位名单",
            "示例省科学技术厅",
            "2026年11月2日",
            "附件",
            "1. 示例甲有限公司",
            "2. 示例乙研究院",
        ],
        [("示例甲有限公司", "1", None), ("示例乙研究院", "2", None)],
        id="导语点名人员名单，附件索引写着单位名单的照读",
    ),
    pytest.param(
        [
            "2026年示例省先进集体名单和先进个人名单",
            "一、先进集体",
            "1. 示例甲有限公司",
            "2. 示例乙研究院",
            "二、先进个人",
            "1. 示例丙医院（张三）",
        ],
        [("示例甲有限公司", "1", None), ("示例乙研究院", "2", None)],
        id="标题写着先进集体名单和先进个人名单",
    ),
    pytest.param(
        [
            "2026年示例省先进个人名单和先进集体名单",
            "一、先进个人",
            "1. 示例丙医院（张三）",
            "二、先进集体",
            "1. 示例甲有限公司",
            "2. 示例乙研究院",
        ],
        [("示例甲有限公司", "1", None), ("示例乙研究院", "2", None)],
        id="标题写着先进个人名单和先进集体名单",
    ),
]

_NOT_READ = [
    pytest.param(
        [
            "关于公示结果的通知",
            "现将有关事项通知如下。",
            "示例市甲服务中心",
            "（示例市甲支队）",
            "2026年11月17日",
        ],
        id="日期上面的落款和括号里的副牌",
    ),
    pytest.param(
        [
            "示例甲中心、示例乙研究院：",
            "请遵照执行。",
            "抄送：示例丙大学、示例丁研究中心。",
        ],
        id="主送和抄送",
    ),
    pytest.param(
        [
            "公示期有异议请反映。",
            "受理单位：示例市人才服务中心",
            "联系地址：示例市示例路1号",
            "联系电话：XXXX-XXXXXX",
            "联系单位：示例甲研究院",
        ],
        id="受理单位和联系单位",
    ),
    pytest.param(
        [
            "发布日期:",
            "2026-11-17",
            "发布单位:",
            "示例市甲中心（示例市甲支队）",
            "来源： 示例市甲中心（示例市甲支队）",
        ],
        id="网页上的发布单位、来源",
    ),
    pytest.param(
        [
            "附件：1.示例甲有限公司",
            "2.示例乙研究中心",
            "示例市甲服务中心",
            "2026年10月13日",
        ],
        id="落款前的附件说明",
    ),
    pytest.param(
        [
            "关于2026年示例省示范企业名单的公示",
            "附件",
            "2026年省级工程技术研究中心",
            "第一部分 示范工厂（共5家）",
            "一、市级企业技术中心（2家）",
            "二、示范中心",
            "",
        ],
        id="标题和分组标题",
    ),
    pytest.param(
        [
            "一、示例甲基金会等26家单位有效期为五年。",
            "现认定示例乙机械厂等单位为示范基地。",
        ],
        id="句子里点名的单位",
    ),
    pytest.param(
        [
            "附件",
            "获奖名单",
            "1. 张三 示例甲医院",
            "2. 李四 示例乙大学",
            "3. 示例丙医院 王五",
            "4. 张三-示例丁研究所",
            "1张某某示例戊大学",
        ],
        id="个人名单：人名和单位在一行",
    ),
    pytest.param(
        [
            "附件",
            "获奖名单",
            "1",
            "张三",
            "示例甲大学",
            "2",
            "李四",
            "示例乙医院",
        ],
        id="个人名单：人名和单位分行、没有表头",
    ),
    pytest.param(
        [
            "附件",
            "高层次人才拟认定名单",
            "序号",
            "姓名",
            "单位",
            "1",
            "示例甲大学",
            "张三",
            "二、先进个人",
            "1.示例乙医院",
        ],
        id="个人名单：姓名列、先进个人一段",
    ),
    pytest.param(
        [
            "附件",
            "拟入选企业名单",
            "",
            "",
            "示例甲研究中心",
        ],
        id="表格后面的字不接着前面的名单读",
    ),
    pytest.param(
        [
            "网站导航：",
            "示例省人民政府网站",
            "示例市工信局",
            "示例省财政厅",
            "示例甲研究中心",
        ],
        id="网站导航里的链接",
    ),
    pytest.param(
        [
            "公示期间，如有异议请向以下受理单位反映：",
            "1. 示例市人才服务中心",
            "2. 示例市科技评估中心",
        ],
        id="受理单位下面带序号的几行",
    ),
    pytest.param(
        ["附件", "高层次人才拟认定名单", "示例市：", "1. 示例甲大学", "2. 示例乙医院"],
        id="人才名单里的地区分组",
    ),
    pytest.param(
        ["附件", "医院专家名单", "1. 示例甲医院", "2. 示例乙医院"],
        id="医院专家名单",
    ),
    pytest.param(
        ["附件", "获奖名单", "序号", "单位", "获奖人", "1", "示例甲大学", "张三"],
        id="获奖人一列",
    ),
    pytest.param(
        [
            "附件",
            "获奖名单",
            "序号",
            "单位、姓名",
            "1",
            "示例甲大学",
            "张三",
            "2",
            "示例乙医院",
            "李四",
        ],
        id="表头 单位、姓名",
    ),
    pytest.param(
        ["附件", "企业和事业单位高层次人才名单", "1. 示例甲有限公司", "2. 示例乙研究院"],
        id="企业和事业单位高层次人才名单",
    ),
    pytest.param(
        ["一、先进个人", "拟表彰名单：", "1. 示例甲医院", "2. 示例乙大学"],
        id="先进个人下面的 拟表彰名单：",
    ),
    pytest.param(
        [
            "2026年示例省先进个人名单",
            "经评审，现将名单公示如下。",
            "1. 示例甲医院",
            "2. 示例乙大学",
        ],
        id="先进个人名单后面隔一句话",
    ),
    pytest.param(
        ["2026年示例省先进个人名单", "", "1. 示例甲医院", "2. 示例乙大学"],
        id="先进个人名单后面隔一个表格",
    ),
    pytest.param(
        ["附件", "2026年示例省高层次人才拟入选名单", "1. 示例甲大学", "2. 示例乙医院"],
        id="人才拟入选名单",
    ),
    pytest.param(
        ["附件", "科技评审专家公示名单", "1. 示例甲医院", "2. 示例乙大学"],
        id="专家公示名单",
    ),
    pytest.param(
        ["附件", "教学名师名单", "1. 示例甲学校", "2. 示例乙学校"],
        id="教学名师名单",
    ),
    pytest.param(
        [
            "如对公示有异议，请向以下受理单位反映：",
            "1. 示例市人才服务中心",
            "2. 示例市科技评估中心",
        ],
        id="句子末尾的 受理单位反映：",
    ),
    pytest.param(
        ["现予公示。受理单位：", "1. 示例市人才服务中心", "2. 示例市科技评估中心"],
        id="句号后面的 受理单位：",
    ),
    pytest.param(
        ["一、联系单位：", "1. 示例市人才服务中心", "2. 示例市科技评估中心"],
        id="带序号的 联系单位：",
    ),
    pytest.param(
        ["一、异议反映途径", "1. 受理部门", "示例市科技评估中心", "2. 联系电话", "XXXX-XXXXXX"],
        id="异议反映途径下面的受理部门",
    ),
    pytest.param(
        ["一、工作安排", "1. 时间节点", "示例市科技评估中心"],
        id="中文序号的分组下面带序号的不是单位",
    ),
    pytest.param(
        ["附件：2026年示例省高层次人才拟认定名单", "示例市：", "1. 示例甲大学", "2. 示例乙医院"],
        id="附件索引写着人才名单",
    ),
    pytest.param(
        ["附件", "2026年示例省教学名师公示名单", "1. 示例甲学校", "2. 示例乙学校"],
        id="名师公示名单",
    ),
    pytest.param(
        ["附件", "2026年示例省教学名师名单（排名不分先后）", "1. 示例甲学校", "2. 示例乙学校"],
        id="名师名单后面带括号",
    ),
    pytest.param(
        ["附件", "2026年示例省科技专家拟入库名单", "1. 示例甲学校", "2. 示例乙学校"],
        id="专家拟入库名单",
    ),
    pytest.param(
        [
            "附件",
            "2026年事业单位拟聘用名单",
            "序号",
            "单位",
            "岗位",
            "准考证号",
            "总成绩",
            "1",
            "示例市第一医院",
            "临床医师",
            "A001",
            "88.5",
        ],
        id="拟聘用名单",
    ),
    pytest.param(
        ["附件", "2026年优秀教师拟表彰名单", "1. 示例甲学校", "2. 示例乙学校"],
        id="教师拟表彰名单",
    ),
    pytest.param(
        ["先进个人名单", "一、省直单位", "1. 张三", "示例甲医院", "2. 李四", "示例乙大学"],
        id="个人名单按省直单位分组，人名下一行的单位",
    ),
    pytest.param(
        [
            "2026年示例省高层次人才拟认定名单",
            "一、省属企业",
            "1. 示例甲有限公司（张三）",
            "2. 示例乙有限公司（李四）",
        ],
        id="人才名单按省属企业分组",
    ),
    pytest.param(
        [
            "2026年示例省高层次人才拟认定名单",
            "一、省属企业：",
            "1. 示例甲有限公司（张三）",
            "2. 示例乙有限公司（李四）",
        ],
        id="人才名单按省属企业分组，分组头带冒号",
    ),
    pytest.param(
        [
            "附件：2026年示例省高层次人才拟认定名单",
            "一、省属企业",
            "1. 示例甲有限公司（张三）",
            "2. 示例乙有限公司（李四）",
        ],
        id="附件索引写着人才名单，下面按省属企业分组",
    ),
    pytest.param(
        [
            "附件",
            "2026年示例省先进个人名单",
            "一、省直单位",
            "1",
            "示例甲医院",
            "张三",
            "2",
            "示例乙大学",
            "李四",
        ],
        id="先进个人名单按省直单位分组，单位在人名上面",
    ),
    pytest.param(
        ["附件", "2026年示例省教学名师名单公示", "1. 示例甲学校", "2. 示例乙学校"],
        id="名师名单公示",
    ),
    pytest.param(
        [
            "经评选，现将2026年示例省优秀教师名单公示如下：",
            "1. 示例甲学校（张三）",
            "2. 示例乙学校（李四）",
        ],
        id="导语写着教师名单公示如下",
    ),
    pytest.param(
        [
            "经评审，现将2026年示例省先进个人名单予以公示。",
            "1. 示例甲医院（张三）",
            "2. 示例乙大学（李四）",
        ],
        id="句号导语点名先进个人名单",
    ),
    pytest.param(
        [
            "经个人申报、单位推荐、专家评审，现将拟入选人员名单公示如下。",
            "1. 示例甲医院（张三）",
            "2. 示例乙大学（李四）",
        ],
        id="句号导语点名拟入选人员名单",
    ),
    pytest.param(
        [
            "经评审，现将2026年示例省先进个人名单予以公示。",
            "附件",
            "1. 示例甲医院（张三）",
            "2. 示例乙大学（李四）",
        ],
        id="导语点名个人名单，下面是附件",
    ),
    pytest.param(
        [
            "经评审，现将2026年示例省先进个人名单予以公示。",
            "示例省人力资源和社会保障厅",
            "2026年11月2日",
            "附件",
            "1. 示例甲医院（张三）",
            "2. 示例乙大学（李四）",
        ],
        id="导语点名个人名单，隔着落款日期再接附件",
    ),
    pytest.param(
        [
            "2026年示例省高层次人才拟认定名单",
            "附件：公示名单",
            "一、省属企业",
            "1. 示例甲有限公司（张三）",
            "2. 示例乙有限公司（李四）",
        ],
        id="整份个人名单的附件索引只写公示名单",
    ),
    pytest.param(
        [
            "2026年示例省高层次人才拟认定名单",
            "附件：",
            "一、省属企业",
            "1. 示例甲有限公司（张三）",
            "2. 示例乙有限公司（李四）",
        ],
        id="整份个人名单下面是附件：",
    ),
    pytest.param(
        [
            "2026年示例省高层次人才拟认定人选",
            "一、省属企业",
            "1. 示例甲有限公司（张三）",
            "2. 示例乙有限公司（李四）",
        ],
        id="人才拟认定人选按省属企业分组",
    ),
    pytest.param(
        [
            "2026年示例省先进个人拟表彰对象",
            "一、省属企业",
            "1. 示例甲有限公司（张三）",
            "2. 示例乙有限公司（李四）",
        ],
        id="先进个人拟表彰对象按省属企业分组",
    ),
    pytest.param(
        [
            "关于2026年示例省先进个人的公示",
            "一、省属企业",
            "1. 示例甲有限公司（张三）",
            "2. 示例乙有限公司（李四）",
        ],
        id="关于先进个人的公示按省属企业分组",
    ),
    pytest.param(
        [
            "现将2026年示例省优秀教师名单予以公示：",
            "1. 示例甲学校（张三）",
            "2. 示例乙学校（李四）",
        ],
        id="冒号导语点名优秀教师名单",
    ),
    pytest.param(
        [
            "2026年示例省教学名师名单公示（排名不分先后）",
            "1. 示例甲学校（张三）",
            "2. 示例乙学校（李四）",
        ],
        id="名师名单公示后面带括号",
    ),
    pytest.param(
        [
            "经审核，现将2026年示例省科技专家拟入库名单予以公示。",
            "1. 示例甲大学（张三）",
            "2. 示例乙医院（李四）",
        ],
        id="导语点名科技专家拟入库名单",
    ),
    pytest.param(
        [
            "经考察，现将2026年事业单位拟聘用名单予以公示。",
            "1. 示例甲医院（张三）",
            "2. 示例乙大学（李四）",
        ],
        id="导语点名事业单位拟聘用名单",
    ),
    pytest.param(
        [
            "现将2026年示例省优秀教师拟表彰人选予以公示。",
            "1. 示例甲学校（张三）",
            "2. 示例乙学校（李四）",
        ],
        id="导语点名优秀教师拟表彰人选",
    ),
    pytest.param(
        [_LONG_INTRO, "1. 示例甲医院（张三）", "2. 示例乙大学（李四）"],
        id="很长的段落里点名先进个人名单",
    ),
    pytest.param(
        [_SAME_PARA, "1. 示例甲医院（张三）", "2. 示例乙大学（李四）"],
        id="导语同一段里另一句写着任何单位和个人",
    ),
]


def _rule_entries(lines: list[str]) -> list[tuple[str, str | None, str | None]]:
    return text_list_entries(lines, lambda name: _org_name(name, None))


@pytest.mark.parametrize(("lines", "expected"), _READ)
def test_text_list_rules_read(lines, expected) -> None:
    assert _rule_entries(lines) == expected


@pytest.mark.parametrize("lines", _NOT_READ)
def test_text_list_rules_do_not_read(lines) -> None:
    assert _rule_entries(lines) == []


class FakeFetcher:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def fetch(self, url):
        self.calls.append(url)
        return self.responses[url]


def _notice(
    session, attachment: bool = False, record: tuple[str, str | None] | None = None
) -> Document:
    """有详情页的名单公示；attachment：详情里带一个 .xlsx 附件；record：详情页以前的解析记录
    （状态, 原因）。"""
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
    now = datetime.now(UTC)
    document = Document(
        source_id=source.id,
        url=PAGE_URL,
        url_key=PAGE_URL.split("://", 1)[1],
        title="2026年示例科技企业名单公示",
        publish_date=date(2026, 11, 2),
        first_seen_at=now,
        last_seen_at=now,
        is_baseline=False,
    )
    session.add(document)
    session.flush()
    attachments = (
        [DocumentAttachment(position=0, name="名单", url=ATTACHMENT_URL, extension="xlsx")]
        if attachment
        else []
    )
    session.add(
        DocumentDetail(
            document_id=document.id,
            body_text="正文",
            fetched_at=now,
            status="ok",
            final_url=PAGE_URL,
            attachments=attachments,
        )
    )
    if record:
        session.add(
            ListParse(
                document_id=document.id,
                source_url=PAGE_URL,
                source_kind="detail",
                status=record[0],
                failure_reason=record[1],
                entry_count=0,
                attempted_at=now - timedelta(days=3),
            )
        )
    session.commit()
    return document


def _ok(page: str) -> FetchResult:
    return FetchResult(PAGE_URL, "ok", final_url=PAGE_URL, text=page)


def _detail_record(session, document: Document) -> ListParse:
    return session.query(ListParse).filter_by(document_id=document.id, source_url=PAGE_URL).one()


def test_service_reads_text_list_without_attachments(session) -> None:
    document = _notice(session)
    fake = FakeFetcher({PAGE_URL: _ok(TEXT_PAGE)})

    parse_lists(session, fetcher=fake)
    record = _detail_record(session, document)
    assert (record.status, record.failure_reason, record.entry_count) == ("ok", None, 3)
    assert [(e.name, e.sequence) for e in session.query(ListEntry).order_by(ListEntry.id)] == [
        ("示例甲科技有限公司", "1"),
        ("示例乙材料有限公司", "2"),
        ("示例丙研究院", "3"),
    ]


def test_service_skips_text_list_when_notice_has_attachments(session) -> None:
    """有附件的名单在附件里：详情页正文里逐行的单位不读，原因照旧记 NO_TABLE。"""
    document = _notice(session, attachment=True)
    fake = FakeFetcher(
        {
            PAGE_URL: _ok(TEXT_PAGE),
            ATTACHMENT_URL: FetchResult(
                ATTACHMENT_URL, "http_error", http_status=404, error="HTTP 404"
            ),
        }
    )

    parse_lists(session, fetcher=fake)
    record = _detail_record(session, document)
    assert (record.status, record.failure_reason) == ("empty", NO_TABLE)
    assert session.query(ListEntry).count() == 0


def test_service_records_text_list_reason_when_nothing_found(session) -> None:
    document = _notice(session)
    fake = FakeFetcher({PAGE_URL: _ok(PLAIN_PAGE)})

    parse_lists(session, fetcher=fake)
    record = _detail_record(session, document)
    assert (record.status, record.failure_reason) == ("empty", NO_TABLE_OR_TEXT)


def test_old_no_table_detail_page_is_reread_once(session) -> None:
    """文字名单上线以前按表格读不出的没附件的详情页：重读一次就读出来了。"""
    document = _notice(session, record=("empty", NO_TABLE))
    fake = FakeFetcher({PAGE_URL: _ok(TEXT_PAGE)})

    report = parse_lists(session, fetcher=fake)
    assert fake.calls == [PAGE_URL]
    assert report.rereads == 1
    record = _detail_record(session, document)
    assert (record.status, record.entry_count) == ("ok", 3)


def test_old_no_table_reread_is_not_repeated(session) -> None:
    """重读完仍读不出的记 NO_TABLE_OR_TEXT，下一轮不再重读。"""
    document = _notice(session, record=("empty", NO_TABLE))
    fake = FakeFetcher({PAGE_URL: _ok(PLAIN_PAGE)})

    parse_lists(session, fetcher=fake)
    assert _detail_record(session, document).failure_reason == NO_TABLE_OR_TEXT
    fake.calls.clear()
    report = parse_lists(session, fetcher=fake)
    assert fake.calls == []
    assert report.rereads == 0


def test_old_no_table_reread_of_gone_page_is_not_repeated(session) -> None:
    """重读时页面没了（404）：原来的状态照旧、原因后面记上，下一轮不再重读。"""
    document = _notice(session, record=("empty", NO_TABLE))
    gone = FetchResult(PAGE_URL, "http_error", http_status=404, error="HTTP 404")
    fake = FakeFetcher({PAGE_URL: gone})

    parse_lists(session, fetcher=fake)
    record = _detail_record(session, document)
    assert record.status == "empty"
    assert record.failure_reason.startswith(f"{NO_TABLE}；重读失败：")
    fake.calls.clear()
    parse_lists(session, fetcher=fake)
    assert fake.calls == []


def test_old_no_table_detail_page_with_attachments_is_not_reread(session) -> None:
    """有附件的详情页不读文字名单，以前记的 NO_TABLE 也不为它重读。"""
    document = _notice(session, attachment=True, record=("empty", NO_TABLE))
    session.add(
        ListParse(
            document_id=document.id,
            source_url=ATTACHMENT_URL,
            source_kind="attachment",
            status="empty",
            failure_reason=NO_TABLE,
            entry_count=0,
            attempted_at=datetime.now(UTC) - timedelta(days=3),
        )
    )
    session.commit()
    fake = FakeFetcher({PAGE_URL: _ok(TEXT_PAGE)})

    report = parse_lists(session, fetcher=fake)
    assert fake.calls == []
    assert report.rereads == 0
    assert _detail_record(session, document).failure_reason == NO_TABLE


def test_service_skips_text_list_when_tables_are_read(session) -> None:
    """网页上的表格读出了企业：正文里逐行的单位不读。"""
    document = _notice(session)
    table = (
        "<table><tr><td>序号</td><td>企业名称</td></tr>"
        "<tr><td>1</td><td>示例丁有限公司</td></tr>"
        "<tr><td>2</td><td>示例戊有限公司</td></tr></table>"
    )
    page = _page(
        "现将拟认定名单公示如下：", "1．示例甲科技有限公司", "2．示例乙材料有限公司", table=table
    )
    parse_lists(session, fetcher=FakeFetcher({PAGE_URL: _ok(page)}))
    assert _detail_record(session, document).status == "ok"
    assert sorted(e.name for e in session.query(ListEntry)) == ["示例丁有限公司", "示例戊有限公司"]


def test_detail_url_serving_pdf_is_not_reread_again(session, monkeypatch) -> None:
    """没附件的详情页网址回的是 PDF、什么也没读出：记 NO_TABLE_OR_TEXT，下一轮不再重读（agy 审阅
    12/09：记 NO_TABLE 会每轮都重读）。"""
    document = _notice(session, record=("empty", NO_TABLE))
    monkeypatch.setattr(
        list_service, "parse_attachment_result", lambda *_args: AttachmentParse(entries=[])
    )
    pdf = FetchResult(PAGE_URL, "ok", final_url=PAGE_URL, text="%PDF-1.4", content=b"%PDF-1.4")
    fake = FakeFetcher({PAGE_URL: pdf})

    parse_lists(session, fetcher=fake)
    assert fake.calls == [PAGE_URL]
    assert _detail_record(session, document).failure_reason == NO_TABLE_OR_TEXT
    fake.calls.clear()
    parse_lists(session, fetcher=fake)
    assert fake.calls == []


def test_old_no_table_reread_transient_failure_retries_later(session) -> None:
    """重读时网站临时出错（HTTP 500）：按平常的抓取失败记，过 6 小时再读时读文字名单。"""
    document = _notice(session, record=("empty", NO_TABLE))
    broken = FetchResult(PAGE_URL, "http_error", http_status=500, error="HTTP 500")
    parse_lists(session, fetcher=FakeFetcher({PAGE_URL: broken}))
    record = _detail_record(session, document)
    assert record.status == "failed"
    record.attempted_at = datetime.now(UTC) - timedelta(hours=7)
    session.commit()

    parse_lists(session, fetcher=FakeFetcher({PAGE_URL: _ok(TEXT_PAGE)}))
    record = _detail_record(session, document)
    assert (record.status, record.entry_count) == ("ok", 3)


def test_old_no_table_reread_throttled(session) -> None:
    """重读时被限流（HTTP 429）：记"访问过于频繁"，以后再试。"""
    document = _notice(session, record=("empty", NO_TABLE))
    too_fast = FetchResult(PAGE_URL, "http_error", http_status=429, error="HTTP 429")
    parse_lists(session, fetcher=FakeFetcher({PAGE_URL: too_fast}))
    record = _detail_record(session, document)
    assert (record.status, record.failure_reason) == ("failed", THROTTLED_REASON)


def test_old_no_table_reread_verification_page_is_not_repeated(session) -> None:
    """重读时回验证页：原来的状态照旧、原因后面记上，下一轮不再重读。"""
    document = _notice(session, record=("empty", NO_TABLE))
    check = _ok("<html><body><p>请输入验证码后继续访问</p></body></html>")
    fake = FakeFetcher({PAGE_URL: check})

    parse_lists(session, fetcher=fake)
    record = _detail_record(session, document)
    assert record.status == "empty"
    assert record.failure_reason == f"{NO_TABLE}；重读失败：{PROTECTED}"
    fake.calls.clear()
    parse_lists(session, fetcher=fake)
    assert fake.calls == []


def test_legacy_no_table_detail_page_reread_reads_text_list(session) -> None:
    """记旧原话（LEGACY_NO_TABLE）、没附件的详情页：照原来重读一次，这次也读文字名单。"""
    document = _notice(session, record=("empty", LEGACY_NO_TABLE))
    fake = FakeFetcher({PAGE_URL: _ok(TEXT_PAGE)})

    report = parse_lists(session, fetcher=fake)
    assert fake.calls == [PAGE_URL]
    assert report.rereads == 1
    record = _detail_record(session, document)
    assert (record.status, record.entry_count) == ("ok", 3)


def test_legacy_no_table_reread_with_nothing_found_is_not_repeated(session) -> None:
    """记旧原话、重读也什么都没读出：记 NO_TABLE_OR_TEXT，下一轮不再重读。"""
    document = _notice(session, record=("empty", LEGACY_NO_TABLE))
    fake = FakeFetcher({PAGE_URL: _ok(PLAIN_PAGE)})

    parse_lists(session, fetcher=fake)
    assert _detail_record(session, document).failure_reason == NO_TABLE_OR_TEXT
    fake.calls.clear()
    report = parse_lists(session, fetcher=fake)
    assert fake.calls == []
    assert report.rereads == 0


def test_old_no_table_reread_parse_error_is_not_repeated(session, monkeypatch) -> None:
    """重读时读文字名单出错：原来的状态照旧、原因后面记上"重读失败：解析失败"，下一轮不再重读。"""
    document = _notice(session, record=("empty", NO_TABLE))

    def broken(*_args):
        raise RuntimeError("坏了")

    monkeypatch.setattr(list_service, "parse_text_list", broken)
    fake = FakeFetcher({PAGE_URL: _ok(TEXT_PAGE)})
    parse_lists(session, fetcher=fake)
    record = _detail_record(session, document)
    assert record.status == "empty"
    assert record.failure_reason == f"{NO_TABLE}；重读失败：解析失败：RuntimeError"
    fake.calls.clear()
    parse_lists(session, fetcher=fake)
    assert fake.calls == []
