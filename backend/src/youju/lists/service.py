"""名单回填：先补详情，再用同一个礼貌抓取器读取政府附件。"""

import logging
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from urllib.parse import urlsplit

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from youju import pdf_sandbox
from youju.classify import effective_kind, list_status
from youju.config import get_settings
from youju.crawler.detail_service import REFETCH_FAILURE_PREFIX, _government_url, fetch_details
from youju.crawler.fetcher import MAX_RESPONSE_BYTES, FetchResult, PoliteFetcher
from youju.lists.parser import (
    MAX_PDF_PAGES,
    OVER_BUDGET,
    NameColumnPicker,
    ParsedEntry,
    parse_attachment_result,
    parse_html_tables,
)
from youju.lists.rules import ListClassification, classify_title, valid_org_name
from youju.lists.text_list import parse_text_list
from youju.models import (
    SOURCE_URL_MAX,
    Document,
    DocumentDetail,
    ListEntry,
    ListParse,
    Source,
)

SUPPORTED = {"pdf", "xlsx", "xls", "et", "docx", "doc", "wps"}
# 10/15 起详情页也识别脚本里的附件链接。旧名单详情且尚未读出企业名的，按新规则补附件。
# 成功后不再重抓；临时失败按详情重试规则退避，永久失败停止。每轮最多 RESCAN_LIMIT 份。
RESCAN_DETAILS_BEFORE = datetime(2026, 10, 15, 8, 0, tzinfo=UTC)
RESCAN_LIMIT = 100
UNSUPPORTED = {"ofd", "zip", "rar"}
# 10/16 起能读 Word 97 二进制（.doc、金山 WPS 文字的 .wps，见 lists/doc97.py），12/08 起能读金山
# WPS 表格的 .et（和 .xls 一样是 Excel 97 二进制，见 parser._sheet_entries）。
# 以前的代码把这几种附件一律记作下面这句原话；原因恰好是这句原话的补解析一次。
# 不看时间：上线前每一轮都还跑在旧代码上，会继续记这句话（#272 审阅）。新代码对 .doc/.wps/.et 的
# 失败原因都带括号说明（如"……（不是 Word 97 文档）"），补过一次就不再等于原话
LEGACY_UNSUPPORTED = "暂不支持旧版或专有格式"
# PDF 只读了前 N 页的记录：原因恰好是 parser 写的截断原话（"PDF 共567页，仅解析前300页"，
# 扫描件前面带"暂不支持扫描件；"），N 小于现在的上限（parser.MAX_PDF_PAGES，10/17 由 300 调到 1000）
# 就重读一次。重读成功后原因里的页数是现在的上限（或不再截断）；重读失败时原因后面加"；重读失败：……"
# （已有条目照旧，见 _save）。两种情况都不再是原话，所以只重读一次（Codex 审阅 #274）
_PDF_TRUNCATED = re.compile(r"(?:暂不支持扫描件；)?PDF 共\d+页，仅解析前(\d+)页")
WORD97_EXTENSIONS = {"doc", "wps"}
LEGACY_REREAD_EXTENSIONS = WORD97_EXTENSIONS | {"et"}
# 读出来没有企业名的记录记的原因。12/08 起换成 NO_TABLE：以前记 LEGACY_NO_TABLE 的是按当时的规则
# 读的（那时还没有 AI 认列、parser._NAME_HEADERS_MORE 这些表头），"empty" 又是永久状态、不会再读，
# 所以原因恰好是旧原话的按现在的规则重读一次（_rereadable，和上面一样不看时间）。去掉空白格以前
# 因为超预算没读的 .xlsx（原因恰好是 parser.OVER_BUDGET）也重读一次。重读每轮最多 REREAD_LIMIT 份、
# 新发的先读；重读的结果和平常一样写，仍读不出、解析出错、链接已经没了的原状态和条目照旧、原因
# 后面加"；重读失败：……"（见 _save），不再是原话，所以只重读一次；临时的抓取失败（断网、网站
# 出错、被限流，_transient）按平常的抓取失败记，6 小时后再试
LEGACY_NO_TABLE = "未识别到企业或机构名称表格"
NO_TABLE = "没有识别到企业或机构名称表格"
# 12/09 起没有附件的名单公示，网页上的表格一条也没读出时，再读正文里逐行列出的单位（文字名单，
# 见 lists/text_list.py 和 _text_list）；两样都读不出记这句，和 NO_TABLE 分开。文字名单上线以前
# 没附件的详情页按表格读不出记的 NO_TABLE 重读一次（_text_list_reread）：重读完是这句或读出了
# 企业，不会再选中。旧原话 LEGACY_NO_TABLE 本来就重读一次（_rereadable），重读时一样会读文字名单
NO_TABLE_OR_TEXT = "没有识别到企业或机构名称表格或逐行列出的单位"
REREAD_LIMIT = 100
PERMANENT = {"ok", "empty", "unsupported"}
_PROTECTED = re.compile(r"验证码|人机验证|安全验证|访问过于频繁|异常访问")
# 网站嫌下载太快、回一句"访问过于频繁，请稍后再试"（12/08 浙江多个网站的附件下载都会这样回，整个
# 回复只有几十个字节）：是暂时的，按抓取失败记、过 6 小时再试，这一轮也不再向这个网站下载（见
# _fetch）。以前和验证码页一样记"暂不支持防护页或验证码"、不再重试，这样记下的重读一次
# （_rereadable）。只认很短的回复（_THROTTLE_MAX_CHARS 字以内），而且整个回复里没有验证码这类字
# （_NOT_THROTTLE）；长网页里带这几个字的和以前一样按防护页记。这些字和以前一样看前 1000 字；很短
# 的回复在 1000 字以后才有的，先照常读，一条也没读出再按整段算（见 _blocked：main 读得出的照旧读出；
# 读的时候出错的照旧记出错，只有被限流的改记限流）。回 HTTP 429 的也记这句、这一轮不再向这个网站
# 下载。上一次被挡回的下一轮放到最后再试（_retry_last）
_THROTTLED = re.compile(r"访问过于频繁")
_NOT_THROTTLE = re.compile(r"验证码|人机验证|安全验证|异常访问")
_THROTTLE_MAX_CHARS = 2000
THROTTLED_REASON = "抓取失败：访问过于频繁"
# 防护页、验证码页：以前（main）记的是 LEGACY_PROTECTED，现在记 PROTECTED，换个说法免得新记下的被
# 当成以前的记录再重读（和 LEGACY_NO_TABLE / NO_TABLE 一样）
LEGACY_PROTECTED = "暂不支持防护页或验证码"
PROTECTED = "暂不支持网站的验证或限流页面"

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ListSample:
    title: str
    name: str
    status: str | None
    url: str


@dataclass(frozen=True)
class ListReport:
    documents: int
    parsed_documents: int
    names: int
    categories: dict[str, int]
    failures: dict[str, int]
    samples: list[ListSample]
    attachments_fetched: int
    attachments_deferred: int
    # 规则找不到名称列、请 AI 认列的表格数，和其中 AI 认出列、抽到机构名称的表格数
    ai_tables_tried: int = 0
    ai_tables_found: int = 0
    # 按现在的规则重读的记录数（见 LEGACY_NO_TABLE），和超过 REREAD_LIMIT 留到下一轮的
    rereads: int = 0
    rereads_pending: int = 0


# 每个来源文件（详情页或一个附件）最多请 AI 认几次列：多表格的附件不至于调用太多次
_AI_TABLES_PER_SOURCE = 5


@dataclass
class _AIStats:
    tried: int = 0
    found: int = 0


def _ai_picker(client, title: str, stats: _AIStats) -> NameColumnPicker | None:
    """规则找不到名称列时请 AI 认列；没配 AI 就返回 None（照旧只用规则）。AI 出错就跳过这张表。"""
    if client is None:
        return None
    from youju.ai.client import AIError
    from youju.ai.tables import pick_name_column

    calls = 0

    def pick(headers: list[str], rows: list[list[str]]) -> int | None:
        nonlocal calls
        if calls >= _AI_TABLES_PER_SOURCE:
            return None
        calls += 1
        stats.tried += 1
        try:
            index = pick_name_column(client, title, headers, rows)
        except AIError as exc:
            log.warning("AI 认名称列失败，跳过这张表：%s", exc)
            return None
        if index is not None:
            stats.found += 1
        return index

    return pick


def _url_too_long(url: str) -> bool:
    """解析记录按网址唯一，数据库里网址有长度上限；超长的多半是异常链接，跳过并记日志。"""
    if len(url) <= SOURCE_URL_MAX:
        return False
    log.warning("名单来源网址过长，跳过：%s…", url[:120])
    return True


def _should_attempt(record: ListParse | None, extension: str | None = None) -> bool:
    """extension：已知的文件类型（附件题录里的，可能是从链接文字认出的）；不给就看网址。"""
    if record is None:
        return True
    if (
        record.status == "unsupported"
        and record.failure_reason == LEGACY_UNSUPPORTED
        and (extension or _extension(record.source_url)).lower() in LEGACY_REREAD_EXTENSIONS
    ):
        return True
    # 和 failed 一样 6 小时内不重复试（临时抓取失败后会留着原话，见 _save）
    if _cut_below_limit(record) and record.attempted_at < datetime.now(UTC) - timedelta(hours=6):
        return True
    return record.status not in PERMANENT and record.attempted_at < datetime.now(UTC) - timedelta(
        hours=6
    )


def _rereadable(record: ListParse | None, extension: str | None = None) -> bool:
    """按以前的规则没读出企业名、按现在的规则重读一次的记录（见 LEGACY_NO_TABLE）。extension 同
    _should_attempt。详情页本身的记录、这份文件已经有企业名的不重读，在 parse_lists 里另外挑掉。"""
    if record is None:
        return False
    if record.status == "empty" and record.failure_reason == LEGACY_NO_TABLE:
        return True
    if record.status == "unsupported" and record.failure_reason == LEGACY_PROTECTED:
        return True
    return (
        record.status == "unsupported"
        and record.failure_reason == OVER_BUDGET
        and (extension or _extension(record.source_url)).lower() == "xlsx"
    )


def _text_list(session: Session, doc: Document, extension: str, kind: str) -> bool:
    """读不读正文里逐行列出的单位（文字名单）：来源是详情页本身（不是直接链到文件的）、这份文件的
    详情里没有附件。有附件的名单在附件里，正文里逐行的单位多半是别的（主送、联系单位等）。"""
    if kind != "detail" or extension != "html":
        return False
    detail = session.get(DocumentDetail, doc.id)
    return detail is not None and not detail.attachments


def _text_list_reread(
    session: Session, doc: Document, record: ListParse | None, extension: str, kind: str
) -> bool:
    """文字名单上线以前按表格读不出、记了 NO_TABLE 的没附件的详情页：重读一次（见
    NO_TABLE_OR_TEXT）。"""
    return (
        record is not None
        and record.status == "empty"
        and record.failure_reason == NO_TABLE
        and _text_list(session, doc, extension, kind)
    )


def _cut_below_limit(record: ListParse) -> bool:
    """以前在更低的页数上限下被截断、还没重读过的 PDF（见 _PDF_TRUNCATED）。"""
    reason = record.failure_reason or ""
    match = _PDF_TRUNCATED.fullmatch(reason)
    if match is None or int(match.group(1)) >= MAX_PDF_PAGES:
        return False
    # 扫描件：前 N 页没有文字，后面的页可能有名单
    return record.status in ("ok", "empty") or (
        record.status == "unsupported" and reason.startswith("暂不支持扫描件；")
    )


def _retry_last(record: ListParse | None) -> bool:
    """这一轮放到最后再试的（见 parse_lists）：上一次被"访问过于频繁"挡回、或回了 HTTP 429 的
    （THROTTLED_REASON），和以前被截断、还没重读成的 PDF（_cut_below_limit：被挡回时原因照旧，认不出
    是被挡回的）。"""
    return record is not None and (
        record.failure_reason == THROTTLED_REASON or _cut_below_limit(record)
    )


def _extension(url: str) -> str:
    name = urlsplit(url).path.rsplit("/", 1)[-1]
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


_PAUSED = "这一轮被访问过于频繁挡回，停取"
# 临时的抓取失败：断网、超时、到了这一轮的期限、robots.txt 暂时取不到；HTTP 429（太快）和 5xx
# （网站出错、维护）。重读时只有这些按平常的抓取失败记（见 _save），到了期限的不写库、留到下一轮
# （见 _parse_source）
_TRANSIENT_STATUSES = {"network_error", "deadline", "robots_error"}


def _transient(response: FetchResult) -> bool:
    if response.status in _TRANSIENT_STATUSES:
        return True
    status = response.http_status or 0
    return response.status == "http_error" and (status == 429 or status >= 500)


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _fetch(fetcher: PoliteFetcher, url: str, paused: set[str] | None) -> FetchResult:
    """取一个文件。paused：这一轮回过"访问过于频繁"的网站，不再去——网址本身在这些网站上的不交给
    取页器（不排队等限速、不查 robots），跳转的每一跳也看（PoliteFetcher.fetch 的 hop_allowed），
    不发请求，返回 site_paused。"""
    if paused is None:
        return fetcher.fetch(url)
    if _host(url) in paused:
        return FetchResult(url, "site_paused", final_url=url, error=_PAUSED)
    if isinstance(fetcher, PoliteFetcher):
        return fetcher.fetch(
            url, hop_allowed=lambda target, record=True: _host(target) not in paused
        )
    # 测试用的假取页器不跟跳转
    return fetcher.fetch(url)


def _blocked(part: str, text: str) -> str | None:
    """回复 text 的 part（前 1000 字，或很短的回复整段）里有限流、验证这类字（_PROTECTED）时记什么：
    很短的"访问过于频繁"回复（整段没有验证码这类字）按被限流（THROTTLED_REASON），别的按验证页
    （PROTECTED）；没有这些字的返回 None。"""
    if not _PROTECTED.search(part):
        return None
    if (
        len(text) <= _THROTTLE_MAX_CHARS
        and _THROTTLED.search(part)
        and not _NOT_THROTTLE.search(text)
    ):
        return THROTTLED_REASON
    return PROTECTED


def _pause(paused: set[str] | None, urls: tuple[str, ...], why: str, what: str = "下载") -> None:
    """这一轮不再向这些网址的网站下载（见 _fetch）：网址本身和跳转以后的都算。what：日志里写停的
    是什么（重读时回验证页只停重读）。"""
    if paused is None:
        return
    hosts = {_host(url) for url in urls} - paused
    if hosts:
        paused.update(hosts)
        log.warning("名单：%s 回了%s，这一轮不再向它%s", "、".join(sorted(hosts)), why, what)


def _save(
    session: Session,
    doc: Document,
    url: str,
    kind: str,
    classification: ListClassification,
    entries: list[ParsedEntry] | None,
    failure: str | None = None,
    partial_reason: str | None = None,
    reread: bool = False,
    transient: bool = False,
    empty_reason: str = NO_TABLE,
) -> None:
    """reread：按现在的规则重读一次（_rereadable）的结果。transient：临时的抓取失败
    （_transient）。empty_reason：读出来没有企业名时记的原因（读过文字名单的是
    NO_TABLE_OR_TEXT）。"""
    if _url_too_long(url):
        return
    record = session.scalar(
        select(ListParse).where(ListParse.document_id == doc.id, ListParse.source_url == url)
    )
    # 按现在的规则重读时临时的抓取失败（断网、网站出错、被"访问过于频繁"挡回来等）：往下按平常的
    # 抓取失败记（failed，6 小时后再试，不再占重读的名额）。只对没有名单的记录（读出空、暂不支持的）
    # 这样做，不会清掉已读到的企业。链接已经没了（404 等）、robots 不让抓的不算临时的，和解析出错
    # 一样记"重读失败"、不再重读：不然以前读不出的旧链接都会变成每 6 小时试一次
    fetch_failed_reread = (
        reread
        and transient
        and failure is not None
        and record is not None
        and record.status in ("empty", "unsupported")
    )
    if (
        failure
        and record is not None
        and (reread or _cut_below_limit(record))
        and not fetch_failed_reread
    ):
        # 重读以前被截断的名单没成功：原来的条目和状态照旧。不能因为一次失败清掉已读到的企业，
        # 也不能把 ok/empty/扫描件这些永久状态变成每 6 小时重试的 failed。
        # 抓取失败（网站临时出错）留着原话，6 小时后再试；解析出错、仍是扫描件等确定的结果
        # 在原因后面记上，不再重读（Codex 审阅 #274）。
        # 按现在的规则重读（reread）仍没读成的（解析出错、仍读不出、非政府网站、文件太大等确定的
        # 结果）：原来就是永久状态，记上、不再重读
        if reread or not failure.startswith("抓取失败"):
            record.failure_reason = f"{record.failure_reason}；重读失败：{failure}"
        record.attempted_at = datetime.now(UTC)
        session.commit()
        return
    session.query(ListEntry).filter_by(document_id=doc.id, source_url=url).delete()
    if record is None:
        record = ListParse(document_id=doc.id, source_url=url)
        session.add(record)
    record.source_kind = kind
    record.status = (
        "unsupported"
        if failure and failure.startswith(("暂不支持", "非政府网站", "文件超过20MB"))
        else "failed"
        if failure
        else "ok"
        if entries
        else "empty"
    )
    record.failure_reason = failure or partial_reason or (empty_reason if not entries else None)
    record.entry_count = len(entries or [])
    record.attempted_at = datetime.now(UTC)
    for entry in entries or []:
        session.add(
            ListEntry(
                document_id=doc.id,
                source_url=url,
                name=entry.name,
                normalized_name=entry.normalized_name,
                credit_code=entry.credit_code,
                sequence=entry.sequence,
                category=classification.category,
                batch=classification.batch,
                region=entry.region,
            )
        )
    session.commit()


def _parse_source(
    session: Session,
    doc: Document,
    url: str,
    extension: str,
    kind: str,
    classification: ListClassification,
    fetcher: PoliteFetcher,
    pick: NameColumnPicker | None = None,
    reread: bool = False,
    paused: set[str] | None = None,
    reread_paused: set[str] | None = None,
) -> bool:
    """读一个来源、写解析记录。paused：这一轮停取的网站（见 _fetch），回"访问过于频繁"的网站记进去。
    reread_paused：重读时传，这一轮重读时回过验证页的网站，只停重读（见下）。要去的网站已停的不写
    库、返回 False（下一轮照常再读），别的返回 True。"""
    if _url_too_long(url):
        return True
    if extension not in SUPPORTED and extension != "html":
        reason = "暂不支持旧版或专有格式"
        _save(session, doc, url, kind, classification, None, reason, reread=reread)
        return True
    if not _government_url(url):
        _save(session, doc, url, kind, classification, None, "非政府网站", reread=reread)
        return True
    skip = (paused or set()) | reread_paused if reread_paused else paused
    response = _fetch(fetcher, url, skip)
    if response.status == "site_paused" or (reread and response.status == "deadline"):
        # 网站这一轮停取了；重读时到了这一轮的期限（取页器设了期限时）：不写库，留到下一轮
        return False
    if response.status != "ok":
        too_fast = response.status == "http_error" and response.http_status == 429
        if too_fast:
            # 回 HTTP 429（太快）和"访问过于频繁"一样记，这一轮不再向这个网站下载
            _pause(paused, (url, response.final_url or url), "HTTP 429")
        reason = (
            THROTTLED_REASON
            if too_fast
            else "文件超过20MB"
            if response.status == "too_large"
            else response.error or "非政府网站"
            if response.status == "unsupported_host"
            else f"抓取失败：{response.status}"
        )
        _save(
            session,
            doc,
            url,
            kind,
            classification,
            None,
            reason,
            reread=reread,
            transient=_transient(response),
        )
        return True
    if not _government_url(response.final_url or url):
        _save(session, doc, url, kind, classification, None, "非政府网站重定向", reread=reread)
        return True
    if len(response.content) > MAX_RESPONSE_BYTES:
        _save(session, doc, url, kind, classification, None, "文件超过20MB", reread=reread)
        return True
    # 被限流、验证页（_blocked）：前 1000 字里有这些字的和以前一样不读；很短的回复这些字在 1000 字
    # 以后才有的，先照常读，一条也没读出再按整段算
    text = response.text
    blocked = _blocked(text[:1000], text)
    # 没附件的详情页（_text_list）：网页上的表格一条也没读出时再读文字名单；读不出记
    # NO_TABLE_OR_TEXT。网址回的是 PDF 这类文件、没读文字名单的也这样记：记 NO_TABLE 的话
    # _text_list_reread 每轮都会再选中它（agy 审阅 12/09）
    text_list = _text_list(session, doc, extension, kind)
    entries: list[ParsedEntry] | None = None
    failure = partial_reason = None
    if blocked is None:
        try:
            actual_extension = (
                "pdf"
                if extension == "html" and response.content.startswith(b"%PDF-")
                else extension
            )
            if actual_extension == "html":
                entries = parse_html_tables(text, pick)
                if not entries and text_list:
                    entries = parse_text_list(text, response.final_url or url)
            else:
                result = parse_attachment_result(response.content, actual_extension, pick)
                entries, partial_reason = result.entries, result.failure_reason
        except Exception as exc:  # noqa: BLE001 - 损坏的外部附件不能中断整批回填
            # PDF 在子进程里读（pdf_sandbox）：出错时记子进程里那个异常的类名，和以前在本进程里
            # 读一样
            name = exc.error if isinstance(exc, pdf_sandbox.Failed) else None
            failure = (
                str(exc)
                if isinstance(exc, ValueError) and str(exc).startswith("暂不支持")
                else f"解析失败：{name or exc.__class__.__name__}"
            )
        if not entries and len(text) <= _THROTTLE_MAX_CHARS:
            late = _blocked(text, text)
            # 读的时候出错的照旧记出错（和 main 一样，"解析失败"的 6 小时后再试），只有被限流的改记
            # 限流：不把会再试的变成不再读
            if late == THROTTLED_REASON or failure is None:
                blocked = late
    if blocked == THROTTLED_REASON:
        _pause(paused, (url, response.final_url or url), "访问过于频繁")
        _save(
            session,
            doc,
            url,
            kind,
            classification,
            None,
            THROTTLED_REASON,
            reread=reread,
            transient=True,
        )
        return True
    if blocked == PROTECTED:
        # 重读时回验证页：可能是嫌太快才要验证，这一轮不再向这个网站重读，没读的留到下一轮。只停
        # 重读（reread_paused），平常读的（放到最后再试的也是）不停：有的网站页面模板里就带这几个
        # 字，停了这个网站的别的名单就一直读不到
        if reread:
            _pause(reread_paused, (url, response.final_url or url), "验证页", "重读")
        entries, failure, partial_reason = None, PROTECTED, None
    _save(
        session,
        doc,
        url,
        kind,
        classification,
        entries,
        failure,
        partial_reason=partial_reason,
        reread=reread,
        empty_reason=NO_TABLE_OR_TEXT if text_list else NO_TABLE,
    )
    return True


def _details_to_rescan(session: Session, selected_ids: list[int]) -> list[int]:
    """选择旧详情且无企业名的名单，按编号取最多 RESCAN_LIMIT 份，遵守失败退避。"""
    if not selected_ids or datetime.now(UTC) < RESCAN_DETAILS_BEFORE:
        return []
    with_entries = select(ListEntry.document_id).where(ListEntry.document_id.in_(selected_ids))
    return list(
        session.scalars(
            select(DocumentDetail.document_id)
            .where(
                DocumentDetail.document_id.in_(selected_ids),
                DocumentDetail.status == "ok",
                DocumentDetail.fetched_at < RESCAN_DETAILS_BEFORE,
                DocumentDetail.document_id.not_in(with_entries),
                or_(
                    DocumentDetail.failure_reason.is_(None),
                    ~DocumentDetail.failure_reason.startswith(REFETCH_FAILURE_PREFIX),
                    DocumentDetail.next_retry_at <= datetime.now(UTC),
                ),
            )
            .order_by(DocumentDetail.document_id)
            .limit(RESCAN_LIMIT)
        )
    )


def _prune_invalid_entries(session: Session, selected_ids: list[int]) -> None:
    if not selected_ids:
        return
    invalid_ids: list[int] = []
    affected: set[tuple[int, str]] = set()
    rows = session.execute(
        select(
            ListEntry.id,
            ListEntry.document_id,
            ListEntry.source_url,
            ListEntry.name,
            ListEntry.credit_code,
        )
        .where(ListEntry.document_id.in_(selected_ids))
        .execution_options(yield_per=1000)
    )
    for entry_id, document_id, source_url, name, code in rows:
        if not valid_org_name(name, code):
            invalid_ids.append(entry_id)
            affected.add((document_id, source_url))
    if not invalid_ids:
        return
    for offset in range(0, len(invalid_ids), 1000):
        session.execute(
            delete(ListEntry).where(ListEntry.id.in_(invalid_ids[offset : offset + 1000]))
        )
    for document_id, source_url in affected:
        count = session.scalar(
            select(func.count(ListEntry.id)).where(
                ListEntry.document_id == document_id, ListEntry.source_url == source_url
            )
        )
        record = session.scalar(
            select(ListParse).where(
                ListParse.document_id == document_id, ListParse.source_url == source_url
            )
        )
        if record is not None:
            record.entry_count = count or 0
            if not count and record.status == "ok":
                record.status = "empty"
                if record.failure_reason is None:
                    record.failure_reason = NO_TABLE
    session.commit()


def _report(
    session: Session,
    selected_ids: list[int],
    attachments_fetched: int,
    attachments_deferred: int,
    ai: _AIStats | None = None,
    rereads: int = 0,
    rereads_pending: int = 0,
) -> ListReport:
    ai = ai or _AIStats()
    if not selected_ids:
        return ListReport(
            0,
            0,
            0,
            {},
            {},
            [],
            attachments_fetched,
            attachments_deferred,
            ai.tried,
            ai.found,
            rereads,
            rereads_pending,
        )
    names = (
        session.scalar(
            select(func.count(ListEntry.id)).where(ListEntry.document_id.in_(selected_ids))
        )
        or 0
    )
    successes = set(
        session.scalars(
            select(ListEntry.document_id).where(ListEntry.document_id.in_(selected_ids)).distinct()
        )
    )
    categories = dict(
        session.execute(
            select(ListEntry.category, func.count(ListEntry.id))
            .where(ListEntry.document_id.in_(selected_ids))
            .group_by(ListEntry.category)
        ).all()
    )
    samples = session.execute(
        select(ListEntry, Document)
        .join(Document)
        .where(
            ListEntry.id.in_(
                select(func.min(ListEntry.id))
                .where(ListEntry.document_id.in_(selected_ids))
                .group_by(ListEntry.document_id)
            )
        )
        .order_by(Document.publish_date.desc(), ListEntry.id)
    ).all()
    failures = Counter(
        reason
        for doc_id, status, reason in session.execute(
            select(ListParse.document_id, ListParse.status, ListParse.failure_reason).where(
                ListParse.document_id.in_(selected_ids), ListParse.failure_reason.is_not(None)
            )
        )
        if reason and (status != "empty" or doc_id not in successes)
    )
    distinct_samples: list[ListSample] = []
    sampled_titles: set[str] = set()
    for entry, doc in samples:
        if doc.title not in sampled_titles:
            sampled_titles.add(doc.title)
            distinct_samples.append(
                ListSample(
                    doc.title,
                    entry.name,
                    list_status(doc.title, effective_kind(doc.title, doc.kind_override)),
                    doc.url,
                )
            )
        if len(distinct_samples) == 10:
            break
    return ListReport(
        documents=len(selected_ids),
        parsed_documents=len(successes),
        names=names,
        categories=categories,
        failures=dict(failures),
        samples=distinct_samples,
        attachments_fetched=attachments_fetched,
        attachments_deferred=attachments_deferred,
        ai_tables_tried=ai.tried,
        ai_tables_found=ai.found,
        rereads=rereads,
        rereads_pending=rereads_pending,
    )


def parse_lists(
    session: Session,
    *,
    since: date = date(2026, 7, 1),
    attachment_limit: int = 200,
    fetcher: PoliteFetcher | None = None,
    ai_client=None,
) -> ListReport:
    """ai_client：配了 AI 时传入（youju.ai.get_chat_client()），
    规则找不到名称列的表格请 AI 认列。"""
    ai_stats = _AIStats()
    if attachment_limit < 1 or attachment_limit > 200:
        raise ValueError("单次附件上限必须在1到200之间")
    documents = session.scalars(
        select(Document)
        .join(Source)
        .where(Source.rights_level == 1, Document.publish_date >= since)
        .order_by(Document.id)
    ).all()
    selected = [
        (doc, info)
        for doc in documents
        if (info := classify_title(doc.title, doc.kind_override)).is_list
    ]
    selected_ids = [doc.id for doc, _ in selected]
    previously_parsed = set(
        session.scalars(
            select(ListParse.document_id)
            .join(Document, Document.id == ListParse.document_id)
            .where(Document.publish_date >= since)
            .distinct()
        )
    )
    stale_ids = previously_parsed - set(selected_ids)
    if stale_ids:
        session.query(ListEntry).filter(ListEntry.document_id.in_(stale_ids)).delete(
            synchronize_session=False
        )
        session.query(ListParse).filter(ListParse.document_id.in_(stale_ids)).delete(
            synchronize_session=False
        )
        session.commit()
    _prune_invalid_entries(session, selected_ids)
    settings = get_settings()
    owned = fetcher is None
    if fetcher is None:
        fetcher = PoliteFetcher(
            settings.user_agent,
            settings.request_timeout,
            settings.per_host_interval,
            url_allowed=_government_url,
        )
    try:
        missing = [
            doc.id
            for doc, _ in selected
            if (doc.detail is None or doc.detail.status != "ok")
            and urlsplit(doc.url).path.rsplit(".", 1)[-1].lower() not in SUPPORTED | UNSUPPORTED
        ]
        if missing:
            fetch_details(session, limit=len(missing), document_ids=missing, fetcher=fetcher)
        rescan = _details_to_rescan(session, selected_ids)
        if rescan:
            fetch_details(
                session, limit=len(rescan), document_ids=rescan, fetcher=fetcher, refetch=True
            )
        attachments_fetched = 0
        attachments_deferred = 0
        # 这一轮回过"访问过于频繁"的网站，不再向它下载（_fetch）；没读的留到下一轮，算在留下的数里
        paused: set[str] = set()
        # 按现在的规则重读一次的（_rereadable）：(文件, 名单分类, 网址, 扩展名, 来源类型)，
        # 这一轮平常的读完以后再读
        rereads: list[tuple[Document, ListClassification, str, str, str]] = []
        # 放到最后再试的（_retry_last）：(上次试的时间, 文件, 名单分类, 网址, 扩展名, 来源类型)。
        # 再被挡回只停后面的：不会每一轮都先试它、一挡回就停站，让这个网站后面的文件一直读不到；
        # 网站一直嫌快时每轮也只被挡回一次。上次试得早的先试，同一个网站上的几个轮流先试
        retry_last: list[tuple[datetime, Document, ListClassification, str, str, str]] = []
        for doc, info in selected:
            path = urlsplit(doc.url).path.lower()
            direct_extension = path.rsplit(".", 1)[-1] if "." in path.rsplit("/", 1)[-1] else ""
            if direct_extension in UNSUPPORTED:
                record = session.scalar(
                    select(ListParse).where(
                        ListParse.document_id == doc.id, ListParse.source_url == doc.url
                    )
                )
                if _should_attempt(record):
                    _save(session, doc, doc.url, "detail", info, None, "暂不支持旧版或专有格式")
                continue
            if direct_extension in SUPPORTED:
                record = session.scalar(
                    select(ListParse).where(
                        ListParse.document_id == doc.id, ListParse.source_url == doc.url
                    )
                )
                if _should_attempt(record, direct_extension):
                    if _retry_last(record):
                        retry_last.append(
                            (record.attempted_at, doc, info, doc.url, direct_extension, "detail")
                        )
                    elif attachments_fetched >= attachment_limit:
                        attachments_deferred += 1
                    elif _parse_source(
                        session,
                        doc,
                        doc.url,
                        direct_extension,
                        "detail",
                        info,
                        fetcher,
                        _ai_picker(ai_client, doc.title, ai_stats),
                        paused=paused,
                    ):
                        attachments_fetched += 1
                    else:
                        attachments_deferred += 1
                elif _rereadable(record, direct_extension):
                    rereads.append((doc, info, doc.url, direct_extension, "detail"))
                continue
            detail = session.get(DocumentDetail, doc.id)
            if detail is None or detail.status != "ok":
                record = session.scalar(
                    select(ListParse).where(
                        ListParse.document_id == doc.id, ListParse.source_url == doc.url
                    )
                )
                if _should_attempt(record):
                    _save(session, doc, doc.url, "detail", info, None, "详情不可用")
                continue
            html_url = detail.final_url or doc.url
            source_url = html_url
            record = session.scalar(
                select(ListParse).where(
                    ListParse.document_id == doc.id, ListParse.source_url == source_url
                )
            )
            if _should_attempt(record):
                if _retry_last(record):
                    retry_last.append(
                        (record.attempted_at, doc, info, source_url, "html", "detail")
                    )
                else:
                    _parse_source(
                        session,
                        doc,
                        source_url,
                        "html",
                        "detail",
                        info,
                        fetcher,
                        _ai_picker(ai_client, doc.title, ai_stats),
                        paused=paused,
                    )
            elif _rereadable(record, "html") or _text_list_reread(
                session, doc, record, "html", "detail"
            ):
                rereads.append((doc, info, source_url, "html", "detail"))
            for attachment in detail.attachments:
                record = session.scalar(
                    select(ListParse).where(
                        ListParse.document_id == doc.id, ListParse.source_url == attachment.url
                    )
                )
                if not _should_attempt(record, attachment.extension):
                    if _rereadable(record, attachment.extension):
                        rereads.append(
                            (doc, info, attachment.url, attachment.extension.lower(), "attachment")
                        )
                    continue
                if _retry_last(record):
                    retry_last.append(
                        (
                            record.attempted_at,
                            doc,
                            info,
                            attachment.url,
                            attachment.extension.lower(),
                            "attachment",
                        )
                    )
                    continue
                downloadable = attachment.extension.lower() in SUPPORTED and _government_url(
                    attachment.url
                )
                if downloadable and attachments_fetched >= attachment_limit:
                    attachments_deferred += 1
                    continue
                if not _parse_source(
                    session,
                    doc,
                    attachment.url,
                    attachment.extension.lower(),
                    "attachment",
                    info,
                    fetcher,
                    _ai_picker(ai_client, doc.title, ai_stats),
                    paused=paused,
                ):
                    attachments_deferred += 1
                elif downloadable:
                    attachments_fetched += 1
        reread_count, reread_pending = _reread(
            session, rereads, fetcher, ai_client, ai_stats, paused
        )
        # 同一份文件里同一个网址只试一次（附件题录里重复列了，记录只有一条；挑的时候看的是同一条
        # 记录，不会一个放到最后、一个这一轮先读了）
        tried: set[tuple[int, str]] = set()
        for _, doc, info, url, extension, kind in sorted(
            retry_last, key=lambda item: (item[0], item[1].id)
        ):
            if (doc.id, url) in tried:
                continue
            tried.add((doc.id, url))
            # 详情页本身不算附件；别的都是以前下载过的文件（扩展名支持、政府网站）
            counted = extension in SUPPORTED
            if counted and attachments_fetched >= attachment_limit:
                attachments_deferred += 1
            elif _parse_source(
                session,
                doc,
                url,
                extension,
                kind,
                info,
                fetcher,
                _ai_picker(ai_client, doc.title, ai_stats),
                paused=paused,
            ):
                if counted:
                    attachments_fetched += 1
            elif counted:
                attachments_deferred += 1
    finally:
        if owned:
            fetcher.close()
    return _report(
        session,
        selected_ids,
        attachments_fetched,
        attachments_deferred,
        ai_stats,
        reread_count,
        reread_pending,
    )


def _reread(
    session: Session,
    rereads: list[tuple[Document, ListClassification, str, str, str]],
    fetcher: PoliteFetcher,
    ai_client,
    ai_stats: _AIStats,
    paused: set[str] | None = None,
) -> tuple[int, int]:
    """按现在的规则重读一次（见 LEGACY_NO_TABLE）：新发的先读，每轮最多 REREAD_LIMIT 份；返回
    (读了几份, 留到下一轮几份)。详情页本身（来源类型 detail、不是直接链到文件的）在这份文件已经有
    企业名时不重读：企业名在附件里，详情页上的表格多半是排版用的。这一轮停取的网站（paused）上的
    不读、不占名额，留到下一轮；这一轮重读时回过验证页的网站（checked，只停重读）也一样。"""
    with_entries = set(
        session.scalars(
            select(ListEntry.document_id)
            .where(ListEntry.document_id.in_({doc.id for doc, *_ in rereads}))
            .distinct()
        )
    )
    # 同一份文件里同一个网址只读一次（附件题录里重复列了、和文件本身的网址相同等，记录只有一条）
    seen: set[tuple[int, str]] = set()
    wanted = []
    for item in rereads:
        doc, _info, url, extension, kind = item
        layout_table = kind == "detail" and extension == "html" and doc.id in with_entries
        if (doc.id, url) in seen or layout_table:
            continue
        seen.add((doc.id, url))
        wanted.append(item)
    # 只选了发布日期在范围里的文件，日期不会是空的；万一是空的排在最后，不让整轮出错
    wanted.sort(key=lambda item: (item[0].publish_date or date.min, item[0].id), reverse=True)
    done = skipped = 0
    checked: set[str] = set()
    for index, (doc, info, url, extension, kind) in enumerate(wanted):
        if done == REREAD_LIMIT:
            return done, skipped + len(wanted) - index
        # 读之前再看一眼记录：这一轮里已经变了的（不再是要重读的那几种）就不读
        record = session.scalar(
            select(ListParse).where(ListParse.document_id == doc.id, ListParse.source_url == url)
        )
        if not (
            _rereadable(record, extension)
            or _text_list_reread(session, doc, record, extension, kind)
        ):
            continue
        if _parse_source(
            session,
            doc,
            url,
            extension,
            kind,
            info,
            fetcher,
            _ai_picker(ai_client, doc.title, ai_stats),
            reread=True,
            paused=paused,
            reread_paused=checked,
        ):
            done += 1
        else:
            skipped += 1
    return done, skipped
