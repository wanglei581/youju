"""名单精确匹配的共享查询核心。

这里不组装 API 返回格式，只负责公开口径、名称/信用代码精确匹配、别名回溯和通知归并。
调用方可以用返回的轻量条目组装自己的展示结果。
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date

from sqlalchemy import Select, and_, func, not_, or_, select
from sqlalchemy.orm import Session, aliased

from youju.dedup import canonical_ids
from youju.lists.rules import (
    HONOR_TITLE,
    PERSON_TITLE,
    PUNITIVE_TITLE,
    normalize_name,
    valid_org_name,
)
from youju.models import Document, DocumentMerge, ListEntry, Source
from youju.takedown import available_condition


@dataclass(frozen=True)
class ListLookupMatch:
    """一份归并后的名单及其最适合展示的匹配条目。"""

    master_id: int
    document_id: int
    publish_date: date | None
    entry_id: int
    name: str
    normalized_name: str
    credit_code: str | None
    category: str
    batch: str | None
    sequence: str | None
    region: str | None


@dataclass(frozen=True)
class ListLookupResult:
    query: str
    matches: tuple[ListLookupMatch, ...]
    ambiguous: bool
    truncated: bool

    @property
    def master_ids(self) -> list[int]:
        return [match.master_id for match in self.matches]


def public_condition(document=Document, source=Source):
    """可以公开给小程序的文件口径。

    调用方的查询必须已经连接 ``Source``；人工定为“不是名单”的文件在各自查询中另外排除。
    """

    twin = aliased(Document)
    twin_source = aliased(Source)
    level1_twin = (
        select(DocumentMerge.duplicate_id)
        .join(twin, twin.id == DocumentMerge.duplicate_id)
        .join(twin_source, twin_source.id == twin.source_id)
        .where(
            DocumentMerge.canonical_id == document.id,
            DocumentMerge.active.is_(True),
            twin_source.rights_level == 1,
        )
        .exists()
    )
    return and_(available_condition(document), or_(source.rights_level == 1, level1_twin))


def list_title_allowed(document=Document):
    """进企业查询的名单（D-091 ③）：标题不带失信、处罚等惩戒类的字（"无失信""无违法违规"这类
    信用、合规状况的名单也不进）；以个人为主的（"人才名单""专家名单""人选"这类）不进。和
    rules.excluded_list_title 同一口径，后者管解析。"""

    def has(words):
        return or_(*[document.title.contains(word, autoescape=True) for word in words])

    return and_(not_(has(PUNITIVE_TITLE)), not_(has(PERSON_TITLE)), not_(has(HONOR_TITLE)))


def _public_entries(stmt: Select) -> Select:
    """给名单条目查询加公开来源、人工类型和名单范围的口径。"""

    return (
        stmt.join(Document, Document.id == ListEntry.document_id)
        .join(Source, Source.id == Document.source_id)
        .where(
            public_condition(),
            or_(Document.kind_override.is_(None), Document.kind_override == "名单"),
            list_title_allowed(),
        )
    )


def lookup_list_matches(
    session: Session,
    value: str,
    *,
    scan_limit: int | None = 2000,
    result_limit: int | None = 100,
) -> ListLookupResult:
    """按查名单接口的口径返回精确匹配。

    ``scan_limit`` 和 ``result_limit`` 保留接口原有的防止极端结果拖慢请求的限制；名单比对传入
    ``None``，逐行取得该企业全部归并后的通知。查询只选择索引字段和展示条目字段，不加载 ORM
    关联整行。
    """

    query = normalize_name(value)
    code = query.upper()
    direct = or_(ListEntry.normalized_name == query, ListEntry.credit_code == code)

    # 只有名称直匹配出来的多个代码才算“多个同名”；信用代码查询本身不会触发该提示。
    name_codes = set(
        session.scalars(
            _public_entries(select(ListEntry.credit_code).distinct()).where(
                ListEntry.normalized_name == query,
                ListEntry.credit_code.is_not(None),
            )
        )
    )
    codes = set(
        session.scalars(
            _public_entries(select(ListEntry.credit_code).distinct())
            .where(direct, ListEntry.credit_code.is_not(None))
            .limit(20)
        )
    )
    matched = or_(direct, ListEntry.credit_code.in_(codes)) if codes else direct

    found_stmt = _public_entries(
        select(ListEntry.document_id, Document.publish_date).distinct()
    ).where(matched)
    if scan_limit is not None:
        found = session.execute(
            found_stmt.order_by(Document.publish_date.desc(), ListEntry.document_id.desc()).limit(
                scan_limit + 1
            )
        ).all()
        scanned_all = len(found) <= scan_limit
        found = found[:scan_limit]
    else:
        found = session.execute(
            found_stmt.order_by(Document.publish_date.desc(), ListEntry.document_id.desc())
        ).all()
        scanned_all = True

    mapping = canonical_ids(session, [doc_id for doc_id, _ in found])
    newest: dict[int, date | None] = {}
    for doc_id, published in found:
        master = mapping.get(doc_id, doc_id)
        if master not in newest or (published and (newest[master] or date.min) < published):
            newest[master] = published
    masters = sorted(
        newest,
        key=lambda master: (newest[master] is not None, newest[master] or date.min, master),
        reverse=True,
    )
    truncated = (
        len(masters) > (result_limit if result_limit is not None else len(masters))
        or not scanned_all
    )
    if result_limit is not None:
        masters = masters[:result_limit]
    keep = set(masters)
    if not keep:
        return ListLookupResult(query, (), len(name_codes) > 1, truncated)

    # 只读取组装 matched 字段需要的列；按条目 id 保持旧接口的稳定优先顺序。
    members = [doc_id for doc_id, _ in found if mapping.get(doc_id, doc_id) in keep]
    rows = session.execute(
        select(
            ListEntry.id,
            ListEntry.document_id,
            Document.publish_date,
            ListEntry.name,
            ListEntry.normalized_name,
            ListEntry.credit_code,
            ListEntry.category,
            ListEntry.batch,
            ListEntry.sequence,
            ListEntry.region,
        )
        .join(Document, Document.id == ListEntry.document_id)
        .where(ListEntry.document_id.in_(members), matched)
        .order_by(ListEntry.id)
    ).all()
    best: dict[int, ListLookupMatch] = {}
    for (
        entry_id,
        document_id,
        publish_date,
        name,
        normalized_name,
        credit_code,
        category,
        batch,
        sequence,
        region,
    ) in rows:
        master = mapping.get(document_id, document_id)
        if master not in keep:
            continue
        current = best.get(master)
        if current is not None and not (
            normalized_name == query and current.normalized_name != query
        ):
            continue
        best[master] = ListLookupMatch(
            master_id=master,
            document_id=document_id,
            publish_date=publish_date,
            entry_id=entry_id,
            name=name,
            normalized_name=normalized_name,
            credit_code=credit_code,
            category=category,
            batch=batch,
            sequence=sequence,
            region=region,
        )

    ordered = tuple(best[master] for master in masters if master in best)
    return ListLookupResult(query, ordered, len(name_codes) > 1, truncated)


# 简称候选：数据库里按名称去重、排好序后最多取这么多行，再逐个做企业/机构校验
CANDIDATE_ROWS = 200
# 包含某个词的名称一页最多取这么多个，再按这一页的名称精确取条目（IN 列表不至于太长）
NAME_BATCH = 1000
# 一页一页取名称最多查这么多次。命中的名称绝大多数有公开条目（12/06 本机线上规模：96.5%），
# 一页就凑够；公开的太稀、两页还不够时，改用改前的一条查询在数据库里做完——再往下取，每页都要把
# 剩下的命中名称再扫一遍，页数一多反而比改前慢
NAME_PAGES = 2


def _escape(part: str) -> str:
    """LIKE 模式里的通配符和转义符先转义（转义符用 !）。"""
    return part.replace("!", "!!").replace("%", "!%").replace("_", "!_")


def names_containing(session: Session, part: str) -> Iterator[list[str] | None]:
    """名单条目里名称（规范化后）包含 part 的名称，去重、按名称排好，一页一页取（每页最多
    NAME_BATCH 个，从上一页最后一个名称往后接着取）。调用方凑够要的行数就不再往下取。
    查了 NAME_PAGES 次还没取完时，最后给一个 None：调用方改用一条查询在数据库里做完。

    两头带通配符的 LIKE 用不上索引，只能逐行看。这里只读名称索引（ix_list_entries_normalized_name，
    里面只有名称和条目编号），不连文件表、不读整行：12/06 本机按线上规模（61 万条）实测扫一遍约
    0.1 秒，原来连着文件表把整张条目表扫一遍要 1–1.5 秒（线上服务器上更慢）。按名称索引的顺序往后
    扫，凑够一页就停，不把包含常见词（如"有限"，30 多万个）的名称一次全取进内存。不看公开口径，
    调用方再按这些名称精确取条目（走同一个索引），照原来的口径过滤、排序。"""
    name = ListEntry.normalized_name
    after = None
    for _ in range(NAME_PAGES):
        stmt = (
            select(name)
            .where(name.like(f"%{_escape(part)}%", escape="!"))
            .group_by(name)
            .order_by(name)
            .limit(NAME_BATCH)
        )
        if after is not None:
            stmt = stmt.where(name > after)
        page = list(session.scalars(stmt))
        if page:
            yield page
        if len(page) < NAME_BATCH:
            return
        after = page[-1]
    yield None


# 按名称长度、名称排序时只让 MySQL 留排在前面的 NAME_BATCH 条，不把命中的几十万条都排一遍、写到
# 磁盘临时文件：名称最长 256 个字，一条排序数据最多约 2 KB，默认 256 KB 的排序内存只放得下 126 条，
# 这一条查询单独给 4 MB（NAME_BATCH 条约 2 MB）。12/06 本机线上规模实测"有限"：默认分 259 块写临时
# 文件、合并 43 遍；给 4 MB 后不写磁盘，最多用约 2 MB。这个提示不影响结果，没生效也只是慢一点
_TOP_SORT_HINT = "/*+ SET_VAR(sort_buffer_size = 4194304) */"


def candidate_names(session: Session, query: str) -> Iterator[list[str] | None]:
    """名称包含 query 的名称，去重，按简称候选的顺序（以 query 开头的在前，再按名称长度、名称）
    一页一页取，调用方凑够就停。查了 NAME_PAGES 次还没取完时，最后给一个 None。

    先取以 query 开头的（前缀 LIKE 走名称索引的范围），再取包含但不以它开头的；每段按名称长度、
    名称排好取前 NAME_BATCH 条，从上一页最后一条往后接着取。不在数据库里分组去重（分组和排序
    不是同一个顺序时，MySQL 要先把命中的名称全放进临时表，"有限"有 30 多万个），只让它按顺序
    留前 NAME_BATCH 条；同一个名称挨在一起，这里去掉重复的。排序在数据库里做，和取条目时的
    ORDER BY 用同样的写法。"""
    name = ListEntry.normalized_name
    length = func.char_length(name)
    starts = name.like(f"{_escape(query)}%", escape="!")
    contains = name.like(f"%{_escape(query)}%", escape="!")
    queries = 0
    for part in (starts, and_(contains, not_(starts))):
        after = None
        while True:
            if queries == NAME_PAGES:
                yield None
                return
            queries += 1
            stmt = (
                select(name, length)
                .prefix_with(_TOP_SORT_HINT, dialect="mysql")
                .where(part)
                .order_by(length, name)
                .limit(NAME_BATCH)
            )
            if after is not None:
                stmt = stmt.where(or_(length > after[1], and_(length == after[1], name > after[0])))
            page = session.execute(stmt).all()
            if page:
                yield list(dict.fromkeys(row[0] for row in page))
            if len(page) < NAME_BATCH:
                break
            after = tuple(page[-1])


def lookup_name_candidates(session: Session, value: str, *, limit: int = 20) -> list[str]:
    """简称候选：公开名单条目里名称包含这个词的企业和机构全称。

    去重后以这个词开头的排前面，再按名称长度、字典序排，最多 20 个。
    查全部名单条目，不只看最近的（10/9 本机 20 万条实测：
    "海尔"查全部有 27 个候选，只查最近 2 万条只有 3 个）。两头带通配符的 LIKE 用不上索引，
    先用 candidate_names 只在名称索引里按候选的顺序一页一页找出包含这个词的名称，再按这一页的
    名称精确取条目，公开口径、去重、排序、取前 CANDIDATE_ROWS 行仍在数据库里做，不把命中的行
    全取回来；接口另有限流。凑够 CANDIDATE_ROWS 行就停，和一次查全部再取前 CANDIDATE_ROWS 行
    结果一样；两页还不够（公开的名称太稀）就照改前一次查全部。条目入库时已校验是企业或机构，
    这里再校验一次，防遗留的个人条目。LIKE 模式参数化，通配符和转义符先转义。
    """
    query = normalize_name(value)
    if len(query) < 2:
        return []
    escaped = _escape(query)
    # 改前的那条查询：分页时加上"名称在这一页里"，两页还不够时原样用
    every = (
        _public_entries(
            select(
                ListEntry.normalized_name,
                func.min(ListEntry.name),
                func.min(ListEntry.credit_code),
            )
        )
        .where(ListEntry.normalized_name.like(f"%{escaped}%", escape="!"))
        .group_by(ListEntry.normalized_name)
        .order_by(
            ListEntry.normalized_name.like(f"{escaped}%", escape="!").desc(),
            func.char_length(ListEntry.normalized_name),
            ListEntry.normalized_name,
        )
    )
    rows = []
    for page in candidate_names(session, query):
        if page is None:
            rows = session.execute(every.limit(CANDIDATE_ROWS)).all()
            break
        rows += session.execute(
            every.where(ListEntry.normalized_name.in_(page)).limit(CANDIDATE_ROWS - len(rows))
        ).all()
        if len(rows) >= CANDIDATE_ROWS:
            break
    # 以这个词开头的排前面（"海尔智家"先于"上海尔控科技"），再按名称长度、字典序
    names = [
        (not normalized.startswith(query), len(name), name)
        for normalized, name, code in rows
        if valid_org_name(name, code)
    ]
    return [name for *_, name in sorted(names)][:limit]
