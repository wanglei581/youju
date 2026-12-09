"""查名单提速（12/06）：换了取法，返回的内容和改前一样。

- 收录份数（"已收录的 N 份"）：看板统计有缓存、只有企业数有缓存、都没有，三种情况都等于名单看板
  各类型份数之和；"读出了企业名称的归并组"和企业数的键是同一个集合。
- 最早日期、没读出和没读全的份数：先取有条目、有解析记录的文件编号再判断，和改前的写法一样。
- 名单看板的发文机关：只取发文机关，和改前读整份详情时挑同一份（正文一样长时也是）。
- 简称候选、相近名称：先在名称索引里一页一页找（一次最多取 NAME_BATCH 个名称）、再按这一页的名称
  取条目，每页大小不影响结果；最多查 NAME_PAGES 页，公开的名称太稀时改用改前的一条查询，结果也一样；
  相近名称照旧只看按名称排在前面的 500 个；凑够就不再往下取。
- 名单看板的企业数仍是一条查询（先读有条目的文件编号再连文件）：先取数据版本再汇总，中间别的连接
  提交了条目也照样算进去；连接顺序提示不出警告。
- 整次查名单在同一个一致性快照里读：数据推送在几步之间提交，这一次照旧看到提交前的数据；
  紧急下架也一样，下一次请求马上就不列了。
- 被拒的请求（参数不对、被限流）不碰数据库：快照在限流之后才设。
"""

import copy
from collections import deque
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, or_, select, text, update

from youju.api import v1
from youju.api.app import app
from youju.db import get_session
from youju.issuer import normalize_issuer
from youju.lists import lookup as lookup_module
from youju.lists.lookup import list_title_allowed
from youju.lists.rules import candidate_key, is_person_query, normalize_name, valid_org_name
from youju.models import (
    Document,
    DocumentDetail,
    DocumentMerge,
    EmergencyTakedown,
    ListEntry,
    ListParse,
    Source,
)
from youju.report_revision import list_count_revision, publication_revision
from youju.takedown import available_condition

NOW = datetime(2026, 9, 27, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
MISS = "某某不存在科技有限公司"


# client 夹具把限流换成空的；被拒请求那条测试要用真的
_LIMIT_LOOKUP = v1._limit_lookup


@pytest.fixture
def client(session_factory, monkeypatch):
    def override():
        with session_factory() as session:
            yield session

    monkeypatch.setattr(v1, "now", lambda: NOW)
    monkeypatch.setattr(v1, "_limit_lookup", lambda request: None)
    app.dependency_overrides[get_session] = override
    yield TestClient(app)
    app.dependency_overrides.clear()


def _source(session, province: str, rights_level: int, host: str) -> Source:
    source = Source(
        level="省级",
        province=province,
        dept="科技",
        dept_full_name=f"{province}省科学技术厅",
        column_name="通知",
        url=f"https://{host}/notice",
        rights_level=rights_level,
    )
    session.add(source)
    session.flush()
    return source


def _doc(session, source: Source, key: str, title: str, published: date, **extra) -> int:
    host = source.url.split("/")[2]
    stamp = datetime.now(UTC)
    document = Document(
        source_id=source.id,
        url=f"https://{host}/{key}.html",
        url_key=f"{host}/{key}.html",
        title=title,
        publish_date=published,
        first_seen_at=stamp,
        last_seen_at=stamp,
        **extra,
    )
    session.add(document)
    session.flush()
    return document.id


def _entry(document_id: int, name: str, sequence: str) -> ListEntry:
    return ListEntry(
        document_id=document_id,
        source_url=f"https://example.gov.cn/{document_id}.pdf",
        name=name,
        normalized_name=name,
        sequence=sequence,
        category="企业",
    )


def _merge(duplicate: int, canonical: int, active: bool = True) -> DocumentMerge:
    return DocumentMerge(
        duplicate_id=duplicate, canonical_id=canonical, active=active, match_key="same"
    )


def _parse(document_id: int, failure_reason: str | None = None) -> ListParse:
    return ListParse(
        document_id=document_id,
        source_url=f"https://example.gov.cn/{document_id}.pdf",
        source_kind="pdf",
        status="ok",
        failure_reason=failure_reason,
        attempted_at=datetime.now(UTC),
    )


@pytest.fixture
def lists_data(session) -> dict[str, int]:
    """各种口径的名单：归并、只有副本读出名称、二级来源和一级来源归并、副本是二级来源、标题排除、
    人工改类型、空名称、正式下架（主文件、单份）、紧急下架（单份、副本、已撤销）、归并停用；
    带解析记录和详情。"""
    pub = _source(session, "山东", 1, "pub.example.gov.cn")
    priv = _source(session, "江苏", 2, "priv.example.gov.cn")
    day = date(2026, 9, 20)
    taken = datetime(2026, 9, 1, tzinfo=UTC)
    high_title = "山东省2026年高新技术企业名单公示"
    ids = {
        "high": _doc(session, pub, "high", high_title, day),
        "high_dup": _doc(session, pub, "high_dup", high_title, day),
        # 主文件自己没读出名称，副本读出了：这一组算读出了
        "special": _doc(session, pub, "special", "山东省2026年拟入选专精特新企业名单公布", day),
        "special_dup": _doc(
            session, pub, "special_dup", "山东省2026年拟入选专精特新企业名单公布", day
        ),
        "green": _doc(session, pub, "green", "山东省2026年绿色工厂名单公示", date(2026, 1, 8)),
        # 二级来源的主文件，和一级来源的副本归并：整组公开
        "jiangsu": _doc(session, priv, "jiangsu", "江苏省2026年高新技术企业名单公布", day),
        "jiangsu_twin": _doc(session, pub, "jiangsu_twin", "江苏省2026年高新技术企业名单公布", day),
        "priv_only": _doc(
            session, priv, "priv_only", "江苏省2026年科技型中小企业名单公布", date(2026, 1, 7)
        ),
        "punitive": _doc(
            session, pub, "punitive", "山东省2026年严重失信企业名单公示", date(2026, 1, 5)
        ),
        "blank": _doc(session, pub, "blank", "山东省2026年科技型中小企业名单公布", day),
        "override_other": _doc(
            session,
            pub,
            "override_other",
            "山东省2026年高新技术企业补充名单公示",
            date(2026, 3, 1),
            kind_override="政策",
        ),
        "override_list": _doc(
            session,
            pub,
            "override_list",
            "关于公布2026年度创新型企业评价结果的通知",
            day,
            kind_override="名单",
        ),
        "gone": _doc(
            session,
            pub,
            "gone",
            "山东省2026年专精特新企业名单公示",
            date(2026, 1, 6),
            taken_down_at=taken,
        ),
        "gone_master": _doc(
            session,
            pub,
            "gone_master",
            "山东省2026年专精特新企业名单公示（第二批）",
            day,
            taken_down_at=taken,
        ),
        "gone_master_dup": _doc(
            session, pub, "gone_master_dup", "山东省2026年专精特新企业名单公示（第二批）", day
        ),
        "batch2": _doc(session, pub, "batch2", "山东省2026年高新技术企业名单公示（第二批）", day),
        "batch2_old": _doc(
            session, pub, "batch2_old", "山东省2026年高新技术企业名单公示（第二批）", day
        ),
        # 副本是二级来源（它自己不公开）：主文件这一组没有能公开的名称
        "lvl2_master": _doc(
            session, pub, "lvl2_master", "山东省2026年科技型中小企业名单公示（第二批）", day
        ),
        "lvl2_dup": _doc(
            session, priv, "lvl2_dup", "山东省2026年科技型中小企业名单公示（第二批）", day
        ),
        # 服务器上的紧急下架：单份、只记在副本上（整组不公开）、已撤销的（照常公开）
        "urgent": _doc(
            session,
            pub,
            "urgent",
            "山东省2026年科技型中小企业名单公示（第三批）",
            date(2026, 1, 4),
        ),
        "urgent_master": _doc(
            session, pub, "urgent_master", "山东省2026年专精特新企业名单公示（第三批）", day
        ),
        "urgent_dup": _doc(
            session, pub, "urgent_dup", "山东省2026年专精特新企业名单公示（第三批）", day
        ),
        "urgent_lifted": _doc(
            session, pub, "urgent_lifted", "山东省2026年高新技术企业名单公示（第三批）", day
        ),
    }
    session.add_all(
        [
            _merge(ids["high_dup"], ids["high"]),
            _merge(ids["special_dup"], ids["special"]),
            _merge(ids["jiangsu_twin"], ids["jiangsu"]),
            _merge(ids["gone_master_dup"], ids["gone_master"]),
            _merge(ids["batch2_old"], ids["batch2"], active=False),
            _merge(ids["lvl2_dup"], ids["lvl2_master"]),
            _merge(ids["urgent_dup"], ids["urgent_master"]),
        ]
    )
    session.add_all(
        EmergencyTakedown(
            document_id=ids[key],
            url_key=f"pub.example.gov.cn/{key}.html",
            batch=f"{n:032x}",
            reason="投诉",
            note="测试",
            created_by="测试",
            lifted_at=lifted,
        )
        for n, (key, lifted) in enumerate(
            [("urgent", None), ("urgent_dup", None), ("urgent_lifted", datetime.now(UTC))]
        )
    )
    names = {
        "high": ["甲公司", "乙公司"],
        "high_dup": ["甲公司", "丙公司"],
        "special_dup": ["丁公司"],
        "jiangsu": ["不公开公司"],
        "jiangsu_twin": ["戊公司"],
        "priv_only": ["己公司"],
        "punitive": ["庚公司"],
        "blank": [""],
        "override_other": ["辛公司"],
        "override_list": ["壬公司"],
        "gone": ["癸公司"],
        "gone_master_dup": ["子公司"],
        "batch2": ["丑公司"],
        "batch2_old": ["寅公司"],
        "lvl2_dup": ["卯公司"],
        "urgent": ["辰公司"],
        "urgent_master": ["巳公司"],
        "urgent_lifted": ["午公司"],
    }
    session.add_all(
        _entry(ids[key], name, str(i))
        for key, values in names.items()
        for i, name in enumerate(values)
    )
    session.add_all(
        [
            _parse(ids["high"], "PDF 共 120 页，仅解析前 50 页"),
            _parse(ids["green"]),  # 没读出名称
            _parse(ids["special"]),  # 没读出名称（副本读出了，主文件自己仍算没读出）
            _parse(ids["punitive"]),
            _parse(ids["priv_only"]),
            _parse(ids["gone"]),
            _parse(ids["lvl2_master"]),
            _parse(ids["urgent"]),
        ]
    )
    # 发文机关：同一组里正文最长的那份详情的；没有就用来源的机关名称
    stamp = datetime.now(UTC)
    session.add_all(
        [
            DocumentDetail(
                document_id=ids["high"],
                body_text="短",
                issuer="山东省工业和信息化厅",
                fetched_at=stamp,
                status="ok",
            ),
            DocumentDetail(
                document_id=ids["high_dup"],
                body_text="较长的正文" * 10,
                issuer="山东省科学技术厅 山东省财政厅",
                fetched_at=stamp,
                status="ok",
            ),
            DocumentDetail(
                document_id=ids["batch2"],
                body_text="正文",
                issuer="",
                fetched_at=stamp,
                status="ok",
            ),
        ]
    )
    session.commit()
    return ids


def _clear() -> None:
    v1._LOOKUP_COVERAGE.clear()
    v1._REPORT_CACHE.clear()
    v1._LIST_COUNTS.clear()


def _coverage(client) -> dict:
    v1._LOOKUP_COVERAGE.clear()
    response = client.get("/api/v1/lists/lookup", params={"q": MISS})
    assert response.status_code == 200
    return response.json()["coverage"]


def _board(client, days: int = 30) -> dict:
    return client.get("/api/v1/reports/lists", params={"days": days, "size": 100}).json()


def _scope(client) -> int:
    return sum(item["lists"] for item in _board(client)["stats"]["by_type"])


def _not_here(*args, **kwargs):
    raise AssertionError("这种缓存状态下不该走到这里")


def test_coverage_lists_is_the_board_scope_in_every_cache_state(
    client, lists_data, session, monkeypatch
):
    ids = lists_data
    listed = v1._documents_with_entries(session)
    revision = publication_revision(session, "lists")
    named = v1._named_list_groups(session, listed)
    assert named == set(v1._list_entry_counts(session, revision))
    assert named == {
        ids[key]
        for key in (
            "high",
            "special",
            "jiangsu",
            "override_list",
            "batch2",
            "batch2_old",
            "urgent_lifted",
        )
    }  # gone_master、urgent_master：整组不公开（主文件下架、副本紧急下架），读出的名称都不算
    _clear()
    scope = _scope(client)
    assert scope == 7

    # 都没缓存（刚推完数据）：不为这一个数去数每份名单的企业，也不顺带算整份看板存起来
    _clear()
    with monkeypatch.context() as patch:
        patch.setattr(v1, "_list_entry_counts", _not_here)
        assert _coverage(client)["lists"] == scope
    assert not v1._REPORT_CACHE and not v1._LIST_COUNTS

    # 看板统计有缓存（同一个键）：直接加（企业数的缓存清掉，只有看板这一份能答）
    _clear()
    _scope(client)
    v1._LIST_COUNTS.clear()
    with monkeypatch.context() as patch:
        patch.setattr(v1, "_list_entry_counts", _not_here)
        patch.setattr(v1, "_named_list_groups", _not_here)
        assert _coverage(client)["lists"] == scope

    # 只有企业数有缓存（看板别的筛选刚算过）：看它的键
    _clear()
    _board(client, days=90)
    with monkeypatch.context() as patch:
        patch.setattr(v1, "_named_list_groups", _not_here)
        assert _coverage(client)["lists"] == scope

    # 数据变了，缓存的企业数版本对不上：不用它
    session.add(_entry(ids["green"], "绿色公司", "1"))
    session.commit()
    v1._REPORT_CACHE.clear()
    assert _coverage(client)["lists"] == scope + 1 == _scope(client)


def test_coverage_reads_each_cache_only_while_fresh(client, lists_data, session, monkeypatch):
    """看板统计的缓存认同一个键、5 分钟内才用；企业数的缓存认同一个版本、1 小时内才用。把缓存里的
    数改成认得出来的，看收录份数是不是照着它算。"""
    ids = lists_data
    _clear()
    scope = _scope(client)
    key = (30, None, "", "", NOW.date(), publication_revision(session, "lists"))
    stamp, board = v1._REPORT_CACHE[key]
    marked = copy.deepcopy(board)
    for item in marked["stats"]["by_type"]:
        item["lists"] = 0
    marked["stats"]["by_type"][0]["lists"] = 1000
    v1._REPORT_CACHE[key] = (stamp, marked)
    v1._LIST_COUNTS.clear()
    assert _coverage(client)["lists"] == 1000
    v1._REPORT_CACHE[key] = (stamp - v1.REPORT_CACHE_TTL, marked)  # 过了 5 分钟
    assert _coverage(client)["lists"] == scope

    # 企业数的缓存（看板别的筛选算的）：缓存里去掉一组，收录份数跟着少一份
    _clear()
    _board(client, days=90)
    assert key not in v1._REPORT_CACHE
    version, stamp, counts = v1._LIST_COUNTS["all"]
    fewer = {doc_id: n for doc_id, n in counts.items() if doc_id != ids["high"]}
    v1._LIST_COUNTS["all"] = (version, stamp, fewer)
    with monkeypatch.context() as patch:
        patch.setattr(v1, "_named_list_groups", _not_here)
        assert _coverage(client)["lists"] == scope - 1
    v1._LIST_COUNTS["all"] = (version, stamp - v1.LIST_COUNTS_TTL, fewer)  # 过了 1 小时
    assert _coverage(client)["lists"] == scope


def test_coverage_with_changes_the_version_does_not_track(client, lists_data, session):
    """来源公开级别这类数据版本管不到的改动：看板缓存还在时，收录份数和看板一样沿用缓存（和改前
    一样）；看板缓存过期后两边都按现在的数据算。冷的时候查名单只算这个数、不存整份看板，之后看板
    自己算，两边一样，不会比改前更旧。"""
    private = session.get(Document, lists_data["priv_only"]).source_id
    _clear()
    before = _scope(client)
    assert _coverage(client)["lists"] == before == 7

    session.get(Source, private).rights_level = 1  # 江苏那几份公开了
    session.commit()
    # 看板缓存还在（版本没变）：两边都沿用缓存
    assert _coverage(client)["lists"] == before == _scope(client)
    # 看板缓存过期：两边都按现在的数据算（企业数的缓存版本含来源公开级别，也不用旧的）
    for key, (stamp, result) in list(v1._REPORT_CACHE.items()):
        v1._REPORT_CACHE[key] = (stamp - v1.REPORT_CACHE_TTL, result)
    after = _coverage(client)["lists"]
    assert after == _scope(client) == before + 2  # 江苏科技型中小企业那份、二级副本那一组

    # 冷的时候先查名单：不存看板；看板随后自己算，和查名单一样
    session.get(Source, private).rights_level = 2
    session.commit()
    _clear()
    assert _coverage(client)["lists"] == before
    assert not v1._REPORT_CACHE
    assert _scope(client) == before

    # 冷的时候先查名单，接着来源公开级别变了，收录范围的 60 秒缓存过期后再查：改前沿用第一次查名单
    # 顺带存下的看板（最多 5 分钟，还是旧数）；现在按现在的数据算，和看板一样（PR 里写明的有意
    # 不同：只会更新，不会更旧）
    _clear()
    assert _coverage(client)["lists"] == before
    session.get(Source, private).rights_level = 1
    session.commit()
    assert _coverage(client)["lists"] == before + 2 == _scope(client)


def test_coverage_since_and_unread_same_as_before(client, lists_data, session):
    """最早日期：有条目、一级来源、没下架、标题不排除的文件里最早的发布日期（人工改成别的类型的
    也算，和改前一样）；没读出、没读全的份数：有解析记录的公开名单里的。都和改前的写法比。"""
    ids = lists_data
    old_since = session.scalar(
        select(func.min(Document.publish_date))
        .select_from(ListEntry)
        .join(Document, Document.id == ListEntry.document_id)
        .join(Source, Source.id == Document.source_id)
        .where(Source.rights_level == 1, available_condition(), list_title_allowed())
    )
    has_entries = (
        select(ListEntry.id).where(ListEntry.document_id == ListParse.document_id).exists()
    )
    old_base = (
        select(func.count(func.distinct(ListParse.document_id)))
        .join(Document, Document.id == ListParse.document_id)
        .join(Source, Source.id == Document.source_id)
        .where(
            Source.rights_level == 1,
            available_condition(),
            or_(Document.kind_override.is_(None), Document.kind_override == "名单"),
            list_title_allowed(),
        )
    )
    old_unread = session.scalar(old_base.where(~has_entries))
    old_partial = session.scalar(
        old_base.where(has_entries, ListParse.failure_reason.like("%仅解析前%"))
    )
    coverage = _coverage(client)
    assert coverage["since"] == old_since.isoformat() == "2026-03-01"
    assert (coverage["unreadLists"], coverage["partialLists"]) == (old_unread, old_partial)
    assert (old_unread, old_partial) == (3, 1)  # 绿色工厂、专精特新主文件、二级副本的主文件；高新

    session.add(_entry(ids["green"], "绿色公司", "1"))
    session.commit()
    coverage = _coverage(client)
    assert coverage["since"] == "2026-01-08"
    assert coverage["unreadLists"] == 2


def test_coverage_without_any_entries_or_parses(client, session):
    _source(session, "山东", 1, "pub.example.gov.cn")
    session.commit()
    coverage = _coverage(client)
    assert (coverage["lists"], coverage["since"]) == (0, None)
    assert (coverage["unreadLists"], coverage["partialLists"]) == (0, 0)


def test_board_issuer_is_from_the_same_detail_as_before(client, lists_data, session):
    ids = lists_data
    details = v1._details(session, [ids["high"], ids["batch2"], ids["special"]])
    records = {int(item["id"]): item for item in _board(client)["recent"]["items"]}
    assert details[ids["high"]].document_id == ids["high_dup"]  # 正文最长的那份
    assert records[ids["high"]]["issuer"] == normalize_issuer(details[ids["high"]].issuer)
    assert records[ids["high"]]["issuer"] == "山东省科学技术厅、山东省财政厅"
    # 详情没写发文机关、没有详情：用来源的机关名称
    assert records[ids["batch2"]]["issuer"] == "山东省科学技术厅"
    assert records[ids["special"]]["issuer"] == "山东省科学技术厅"


def test_board_issuer_ties_pick_the_same_detail_as_before(client, lists_data, session):
    """正文一样长时：主文件那份优先；几份副本一样长时，和改前读整份详情时挑同一份。"""
    ids = lists_data
    session.execute(
        update(DocumentDetail)
        .where(DocumentDetail.document_id == ids["high"])
        .values(body_text="较长的正文" * 10)
    )
    session.commit()
    _clear()
    records = {int(item["id"]): item for item in _board(client)["recent"]["items"]}
    assert records[ids["high"]]["issuer"] == "山东省工业和信息化厅"  # 主文件那份

    high = session.get(Document, ids["high"])
    extra = _doc(
        session, session.get(Source, high.source_id), "high_dup2", high.title, date(2026, 9, 20)
    )
    session.add_all(
        [
            _merge(extra, ids["high"]),
            DocumentDetail(
                document_id=extra,
                body_text="另一份正文" * 12,
                issuer="山东省发展和改革委员会",
                fetched_at=datetime.now(UTC),
                status="ok",
            ),
        ]
    )
    session.execute(
        update(DocumentDetail)
        .where(DocumentDetail.document_id == ids["high_dup"])
        .values(body_text="较长的正文" * 12)
    )
    session.commit()
    _clear()
    records = {int(item["id"]): item for item in _board(client)["recent"]["items"]}
    chosen = v1._details(session, [ids["high"]])[ids["high"]]
    assert chosen.document_id in (ids["high_dup"], extra)
    assert records[ids["high"]]["issuer"] == normalize_issuer(chosen.issuer)


def _old_candidates(session, value: str, *, limit: int = 20) -> list[str]:
    """改前的简称候选（主分支原样）：一条查询在数据库里去重、排序、取前 CANDIDATE_ROWS 行。"""
    query = normalize_name(value)
    if len(query) < 2:
        return []
    escaped = query.replace("!", "!!").replace("%", "!%").replace("_", "!_")
    rows = session.execute(
        lookup_module._public_entries(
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
        .limit(lookup_module.CANDIDATE_ROWS)
    )
    names = [
        (not normalized.startswith(query), len(name), name)
        for normalized, name, code in rows
        if valid_org_name(name, code)
    ]
    return [name for *_, name in sorted(names)][:limit]


def _old_similar(session, value: str, shown: set[str]) -> list[dict]:
    """改前的相近名称（主分支原样，没写 ORDER BY：MySQL 8.0 对带 COUNT(DISTINCT) 的分组是先按名称
    排序再分组，执行计划是 Sort → Group aggregate，输出就是名称顺序，前 500 个也就是按名称排在
    前面的 500 个）。shown 是结果里已列出的名称。"""
    query = normalize_name(value)
    key = candidate_key(query)
    if is_person_query(query) or len(query) < 4 or query.isascii() or len(key) < 2:
        return []
    names = session.execute(
        select(
            ListEntry.normalized_name,
            func.min(ListEntry.name),
            func.count(func.distinct(ListEntry.document_id)),
        )
        .join(Document, Document.id == ListEntry.document_id)
        .join(Source, Source.id == Document.source_id)
        .where(
            Source.rights_level == 1,
            available_condition(),
            ListEntry.normalized_name.like(f"%{v1._escape_like(key[:4])}%", escape="\\"),
            ListEntry.normalized_name != query,
        )
        .group_by(ListEntry.normalized_name)
        .limit(500)
    ).all()
    return sorted(
        (
            {"name": name, "lists": n}
            for normalized, name, n in names
            if candidate_key(normalized) == key and normalized not in shown
        ),
        key=lambda x: -x["lists"],
    )[:10]


@pytest.fixture
def names_data(session) -> dict[str, int]:
    pub = _source(session, "山东", 1, "pub.example.gov.cn")
    priv = _source(session, "江苏", 2, "priv.example.gov.cn")
    day = date(2026, 9, 20)
    ids = {
        "a": _doc(session, pub, "a", "山东省2026年高新技术企业名单公示", day),
        "b": _doc(session, pub, "b", "山东省2026年专精特新企业名单公示", day),
        "hidden": _doc(session, priv, "hidden", "江苏省2026年高新技术企业名单公示", day),
        "punitive": _doc(session, pub, "punitive", "山东省2026年严重失信企业名单公示", day),
        "gone": _doc(
            session,
            pub,
            "gone",
            "山东省2026年科技型中小企业名单公示",
            day,
            taken_down_at=datetime(2026, 9, 1, tzinfo=UTC),
        ),
        "other": _doc(
            session, pub, "other", "山东省2026年绿色工厂名单公示", day, kind_override="其他"
        ),
    }
    names = {
        "a": [
            "星河科技有限公司",
            "星河电子有限公司",
            "青岛星河科技有限公司",
            "山东星河科技有限公司",
            "星河研究院",
            "星河(青岛)科技有限公司",
            "星河集团有限公司",
            "星河%科技有限公司",
            # 大小写、尾部空格不同的算不同名称；通配符、转义符按字面
            "星河科技有限公司 ",
            "星河科技(北京)有限公司",
            "ABC星河有限公司",
            "abc星河有限公司",
            "星河!科技有限公司",
            "星河_科技有限公司",
            "星河\\科技有限公司",
        ],
        "b": ["星河科技有限公司", "上海星河软件有限公司", "星河一号"],
        "hidden": ["星河隐秘有限公司"],
        "punitive": ["星河失信有限公司"],
        "gone": ["星河下架有限公司"],
        "other": ["星河其他有限公司"],
    }
    session.add_all(
        _entry(ids[key], name, str(i))
        for key, values in names.items()
        for i, name in enumerate(values)
    )
    session.commit()
    return ids


QUERIES = (
    "星河",
    "星河科技",
    "星河科技有限公司",
    "星河科技股份有限公司",
    "青岛星河科技股份有限公司",
    "上海星河",
    "星河%科",
    "星河!科",
    "星河_科",
    "星河\\科",
    "ABC星河",
    "abc星河",
    "星河下架",
    "星河其他",
    "星河隐秘科技有限公司",
    MISS,
)


def _set_batch(monkeypatch, size: int, pages: int = 10_000) -> None:
    """一页取多少个名称、最多查几页（默认不限页数：只走一页一页取的路）。"""
    monkeypatch.setattr(lookup_module, "NAME_BATCH", size)
    monkeypatch.setattr(lookup_module, "NAME_PAGES", pages)


def _answers(client) -> list:
    out = []
    for query in QUERIES:
        response = client.get("/api/v1/lists/lookup", params={"q": query})
        body = response.json()
        out.append((query, response.status_code, body.get("candidates"), body.get("similar")))
    return out


def _assert_same_as_before(client, session) -> None:
    for query in QUERIES:
        assert lookup_module.lookup_name_candidates(session, query) == _old_candidates(
            session, query
        ), query
        response = client.get("/api/v1/lists/lookup", params={"q": query})
        if response.status_code != 200:
            continue
        body = response.json()
        shown = {item["matched"]["name"] for item in body["items"]}
        assert body["similar"] == _old_similar(session, query, shown), query


def test_name_lookups_same_as_before_for_any_batch_size(client, names_data, session, monkeypatch):
    """简称候选、相近名称和改前的查询逐个比；分批大小、候选行数上限怎么取都一样。"""
    expected = _answers(client)
    by_query = {
        query: (status, candidates, similar) for query, status, candidates, similar in expected
    }
    # 公开的、标题不排除的、像企业或机构的；以这个词开头的在前，再按长度、字典序
    assert by_query["星河"][1][:5] == [
        "星河研究院",
        "星河电子有限公司",
        "星河科技有限公司",
        "星河集团有限公司",
        "星河!科技有限公司",
    ]
    assert "星河隐秘有限公司" not in by_query["星河"][1]  # 二级来源
    assert "星河失信有限公司" not in by_query["星河"][1]  # 标题排除
    assert by_query["星河下架"] == (422, None, None)  # 下架的不列，也就没有候选
    assert by_query["星河其他"] == (422, None, None)  # 人工定为不是名单
    # 通配符、转义符按字面；大小写不同的不混
    assert by_query["星河%科"][1:] == (["星河%科技有限公司"], [])
    assert by_query["星河_科"][1:] == (["星河_科技有限公司"], [])
    assert by_query["星河\\科"][1:] == (["星河\\科技有限公司"], [])
    assert by_query["abc星河"][1:] == (
        ["abc星河有限公司"],
        [{"name": "abc星河有限公司", "lists": 1}],
    )
    # 份数一样的按名称排（"(" 排在汉字前面）；尾部带空格的另算一个
    assert by_query["星河科技股份有限公司"][1:] == (
        [],
        [
            {"name": "星河科技有限公司", "lists": 2},
            {"name": "星河科技(北京)有限公司", "lists": 1},
            {"name": "星河科技有限公司 ", "lists": 1},
        ],
    )
    _assert_same_as_before(client, session)
    # 一页一页取到底；页数用完就改用改前的一条查询：怎么取都一样
    for size, pages in ((1, 10_000), (2, 10_000), (3, 10_000), (1, 2), (2, 1), (3, 2)):
        with monkeypatch.context() as patch:
            _set_batch(patch, size, pages)
            assert _answers(client) == expected, (size, pages)
            _assert_same_as_before(client, session)
    # 数据库里只取前 CANDIDATE_ROWS 行再校验：分批取时凑够就停，和一次取完再截一样
    for rows in (3, 5):
        with monkeypatch.context() as patch:
            patch.setattr(lookup_module, "CANDIDATE_ROWS", rows)
            cut = _old_candidates(session, "星河")
            for size, pages in ((1000, 2), (1, 10_000), (2, 10_000), (3, 10_000), (1, 2), (2, 1)):
                _set_batch(patch, size, pages)
                assert lookup_module.lookup_name_candidates(session, "星河") == cut
    with monkeypatch.context() as patch:
        patch.setattr(lookup_module, "CANDIDATE_ROWS", 3)
        # 前 3 行里"星河一号"像人名，不列
        assert lookup_module.lookup_name_candidates(session, "星河") == [
            "星河研究院",
            "星河电子有限公司",
        ]


def test_similar_names_look_at_the_first_500_names_only(client, names_data, session, monkeypatch):
    """相近名称照旧只看按名称排在前面的 500 个：这 520 个带编号的都排在"星河科技有限公司"前面，
    它就不再列出，排在编号前面的"星河科技(北京)有限公司"照列（改前的写法也是这样）。"""
    query = "星河科技股份有限公司"
    session.add_all(
        _entry(names_data["a"], f"星河科技{i:03d}有限公司", str(100 + i)) for i in range(520)
    )
    session.commit()
    cut = [{"name": "星河科技(北京)有限公司", "lists": 1}]
    assert _old_similar(session, query, set()) == cut
    for size, pages in ((1000, 2), (500, 10_000), (499, 10_000), (7, 10_000), (7, 2), (499, 1)):
        with monkeypatch.context() as patch:
            _set_batch(patch, size, pages)
            body = client.get("/api/v1/lists/lookup", params={"q": query}).json()
            assert body["similar"] == cut, (size, pages)
    session.execute(
        ListEntry.__table__.delete().where(ListEntry.normalized_name.like("星河科技0%"))
    )
    session.execute(
        ListEntry.__table__.delete().where(ListEntry.normalized_name.like("星河科技1%"))
    )
    session.commit()
    body = client.get("/api/v1/lists/lookup", params={"q": query}).json()
    assert body["similar"] == _old_similar(session, query, set())
    assert body["similar"][0] == {"name": "星河科技有限公司", "lists": 2}


def test_name_lookups_stop_once_they_have_enough(client, names_data, session, monkeypatch):
    """凑够就停：简称候选凑够 CANDIDATE_ROWS 行、相近名称凑够 500 个，就不再往下取名称（不然常见词
    每次都要取满页数、再退回改前的整条查询，比改前还慢）。"""
    session.add_all(
        _entry(names_data["a"], f"星河科技{i:03d}有限公司", str(100 + i)) for i in range(700)
    )
    session.commit()
    _set_batch(monkeypatch, 100)
    monkeypatch.setattr(lookup_module, "CANDIDATE_ROWS", 150)
    every = {
        "candidates": len(list(lookup_module.candidate_names(session, "星河"))),
        "similar": len(list(v1.names_containing(session, "星河科技"))),
    }
    taken: dict[str, list] = {"candidates": [], "similar": []}

    def counted(original, pages):
        def wrapper(session, part):
            for page in original(session, part):
                pages.append(page)
                yield page

        return wrapper

    monkeypatch.setattr(
        lookup_module,
        "candidate_names",
        counted(lookup_module.candidate_names, taken["candidates"]),
    )
    monkeypatch.setattr(v1, "names_containing", counted(v1.names_containing, taken["similar"]))
    assert client.get("/api/v1/lists/lookup", params={"q": "星河"}).json()["candidates"]
    query = "星河科技股份有限公司"
    assert client.get("/api/v1/lists/lookup", params={"q": query}).json()["similar"]
    for kind, pages in taken.items():
        assert 0 < len(pages) < every[kind] and None not in pages, (kind, len(pages), every)


class _Rows(list):
    def all(self):
        return list(self)


class _Watched:
    """记下每条查询的 SQL、取回了几行、MySQL 有没有警告（优化器提示写错或不让用，都只给警告）。"""

    def __init__(self, session):
        self.session, self.sql, self.rows, self.warnings = session, [], [], []

    def _note(self, stmt, out):
        self.sql.append(str(stmt.compile(dialect=self.session.get_bind().dialect)))
        self.rows.append(len(out))
        self.warnings += self.session.execute(text("SHOW WARNINGS")).all()
        return _Rows(out)

    def scalars(self, stmt):
        return self._note(stmt, list(self.session.scalars(stmt)))

    def execute(self, stmt):
        return self._note(stmt, self.session.execute(stmt).all())


def test_names_come_in_pages(names_data, session, monkeypatch):
    """包含某个词的名称一页一页取：一条查询最多取 NAME_BATCH 行，接着上一页往下取，合起来是全部
    名称、顺序对；调用方不要了就不再查；查满 NAME_PAGES 页还没取完，最后给一个 None。"""
    _set_batch(monkeypatch, 2)
    every = sorted({n for n in session.scalars(select(ListEntry.normalized_name)) if "星河" in n})
    assert len(every) > 20

    watched = _Watched(session)
    pages = list(lookup_module.names_containing(watched, "星河"))
    assert [name for page in pages for name in page] == every
    assert max(watched.rows) == 2 and not watched.warnings

    watched = _Watched(session)
    pages = list(lookup_module.candidate_names(watched, "星河"))
    expected = sorted(every, key=lambda n: (not n.startswith("星河"), len(n), n))
    assert [name for page in pages for name in page] == expected
    assert max(watched.rows) == 2 and not watched.warnings  # 排序提示没写错

    watched = _Watched(session)
    next(lookup_module.candidate_names(watched, "星河"))
    assert watched.rows == [2]

    monkeypatch.setattr(lookup_module, "NAME_PAGES", 2)
    pages = list(lookup_module.names_containing(session, "星河"))
    assert pages[:2] == [every[:2], every[2:4]] and pages[2:] == [None]
    pages = list(lookup_module.candidate_names(session, "星河"))
    assert pages[:2] == [expected[:2], expected[2:4]] and pages[2:] == [None]
    # 只有一页的不给 None
    assert list(lookup_module.names_containing(session, "星河%科")) == [["星河%科技有限公司"]]


def test_sparse_public_names_fall_back_to_one_query(client, names_data, session, monkeypatch):
    """命中的名称大多不公开（这里是二级来源的 30 个短名称，排在最前面）：最多查 NAME_PAGES 页，
    还不够就改用改前的一条查询，不一页一页扫到底；结果和改前一样。"""
    expected = _answers(client)
    session.add_all(
        _entry(names_data["hidden"], name, str(100 + i))
        for i, name in enumerate(
            [f"星河{chr(0x4E00 + i)}" for i in range(30)] + [f"星河科技0{i:02d}" for i in range(30)]
        )
    )
    session.commit()
    _set_batch(monkeypatch, 10, 2)
    assert _answers(client) == expected
    _assert_same_as_before(client, session)

    watched = _Watched(session)
    assert lookup_module.lookup_name_candidates(watched, "星河") == _old_candidates(session, "星河")
    assert sum("SET_VAR" in sql for sql in watched.sql) == 2  # 只查了两页名称
    monkeypatch.setattr(lookup_module, "NAME_PAGES", 10_000)
    watched = _Watched(session)
    assert lookup_module.lookup_name_candidates(watched, "星河") == _old_candidates(session, "星河")
    assert sum("SET_VAR" in sql for sql in watched.sql) > 2  # 不限页数要多查好几页


def test_api_account_can_use_the_sort_hint(restricted_api_factory, names_data, session):
    """线上接口的数据库账号（按部署文件授权）用得上排序提示：MySQL 不给警告。"""
    with restricted_api_factory() as limited, limited() as api:
        watched = _Watched(api)
        assert lookup_module.lookup_name_candidates(watched, "河科") == (
            lookup_module.lookup_name_candidates(session, "河科")
        )
    assert watched.rows and not watched.warnings


def _push_midway(session_factory, change):
    """包一层：取出一页名称之后、按名称取条目之前，别的连接提交一次改动（只提交一次）。"""
    done = []

    def wrap(original):
        def pages(session, part):
            for page in original(session, part):
                if not done:
                    with session_factory() as other:
                        change(other)
                        other.commit()
                    done.append(True)
                yield page

        return pages

    return wrap


def test_lookup_reads_one_snapshot_while_data_is_pushed(
    client, names_data, session, session_factory, monkeypatch
):
    """数据推送在找出名称和按名称取条目之间提交：这一次照旧是提交前的结果，下一次才是新的。"""

    def candidates():
        return client.get("/api/v1/lists/lookup", params={"q": "星河"}).json()["candidates"]

    def similar():
        query = "星河科技股份有限公司"
        return client.get("/api/v1/lists/lookup", params={"q": query}).json()["similar"]

    before = candidates()
    assert "星河电子有限公司" in before
    wrap = _push_midway(
        session_factory,
        lambda other: other.execute(
            ListEntry.__table__.delete().where(ListEntry.normalized_name == "星河电子有限公司")
        ),
    )
    with monkeypatch.context() as patch:
        patch.setattr(lookup_module, "candidate_names", wrap(lookup_module.candidate_names))
        assert candidates() == before
    assert candidates() == [name for name in before if name != "星河电子有限公司"]

    before = similar()
    assert {"name": "星河科技(北京)有限公司", "lists": 1} in before
    wrap = _push_midway(
        session_factory,
        lambda other: other.execute(
            ListEntry.__table__.delete().where(
                ListEntry.normalized_name == "星河科技(北京)有限公司"
            )
        ),
    )
    with monkeypatch.context() as patch:
        patch.setattr(v1, "names_containing", wrap(v1.names_containing))
        assert similar() == before
    assert similar() == [item for item in before if item["name"] != "星河科技(北京)有限公司"]
    # 快照只管查名单这一次：连接还回去以后照旧是读已提交
    with session_factory() as other:
        assert other.scalar(text("SELECT @@transaction_isolation")) == "READ-COMMITTED"


def test_takedown_during_a_lookup_shows_from_the_next_lookup(
    client, names_data, session_factory, monkeypatch
):
    """请求进行中别处提交的紧急下架：这一次整次请求按开头那一刻的数据，还会列出（改前取完详情之后才
    提交的下架也一样，而且改前一次请求要几秒到二十几秒）；下一次请求马上就不列了，中间没有缓存挡着。"""
    ids = names_data

    def get(q):
        return client.get("/api/v1/lists/lookup", params={"q": q})

    def lookup(q):
        return get(q).json()

    def taken_down(other):
        other.add(
            EmergencyTakedown(
                document_id=ids["b"],
                url_key="pub.example.gov.cn/b.html",
                batch=f"{99:032x}",
                reason="投诉",
                note="测试",
                created_by="测试",
            )
        )

    found = lookup("上海星河软件有限公司")["items"]
    assert [item["id"] for item in found] == [str(ids["b"])]
    assert lookup("上海星河")["candidates"] == ["上海星河软件有限公司"]
    assert {"name": "星河科技有限公司", "lists": 2} in lookup("星河科技股份有限公司")["similar"]

    original = v1.lookup_list_matches
    done = []

    def matched_then_taken_down(session, *args, **kwargs):
        result = original(session, *args, **kwargs)
        if not done:
            with session_factory() as other:
                taken_down(other)
                other.commit()
            done.append(True)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(v1, "lookup_list_matches", matched_then_taken_down)
        assert lookup("上海星河软件有限公司")["items"] == found
    assert done
    assert lookup("上海星河软件有限公司")["items"] == []
    assert get("上海星河").status_code == 422  # 没有公开的名称包含它了，和别的查不到的简称一样
    assert {"name": "星河科技有限公司", "lists": 1} in lookup("星河科技股份有限公司")["similar"]


class _NoDatabase:
    """被拒的请求拿到的会话：一碰就报错。"""

    def __getattr__(self, name):
        raise AssertionError(f"被拒的请求不该碰数据库（{name}）")


def test_rejected_lookups_do_not_touch_the_database(client, monkeypatch):
    """参数不对（422）和被限流（429）的查名单不借数据库连接：快照在限流之后才设，限流照旧替数据库
    挡住刷接口的请求。"""
    # 直接改、不用 monkeypatch：client 拆夹具时 clear() 一并清掉；monkeypatch 会在那之后把 client 的
    # 覆盖写回全局 app，留给后面的测试文件
    app.dependency_overrides[get_session] = _NoDatabase
    assert client.get("/api/v1/lists/lookup", params={"q": "星"}).status_code == 422
    monkeypatch.setattr(v1, "_limit_lookup", _LIMIT_LOOKUP)
    monkeypatch.setattr(v1, "_LOOKUP_INSTANCE", deque([v1._time.monotonic()] * 300))
    response = client.get("/api/v1/lists/lookup", params={"q": "星河科技有限公司"})
    assert response.status_code == 429


def test_coverage_reads_one_snapshot_while_data_is_pushed(
    client, lists_data, session_factory, monkeypatch
):
    """收录范围分几条统计：数据推送在中间提交（一份名单重新解析，条目先删后加），这一次的几个数
    照旧是提交前的，下一次才是新的。"""
    ids = lists_data
    _clear()
    before = _coverage(client)
    original = v1._documents_with_entries

    def pushed_midway(session):
        listed = original(session)
        with session_factory() as other:
            other.execute(
                ListEntry.__table__.delete().where(ListEntry.document_id == ids["override_list"])
            )
            other.commit()
        return listed

    with monkeypatch.context() as patch:
        patch.setattr(v1, "_documents_with_entries", pushed_midway)
        _clear()
        assert _coverage(client) == before
    _clear()
    after = _coverage(client)
    assert after["lists"] == before["lists"] - 1


def test_lookup_keeps_its_rules_state_while_rules_finish(
    client, lists_data, session, session_factory, monkeypatch
):
    """规则列还没算完（刚升级、还没重算）时查名单开始；中途重算完，别的请求把进程里的 _rules_complete
    改成真：这一次照旧按标题兜底（快照里那些文件的规则列还是空的），收录份数不少算；下一次按算好的
    规则列，份数一样。"""
    columns = ("rule_kind", "rule_category", "rule_supports", "rule_industries")
    computed = [
        {"id": row[0], **dict(zip(columns, row[1:], strict=True))}
        for row in session.execute(
            select(Document.id, *(getattr(Document, column) for column in columns))
        )
    ]
    session.execute(update(Document).values(dict.fromkeys(columns)))
    session.commit()
    _clear()
    before = _coverage(client)
    assert before["lists"] > 0
    original = v1._documents_with_entries
    done = []

    def finished_midway(session):
        listed = original(session)
        if not done:
            with session_factory() as other:
                for row in computed:
                    other.execute(
                        update(Document)
                        .where(Document.id == row["id"])
                        .values({column: row[column] for column in columns})
                    )
                other.commit()
                assert v1.note_rules_complete(other)
            done.append(True)
        return listed

    with monkeypatch.context() as patch:
        patch.setattr(v1, "_documents_with_entries", finished_midway)
        _clear()
        assert _coverage(client) == before
    assert done and v1._rules_complete
    _clear()
    assert _coverage(client) == before


def test_board_counts_see_entries_committed_after_the_version_is_read(
    client, lists_data, session, session_factory, monkeypatch
):
    """名单看板的企业数先取数据版本、再用一条查询汇总（看板用读已提交）：两步之间别的连接提交了新读出
    的条目（绿色工厂那份），这次照样算进去，和改前一样；存下的是提交前的版本，下次对不上就重算。"""
    ids = lists_data
    _clear()
    before = _scope(client)
    old = (publication_revision(session, "lists"), list_count_revision(session))
    original = v1.list_count_revision
    done = []

    def pushed_after(session):
        revision = original(session)
        if not done:
            with session_factory() as other:
                other.add(_entry(ids["green"], "绿色公司", "1"))
                other.commit()
            done.append(True)
        return revision

    with monkeypatch.context() as patch:
        patch.setattr(v1, "list_count_revision", pushed_after)
        _clear()
        assert _scope(client) == before + 1
    assert done
    new = (publication_revision(session, "lists"), list_count_revision(session))
    assert new != old
    assert v1._LIST_COUNTS["all"][0] == old
    v1._REPORT_CACHE.clear()
    assert _scope(client) == before + 1
    assert v1._LIST_COUNTS["all"][0] == new


def test_board_counts_start_from_documents_with_entries(
    restricted_api_factory, lists_data, session
):
    """名单看板企业数那条查询的连接顺序提示：线上接口的数据库账号用它，MySQL 不给警告（提示里的表名
    写错只给警告），执行计划里有条目的文件编号（派生表）排在文件表前面；算出来的数不变。"""
    from sqlalchemy import event

    seen = []

    def note(conn, cursor, statement, parameters, context, executemany):
        if "JOIN_ORDER" in statement:
            raw = cursor.connection.cursor()
            raw.execute("SHOW WARNINGS")
            warnings = raw.fetchall()
            raw.execute("EXPLAIN " + statement, parameters)
            seen.append((warnings, raw.fetchall()))

    lists_revision = publication_revision(session, "lists")
    _clear()
    expected = v1._list_entry_counts(session, lists_revision)
    assert expected
    with restricted_api_factory() as limited, limited() as api:
        event.listen(api.get_bind(), "after_cursor_execute", note)
        try:
            _clear()
            assert v1._list_entry_counts(api, lists_revision) == expected
        finally:
            event.remove(api.get_bind(), "after_cursor_execute", note)
    [(warnings, plan)] = seen
    assert not warnings
    first_block = [row[2] for row in plan if row[0] == 1]
    derived = next(i for i, table in enumerate(first_block) if table.startswith("<derived"))
    assert derived < first_block.index("documents")
