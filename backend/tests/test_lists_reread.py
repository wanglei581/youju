"""12/08 线上读不出的名单：第二遍表头、.et 表格、WPS 表格的空白格、按内容认表格和 Word 97、
下载太快被挡、按现在的规则重读一次。只用合成文件和仓库里原有的样例文件。"""

import zipfile
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from pathlib import Path

import pytest
from openpyxl import Workbook
from openpyxl.styles import Font

from youju.crawler.fetcher import FetchResult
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
from youju.models import Document, ListEntry, ListParse, Source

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
    assert not _rereadable(_record("empty", f"{LEGACY_NO_TABLE}；重读失败：抓取失败：http_error"))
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


def test_failed_reread_keeps_status_and_stops(session) -> None:
    """重读没成功（打不开）：原状态照旧、原因后面记上，以后不再重读（不占每轮的重读名额）。"""
    url = "https://kjt.example.gov.cn/files/2026-gone.xlsx"
    document = _direct_list(session, url, date(2026, 11, 2), "empty", LEGACY_NO_TABLE)
    fake = FakeFetcher({url: FetchResult(url, "http_error", final_url=url, http_status=404)})

    parse_lists(session, fetcher=fake)
    record = session.query(ListParse).filter_by(document_id=document.id).one()
    assert record.status == "empty"
    assert record.failure_reason == f"{LEGACY_NO_TABLE}；重读失败：抓取失败：http_error"
    record.attempted_at = datetime.now(UTC) - timedelta(days=1)
    session.commit()
    parse_lists(session, fetcher=fake)
    assert fake.calls == [url]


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
    list_service._save(session, document, url, "detail", info, None, THROTTLED_REASON, reread=True)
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
