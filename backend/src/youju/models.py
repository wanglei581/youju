"""数据模型 v1：来源、检查记录、文件题录。设计说明见 docs/adr/0003-数据模型v1.md。"""

from datetime import date, datetime, time

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Time,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from youju.categories import doc_category
from youju.classify import doc_kind
from youju.dbtypes import NOW, JSONType, LongText, UTCDateTime
from youju.title_tags import INDUSTRY_RULES, SUPPORT_RULES

# 网址类字段参与唯一索引，MySQL 要求定长：utf8mb4 每字 4 字节，一个索引总长不超过 3072 字节。
# 名单记录的唯一索引含网址、名称（256）和序号（32），所以网址最长 400；开发库里最长的是 307。
URL_KEY_MAX = 512
SOURCE_URL_MAX = 400


def _rule_kind(context) -> str:
    """入库时按标题规则算好类型（ORM 和批量插入都会调用），筛选时只比较这一列。"""
    return doc_kind(context.get_current_parameters().get("title") or "")


def _rule_category(context) -> str:
    """入库时按标题规则算好项目类别（同 _rule_kind），按类别筛选时只比较这一列。"""
    return doc_category(context.get_current_parameters().get("title") or "")


def _rule_supports(context) -> str:
    """入库时按标题规则算好支持方式（逗号分隔，没有为空串），按支持方式筛选时只比较这一列。"""
    return SUPPORT_RULES.stored(context.get_current_parameters().get("title") or "")


def _rule_industries(context) -> str:
    """入库时按标题规则算好产业方向（同 _rule_supports）。"""
    return INDUSTRY_RULES.stored(context.get_current_parameters().get("title") or "")


class Base(DeclarativeBase):
    pass


class JobRun(Base):
    """定时任务运行台账；摘要只记任务结果，不复制命令输出或异常正文。"""

    __tablename__ = "job_runs"
    __table_args__ = (
        Index("ix_job_runs_started", "started_at"),
        Index("ix_job_runs_job_started", "job", "started_at"),
        CheckConstraint("status IN ('running', 'ok', 'failed')", name="ck_job_runs_status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    job: Mapped[str] = mapped_column(String(64))
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    status: Mapped[str] = mapped_column(String(16), default="running", server_default="running")
    summary: Mapped[str] = mapped_column(String(500), default="", server_default="")


class DigestProfile(Base):
    """固定模板周报方案；空省份列表表示全国，国家部委始终包含。"""

    __tablename__ = "digest_profiles"
    __table_args__ = (CheckConstraint("weekday BETWEEN 1 AND 7", name="ck_digest_profile_weekday"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80), unique=True)
    provinces: Mapped[list] = mapped_column(JSONType, default=list)
    keywords: Mapped[list] = mapped_column(JSONType, default=list)
    columns: Mapped[dict] = mapped_column(
        JSONType,
        default=lambda: dict.fromkeys(("applications", "deadlines", "lists", "policies"), True),
    )
    weekday: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")


class DigestIssue(Base):
    """人工发布的周报快照；依赖编号用于阻止复制后来已下架的内容。

    kind 区分周报（weekly，按统计周）和临期提醒（reminder，按生成当天所在的周）；
    同一方案每周每种稿件各一份。
    """

    __tablename__ = "digest_issues"
    __table_args__ = (
        UniqueConstraint("profile_id", "kind", "week_start", name="uq_digest_issue_kind_week"),
        CheckConstraint("status IN ('draft', 'published')", name="ck_digest_issue_status"),
        CheckConstraint("week_end >= week_start", name="ck_digest_issue_interval"),
        CheckConstraint("kind IN ('weekly', 'reminder')", name="ck_digest_issue_kind"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("digest_profiles.id", ondelete="RESTRICT"))
    kind: Mapped[str] = mapped_column(String(16), default="weekly", server_default="weekly")
    week_start: Mapped[date] = mapped_column(Date)
    week_end: Mapped[date] = mapped_column(Date)
    title: Mapped[str] = mapped_column(String(200))
    body_html: Mapped[str] = mapped_column(LongText)
    body_text: Mapped[str] = mapped_column(LongText)
    body_text_with_links: Mapped[str] = mapped_column(LongText)
    counts: Mapped[dict] = mapped_column(JSONType)
    document_ids: Mapped[list] = mapped_column(JSONType)
    generated_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)
    status: Mapped[str] = mapped_column(String(16), default="draft", server_default="draft")
    note: Mapped[str] = mapped_column(String(500), default="", server_default="")


class Source(Base):
    """一个被监测的网站栏目（通常是某部门的"通知公告"列表页）。"""

    __tablename__ = "sources"

    id: Mapped[int] = mapped_column(primary_key=True)
    level: Mapped[str] = mapped_column(String(16))  # 国家级 / 省级 / 市级 / 区县级
    province: Mapped[str] = mapped_column(String(32))  # 国家级来源填"国家"
    city: Mapped[str | None] = mapped_column(String(32))  # 市级及区县级来源的父城市
    district: Mapped[str | None] = mapped_column(String(32))  # 仅区县级填写，不推断历史来源
    dept: Mapped[str] = mapped_column(String(32))  # 部门简称：科技、工信、发改委……
    dept_full_name: Mapped[str] = mapped_column(String(128))
    column_name: Mapped[str] = mapped_column(String(64))
    url: Mapped[str] = mapped_column(String(URL_KEY_MAX), unique=True)

    # static：直接抓取；browser：需浏览器渲染；manual：需人工确认或暂不可访问
    fetch_mode: Mapped[str] = mapped_column(String(16), default="static")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # 按栏目覆盖通用识别规则，如 {"item_selector": "ul.list li", "require_date": false}
    parser_config: Mapped[dict] = mapped_column(JSONType, default=dict)
    # 1：法定公文、公示名单等，可存全文和导出；2：只存题录；3：按授权（见总方案 §4.5）
    rights_level: Mapped[int] = mapped_column(Integer, default=1)
    verification_status: Mapped[str | None] = mapped_column(String(64))
    verified_on: Mapped[date | None] = mapped_column(Date)
    note: Mapped[str | None] = mapped_column(Text)

    # 健康：unknown / ok / degraded / failing / blocked
    health: Mapped[str] = mapped_column(String(16), default="unknown")
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    last_check_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    last_success_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    last_error: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), server_default=NOW, onupdate=func.now(6)
    )

    checks: Mapped[list["SourceCheck"]] = relationship(back_populates="source")


class SourceCheck(Base):
    """对某个来源的一次检查（抓取一次列表页）。失败也要记录，前台据此显示"截至上次成功检查"。"""

    __tablename__ = "source_checks"
    __table_args__ = (Index("ix_source_checks_source_started", "source_id", "started_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"))
    started_at: Mapped[datetime] = mapped_column(UTCDateTime())
    finished_at: Mapped[datetime] = mapped_column(UTCDateTime())
    # ok / http_error / network_error / ssl_error / robots_disallowed / robots_error / parse_empty
    # / list_api_refused（列表接口被读取护栏拦下，D-128）
    status: Mapped[str] = mapped_column(String(32))
    http_status: Mapped[int | None] = mapped_column(Integer)
    items_found: Mapped[int] = mapped_column(Integer, default=0)
    items_new: Mapped[int] = mapped_column(Integer, default=0)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    # 该来源第一次成功检查：本次新入库的条目都是基线，不计入"新增"
    is_baseline: Mapped[bool] = mapped_column(Boolean, default=False)

    source: Mapped[Source] = relationship(back_populates="checks")


class Document(Base):
    """按规范网址键保存的原始题录；内容相同的不同网址由 DocumentMerge 归并展示。"""

    __tablename__ = "documents"
    __table_args__ = (
        Index("ix_documents_publish_date", "publish_date"),
        Index("ix_documents_first_seen_at", "first_seen_at"),
        Index("ix_documents_source_id", "source_id"),
        # 标题模糊搜索是 LIKE '%词%' 全表扫描：几万份文件以内足够快，不再建索引
        CheckConstraint(
            "kind_override IS NULL OR kind_override IN "
            "('申报通知', '名单', '政策', '资讯与指南', '其他')",
            name="ck_document_kind_override",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    # 删除来源不能连带删掉已发现的文件：来源应停用而不是删除
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id", ondelete="RESTRICT"))
    # 第一次发现时的原始网址，用于展示和访问
    url: Mapped[str] = mapped_column(Text)
    # 规范网址键（见 crawler/urls.py 的 url_key）：http 与 https、端口、会话参数、
    # 查询参数顺序不同的网址算同一份文件，以它去重
    url_key: Mapped[str] = mapped_column(String(URL_KEY_MAX), unique=True)
    title: Mapped[str] = mapped_column(Text)
    publish_date: Mapped[date | None] = mapped_column(Date)
    first_seen_at: Mapped[datetime] = mapped_column(UTCDateTime())
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime())
    # 来源第一次成功检查时就已存在的条目算"基线"，不计入"新增"。
    is_baseline: Mapped[bool] = mapped_column(Boolean, default=False)
    # discovered：只有题录；fetched：详情抓取成功；后续可加入 extracted 等状态
    status: Mapped[str] = mapped_column(String(16), default="discovered")
    # 人工定的类型：AI 和标题规则判断不一致时，在核对台选定（D-023）；或在管理台确认"改回申报通知"
    # 的建议（D-051）。有值时给用户看这个
    kind_override: Mapped[str | None] = mapped_column(String(8))
    # 按标题规则算出的类型（申报通知 / 名单 / 政策 / 资讯与指南 / 其他）：入库时算好；规则改了由
    # youju reclassify 重算（admin 服务每次启动时跑）。用户看到的类型 = 人工定的，没定过的按这一列
    rule_kind: Mapped[str | None] = mapped_column(String(8), default=_rule_kind)
    # 按标题规则算出的项目类别（见 youju.categories）：同 rule_kind，入库时算好，规则改了由
    # youju reclassify 重算。只对申报通知和名单显示、筛选
    rule_category: Mapped[str | None] = mapped_column(String(16), default=_rule_category)
    # 按标题规则算出的支持方式、产业方向（见 youju.title_tags，只用于筛选、不展示）：逗号分隔，
    # 没有标签存空串，NULL 是还没算；同 rule_category，入库时算好，规则改了由 youju reclassify 重算
    rule_supports: Mapped[str | None] = mapped_column(String(40), default=_rule_supports)
    rule_industries: Mapped[str | None] = mapped_column(String(80), default=_rule_industries)
    kind_decided_by: Mapped[str | None] = mapped_column(String(80))
    kind_decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime())

    # 下架独立于采集状态，恢复后采集、核对和分类结果原样保留。
    taken_down_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), index=True)
    takedown_reason: Mapped[str | None] = mapped_column(String(16))
    takedown_note: Mapped[str | None] = mapped_column(String(300))
    taken_down_by: Mapped[str | None] = mapped_column(String(80))
    restored_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    restore_note: Mapped[str | None] = mapped_column(String(300))
    restored_by: Mapped[str | None] = mapped_column(String(80))

    # 原网页还在不在（youju/link_check.py）：上次检查时间；第一次 404/410 的时间；
    # 隔天再确认仍是 404/410 的时间（有值即"原网页已失效"），一次能打开就清空
    link_checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), index=True)
    link_suspect_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    link_gone_at: Mapped[datetime | None] = mapped_column(UTCDateTime())

    source: Mapped[Source] = relationship()
    detail: Mapped["DocumentDetail | None"] = relationship(back_populates="document", uselist=False)
    fields: Mapped[list["DocumentField"]] = relationship(
        back_populates="document", cascade="all, delete-orphan"
    )
    deadlines: Mapped[list["DocumentDeadline"]] = relationship(
        back_populates="document", foreign_keys="DocumentDeadline.document_id"
    )
    list_entries: Mapped[list["ListEntry"]] = relationship(back_populates="document")


class DocumentTakedownEvent(Base):
    """每次下架、恢复为归并组各副本保留一条历史，不覆盖旧操作。"""

    __tablename__ = "document_takedown_events"
    __table_args__ = (
        Index("ix_takedown_events_document_id", "document_id", "id"),
        CheckConstraint("action IN ('takedown', 'restore')", name="ck_takedown_event_action"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id", ondelete="RESTRICT"))
    action: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str | None] = mapped_column(String(16))
    note: Mapped[str] = mapped_column(String(300))
    operated_by: Mapped[str] = mapped_column(String(80))
    operated_at: Mapped[datetime] = mapped_column(UTCDateTime())


class TakedownBlock(Base):
    """首发前搬家（D-127）从云托管带过来的已下架网址：本机（公开数据的主库）的数据来自不含下架
    文件的公开导出，不知道哪些通知下架过；这张表让本机以后再抓到同一个规范网址时不再收录
    （crawler/service.py 的 save_items），本机已经收进来的由 youju takedown-carry apply 整组下架。

    只存规范网址键、原来的来源编号（只作参考，两边的来源编号不一定一样）、下架时间、原因类别；
    不存备注、操作人和标题（可能写到投诉人或个人信息）。要让某个网址重新收录，删掉这一行。"""

    __tablename__ = "takedown_blocks"
    id: Mapped[int] = mapped_column(primary_key=True)
    url_key: Mapped[str] = mapped_column(String(URL_KEY_MAX), unique=True)
    origin_source_id: Mapped[int | None] = mapped_column(Integer)
    taken_down_at: Mapped[datetime] = mapped_column(UTCDateTime())
    reason: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)


class EmergencyTakedown(Base):
    """电脑（公开数据的主库）不在线时，在服务器上紧急下架（youju/emergency_takedown.py）。

    服务器上的公开数据是本机同步过来的，直接改文件的下架时间会被下一次同步盖回去，所以另记在
    这张只在服务器上的表里：和正式下架一样，归并组里每份各记一行；没撤销（lifted_at 为空）的行，
    它指的文件所在的归并组整组不对外（takedown.available_condition）。不同步、不进公开快照，随服务器
    的用户数据备份。电脑恢复后带回本机正式下架（takedown-carry），带回的下架记录同步过来后自动撤掉
    （settle）。
    说明可能写到投诉人，不带回本机。行不删：撤销只填撤销的人、时间和说明。本机删了这份文件
    （同步删除）时文件编号置空、下架时的规范网址留着，下一次 settle 自动撤销；和纠错一样置空，
    不挡同步，也不挡用户数据恢复到新服务器（备份恢复遇到不许删上级的外键会整份停下）。"""

    __tablename__ = "emergency_takedowns"
    __table_args__ = (Index("ix_emergency_takedowns_active", "lifted_at", "document_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int | None] = mapped_column(
        ForeignKey("documents.id", ondelete="SET NULL"), index=True
    )
    url_key: Mapped[str] = mapped_column(String(URL_KEY_MAX))
    # 同一次紧急下架的几行共用的编号（随机 32 位十六进制，用旧备份恢复的新服务器上也不会重号）：
    # 带回本机时写进下架记录的操作人（"服务器紧急下架#编号"），settle 按它认是哪一次带回的，
    # 旧清单晚到也撤不了别的一次
    batch: Mapped[str] = mapped_column(String(32))
    reason: Mapped[str] = mapped_column(String(16))
    note: Mapped[str] = mapped_column(String(300))
    created_by: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)
    lifted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    lifted_by: Mapped[str | None] = mapped_column(String(80))
    lift_note: Mapped[str | None] = mapped_column(String(300))


class DocumentMerge(Base):
    """同一文件的别名关系；停用映射即可撤销，原始文件及衍生记录均保留。"""

    __tablename__ = "document_merges"
    __table_args__ = (
        Index("ix_document_merges_canonical_active", "canonical_id", "active"),
        CheckConstraint("duplicate_id <> canonical_id", name="ck_document_merge_not_self"),
    )

    duplicate_id: Mapped[int] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True
    )
    canonical_id: Mapped[int] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    match_key: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)


class RepostSignal(Base):
    """转发归组的正文信号（D-129 ②"归组改增量"，见 youju/repost.py refresh_signals）。

    正文前 1500 字里引用的上游文号（cited）、正文写明转发（body_forward）、有没有正文（has_body）、
    自己的发文字号（own_number，部里的原件按它对上转发件引用的文号）每份文件算一次存起来，以后只在
    详情重抓（document_details.fetched_at 比 body_at 新）时重算。
    有这一行也表示归组程序处理过这份文件：同步据此让新文件等归组跑完再推（只看有没有这一行）。
    只在本机用：不进公开快照、不同步。grouped_at 是第一次处理的时间，以后不改。"""

    __tablename__ = "repost_signals"

    document_id: Mapped[int] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True
    )
    cited: Mapped[list] = mapped_column(JSONType, default=list)
    body_forward: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    has_body: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    own_number: Mapped[str | None] = mapped_column(String(64))
    body_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # 确认过的组员：最近一次拿全文核对确认快照的时间（详情没再重抓、也没轮到定期核对就不再核对，
    # 见 rebuild）
    checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    grouped_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)
    computed_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)


class RepostAutoCheck(Base):
    """转发组抽查记录，仅在本机保存。抽样时整份名单就记进来（结论空着），判完再填结论：correct、
    wrong，或者抽样以后组变了（changed，程序判的，不算进准确率）。见 youju/repost_checks.py。"""

    __tablename__ = "repost_auto_checks"
    __table_args__ = (
        UniqueConstraint("round", "group_id", name="uq_repost_auto_checks_round_group"),
        CheckConstraint("purpose IN ('gate', 'weekly')", name="ck_repost_auto_checks_purpose"),
        CheckConstraint(
            "verdict IN ('correct', 'wrong', 'changed')", name="ck_repost_auto_checks_verdict"
        ),
        Index(
            "ix_repost_auto_checks_purpose_version_time", "purpose", "rule_version", "sampled_at"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    round: Mapped[str] = mapped_column(String(40))
    purpose: Mapped[str] = mapped_column(String(8))
    group_id: Mapped[int] = mapped_column(Integer)
    revision: Mapped[int] = mapped_column(Integer)
    document_ids: Mapped[list] = mapped_column(JSONType)
    # 抽样时判的这几个版本的证据指纹（见 repost_checks._evidence）：记录时对不上就算组变了
    evidence: Mapped[str] = mapped_column(String(64), default="", server_default="")
    rule_version: Mapped[str] = mapped_column(String(16))
    verdict: Mapped[str | None] = mapped_column(String(8))
    note: Mapped[str] = mapped_column(String(300), default="", server_default="")
    checked_by: Mapped[str | None] = mapped_column(String(40))
    checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    sampled_at: Mapped[datetime] = mapped_column(UTCDateTime())


class RepostGroup(Base):
    """转发组（D-055，见 youju/repost.py）：同一份部里通知的各地版本。

    各版本的截止日期仍挂在各自的文件上、各自核对，不随组同步。
    strength：strong 强证据 / weak 疑似。topic 是事项名（核心标题），
    upstream_title、upstream_number 照录正文里引用的部里通知，没有为空。
    no_auto：保留人工处理过的组；组员的人工决定另按 active、joined_by、confirmed_at 保留。
    needs_review：确认后的内容或整组约束变化，立即停止对外折叠，等待人工重新确认。
    """

    __tablename__ = "repost_groups"
    __table_args__ = (
        CheckConstraint("strength IN ('strong', 'weak')", name="ck_repost_groups_strength"),
        CheckConstraint("created_by IN ('rule', 'human')", name="ck_repost_groups_created_by"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    strength: Mapped[str] = mapped_column(String(8))
    topic: Mapped[str] = mapped_column(String(200))
    upstream_title: Mapped[str | None] = mapped_column(String(300))
    upstream_number: Mapped[str | None] = mapped_column(String(64))
    created_by: Mapped[str] = mapped_column(String(8), default="rule", server_default="rule")
    no_auto: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # 修订号：成员进出、确认状态、事项信息有变化就加一；管理台确认、撤回、拆组、整组不合并时
    # 带上看到的修订号，对不上就不执行（返回 409，提示刷新）
    revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)


class RepostGroupMember(Base):
    """转发组里的一个版本（同一文件层的主文件）；一份文件最多属于一个转发组。

    confirmed_at 有值且整组无需复核才对外按组折叠（所有组都要人确认）。active=False 是人工移出，
    归组任务不会再把它加回来。joined_by：rule 归组规则加入 / human 人工加入或拆出。
    """

    __tablename__ = "repost_group_members"
    __table_args__ = (
        Index("ix_repost_group_members_group", "group_id", "active"),
        CheckConstraint("joined_by IN ('rule', 'human')", name="ck_repost_members_joined_by"),
        CheckConstraint(
            "confirmed_at IS NULL OR confirmed_by IS NOT NULL",
            name="ck_repost_members_confirmed",
        ),
    )

    document_id: Mapped[int] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True
    )
    group_id: Mapped[int] = mapped_column(ForeignKey("repost_groups.id", ondelete="CASCADE"))
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    joined_by: Mapped[str] = mapped_column(String(8), default="rule", server_default="rule")
    # 归组证据（标题转发、正文转发、上游文号、标题含部委或国家计划），只给核对人看
    evidence: Mapped[str] = mapped_column(String(200), default="", server_default="")
    joined_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)
    confirmed_by: Mapped[str | None] = mapped_column(String(80))
    confirmed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # 确认时的发布日期、机关、标题和完整正文指纹；变化后整组需复核。
    confirmed_fingerprint: Mapped[str | None] = mapped_column(String(64))
    removed_by: Mapped[str | None] = mapped_column(String(80))
    removed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class DocumentDetail(Base):
    """详情抓取结果；失败也留一行，仅临时错误按退避时间重试。"""

    __tablename__ = "document_details"
    # AI 解读可用性每 10 分钟按抓取时间找最近有变化的正文（D-075，youju/ai/eligibility.py）
    __table_args__ = (Index("ix_document_details_fetched_at", "fetched_at"),)

    document_id: Mapped[int] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True
    )
    body_text: Mapped[str] = mapped_column(LongText, default="")
    issuer: Mapped[str | None] = mapped_column(Text)
    doc_number: Mapped[str | None] = mapped_column(String(128))
    publish_date: Mapped[date | None] = mapped_column(Date)
    fetched_at: Mapped[datetime] = mapped_column(UTCDateTime())
    http_status: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(32))
    failure_reason: Mapped[str | None] = mapped_column(Text)
    final_url: Mapped[str | None] = mapped_column(Text)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    next_retry_at: Mapped[datetime | None] = mapped_column(UTCDateTime())

    document: Mapped[Document] = relationship(back_populates="detail")
    attachments: Mapped[list["DocumentAttachment"]] = relationship(
        back_populates="detail",
        cascade="all, delete-orphan",
        order_by="DocumentAttachment.position",
    )


class DocumentAttachment(Base):
    """只存附件题录和原站链接，不下载附件内容。"""

    __tablename__ = "document_attachments"
    __table_args__ = (Index("ix_document_attachments_document_id", "document_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(
        ForeignKey("document_details.document_id", ondelete="CASCADE")
    )
    position: Mapped[int] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(Text)
    url: Mapped[str] = mapped_column(Text)
    extension: Mapped[str] = mapped_column(String(16))

    detail: Mapped[DocumentDetail] = relationship(back_populates="attachments")


class AttachmentCopy(Base):
    """附件副本（见 youju/attachments.py）：admin 定时任务从原网站下载、校验后存到对象存储
    attachments/，小程序经 api 分段读取后在微信里打开。按原站链接一条，多份文件引用同一链接时共用；
    内容相同的链接共用同一个对象（对象名是内容的 SHA-256）。api 只读这张表。"""

    __tablename__ = "attachment_copies"
    __table_args__ = (
        UniqueConstraint("url_hash", name="uq_attachment_copies_url"),
        Index("ix_attachment_copies_sha256", "sha256"),
        CheckConstraint(
            "status IN ('pending', 'ready', 'failed')", name="ck_attachment_copies_status"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    # 原站链接的 SHA-256（链接可能很长，唯一索引建在它上面）
    url_hash: Mapped[str] = mapped_column(String(64))
    url: Mapped[str] = mapped_column(Text)
    # 附件题录里的扩展名；下载后按文件头判断的实际格式要和它是同一类（见 file_type）
    declared_type: Mapped[str] = mapped_column(String(8))
    # pending：还没下载；ready：有副本可以打开；failed：没有副本（原因见 failure）
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    # 有副本时：实际格式（打开时用）、对象存储文件 ID、大小、内容的 SHA-256、下载时间
    file_type: Mapped[str | None] = mapped_column(String(8))
    file_id: Mapped[str | None] = mapped_column(String(512))
    size: Mapped[int | None] = mapped_column(Integer)
    sha256: Mapped[str | None] = mapped_column(String(64))
    fetched_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # 换下来、还没从对象存储删掉的旧副本（删除失败时下一轮再删）
    stale_file_ids: Mapped[list[str] | None] = mapped_column(JSONType)
    # 最近一次没成功的原因（代码 + 说明）；有副本时检查失败也记在这里，副本照常可用
    failure: Mapped[str | None] = mapped_column(String(16))
    failure_detail: Mapped[str | None] = mapped_column(String(300))
    # 连续失败次数（成功后清零），决定多久后重试
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 检查这份副本时用的规则版本（youju.attachments.RULES_VERSION）：不是当前版本的不提供，
    # 等定时任务按新规则重查
    rules_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 上次按新规则重查的时间（不论结果）：重查按它排，读不到的排到后面
    rechecked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # 下次检查时间：空值表示尽快
    next_check_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)


# 附件文字取不出、下载不了的原因（youju/attachment_text.py 的 REASONS 写了每个的意思）
ATTACHMENT_TEXT_REASONS = (
    "scan",
    "empty",
    "broken",
    "format",
    "too_large",
    "webpage",
    "gone",
    "unavailable",
)
_TEXT_REASON_SQL = ", ".join(f"'{r}'" for r in ATTACHMENT_TEXT_REASONS)


class AttachmentTextUrl(Base):
    """给 AI 用的附件文字，第一层"附件（原网站链接）"（youju/attachment_text.py）：按原站链接一条，
    指向这个链接现在的内容版本。附件副本的定时任务下载时顺带取文字、更新这一行；原网站删了、
    内容变了，这一行改指新版本或清空（撤下旧文字）。超出范围（申报通知 180 天、政策 90 天、
    下架、名单类）的整行删掉。"""

    __tablename__ = "attachment_text_urls"
    __table_args__ = (
        UniqueConstraint("url_hash", name="uq_attachment_text_urls_url"),
        Index("ix_attachment_text_urls_changed_at", "changed_at"),
        CheckConstraint(
            "status IN ('pending', 'ok', 'failed')", name="ck_attachment_text_urls_status"
        ),
        CheckConstraint(
            f"reason IS NULL OR reason IN ({_TEXT_REASON_SQL})",
            name="ck_attachment_text_urls_reason",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    url_hash: Mapped[str] = mapped_column(String(64))
    url: Mapped[str] = mapped_column(Text)
    # 附件题录里的扩展名（统计"每种格式能读多少"按它分）
    declared_type: Mapped[str] = mapped_column(String(8))
    # pending：还没取；ok：有文字（version_id）；failed：取不出或下载不了（reason）
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    reason: Mapped[str | None] = mapped_column(String(16))
    detail: Mapped[str | None] = mapped_column(String(300))
    # 现在的内容版本：下载到了文件就有（取不出文字的版本也记，原因在版本上）；原网站删了、
    # 下载到的是网页、超过 20MB 等就清空
    version_id: Mapped[int | None] = mapped_column(
        ForeignKey("attachment_text_versions.id", ondelete="SET NULL")
    )
    # 按哪一版取文字规则处理过（attachment_text.EXTRACTOR_VERSION）：0 是还没处理过；不是当前
    # 版本的要重新下载、重取。网络等临时问题不改它，到 retry_at 再试
    extractor: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    retry_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # 指向的版本、状态或原因变了的时间（第 2 步按它找要重算"能不能解读"的通知）
    changed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)


class AttachmentTextVersion(Base):
    """附件文字第二层"内容版本"：按文件内容的 SHA-256 一条，内容相同的几个链接共用。记下这份内容
    能不能取出文字、取了多少；文字本身在 AttachmentTextSegment。没有链接指向的版本连同文字删掉。"""

    __tablename__ = "attachment_text_versions"
    __table_args__ = (
        UniqueConstraint("sha256", name="uq_attachment_text_versions_sha256"),
        CheckConstraint("status IN ('ok', 'failed')", name="ck_attachment_text_versions_status"),
        CheckConstraint(
            f"reason IS NULL OR reason IN ({_TEXT_REASON_SQL})",
            name="ck_attachment_text_versions_reason",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64))
    # 按文件头判断的实际格式（wps 多半是 doc、et 多半是 xls）；认不出时为空
    file_type: Mapped[str | None] = mapped_column(String(8))
    size: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str | None] = mapped_column(String(16))
    detail: Mapped[str | None] = mapped_column(String(300))
    extractor: Mapped[int] = mapped_column(Integer)
    # 取出的段数、字数（遮过号码以后的；表格行按"格 | 格"连起来算）
    segments: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    chars: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # PDF 的页数，以及其中像扫描件（几乎没有文字、只有图片）的页数：这些页的字没取到
    pages: Mapped[int | None] = mapped_column(Integer)
    scanned_pages: Mapped[int | None] = mapped_column(Integer)
    # 遮过号码的段数
    masked: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    extracted_at: Mapped[datetime] = mapped_column(UTCDateTime())


class AttachmentTextSegment(Base):
    """附件文字第三层：按阅读顺序一段一行（段落一行、表格一行一行），身份证号、手机号、银行账号
    入库前已遮掉。loc 记出处：PDF 第几页、工作表名和行号、第几个表格的第几行、第几张幻灯片；
    表格行的 cells 记每一格的列号、所在列的表头和文字。"""

    __tablename__ = "attachment_text_segments"
    __table_args__ = (
        UniqueConstraint("version_id", "n", name="uq_attachment_text_segments_n"),
        CheckConstraint("kind IN ('p', 'head', 'row')", name="ck_attachment_text_segments_kind"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    version_id: Mapped[int] = mapped_column(
        ForeignKey("attachment_text_versions.id", ondelete="CASCADE")
    )
    # 第几段（从 1 起，段落和表格行一起按阅读顺序编）
    n: Mapped[int] = mapped_column(Integer)
    # p：段落；head：表头行；row：表格的其他行
    kind: Mapped[str] = mapped_column(String(8))
    text: Mapped[str] = mapped_column(LongText)
    loc: Mapped[dict | None] = mapped_column(JSONType)
    cells: Mapped[list | None] = mapped_column(JSONType)


class DocumentField(Base):
    """申报通知的结构化字段候选；公开端只读取人工通过的记录。"""

    __tablename__ = "document_fields"
    __table_args__ = (
        UniqueConstraint("document_id", "field", "value", name="uq_document_fields_value"),
        Index("ix_document_fields_status", "status"),
        Index("ix_document_fields_document_field", "document_id", "field"),
        CheckConstraint("field IN ('support', 'audience')", name="ck_document_fields_field"),
        CheckConstraint("source IN ('rule', 'ai', 'both')", name="ck_document_fields_source"),
        CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'stale')",
            name="ck_document_fields_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"))
    field: Mapped[str] = mapped_column(String(16))
    value: Mapped[str] = mapped_column(String(300))
    evidence: Mapped[str] = mapped_column(String(300))
    evidence_offset: Mapped[int] = mapped_column(Integer)
    body_hash: Mapped[str] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(8), default="rule", server_default="rule")
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    approved_value: Mapped[str | None] = mapped_column(String(300))
    reviewed_by: Mapped[str | None] = mapped_column(String(80))
    reviewed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)

    document: Mapped[Document] = relationship(back_populates="fields")


class DocumentDeadline(Base):
    """规则候选和人工核对结果；公开端只读取 approved。"""

    __tablename__ = "document_deadlines"
    __table_args__ = (
        UniqueConstraint("document_id", "fingerprint", name="uq_document_deadline_fingerprint"),
        Index("ix_document_deadlines_status", "status"),
        CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'changed')",
            name="ck_document_deadline_status",
        ),
        CheckConstraint(
            "status != 'approved' OR approved_date IS NOT NULL",
            name="ck_document_deadline_approved_date",
        ),
        # 已变更的必须保留原核定日期，写明原因（延期 / 调整 / 撤销），并关联发布变更的通知
        CheckConstraint(
            "status != 'changed' OR (approved_date IS NOT NULL"
            " AND change_reason IS NOT NULL AND change_reason IN ('延期', '调整', '撤销')"
            " AND changed_to_document_id IS NOT NULL)",
            name="ck_document_deadline_changed",
        ),
        CheckConstraint("origin IN ('rule', 'ai', 'user')", name="ck_document_deadline_origin"),
        CheckConstraint(
            "audit_state IS NULL OR audit_state IN ('flagged', 'cleared', 'reopened')",
            name="ck_document_deadline_audit_state",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"))
    fingerprint: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(32))
    candidate_date: Mapped[date] = mapped_column(Date)
    candidate_time: Mapped["time | None"] = mapped_column(Time)
    evidence: Mapped[str] = mapped_column(String(200))
    confidence: Mapped[str] = mapped_column(String(8))
    status: Mapped[str] = mapped_column(String(16), default="pending")
    reviewed_by: Mapped[str | None] = mapped_column(String(80))
    reviewed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    verification_quote: Mapped[str | None] = mapped_column(Text)
    verification_unclear_hash: Mapped[str | None] = mapped_column(String(64))
    verification_unclear_note: Mapped[str | None] = mapped_column(Text)
    verification_corrected: Mapped[bool | None] = mapped_column(Boolean)
    verification_unclear_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    approved_date: Mapped[date | None] = mapped_column(Date)
    approved_time: Mapped["time | None"] = mapped_column(Time)
    # 截止变更（验收清单 A7）：发了延期、调整或撤销的通知后，原来通过的截止标为 changed，
    # 公开端不再当作有效截止，详情里写明"已延期，见新通知"
    changed_to_document_id: Mapped[int | None] = mapped_column(
        ForeignKey("documents.id", ondelete="RESTRICT")
    )
    change_reason: Mapped[str | None] = mapped_column(String(8))
    changed_by: Mapped[str | None] = mapped_column(String(80))
    changed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)
    # 候选来源 rule / ai / user；所有来源都必须人工核对后才公开。
    origin: Mapped[str] = mapped_column(String(8), default="rule", server_default="rule")
    # 规则候选里 AI 是否也找到了同一天：True 一致 / False AI 查过但没找到 / 空 AI 还没查
    ai_agrees: Mapped[bool | None] = mapped_column(Boolean)
    # 质检：flagged 已通过但存疑、等人复核 / cleared 人确认无误 / reopened 质检退回、回到待核对，
    # 要带着退回原因重新核对：Claude 按带退回原因的清单写回（D-130），或在核对台核对；
    # 不按同组已通过自动沿用，也不按导入结果通过；空表示没发现问题。
    # audit_note 存疑原因；audit_at 最近一次质检的时间（AI 抽查过、标存疑、复核或退回）
    audit_state: Mapped[str | None] = mapped_column(String(8))
    audit_note: Mapped[str | None] = mapped_column(String(200))
    audit_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    audit_by: Mapped[str | None] = mapped_column(String(80))

    document: Mapped[Document] = relationship(
        back_populates="deadlines", foreign_keys=[document_id]
    )


class AICheck(Base):
    """AI 对一份文件做过的一项检查（kind 类型判断 / deadlines 截止抽取）：结果、用量和出错原因。

    每份文件每项只留最新一次；出错的隔一段时间重试。只发政府公开文件给 AI，不含用户数据。
    """

    __tablename__ = "ai_checks"
    __table_args__ = (UniqueConstraint("document_id", "task", name="uq_ai_check_task"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"))
    task: Mapped[str] = mapped_column(String(16))
    model: Mapped[str] = mapped_column(String(64))
    result: Mapped[dict | list | None] = mapped_column(JSONType)
    error: Mapped[str | None] = mapped_column(String(200))
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    checked_at: Mapped[datetime] = mapped_column(UTCDateTime())


class AIUsage(Base):
    """AI 用量台账：每天（北京时间）、每项任务、每个模型的调用次数、出错次数和 tokens。

    AICheck 每份文件每项只留最新一次，名单认列也不留检查记录，所以另记台账；
    运维日报据此报用量和费用。
    """

    __tablename__ = "ai_usage"
    __table_args__ = (UniqueConstraint("day", "task", "model", name="uq_ai_usage_day_task_model"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    day: Mapped[date] = mapped_column(Date)
    task: Mapped[str] = mapped_column(String(16))
    model: Mapped[str] = mapped_column(String(64))
    calls: Mapped[int] = mapped_column(Integer, default=0)
    errors: Mapped[int] = mapped_column(Integer, default=0)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)


# 不能做 AI 解读的原因代码（D-075）：小程序按代码写原因和下一步，见 youju/ai/eligibility.py。
# link_gone（原网页已撤下，youju/link_check.py）不存进 ai_eligibility：读表时按
# documents.link_gone_at 当场换上，标上、恢复都不用等重算（表的约束只认前面几种）
AI_REASONS = ("unavailable", "list", "kind", "source", "no_body", "too_long", "link_gone")
AI_STORED_REASONS = tuple(reason for reason in AI_REASONS if reason != "link_gone")


class AIEligibility(Base):
    """每份文件能不能做 AI 解读（D-075）：列表行上的"AI 解读"按钮读这里，列表请求不逐份读正文。

    reason 为空表示能解读，否则是 AI_STORED_REASONS 之一。admin 的定时任务按 content.check
    算好写入（youju/ai/eligibility.py）；详情页和提交任务仍实时判断，以实时为准。原网页撤下不存这里，
    读表时另看 documents.link_gone_at（eligibility.flags、eligible_ids）。
    能不能解读是文件本身的属性，和 AI 开没开无关，所以 admin、api 两个服务回的一样。"""

    __tablename__ = "ai_eligibility"
    __table_args__ = (
        CheckConstraint(
            "reason IS NULL OR reason IN (" + ", ".join(f"'{r}'" for r in AI_STORED_REASONS) + ")",
            name="ck_ai_eligibility_reason",
        ),
        # 轮转重算按计算时间从早到晚取（youju/ai/eligibility.py）
        Index("ix_ai_eligibility_computed_at", "computed_at"),
    )

    document_id: Mapped[int] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True
    )
    reason: Mapped[str | None] = mapped_column(String(16))
    computed_at: Mapped[datetime] = mapped_column(UTCDateTime())


class AIHeartbeat(Base):
    """AI 设置心跳（D-075）：两个服务各一行。

    - service=admin：admin 的后台任务每分钟写一次，写明它这边能不能处理 AI 任务；
    - service=api：api 服务最多每 5 分钟写一次自己的设置指纹，给 admin 比对、发提醒。

    fingerprint 是总开关、开放范围、白名单、全站每天上限的哈希，不存白名单明文
    （youju/ai/heartbeat.py）。admin 那一行另记：alerted_at 上次为设置不一致、admin 处理不了、
    退回任务发提醒的时间（每小时最多一次）；notice_at 上次提醒"api 心跳没来"的时间（每天最多
    一次）；refunds_pending 因为 admin 处理不了（没开 AI 或缺密钥）退回、还没报出去的任务个数
    （advisor-run 加，提醒发出去后减）。"""

    __tablename__ = "ai_heartbeat"
    __table_args__ = (
        CheckConstraint("service IN ('admin', 'api')", name="ck_ai_heartbeat_service"),
    )

    service: Mapped[str] = mapped_column(String(16), primary_key=True)
    beat_at: Mapped[datetime] = mapped_column(UTCDateTime())
    ai_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    fingerprint: Mapped[str] = mapped_column(String(64))
    alerted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    notice_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    refunds_pending: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # admin 那一行：问答能用（对外 AI 的单独线路配齐了，问一问开发设计第六节第 3 条）；api 只读
    ask_ready: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")


class AISafetyHit(Base):
    """内容安全的处置记录（迁移 0042）：本地高危词库或微信内容安全接口拦下的 AI 结果和用户提问。

    D-093 门槛第 4 条、《生成式人工智能服务管理暂行办法》第十四条（发现违法内容要停止生成、
    停止传输、消除，保存有关记录）。kind 是哪个功能（解读、对照、问一问的两个技能）；stage 是
    拦在用户提问（question）还是 AI 结果（answer）；layer 是哪一层；reason_json 是原因（本地词库的
    类别、词条编号、词库版本，或微信返回的 suggest、label），不写词本身；解读、对照的另记缓存键、
    提示词版本和模型（1 天内认同一份内容用，advisor_tasks._recently_blocked）。

    - AI 结果被拦的：只记通知编号和任务编号，不存结果文字（结果全是政府原文的原句，按编号能找回）；
      解读、对照不记用户编号（uid 为空）：结果不是用户写的。问这份通知的回答被拦的（PR-3 起）
      另记这一问的编号和提问的人去标识化的用户编号（问一问使用说明第 3 条）。
    - 问一问的提问被拦的（PR-2 起）：记那句话（最多 200 字）和去标识化的用户编号（同访问日志）。
    不建外键：删任务、删对话、注销都不动它；190 天到期由每天的清理删除。只在处置违法违规内容、
    依法向主管部门报告时由创始人在生产库里查；管理台、日报只给次数和类别。"""

    __tablename__ = "ai_safety_hits"
    __table_args__ = (
        Index("ix_ai_safety_hits_expires", "expires_at"),
        CheckConstraint(
            "kind IN ('interpret', 'clause', 'find', 'ask')", name="ck_ai_safety_hits_kind"
        ),
        CheckConstraint("stage IN ('question', 'answer')", name="ck_ai_safety_hits_stage"),
        CheckConstraint("layer IN ('local', 'wechat')", name="ck_ai_safety_hits_layer"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    uid: Mapped[str | None] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(16))
    stage: Mapped[str] = mapped_column(String(8))
    layer: Mapped[str] = mapped_column(String(8))
    reason_json: Mapped[dict | None] = mapped_column(JSONType)
    text: Mapped[str | None] = mapped_column(String(200))
    document_id: Mapped[int | None] = mapped_column(Integer)
    task_id: Mapped[int | None] = mapped_column(Integer)
    turn_id: Mapped[int | None] = mapped_column(Integer)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime())


# 申报条件的类别（D-052 第④项）：顺序也是对外展示的顺序
CONDITION_CATEGORIES = ("主体资格", "财务指标", "知识产权", "人员", "其他")


class ConditionList(Base):
    """一份申报通知某一版正文的“申报条件清单”（D-052 第④项）：后台模型抽出条目，人逐条核对后
    整份确认，确认后才对外。

    按正文指纹（body_hash，同 DocumentField）一版一份：正文变了就按新正文另抽一份，旧的保留作留痕，
    对外读取时核对当前正文指纹，旧版即使确认过也不再显示。
    status：pending 待核对 / confirmed 已整份确认（对外只显示其中 approved 的条目）/
    empty 抽过但没有通过原文核对的条目（不进核对台）/ superseded 正文变了、还没确认就被新版替代。
    """

    __tablename__ = "condition_lists"
    __table_args__ = (
        UniqueConstraint("document_id", "body_hash", name="uq_condition_lists_body"),
        Index("ix_condition_lists_status", "status"),
        CheckConstraint(
            "status IN ('pending', 'confirmed', 'empty', 'superseded')",
            name="ck_condition_lists_status",
        ),
        CheckConstraint(
            "status != 'confirmed' OR (confirmed_by IS NOT NULL AND confirmed_at IS NOT NULL)",
            name="ck_condition_lists_confirmed",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"))
    body_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    model: Mapped[str] = mapped_column(String(64))
    prompt_version: Mapped[str] = mapped_column(String(32))
    # 模型给了、但引用在正文里逐字找不到等原因丢掉的条数（核对台提示用）
    dropped: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    extracted_at: Mapped[datetime] = mapped_column(UTCDateTime())
    confirmed_by: Mapped[str | None] = mapped_column(String(80))
    confirmed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)

    items: Mapped[list["ConditionItem"]] = relationship(
        back_populates="condition_list",
        cascade="all, delete-orphan",
        order_by="ConditionItem.position",
    )


class ConditionItem(Base):
    """清单里的一条条件：一句话的条件（text，人可以改）+ 原文逐字引用（quote，人不能改）。

    quote 是脱敏后正文里的一段原文（对外展示的正文也是脱敏后的），quote_offset 是它在脱敏后正文里的
    位置。original_text 留着模型最初给的那句话，改过的能看出改了什么。
    status：pending 待核 / approved 通过（含改后通过）/ deleted 删除（不对外，留作留痕）。
    """

    __tablename__ = "condition_items"
    __table_args__ = (
        Index("ix_condition_items_list", "list_id", "position"),
        CheckConstraint(
            "status IN ('pending', 'approved', 'deleted')", name="ck_condition_items_status"
        ),
        CheckConstraint(
            "category IN ('主体资格', '财务指标', '知识产权', '人员', '其他')",
            name="ck_condition_items_category",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    list_id: Mapped[int] = mapped_column(ForeignKey("condition_lists.id", ondelete="CASCADE"))
    position: Mapped[int] = mapped_column(Integer)
    category: Mapped[str] = mapped_column(String(8))
    text: Mapped[str] = mapped_column(String(300))
    original_text: Mapped[str] = mapped_column(String(300))
    quote: Mapped[str] = mapped_column(String(500))
    quote_offset: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    reviewed_by: Mapped[str | None] = mapped_column(String(80))
    reviewed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())

    condition_list: Mapped[ConditionList] = relationship(back_populates="items")


class ListParse(Base):
    """一份详情页或附件的解析记录，失败原因用于回填报告和安全重试。"""

    __tablename__ = "list_parses"
    __table_args__ = (UniqueConstraint("document_id", "source_url", name="uq_list_parse_source"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"))
    source_url: Mapped[str] = mapped_column(String(SOURCE_URL_MAX))
    source_kind: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(24))
    failure_reason: Mapped[str | None] = mapped_column(Text)
    entry_count: Mapped[int] = mapped_column(Integer, default=0)
    attempted_at: Mapped[datetime] = mapped_column(UTCDateTime())


class ListEntry(Base):
    """只存已从政府原文的企业或机构名称列抽取的字段。名单状态按文件标题实时算（D-018），不存。"""

    __tablename__ = "list_entries"
    __table_args__ = (
        UniqueConstraint(
            "document_id", "source_url", "normalized_name", "sequence", name="uq_list_entry_row"
        ),
        Index("ix_list_entries_normalized_name", "normalized_name"),
        Index("ix_list_entries_credit_code", "credit_code"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"))
    source_url: Mapped[str] = mapped_column(String(SOURCE_URL_MAX))
    name: Mapped[str] = mapped_column(String(256))
    normalized_name: Mapped[str] = mapped_column(String(256))
    credit_code: Mapped[str | None] = mapped_column(String(18))
    sequence: Mapped[str | None] = mapped_column(String(32))
    category: Mapped[str] = mapped_column(String(32))
    batch: Mapped[str | None] = mapped_column(String(32))
    region: Mapped[str | None] = mapped_column(String(64))

    document: Mapped[Document] = relationship(back_populates="list_entries")


class ListEvidenceSource(Base):
    """查名单站内闭环（D-088）：一份名单附件（原站链接）读取的结果。

    名单附件只为找到"企业在原名单里的那一行"读一遍，整份文字不落库、不存副本，也不进给 AI 用的
    附件文字表；每条条目命中的那几行存进 list_entry_locations。"""

    __tablename__ = "list_evidence_sources"
    __table_args__ = (
        UniqueConstraint("url_hash", name="uq_list_evidence_sources_url"),
        CheckConstraint(
            "status IN ('ok', 'partial', 'failed')", name="ck_list_evidence_sources_status"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    url_hash: Mapped[str] = mapped_column(String(64))
    url: Mapped[str] = mapped_column(Text)
    # ok 读全了；partial 只读了前面一部分（PDF 超过页数上限）；failed 没读出来
    status: Mapped[str] = mapped_column(String(16))
    # 没读出来的原因（attachment_text.REASONS 的代码，或下载失败的原因）
    reason: Mapped[str | None] = mapped_column(String(16))
    detail: Mapped[str | None] = mapped_column(String(300))
    content_sha256: Mapped[str | None] = mapped_column(String(64))
    file_type: Mapped[str | None] = mapped_column(String(8))
    pages_total: Mapped[int | None] = mapped_column(Integer)
    pages_read: Mapped[int | None] = mapped_column(Integer)
    # 取文字规则（attachment_text.EXTRACTOR_VERSION）和定位规则（evidence.LOCATOR_VERSION）的版本，
    # 任何一个升级就重读
    extractor: Mapped[int] = mapped_column(Integer)
    locator: Mapped[int] = mapped_column(Integer)
    # 读的时候这份附件有几条条目、几条找到了原文那一行；条目数变了（名单重新解析过）就重读
    entries: Mapped[int] = mapped_column(Integer, default=0)
    located: Mapped[int] = mapped_column(Integer, default=0)
    checked_at: Mapped[datetime] = mapped_column(UTCDateTime)
    # 网络等临时问题：到这个时间再试
    retry_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class ListEntryLocation(Base):
    """名单条目在原文附件里的那一行（D-088）：rows 是命中的行，最多 5 行；每行记在原文的位置和各格
    （列名、文字），个人信息列已去掉，号码已遮。state：ok 一处、multiple 两到五处、ambiguous 超过
    五处（只存前五处）、notfound 原文里没找到、no_name_column 认不出名称列。不按序号推算位置。
    条目重新解析（删了重写）时随外键删除，下一轮重读。"""

    __tablename__ = "list_entry_locations"
    __table_args__ = (
        CheckConstraint(
            "state IN ('ok', 'multiple', 'ambiguous', 'notfound', 'no_name_column')",
            name="ck_list_entry_locations_state",
        ),
        Index("ix_list_entry_locations_source", "source_id"),
    )

    entry_id: Mapped[int] = mapped_column(
        ForeignKey("list_entries.id", ondelete="CASCADE"), primary_key=True, autoincrement=False
    )
    source_id: Mapped[int] = mapped_column(
        ForeignKey("list_evidence_sources.id", ondelete="CASCADE")
    )
    state: Mapped[str] = mapped_column(String(16))
    rows: Mapped[list] = mapped_column(JSONType)
    computed_at: Mapped[datetime] = mapped_column(UTCDateTime)


class SigningKey(Base):
    """服务端签名用的随机密钥（迁移时生成，两个服务都只读）。list_entry：查名单结果里条目编号的
    签名，只有查到这家企业的人拿得到某条条目的编号，不能按顺序把整份名单一条条翻出来（D-088）。"""

    __tablename__ = "signing_keys"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    key_hex: Mapped[str] = mapped_column(String(64))


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    openid: Mapped[str] = mapped_column(String(128), unique=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)
    last_visited_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)
    agreement_version: Mapped[str | None] = mapped_column(String(20))
    agreement_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    advisor_agreement_version: Mapped[str | None] = mapped_column(String(20))
    advisor_agreement_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # "问一问使用说明"的同意（agreements.CHAT_AGREEMENT_VERSION），同批量工具的使用说明
    chat_agreement_version: Mapped[str | None] = mapped_column(String(32))
    chat_agreement_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class AdvisorTask(Base):
    """第一批顾问技能包的持久任务；客户名单只在 input_rows 中短期保存。"""

    __tablename__ = "advisor_tasks"
    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key", name="uq_advisor_tasks_user_key"),
        Index("ix_advisor_tasks_user_created", "user_id", "created_at"),
        Index("ix_advisor_tasks_status_created", "status", "created_at"),
        CheckConstraint(
            "kind IN ('compare', 'track', 'interpret', 'clause', 'ask')",
            name="ck_advisor_tasks_kind",
        ),
        Index("ix_advisor_tasks_cache", "cache_key", "finished_at"),
        CheckConstraint(
            "status IN ('queued', 'running', 'done', 'failed', 'cancelled')",
            name="ck_advisor_tasks_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    pass_id: Mapped[int | None] = mapped_column(
        ForeignKey("workbench_passes.id", ondelete="SET NULL"), index=True
    )
    usage_source: Mapped[str] = mapped_column(String(16), default="free", server_default="free")
    usage_released: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    kind: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default="queued", server_default="queued")
    input_rows: Mapped[list | None] = mapped_column(JSONType)
    input_json: Mapped[dict | None] = mapped_column(JSONType)
    result_json: Mapped[dict | None] = mapped_column(JSONType)
    snapshot: Mapped[dict | None] = mapped_column(JSONType)
    cache_key: Mapped[str | None] = mapped_column(String(64))
    prompt_version: Mapped[str | None] = mapped_column(String(32))
    model: Mapped[str | None] = mapped_column(String(128))
    row_count: Mapped[int] = mapped_column(Integer)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    result_file_id: Mapped[str | None] = mapped_column(Text)
    result_rows: Mapped[int | None] = mapped_column(Integer)
    result_document_ids: Mapped[list[int] | None] = mapped_column(JSONType)
    error: Mapped[str | None] = mapped_column(String(500))
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class AIChat(Base):
    """问一问的一条对话（迁移 0043）：每份通知一条，另有一条不带通知的（doc_key 为 0）。

    doc_key 是建的时候那份通知的编号，建好以后不改；按通知找对话时换成现在的合并组再找
    （api/chat.py）。updated_at 是最近一问的时间，"我的 AI 记录"按它排。"""

    __tablename__ = "ai_chats"
    __table_args__ = (
        UniqueConstraint("user_id", "doc_key", name="uq_ai_chats_user_doc"),
        Index("ix_ai_chats_user_updated", "user_id", "updated_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    doc_key: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


class AIChatTurn(Base):
    """对话里的一问一答。用户打的字只存在 question 一处（和 answer_json 里从原话取出的
    keywords、docNumber），保存 30 天（expires_at）。问这份通知有 task_id 和 doc_id；
    找通知的回答、规则当场答的回答存在 answer_json。"""

    __tablename__ = "ai_chat_turns"
    __table_args__ = (
        UniqueConstraint("chat_id", "seq", name="uq_ai_chat_turns_chat_seq"),
        UniqueConstraint("chat_id", "idempotency_key", name="uq_ai_chat_turns_chat_key"),
        Index("ix_ai_chat_turns_expires", "expires_at"),
        CheckConstraint("skill IN ('find', 'ask')", name="ck_ai_chat_turns_skill"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    chat_id: Mapped[int] = mapped_column(ForeignKey("ai_chats.id", ondelete="CASCADE"))
    seq: Mapped[int] = mapped_column(Integer)
    skill: Mapped[str] = mapped_column(String(8))
    question: Mapped[str] = mapped_column(String(200))
    task_id: Mapped[int | None] = mapped_column(ForeignKey("advisor_tasks.id", ondelete="SET NULL"))
    doc_id: Mapped[int | None] = mapped_column(Integer)
    answer_json: Mapped[dict | None] = mapped_column(JSONType)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime())


class AdvisorUsage(Base):
    """顾问技能包按北京时间、用户和类型记账的已用次数。"""

    __tablename__ = "advisor_usage"
    __table_args__ = (
        UniqueConstraint("user_id", "kind", "day", name="uq_advisor_usage_user_kind_day"),
        CheckConstraint("used_count >= 0", name="ck_advisor_usage_count"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(16))
    day: Mapped[date] = mapped_column(Date)
    used_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class AdvisorFileTrash(Base):
    """对象存储删除失败的文件，定时任务会重试。"""

    __tablename__ = "advisor_file_trash"
    __table_args__ = (UniqueConstraint("file_id", name="uq_advisor_file_trash_file"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    file_id: Mapped[str] = mapped_column(String(512))
    user_hash: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)


class Follow(Base):
    __tablename__ = "follows"
    __table_args__ = (Index("ix_follows_user", "user_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(40))
    conditions: Mapped[dict] = mapped_column(JSONType)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)
    last_seen_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    last_notified_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class FollowRepostNotification(Base):
    """本关注已成功提醒的转发组；随关注或组删除，避免用时间推断而误抑制新匹配。"""

    __tablename__ = "follow_repost_notifications"

    follow_id: Mapped[int] = mapped_column(
        ForeignKey("follows.id", ondelete="CASCADE"), primary_key=True
    )
    group_id: Mapped[int] = mapped_column(
        ForeignKey("repost_groups.id", ondelete="CASCADE"), primary_key=True
    )
    notified_at: Mapped[datetime] = mapped_column(UTCDateTime())


class Subscription(Base):
    __tablename__ = "subscriptions"
    __table_args__ = (
        Index("ix_subscriptions_status_kind", "status", "kind"),
        CheckConstraint("kind IN ('newDocs', 'deadline')", name="ck_subscription_kind"),
        CheckConstraint(
            "status IN ('unused', 'sent', 'failed', 'refused', 'expired')",
            name="ck_subscription_status",
        ),
        CheckConstraint(
            "(kind = 'newDocs' AND follow_id IS NOT NULL AND document_id IS NULL)"
            " OR (kind = 'deadline' AND document_id IS NOT NULL AND follow_id IS NULL)",
            name="ck_subscription_target",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(16))
    template_id: Mapped[str] = mapped_column(String(128))
    follow_id: Mapped[int | None] = mapped_column(ForeignKey("follows.id", ondelete="CASCADE"))
    document_id: Mapped[int | None] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(16), default="unused", server_default="unused")
    errcode: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)
    attempted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


# 纠错处理结果（差距清单 C1，《网络信息内容生态治理规定》第十六条"反馈处理结果"）：
# 管理台标记已处理时选一项，用户在"我的数据"里看到这句话和处理人写的说明
# 纠错、申请覆盖、支付问题的处理结果（差距清单 C1）：代码 → 用户在"我的数据"里看到的文字。
# 每类反馈能选哪几个见 api/app.py 的 FEEDBACK_OUTCOME_CHOICES
FEEDBACK_OUTCOMES = {
    "fixed": "已更正",
    "unchanged": "已核对，和原文一致，没有改",
    "removed": "已下架这份文件",
    "noted": "已收到，作为建议记下",
    "added": "已接入这个栏目",
    "declined": "暂不接入",
    "resolved": "已处理",
}


class Feedback(Base):
    __tablename__ = "feedback"
    __table_args__ = (
        Index("ix_feedback_user", "user_id"),
        CheckConstraint(
            "outcome IS NULL OR outcome IN "
            "('fixed', 'unchanged', 'removed', 'noted', 'added', 'declined', 'resolved')",
            name="ck_feedback_outcome",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    document_id: Mapped[int | None] = mapped_column(ForeignKey("documents.id", ondelete="SET NULL"))
    content: Mapped[str] = mapped_column(String(500))
    check_result: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)
    handled_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # 处理结果（见 FEEDBACK_OUTCOMES）和处理人写给用户的一句说明，标记处理时填、撤回时一起清掉。
    # 0038 之前标记处理的旧记录这两列是空的，小程序照旧只写"已处理"
    outcome: Mapped[str | None] = mapped_column(String(16))
    reply: Mapped[str | None] = mapped_column(String(200))
    # 纠错分诊（D-023）：规则和 AI 复查对应文件已发布的截止日期的结果，给处理的人看；
    # 用户写的内容不发给 AI
    triage_note: Mapped[str | None] = mapped_column(String(300))
    triaged_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class Event(Base):
    __tablename__ = "events"
    __table_args__ = (Index("ix_events_user_created", "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(32))
    props: Mapped[dict] = mapped_column(JSONType, default=dict)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)


class AccessLog(Base):
    """网络日志（《网络安全法》要求留存不少于六个月）：每次请求一条，健康检查除外。

    这张表只是暂存：每天把前一天的归档到云托管对象存储后删掉，归档保留 190 天
    （youju/access_log.py）；不进数据库备份。只记最少的字段：不记查询参数和请求内容
    （检索词、企业名称都不记），用户只记去标识化的编号。
    """

    __tablename__ = "access_logs"
    __table_args__ = (
        Index("ix_access_logs_logged_at", "logged_at"),
        UniqueConstraint("rid", name="uq_access_logs_rid"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # 这条记录的随机编号（128 位）：写库失败后补写时，同一条不会写进两次
    rid: Mapped[str] = mapped_column(String(32))
    # 请求处理完、写日志的时间
    at: Mapped[datetime] = mapped_column(UTCDateTime())
    # 写进数据库的时间（数据库的时钟）：每天按它归档，写库失败后补写的记录归进补写那天
    logged_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)
    service: Mapped[str] = mapped_column(String(8))
    method: Mapped[str] = mapped_column(String(8))
    # 只有路径，不含问号后面的查询参数
    path: Mapped[str] = mapped_column(String(200))
    status: Mapped[int] = mapped_column(Integer)
    # 开始处理到返回响应头的毫秒数
    ms: Mapped[int] = mapped_column(Integer)
    ip: Mapped[str | None] = mapped_column(String(64))
    # 小程序用户：openid 用程序自己的密钥做 HMAC 后的前 16 位（见 AppKey），不是 openid 本身
    uid: Mapped[str | None] = mapped_column(String(16))
    # 核对台操作：做了什么、对哪条记录（操作人、编号、条数），见 api/app.py 的 _audit
    detail: Mapped[dict | None] = mapped_column(JSONType)


class AccessDaily(Base):
    """每天（北京时间）每个服务的小程序接口请求汇总，访问日志归档前算好（差距清单 M3）：
    运维日报据此报"接口 99% 在 3 秒内成功"（D-061 第七节）这个数。暂存表每天归档后就删，
    到早上 8 点的日报已经算不到前一天，所以要先存下来。只有计数：不含 IP、用户编号和路径。
    只算 /api/v1/ 下的接口（小程序用的）；管理台、平台探测不算。"""

    __tablename__ = "access_daily"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    service: Mapped[str] = mapped_column(String(16), primary_key=True)
    requests: Mapped[int] = mapped_column(Integer)
    # 返回 5xx 的
    errors: Mapped[int] = mapped_column(Integer)
    # 没返回 5xx、但超过 3 秒才答复的
    slow: Mapped[int] = mapped_column(Integer)


class AppKey(Base):
    """程序自己生成、自己用的密钥（如访问日志里用户编号的去标识化密钥）：第一次用到时随机生成，
    随数据库备份。不用人配置，也不出现在日志里。"""

    __tablename__ = "app_keys"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    value: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)


class PayOrder(Base):
    """价格、商品和环境均为下单快照；金额留作对账。"""

    __tablename__ = "pay_orders"
    __table_args__ = (
        UniqueConstraint("out_trade_no", name="uq_pay_orders_trade"),
        Index("ix_pay_orders_user_created", "user_id", "created_at"),
        Index("ix_pay_orders_status_created", "status", "created_at"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    pseudonym: Mapped[str | None] = mapped_column(String(64))
    out_trade_no: Mapped[str] = mapped_column(String(32))
    product_id: Mapped[str] = mapped_column(String(128))
    price: Mapped[int] = mapped_column(Integer)
    # 这一档的天数（30 或 90，D-070）：下单快照，开通时按它给使用期，不按当时的配置
    days: Mapped[int] = mapped_column(Integer)
    # 续买多送的天数（D-070 ⑥）：下单时开关开着记 3，关着记 0；付款时间符合"到期前后 7 天"才真的送
    bonus_days: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 下单时购买页写的"能开哪种发票"（YOUJU_PAY_INVOICE_TYPE 当时的值），日后改了配置也查得到
    invoice_type: Mapped[str | None] = mapped_column(String(100))
    env: Mapped[int] = mapped_column(Integer)
    # 下单时用户勾选同意的《付费服务协议》版本
    terms_version: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    wx_order_id: Mapped[str | None] = mapped_column(String(128))
    paid_fee: Mapped[int | None] = mapped_column(Integer)
    paid_time: Mapped[datetime | None] = mapped_column(UTCDateTime())
    platform: Mapped[str] = mapped_column(String(16), default="unknown", server_default="unknown")
    refund_order_id: Mapped[str | None] = mapped_column(String(32), unique=True)
    refund_status: Mapped[str | None] = mapped_column(String(16))
    # 这次退多少（分）：自助退款是全额；系统故障、停止服务按剩余天数退（payments.remaining_fee）。
    # 旧订单为空，按全额处理
    refund_fee: Mapped[int | None] = mapped_column(Integer)
    # 谁发起的：self 用户自助；staff 负责人按规则人工发起（youju pay-refund）
    refund_source: Mapped[str | None] = mapped_column(String(16))
    # 人工退款的原因（负责人填写），自助退款为空
    refund_note: Mapped[str | None] = mapped_column(String(200))
    refund_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    refund_retry_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    refund_started_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # 负责人核实这笔应当退款（因我们的原因不能使用、未成年人未经监护人同意购买等）的时间和原因
    # （youju pay-refund-due）：苹果退款问询照它答"建议退款"（付费服务协议第二条第 7 项）
    refund_due_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    refund_due_note: Mapped[str | None] = mapped_column(String(100))
    query_retry_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    goods_notified: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # 通知发货失败次数；达到上限不再重试，转人工。
    provide_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    error: Mapped[str | None] = mapped_column(String(500))
    alerted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)


class InvoiceRequest(Base):
    """开票申请：每笔已完成的订单一份，用户填抬头和接收邮箱，创始人当月开出后在管理台标记。
    属于订单的会计凭证：注销时只断开用户，不删除；订单按保存期清理时一并删除。"""

    __tablename__ = "invoice_requests"
    __table_args__ = (
        UniqueConstraint("order_id", name="uq_invoice_requests_order"),
        Index("ix_invoice_requests_status_created", "status", "created_at"),
        CheckConstraint("title_type IN ('personal', 'company')", name="ck_invoice_title_type"),
        CheckConstraint(
            "status IN ('pending', 'issued', 'rejected')", name="ck_invoice_request_status"
        ),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("pay_orders.id", ondelete="CASCADE"))
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    # personal：个人；company：单位（要税号）
    title_type: Mapped[str] = mapped_column(String(16))
    title: Mapped[str] = mapped_column(String(100))
    tax_id: Mapped[str | None] = mapped_column(String(20))
    email: Mapped[str] = mapped_column(String(254))
    # pending 待开；issued 已开；rejected 不开（note 写原因，用户能看到）
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    note: Mapped[str | None] = mapped_column(String(300))
    issued_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # 已开的发票、订单退款后，负责人按退款金额开了红字发票的时间（迁移 0036；退款不等冲红，D-074）
    reversed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)


class DeadlineClue(Base):
    """私有线索；只有负责人核对 DocumentDeadline 后才影响公开截止。"""

    __tablename__ = "deadline_clues"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'accepted', 'rejected')", name="ck_deadline_clue_status"
        ),
        CheckConstraint(
            "kind IN ('企业申报截止', '推荐或审核截止', '材料报送截止', '其他')",
            name="ck_deadline_clue_kind",
        ),
        Index("ix_deadline_clues_status", "status"),
        Index("ix_deadline_clues_user_status", "user_id", "status"),
        Index("ix_deadline_clues_document_kind", "document_id", "kind"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(32))
    date: Mapped[date] = mapped_column(Date)
    time: Mapped["time | None"] = mapped_column(Time)
    quote: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(16), default="pending")
    submitted_at: Mapped[datetime] = mapped_column(UTCDateTime())
    processed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    deadline_id: Mapped[int | None] = mapped_column(
        ForeignKey("document_deadlines.id", ondelete="SET NULL")
    )


class PassReward(Base):
    """赠送天数的流水，每次赠送一笔（D-070 逐笔记账）；包括发放零天的奖励审计；
    注销保留流水并断开用户关联。

    renewal（续买多送）、trial（加量体验折算）随订单发：ref_type 是 order_renewal / order_trial，
    ref_id 是订单编号，见 payments.py；其余是奖励（rewards.py）。"""

    __tablename__ = "pass_rewards"
    __table_args__ = (
        UniqueConstraint("ref_type", "ref_id", name="uq_pass_rewards_ref"),
        Index("ix_pass_rewards_user_granted", "user_id", "granted_at"),
        # first_batch、referral 两项奖励已删（D-061、D-070），旧流水还要照常显示，所以约束保留
        CheckConstraint(
            "kind IN ('first_batch', 'correction', 'source', 'referral', 'deadline_clue',"
            " 'renewal', 'trial')",
            name="ck_pass_rewards_kind",
        ),
        CheckConstraint(
            "requested_days > 0 AND granted_days >= 0 AND granted_days <= requested_days",
            name="ck_pass_rewards_days",
        ),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    kind: Mapped[str] = mapped_column(String(20))
    requested_days: Mapped[int] = mapped_column(Integer)
    granted_days: Mapped[int] = mapped_column(Integer)
    ref_type: Mapped[str] = mapped_column(String(32))
    ref_id: Mapped[int | None] = mapped_column(Integer)
    granted_at: Mapped[datetime] = mapped_column(UTCDateTime())
    note: Mapped[str | None] = mapped_column(String(200))


class BoostTrial(Base):
    """加量体验（D-070 ③）：用户自己点开始才建，一人一行，不是批量工具的使用天数。

    体验期内每次提交记在 advisor_usage 的 trial 账本上（按北京日期），不占每月免费次数。
    注销随用户删除，不另留凭据（D-071 第②条改为注销即删）。"""

    __tablename__ = "boost_trials"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_boost_trials_user"),
        CheckConstraint("ends_at > started_at", name="ck_boost_trials_period"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    started_at: Mapped[datetime] = mapped_column(UTCDateTime())
    ends_at: Mapped[datetime] = mapped_column(UTCDateTime())


class WorkbenchPass(Base):
    """每张订单或奖励对应一段使用期；任务删除后仍保留最少使用凭据。"""

    __tablename__ = "workbench_passes"
    __table_args__ = (
        CheckConstraint(
            "(order_id IS NULL) <> (reward_id IS NULL)", name="ck_workbench_pass_origin"
        ),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
    order_id: Mapped[int | None] = mapped_column(
        ForeignKey("pay_orders.id", ondelete="CASCADE"), unique=True
    )
    reward_id: Mapped[int | None] = mapped_column(ForeignKey("pass_rewards.id"), unique=True)
    starts_at: Mapped[datetime] = mapped_column(UTCDateTime())
    ends_at: Mapped[datetime] = mapped_column(UTCDateTime())
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    last_task_id: Mapped[int | None] = mapped_column(Integer)
    # 最近一次付费任务出结果的时间（payments.paid_usage）：任务删了、账号注销了也还在；
    # 提交时不记，系统出错、取消的不记。迁移 0044 以前的旧行记的是提交时间（只会多算用过，不会少算）
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    last_task_completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class AICreditGrant(Base):
    """卡里的 AI 次数：每给一次记一笔（D-109 甲，迁移 0046；youju/ai_credits.py）。

    kind：purchase 买卡（天数 × 10）、renewal 续买多送（30）、trial 加量体验送的（30）、backfill
    AI 进卡那一版上线时补给老卡的（剩下的整天数 × 10）。买来的、续买多送的、补给的挂在那一段使用期上
    （pass_id），到期跟着那一段的 ends_at 走（段往前挪，到期跟着挪）；
    体验送的挂在加量体验上（trial_id），
    到期是体验原定的结束时间（expires_at，体验期里买卡、体验提前结束也不变）。
    used 已扣、held 占着，都记在这一行上：锁住这一行就读到最新的数（读已提交、可重复读都一样）。
    订单按保存期删掉时随使用期一起删；体验随用户删；注销时断开用户、收回（revoked_at）。"""

    __tablename__ = "ai_credit_grants"
    __table_args__ = (
        CheckConstraint(
            "(pass_id IS NULL) <> (trial_id IS NULL)", name="ck_ai_credit_grants_origin"
        ),
        CheckConstraint(
            "kind IN ('purchase', 'renewal', 'trial', 'backfill')", name="ck_ai_credit_grants_kind"
        ),
        CheckConstraint(
            "amount > 0 AND used >= 0 AND held >= 0 AND used + held <= amount",
            name="ck_ai_credit_grants_counts",
        ),
        UniqueConstraint("pass_id", "kind", name="uq_ai_credit_grants_pass_kind"),
        UniqueConstraint("trial_id", name="uq_ai_credit_grants_trial"),
        Index("ix_ai_credit_grants_user", "user_id"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    pass_id: Mapped[int | None] = mapped_column(
        ForeignKey("workbench_passes.id", ondelete="CASCADE")
    )
    trial_id: Mapped[int | None] = mapped_column(ForeignKey("boost_trials.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(16))
    amount: Mapped[int] = mapped_column(Integer)
    used: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    held: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    granted_at: Mapped[datetime] = mapped_column(UTCDateTime())
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class AICreditUse(Base):
    """卡里的 AI 次数每占一次记一行（D-109 甲，迁移 0046）：提交时占（reserved），结果给到用户时扣
    （charged），没出结果退回（released）。use_key 是调用方给的唯一编号（解读、对照、问一问是
    task:{任务编号}），不建任务外键：任务 30 天删掉以后这行照样在，退款、苹果问询靠它
    （方案第三节第 4 条第 6 项）。reason 是为什么走卡（free_used 当天免费次数用完、
    site_full 全站免费名额满了）；pool_day 是北京日期，数付费全站名额用。不存任务内容。"""

    __tablename__ = "ai_credit_uses"
    __table_args__ = (
        UniqueConstraint("use_key", name="uq_ai_credit_uses_key"),
        CheckConstraint(
            "state IN ('reserved', 'charged', 'released')", name="ck_ai_credit_uses_state"
        ),
        CheckConstraint(
            "kind IN ('interpret', 'clause', 'ask', 'photo', 'compile')",
            name="ck_ai_credit_uses_kind",
        ),
        CheckConstraint("reason IN ('free_used', 'site_full')", name="ck_ai_credit_uses_reason"),
        Index("ix_ai_credit_uses_grant_state", "grant_id", "state"),
        Index("ix_ai_credit_uses_user", "user_id"),
        Index("ix_ai_credit_uses_pool_day", "pool_day"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    grant_id: Mapped[int] = mapped_column(ForeignKey("ai_credit_grants.id", ondelete="CASCADE"))
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    use_key: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(16))
    state: Mapped[str] = mapped_column(String(16), default="reserved", server_default="reserved")
    reason: Mapped[str] = mapped_column(String(16))
    release_reason: Mapped[str | None] = mapped_column(String(32))
    reserved_at: Mapped[datetime] = mapped_column(UTCDateTime())
    settled_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    pool_day: Mapped[date] = mapped_column(Date)


class AICreditPoolDay(Base):
    """付费全站名额的当天计数（D-109 甲，迁移 0046）：从卡里占一次加 1，后来扣了、退了都不减。
    单独一张表、不存用户：用户注销（体验送的次数随体验删掉）、订单按保存期删掉，都不会让当天的数变少
    （Codex 10/29）。一天一行。"""

    __tablename__ = "ai_credit_pool_days"
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    reserved: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class PayEvent(Base):
    """只保留允许的交易字段；原始 attach、姓名、手机号等不入库。"""

    __tablename__ = "pay_events"
    __table_args__ = (Index("ix_pay_events_created", "created_at"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int | None] = mapped_column(ForeignKey("pay_orders.id", ondelete="SET NULL"))
    kind: Mapped[str] = mapped_column(String(64))
    summary: Mapped[dict] = mapped_column(JSONType)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)


class PayReconciliation(Base):
    __tablename__ = "pay_reconciliations"
    id: Mapped[int] = mapped_column(primary_key=True)
    day: Mapped[date] = mapped_column(Date, unique=True)
    local_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    local_fee: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    bill_count: Mapped[int | None] = mapped_column(Integer)
    bill_fee: Mapped[int | None] = mapped_column(Integer)
    differences: Mapped[dict] = mapped_column(JSONType)
    # pending / matched / different / failed；下载或解析失败次数，达到上限转 failed。
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=NOW)


# —— 覆盖看板（全国数据覆盖，D-122）：一格 = 行政区 × 目标部门，状态由来源抓取结果算出 ——


class CoverageDivision(Base):
    """行政区（国家地名信息库）和盘点找到的门户。国家级用 000000。"""

    __tablename__ = "coverage_divisions"

    code: Mapped[str] = mapped_column(String(6), primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(16))
    level: Mapped[str] = mapped_column(String(8), index=True)
    province: Mapped[str] = mapped_column(String(32), index=True)
    city: Mapped[str | None] = mapped_column(String(32))
    district: Mapped[str | None] = mapped_column(String(32))
    parent_code: Mapped[str | None] = mapped_column(String(6))
    # 已找到 / 导航未找到 / 打不开 / 不能抓 / 出错
    portal_status: Mapped[str] = mapped_column(String(8), default="导航未找到")
    portal_url: Mapped[str | None] = mapped_column(String(512))
    portal_reason: Mapped[str | None] = mapped_column(String(300))
    # 在哪个官方页面上找到的（可追溯）
    portal_nav_source: Mapped[str | None] = mapped_column(String(512))
    site_id_code: Mapped[str | None] = mapped_column(String(20))
    platform: Mapped[str | None] = mapped_column(String(64))
    inventoried_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class CoverageCell(Base):
    """覆盖看板的一格：一个行政区的一个目标部门（开发区可有几个，按 seq 区分）。"""

    __tablename__ = "coverage_cells"
    __table_args__ = (
        UniqueConstraint("division_code", "dept", "seq", name="uq_coverage_cells_division_dept"),
        Index("ix_coverage_cells_state", "state"),
        Index("ix_coverage_cells_dept", "dept"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    division_code: Mapped[str] = mapped_column(
        ForeignKey("coverage_divisions.code", ondelete="CASCADE")
    )
    dept: Mapped[str] = mapped_column(String(16))
    seq: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 标准部门（11 个，每个行政区都应有）；数据局、开发区是"有就收"
    required: Mapped[bool] = mapped_column(Boolean, default=True)
    dept_full_name: Mapped[str | None] = mapped_column(String(128))
    site_url: Mapped[str | None] = mapped_column(String(512))
    site_type: Mapped[str | None] = mapped_column(String(8))
    nav_source: Mapped[str | None] = mapped_column(String(512))
    # 盘点结论（已找到 / 导航未找到 / 打不开 / 不能抓）和原因
    inventory_status: Mapped[str] = mapped_column(String(8))
    inventory_reason: Mapped[str | None] = mapped_column(String(300))
    # 盘点找到的栏目：[{kind, name, url, source}]；导入时按网址挂到 sources（coverage_cell_sources）
    columns: Mapped[list] = mapped_column(JSONType, default=list)
    # 看板状态：已收录 / 抓取失败 / 网站无此栏目 / 需人工 / 不能抓 / 待启用
    state: Mapped[str] = mapped_column(String(8), default="需人工")
    reason: Mapped[str | None] = mapped_column(String(300))
    last_success_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    state_changed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # 状态最后一次按抓取结果重算的时间（看板据此提示数据是不是旧了）
    refreshed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # 人工能改的三件事：确认网站无此栏目、填替代来源、备注（都写审计）
    confirmed_no_column: Mapped[bool] = mapped_column(Boolean, default=False)
    confirmed_by: Mapped[str | None] = mapped_column(String(80))
    confirmed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    alt_source: Mapped[str | None] = mapped_column(String(512))
    note: Mapped[str | None] = mapped_column(String(300))
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), server_default=NOW, onupdate=func.now(6)
    )


class CoverageCellSource(Base):
    """格 ↔ 来源（多对多：合并部门的一个栏目可同时服务几格）。来源只停用不删除。"""

    __tablename__ = "coverage_cell_sources"

    cell_id: Mapped[int] = mapped_column(
        ForeignKey("coverage_cells.id", ondelete="CASCADE"), primary_key=True
    )
    source_id: Mapped[int] = mapped_column(
        ForeignKey("sources.id", ondelete="RESTRICT"), primary_key=True
    )
    kind: Mapped[str] = mapped_column(String(8))


class CoverageAcceptance(Base):
    """按省抽查（D-122：每省抽查合格才算接好，没抽查或没过的省新来源先不放给用户）。"""

    __tablename__ = "coverage_acceptances"
    __table_args__ = (Index("ix_coverage_acceptances_province", "province", "level"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    province: Mapped[str] = mapped_column(String(32))
    level: Mapped[str] = mapped_column(String(8))  # 省级 / 市级 / 区县级 / 全部
    sampled_by: Mapped[str] = mapped_column(String(80))
    sampled_at: Mapped[datetime] = mapped_column(UTCDateTime())
    sample_size: Mapped[int] = mapped_column(Integer)
    passed: Mapped[bool] = mapped_column(Boolean)
    note: Mapped[str | None] = mapped_column(String(300))
