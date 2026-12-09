"""命令行：数据库、来源抓取、详情抓取、报告和 API。"""

import argparse
import contextlib
import json
import logging
import os
import re
import sys
import tempfile
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import func, select

from youju.config import get_settings
from youju.db import session_factory
from youju.models import Document, Source

log = logging.getLogger("youju")


def _finish_ai(client, task: str) -> bool:
    """命令结束时把这次的 AI 用量记到台账，再关掉客户端。记账失败重试一次，还失败就把没记上的
    用量打到日志里并返回 False：命令按失败退出、由 job.sh 提醒，免得 AI 花费悄悄漏记。"""
    if client is None:
        return True
    try:
        if not client.totals["calls"]:
            return True
        from youju.ai.usage import record_usage

        for attempt in (1, 2):
            try:
                with session_factory()() as session:
                    record_usage(session, client, task)
                return True
            except Exception:
                log.exception("AI 用量记账失败（%s，第 %d 次）", task, attempt)
        totals = client.totals
        print(
            f"AI 用量没记进台账（{task}）：调用 {totals['calls']} 次、出错 {totals['errors']} 次、"
            f"输入 {totals['prompt_tokens']}、输出 {totals['completion_tokens']} tokens"
        )
        return False
    finally:
        client.close()


def _cmd_db_upgrade(_: argparse.Namespace) -> int:
    from youju.alerts import send_alert
    from youju.migrations import upgrade

    ahead = upgrade()
    if ahead is None:
        print("数据库已迁移到最新结构")
        return 0
    # 库比代码新：不迁移、照常启动（回退的 admin 不能因此起不来），提醒一声；提醒本身出任何错
    # 都不能让这条命令失败（启动脚本 set -e，失败就起不来了）
    message = (
        f"启动时发现库里的迁移版本 {'、'.join(ahead.unknown)} 比这版代码新"
        f"（这版代码最新是 {'、'.join(ahead.code_heads) or '无'}），没有迁移，照常启动。"
        "刚回退过就不用管；当时不是在回退，就是发错了版本，要立即停下来查。"
        + (
            f"库里另有这版代码认识的迁移版本 {'、'.join(ahead.known)}，也没有补迁移。"
            if ahead.known
            else ""
        )
        + "删表删列的迁移回退前要先降库，见《发版与回退》"
    )
    log.warning("%s", message)
    try:
        sent = send_alert(message)
    except Exception as exc:  # noqa: BLE001 - 提醒发不出去不能拦住启动；只记类型
        log.warning("库比代码新的提醒没发出去：%s", type(exc).__name__)
    else:
        if sent is False:
            log.warning("库比代码新的提醒没发出去")
    print(f"数据库比代码新（{'、'.join(ahead.unknown)}），没有迁移")
    return 0


def _cmd_import_sources(args: argparse.Namespace) -> int:
    from youju.sources.importer import import_sources

    csv_path: Path = args.csv or get_settings().sources_csv
    with session_factory()() as session:
        s = import_sources(session, csv_path, only_new=args.only_new, dry_run=args.dry_run)
    head = "试算（没写库）" if args.dry_run else "导入完成"
    print(
        f"{head}：新增 {s.created}，更新 {s.updated}，跳过已有 {s.skipped}；"
        f"启用 {s.enabled}，暂不抓取 {s.disabled}"
    )
    if s.existing:
        shown = "；".join(s.existing[:20])
        more = f" 等 {len(s.existing)} 个" if len(s.existing) > 20 else ""
        print(f"库里已有的网址：{shown}{more}")
    if s.near:
        print(f"和库里只差 http/https 等写法的（同一个列表，没有新建）：{'；'.join(s.near)}")
    return 0


def _cmd_crawl(args: argparse.Namespace) -> int:
    from youju.crawler.fetcher import PoliteFetcher
    from youju.crawler.service import crawl_sources

    settings = get_settings()
    factory = session_factory()
    with factory() as session:
        stmt = select(Source.id).order_by(Source.id)
        if not args.include_disabled:
            stmt = stmt.where(Source.enabled.is_(True))
        if args.source_id:
            stmt = stmt.where(Source.id.in_(args.source_id))
        if args.province:
            stmt = stmt.where(Source.province == args.province)
        if args.skip_blocked:
            # 网站明确拒绝过的（导入时就判了防护拦截，或抓取时被 robots 禁止）不再去请求
            stmt = stmt.where(Source.fetch_mode != "blocked", Source.health != "blocked")
        if args.limit:
            stmt = stmt.limit(args.limit)
        ids = list(session.scalars(stmt).all())
        if args.skip_blocked and ids:
            # 最近一次被 401/403/412/521 拒绝的（含列表接口被拒）也不再请求
            refused = re.compile(r"HTTP (?:401|403|412|521)\b")
            errors = dict(
                session.execute(
                    select(Source.id, Source.last_error).where(Source.id.in_(ids))
                ).all()
            )
            ids = [i for i in ids if not refused.search(errors.get(i) or "")]
    if not ids:
        print("没有符合条件的来源（先运行 youju import-sources？）")
        return 1
    print(f"开始检查 {len(ids)} 个来源……")
    with PoliteFetcher(
        settings.user_agent, settings.request_timeout, settings.per_host_interval
    ) as fetcher:
        results = crawl_sources(
            factory,
            ids,
            fetcher,
            max_workers=args.workers or settings.max_workers,
            failure_threshold=settings.failure_alert_threshold,
        )
    by_status = Counter(r.status for r in results)
    print("检查结果：" + "，".join(f"{k} {v}" for k, v in by_status.most_common()))
    baseline_new = sum(r.items_new for r in results if r.baseline)
    real_new = sum(r.items_new for r in results if not r.baseline)
    print(
        f"识别到条目 {sum(r.items_found for r in results)} 条；"
        f"新入库 {baseline_new + real_new} 条，其中首次检查的基线 {baseline_new} 条、"
        f"真正新增 {real_new} 条"
    )
    failed = [r for r in results if r.status != "ok"]
    if failed:
        with factory() as session:
            names = {
                s.id: f"{s.province} {s.dept_full_name} {s.column_name}"
                for s in session.scalars(
                    select(Source).where(Source.id.in_([r.source_id for r in failed]))
                )
            }
        print("未成功的来源：")
        for r in failed:
            print(f"  #{r.source_id} {names.get(r.source_id, '')}：{r.status}（{r.error or ''}）")
    # 正常失败已有检查记录，仍让 round.sh 继续核对；记账失败则不能用旧记录判成功。
    if any(not r.recorded for r in results):
        print("部分来源的失败记录未能保存，本轮检查未完成")
        return 1
    return 0


def _cmd_report(_: argparse.Namespace) -> int:
    week_ago = datetime.now(UTC) - timedelta(days=7)
    with session_factory()() as session:
        health = dict(
            session.execute(select(Source.health, func.count()).group_by(Source.health)).all()
        )
        enabled = session.scalar(select(func.count()).where(Source.enabled)) or 0
        total_sources = session.scalar(select(func.count(Source.id))) or 0
        docs = session.scalar(select(func.count(Document.id))) or 0
        new_docs = (
            session.scalar(
                select(func.count(Document.id)).where(
                    Document.is_baseline.is_(False), Document.first_seen_at >= week_ago
                )
            )
            or 0
        )
        failing = session.scalars(
            select(Source)
            .where(Source.health.in_(["failing", "degraded", "blocked"]))
            .order_by(Source.id)
        ).all()
        print(f"来源：共 {total_sources}，启用 {enabled}；健康分布：{health}")
        print(f"文件题录：共 {docs}；近 7 天新发现（不含基线）{new_docs}")
        for s in failing:
            print(
                f"  [{s.health}] #{s.id} {s.province} {s.dept_full_name} {s.column_name}"
                f" 连续失败 {s.consecutive_failures}：{s.last_error or ''}"
            )
    return 0


def _cmd_fetch_details(args: argparse.Namespace) -> int:
    from youju.crawler.detail_service import fetch_details

    with session_factory()() as session:
        results = fetch_details(
            session,
            limit=args.limit,
            source_id=args.source_id,
            max_workers=args.workers,
            since=args.since,
            notices_only=args.notices_only,
        )
    by_status = Counter(r.status for r in results)
    print(f"处理 {len(results)} 份文件：" + "，".join(f"{k} {v}" for k, v in by_status.items()))
    for result in results:
        if result.status != "ok":
            print(f"  #{result.document_id} {result.status}：{result.failure_reason or ''}")
    return 0


def _cmd_rescan_list_details(args: argparse.Namespace) -> int:
    """一次性：重抓还没读出企业名的名单详情，补上按新规则才认得出的附件；默认只预览。"""
    from youju.lists.rescan import file_server_suffixes, rescan_list_details

    suffixes = args.host_suffix or file_server_suffixes()
    with session_factory()() as session:
        results = rescan_list_details(
            session, apply=args.apply, limit=args.limit, suffixes=suffixes
        )
    gained = [r for r in results if r.new_attachments]
    failed = [r for r in results if r.reason and not r.new_attachments]
    for r in results:
        if r.new_attachments:
            print(f"  #{r.document_id} {r.title}")
            for name, url in r.new_attachments:
                print(f"      + {name}  {url}")
            if r.reason:
                print(f"      ！{r.reason}")
        elif r.reason:
            print(f"  #{r.document_id} {r.reason}：{r.title}")
    verb = "新记下" if args.apply else "会新认出"
    print(
        f"{'已写入' if args.apply else '预览（未写入）'}：检查 {len(results)} 份名单"
        f"（{'、'.join(suffixes)}），{verb}附件的 {len(gained)} 份，"
        f"没有新附件的 {len(results) - len(gained) - len(failed)} 份，"
        f"没抓成功或未写入的 {len(failed)} 份"
    )
    if args.apply and gained:
        print("下一轮名单解析（youju parse-lists）会读这些附件。")
    elif not args.apply and gained:
        print("加 --apply 写入（只追加新附件，不改正文和原有附件）")
    if len(results) == args.limit:
        print(f"已到 --limit {args.limit} 上限，可能还有没检查的，调大 --limit 再跑")
    return 0


def _id_list(value: str) -> list[int]:
    """逗号隔开的文件编号（"12,34,56"），重复的只留一个。"""
    try:
        ids = list(dict.fromkeys(int(part) for part in value.split(",") if part.strip()))
    except ValueError:
        raise argparse.ArgumentTypeError("编号要用逗号隔开的数字，例如 12,34,56") from None
    if not ids:
        raise argparse.ArgumentTypeError("至少写一个编号")
    return ids


def _cmd_refetch_redacted(args: argparse.Namespace) -> int:
    """一次性：重抓被旧的正文脱敏规则吞了字的文件详情；默认只预览，加 --apply 才写入。"""
    from youju.refetch_redacted import BatchChanged, count_affected, refetch_redacted

    if args.count:
        with session_factory()() as session:
            n = count_affected(session)
        print(
            f"有正文的 {n['bodies']} 份：含[邮箱已脱敏] {n['email']} 份，"
            f"含[姓名已脱敏][电话已脱敏] {n['name_phone']} 份，含[姓名已脱敏] {n['name']} 份；"
            f"要重新打开看的（含[邮箱已脱敏]或[姓名已脱敏]）{n['candidates']} 份"
            + (f"，编号 {n['first_id']}–{n['last_id']}" if n["candidates"] else "")
            + f"；库里的正文按新规则再过一遍会变的 {n['display_changes']} 份"
            "（这些文件的 AI 解读旧结果会作废）"
        )
        print(
            "refetch_redacted_count "
            + " ".join(f"{k}={v if v is not None else 0}" for k, v in n.items())
        )
        return 0
    if args.apply and args.batch is None:
        print("写入要先预览：同一条命令加 --apply --batch（照抄这一批预览那一行的 batch=…）")
        return 2
    # --ids、--batch 已经定了是哪几份，不看 --limit
    limit = None if args.ids or args.batch else (200 if args.limit is None else args.limit)
    with session_factory()() as session:
        try:
            report = refetch_redacted(
                session,
                apply=args.apply,
                limit=limit,
                after_id=args.after_id,
                ids=args.ids,
                batch=args.batch,
                max_workers=args.workers,
            )
        except BatchChanged:
            print(
                "这一批和预览时不一样了：预览以后有文件的正文被别的任务换过（或者多了、少了），"
                "或者命令里的 --after-id、--ids 和预览那条不一样。什么都没做；请重新预览这一批，"
                "按新的 batch 写入"
            )
            print("refetch_redacted_refused reason=batch_changed")
            return 3
    results = report.results
    by_result = Counter(r.result for r in results)
    names = {
        "fixed": "已换成新正文" if args.apply else "可以换成新正文",
        "same": "不用改",
        "changed": "原网页变了，没改",
        "unavailable": "没打开，没改",
        "missing": "已删除",
    }
    for r in results:
        title = r.title[:40]
        if r.result == "fixed":
            print(f"  #{r.document_id} {names['fixed']}：{title}")
            for piece in r.restored:
                print(f"      + {piece}")
        elif r.result == "changed":
            similar = f"（相似度 {r.similarity}）" if r.similarity is not None else ""
            print(f"  #{r.document_id} {r.reason or names['changed']}{similar}：{title}")
        elif r.result != "same":
            print(f"  #{r.document_id} {names[r.result]}（{r.reason or ''}）：{title}")
    verb = "已写入" if args.apply else "预览（未写入）"
    print(
        f"{verb}：检查 {len(results)} 份，{names['fixed']} {by_result['fixed']} 份，"
        f"不用改 {by_result['same']} 份，原网页变了 {by_result['changed']} 份，"
        f"没打开 {by_result['unavailable']} 份，已删除 {by_result['missing']} 份"
    )
    if by_result["fixed"]:
        print(
            f"这些文件里：已核对的字段 {report.approved_fields} 份、确认过的申报条件"
            f" {report.confirmed_conditions} 份要重新核对；找回了日期、时刻的 AI 截止检查"
            f" {report.ai_checks} 份"
            + ("已清掉、下一轮重查" if args.apply else "会清掉、下一轮重查")
        )
    if args.apply and by_result["fixed"]:
        refreshed = "已重算" if report.eligibility_refreshed else "没拿到写锁，夜里全量重算会补上"
        print(f"新增待核对截止候选 {report.new_candidates} 条；能不能 AI 解读：{refreshed}")
    # 重试（--ids）的编号不是分批的进度，last_id 打成"-"，免得拿去接下一批
    last = "-" if args.ids else results[-1].document_id if results else (args.after_id or 0)
    if limit is not None and len(results) == limit:
        print(f"已到 --limit {limit} 份，后面可能还有：加 --after-id {last} 接着处理")
    if not args.apply and by_result["fixed"]:
        print(
            f"确认无误后，同一条命令加 --apply --batch {report.batch} 写入（只写这一批，这一批的"
            "文件或正文和预览时不一样就什么都不做）；写入时会再打开一次页面、按当时库里的正文再核对"
            "一次"
        )
    # 写入时换过正文的编号（回退时按这一行找）；没打开的分批时会被 --after-id 跳过，全部批次跑完后用
    # --ids 单独重试。都打在汇总行前面，最后一行总是汇总行
    if args.apply and (written := [str(r.document_id) for r in results if r.result == "fixed"]):
        print(f"refetch_redacted_written ids={','.join(written)}")
    if retry := [str(r.document_id) for r in results if r.result == "unavailable"]:
        print(f"refetch_redacted_retry ids={','.join(retry)}")
    # 只用 ASCII 的一行，贴回来乱码也能看清（容器终端粘贴中文会掉字）：各种结果的份数，fixed 里
    # 要重新核对的字段、申报条件和要清掉的 AI 截止检查份数；写入时还有新增的截止候选条数
    # （new_deadlines，和 --count 的 candidates 不是一回事）、重算了没有
    counts = {k: by_result[k] for k in names} | {
        "fields": report.approved_fields,
        "conditions": report.confirmed_conditions,
        "ai_checks": report.ai_checks,
    }
    if args.apply:
        counts |= {
            "new_deadlines": report.new_candidates,
            "eligibility": int(report.eligibility_refreshed),
        }
    print(
        f"refetch_redacted mode={'apply' if args.apply else 'preview'} checked={len(results)} "
        + " ".join(f"{k}={v}" for k, v in counts.items())
        + f" last_id={last} batch={report.batch}"
    )
    return 0


def _short_lines(lines: list[str]) -> str:
    return " | ".join(line[:30] for line in lines[:3]) + (" …" if len(lines) > 3 else "")


def _impact_text(impact) -> str:
    parts = [
        (impact.approved_fields, "已核对的支持方式 {} 条（转待重新核对）"),
        (impact.confirmed_conditions, "已确认的申报条件 {} 份（不再对外，重抽后重新确认）"),
        (impact.confirmed_reposts, "确认过的转发组成员 {} 个（组转待复核）"),
        (impact.ai_results, "用户的 AI 解读结果 {} 份（显示“通知正文已变化，请重新解读”）"),
        (impact.lost_quotes, "已核对截止的原句在新正文里没有了 {} 条（要人看）"),
        (impact.ai_checks, "按旧正文做的后台 AI 复查 {} 项（删掉，下一轮重查）"),
    ]
    return "，".join(text.format(n) for n, text in parts if n) or "没有"


def _cmd_refetch_bodies(args: argparse.Namespace) -> int:
    """一次性：重新打开原网页，按现在的规则重取正文（10/22 正文混进网页上的字）；默认只预览。"""
    from youju.crawler.body_refresh import Impact, refresh_bodies, survey

    if args.survey:
        # 只读、不联网：按来源数正文带网页字样的份数，挑要重抓的网站
        with session_factory()() as session:
            rows = survey(session)
        for row in rows:
            if not row.hits:
                continue
            s = row.source
            host = (urlsplit(s.url).hostname or "").lower()
            print(
                f"  #{s.id} {s.province} {s.dept_full_name} {s.column_name}（{host}）："
                f"抓成功 {row.ok} 份，正文带网页字样 {row.hits} 份"
            )
            print(f"refetch_bodies survey source={s.id} host={host} ok={row.ok} hits={row.hits}")
        print(
            f"共 {len(rows)} 个来源，{sum(1 for r in rows if r.hits)} 个有带网页字样的正文，"
            f"合计 {sum(r.hits for r in rows)} 份；逐个网站先预览：youju refetch-bodies --host 网站"
        )
        return 0
    if not args.host and not args.source_id:
        print("要用 --host 或 --source-id 指定网站或来源（不整库重抓）", file=sys.stderr)
        return 2
    with session_factory()() as session:
        results = refresh_bodies(
            session,
            hosts=args.host or [],
            source_ids=args.source_id or [],
            apply=args.apply,
            include_changed=args.include_changed,
            limit=args.limit,
            after_id=args.after_id,
            max_workers=args.workers,
        )
    totals = {"trimmed": Impact(), "changed": Impact()}
    for r in results:
        if r.result == "trimmed":
            print(f"  #{r.document_id} {r.title}")
            if r.head:
                print(f"      去掉开头 {len(r.head)} 行：{_short_lines(r.head)}")
            if r.tail:
                print(f"      去掉结尾 {len(r.tail)} 行：{_short_lines(r.tail)}")
        elif r.result == "changed":
            print(f"  #{r.document_id} {r.title}")
            print(f"      其他变化：原来「{r.old_start}」→ 现在「{r.new_start}」")
            if r.not_on_page:
                missing = _short_lines(r.not_on_page)
                print(f"      去掉的行原网页上找不到 {len(r.not_on_page)} 行：{missing}")
        elif r.result in ("empty", "failed"):
            print(f"  #{r.document_id} 没换（{r.reason}）：{r.title}")
        if r.result in totals:
            totals[r.result].add(r.impact)
            if any(vars(r.impact).values()):
                print(f"      受影响：{_impact_text(r.impact)}")
        if r.written:
            print("      已写入")
        elif r.reason and r.result in totals:
            print(f"      ！{r.reason}")
    by_result = Counter(r.result for r in results)
    written = sum(r.written for r in results)
    print(
        f"{'已写入' if args.apply else '预览（未写入）'}：检查 {len(results)} 份，"
        f"只去掉网页上的字 {by_result['trimmed']} 份，其他变化 {by_result['changed']} 份，"
        f"没变 {by_result['unchanged']} 份，新正文为空 {by_result['empty']} 份，"
        f"没抓成功 {by_result['failed']} 份；写入 {written} 份"
    )
    print(f"只去掉网页上的字的，写入后受影响：{_impact_text(totals['trimmed'])}")
    print(
        f"其他变化的（加 --include-changed 才换），写入后受影响：{_impact_text(totals['changed'])}"
    )
    if not args.apply and (by_result["trimmed"] or by_result["changed"]):
        print(
            "加 --apply 写入（换正文和抓取时间，后台 AI 复查下一轮重查）；"
            "其他变化的要再加 --include-changed"
        )
    last_id = results[-1].document_id if results else args.after_id or 0
    if len(results) == args.limit:
        print(f"已到 --limit {args.limit} 上限，可能还有没检查的，用 --after-id {last_id} 接着跑")
    # 容器终端里复制出来的中文可能有乱码，以这一行为准（只有英文和数字）
    total = Impact()
    for impact in totals.values():
        total.add(impact)
    print(
        f"refetch_bodies mode={'apply' if args.apply else 'preview'} checked={len(results)} "
        + " ".join(f"{k}={by_result[k]}" for k in ("trimmed", "changed", "unchanged", "empty"))
        + f" failed={by_result['failed']} written={written} last_id={last_id} "
        + " ".join(f"{k}={v}" for k, v in vars(total).items())
    )
    return 0


def _cmd_backfill_titles(args: argparse.Namespace) -> int:
    """一次性补全列表页截断的历史标题；默认只预览，加 --apply 才写入。"""
    from youju.classify import doc_kind
    from youju.crawler.detail_service import backfill_truncated_titles

    with session_factory()() as session:
        results = backfill_truncated_titles(
            session,
            apply=args.apply,
            limit=args.limit,
            source_id=args.source_id,
            since=args.since,
            after_id=args.after_id,
            max_workers=args.workers,
        )
    by_result = Counter(r.result for r in results)
    kind_changed = 0
    for r in results:
        if r.result == "filled" and r.new_title:
            before, after = doc_kind(r.old_title), doc_kind(r.new_title)
            kind_changed += before != after
            change = f"（类型 {before} → {after}）" if before != after else ""
            print(f"  #{r.document_id} {r.old_title}\n      → {r.new_title}{change}")
        elif r.result == "no_match":
            seen = "｜".join(t[:60] for t in r.page_titles[:3]) or "无"
            print(f"  #{r.document_id} 对不上，不改：{r.old_title}（页面标题：{seen}）")
        elif r.result == "unavailable":
            print(f"  #{r.document_id} 详情页不可用（{r.reason}），不改：{r.old_title}")
        elif r.result == "not_truncated":
            print(f"  #{r.document_id} 清理后不是截断标题，不改（youju reclassify 会清理）")
        else:
            print(f"  #{r.document_id} 题录已删除")
    print(
        f"{'已写入' if args.apply else '预览（未写入）'}：截断标题 {len(results)} 份，"
        f"{'已补全' if args.apply else '可补全'} {by_result['filled']} 份"
        f"（其中按标题算的类型会变 {kind_changed} 份），对不上不改 {by_result['no_match']} 份，"
        f"详情页不可用 {by_result['unavailable']} 份，"
        f"清理后不是截断标题 {by_result['not_truncated']} 份"
    )
    if len(results) == args.limit:
        last = results[-1].document_id
        print(f"已到 --limit {args.limit} 份，后面可能还有：加 --after-id {last} 接着处理")
    if not args.apply:
        print("确认无误后加 --apply 写入；写入时按库里当时的标题重新判断")
    return 0


def _cmd_extract_deadlines(args: argparse.Namespace) -> int:
    from youju.extract.service import extract_existing

    with session_factory()() as session:
        documents, added = extract_existing(session, since=args.since)
    print(f"检查 {documents} 份已抓取正文，新增 {added} 条待核对截止候选")
    return 0


def _cmd_deadline_excerpts(args: argparse.Namespace) -> int:
    """只读抽查：仅展示汇总，不输出正文或候选日期。"""
    from youju.api import v1
    from youju.classify import effective_kind
    from youju.deadline_excerpts import batch
    from youju.models import DocumentDeadline

    with session_factory()() as session:
        candidates = list(
            session.scalars(
                select(DocumentDeadline.document_id)
                .where(DocumentDeadline.status.in_(("pending", "approved")))
                .distinct()
                .order_by(DocumentDeadline.document_id.desc())
                .limit(args.sample * 10)
            )
        )
        raw = [
            doc.id
            for doc, _ in session.execute(
                v1._base().where(Document.id.in_(candidates)).order_by(Document.id.desc())
            )
            if effective_kind(doc.title, doc.kind_override) == "申报通知"
        ][: args.sample]
        approved = v1._approved(session, raw)
        views, _, reasons = batch(session, raw, approved, v1.now().date())
    counts = Counter(view.source for entries in views.values() for view in entries)
    names = {"verified": "已核对", "excerpt": "机器摘录", "unverified": "不写日期"}
    print(
        f"抽查 {len(raw)} 份通知，按截止类型计："
        + "，".join(f"{names[source]} {counts[source]}" for source in names)
    )
    print(
        "不写日期的原因："
        + "，".join(
            f"{reason} {reasons[reason]}"
            for reason in (
                "7 天内",
                "30 天以后",
                "过期",
                "冲突",
                "日期不在原句里",
                "原句不在正文里",
            )
        )
    )
    return 0


def _cmd_deadline_verify_queue(args: argparse.Namespace) -> int:
    from youju.api.v1 import now
    from youju.deadline_verify import queue

    with session_factory()() as session:
        result = queue(session, now().date(), args.days)
    output = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        args.out.write_text(output, encoding="utf-8")
    else:
        print(output, end="")
    return 0


def _cmd_deadline_verify_apply(args: argparse.Namespace) -> int:
    from youju.deadline_verify import apply_one

    items = json.loads(args.file.read_text(encoding="utf-8-sig"))
    if not isinstance(items, list):
        raise ValueError("输入必须是 JSON 数组")
    with session_factory()() as session:
        for item in items:
            outcome = apply_one(session, item, args.apply)
            if args.apply:
                session.commit()
            else:
                session.rollback()
            print(
                json.dumps(
                    {
                        "id": item.get("id") if isinstance(item, dict) else None,
                        "result": outcome,
                        "write_enabled": args.apply,
                    },
                    ensure_ascii=False,
                )
            )
    return 0


def _cmd_deadline_verify_auto(args: argparse.Namespace) -> int:
    from youju.deadline_verify import auto_switch

    if args.apply:
        # D-135：开关只认 0 和 1（round.sh 先按同一个规则判断，值是 1 才调用这一步）
        switch = auto_switch(get_settings().deadline_auto_verify)
        if switch is None:
            print(
                "截止日期自动核对的开关 YOUJU_DEADLINE_AUTO_VERIFY 只认 0 或 1，"
                "现在的值按关处理，跳过"
            )
            return 0
        if not switch:
            print("截止日期自动核对的开关没开（YOUJU_DEADLINE_AUTO_VERIFY），跳过")
            return 0
        from youju.ai import get_chat_client

        if get_chat_client() is None:
            print("没有配置 AI 密钥（YOUJU_AI_API_KEY），跳过截止日期自动核对")
            return 0
    if args.apply and not getattr(args, "in_round", False):
        # 手工跑：先拿每轮任务的锁（不等），每轮任务正在跑或在等锁就跳过。这样自动核对写库时，
        # 抽截止、AI 检查、补详情都不会同时在改候选、AI 结果和正文
        # （round.sh 里跑时它已经拿着这把锁）
        from youju.ai.pipeline import round_slot, round_wanted

        with round_slot() as free:
            if not free:
                print("每轮抓取和处理正在跑或在等锁，跳过截止日期自动核对（不和每轮任务同时写）")
                return 0
            # 拿着锁的时候 round.sh 来了（留了等锁标记）：做完手上这一条就停，让每轮任务先跑
            return _run_deadline_verify_auto(args, stop=round_wanted)
    return _run_deadline_verify_auto(args)


def _run_deadline_verify_auto(args: argparse.Namespace, stop=None) -> int:
    from collections import Counter

    from youju.api.v1 import now
    from youju.deadline_verify import auto_verify

    current = now()
    counts = Counter()
    with session_factory()() as session:
        # 每条判断时重新取当前时间（clock）：跑的过程中跨过截止时刻的不放
        for item in auto_verify(
            session, current.date(), current, write=args.apply, clock=now, stop=stop
        ):
            counts[item["result"]] += 1
            print(json.dumps(item, ensure_ascii=False))
    if stop is not None and stop():
        print("每轮抓取和处理要开始了，自动核对先停下，没做到的下一轮再核")
    passed = counts.pop("通过", 0)
    failed = "、".join(f"{reason} {n}" for reason, n in counts.most_common())
    print(
        ("截止日期自动核对" if args.apply else "截止日期自动核对（演练，没写库）")
        + f"：候选 {passed + sum(counts.values())} 条，通过 {passed} 条"
        + (f"；没通过：{failed}" if failed else "")
    )
    return 0


def _cmd_deadline_verify_sample(args: argparse.Namespace) -> int:
    from youju.deadline_verify import sample

    with session_factory()() as session:
        result = sample(session, args.days, args.rate, args.minimum, args.seed)
    output = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        args.out.write_text(output, encoding="utf-8")
    else:
        print(output, end="")
    return 0


def _cmd_deadline_verify_spotcheck(args: argparse.Namespace) -> int:
    from youju.deadline_verify import spotcheck

    items = json.loads(args.file.read_text(encoding="utf-8-sig"))
    if not isinstance(items, list):
        raise ValueError("输入必须是 JSON 数组")
    with session_factory()() as session:
        for item in items:
            result = spotcheck(session, item, args.apply)
            if args.apply:
                session.commit()
            else:
                session.rollback()
            result["write_enabled"] = args.apply
            print(json.dumps(result, ensure_ascii=False))
    return 0


def _cmd_deadline_verify_stats(args: argparse.Namespace) -> int:
    from youju.deadline_verify import stats

    with session_factory()() as session:
        result = stats(session, args.since)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        for key, label in (
            ("total", "全部"),
            ("ai_agrees", "程序和 AI 一致"),
            ("other", "不一致或 AI 没看过"),
        ):
            counts = result[key]
            accuracy = "暂无" if counts["accuracy"] is None else f"{counts['accuracy']:.1%}"
            print(
                f"{label}：确认 {counts['confirmed']}，修正 {counts['corrected']}，"
                f"看不准 {counts['unclear']}，准确率 {accuracy}"
            )
    if not args.json:
        counts = result["auto"]
        print(
            f"AI 自动通过（D-135）：现存 {counts['approved']}，其中 Codex 抽查一致 "
            f"{counts['spotchecked']}；被退回（Codex 抽查或管理台）{counts['reopened']}"
        )
    return 0


def _cmd_repost_groups(_: argparse.Namespace) -> int:
    """按转发归组规则增量更新转发组（D-055）：新组和新加入的版本都待确认，确认后才对外合并。"""
    from youju.repost import rebuild

    with session_factory()() as session:
        summary = rebuild(session)
        session.commit()
    print(
        f"转发归组：规则提出 {summary.proposals} 组；新建 {summary.created} 组，新加入 "
        f"{summary.joined} 个版本，去掉规则不再支持的 {summary.dropped} 个，转给主文件 "
        f"{summary.moved} 个；需复核 {summary.needs_review} 组，所有组等人工确认"
    )
    return 0


def _cmd_extract_fields(args: argparse.Namespace) -> int:
    from youju.ai import get_chat_client
    from youju.fields import extract_existing

    client = get_chat_client()
    usage_ok = False
    try:
        with session_factory()() as session:
            report = extract_existing(session, since=args.since, ai_client=client)
    finally:
        usage_ok = _finish_ai(client, "fields")
    print(
        f"检查 {report.documents} 份申报通知正文，新增或更新 {report.fields} 条字段候选，"
        f"正文变化 {report.changed} 份"
    )
    return 0 if usage_ok else 1


def _cmd_ai_recheck_deadlines(args: argparse.Namespace) -> int:
    """旧版本的 AI 截止检查重跑一遍（D-099 期 0）。
    不加 --apply 只清点、估费用，不调模型、不改数据。"""
    from youju.ai import get_chat_client
    from youju.ai.deadlines import RESULT_VERSION
    from youju.ai.pipeline import (
        old_deadline_checks,
        rerun_old_deadlines,
        round_running,
        round_slot,
        round_wanted,
    )
    from youju.ai.usage import cost_yuan

    now = datetime.now(UTC)
    with session_factory()() as session:
        # （上次用的模型, 输入 tokens, 输出 tokens），新的排前面
        checks = [
            (check.model, check.prompt_tokens, check.completion_tokens)
            for _, _, check in old_deadline_checks(session, now, args.days)
        ]
        session.rollback()

    # 这次要用的后台模型（和 get_chat_client 同一个取法，不用密钥）：按它的列表价估，
    # 没列价的按上次的模型估
    settings = get_settings()
    configured = getattr(settings, "ai_background_model", "") or getattr(settings, "ai_model", "")

    def estimate(rows) -> tuple[float, bool]:
        """按这些文件上次截止检查的用量估（参考、上限）：价钱按这次配置的模型，没列价的按上次用的模型；
        都没列价时第二项为假。"""
        total, priced = 0.0, True
        for model, prompt_tokens, completion_tokens in rows:
            cost = cost_yuan(configured, prompt_tokens, completion_tokens)
            if cost is None:
                cost = cost_yuan(model, prompt_tokens, completion_tokens)
            if cost is None:
                priced = False
            else:
                total += cost
        return total, priced

    batch = checks[: args.limit]
    everything, priced_all = estimate(checks)
    this_run, priced_run = estimate(batch)
    print(
        f"近 {args.days} 天发布、截止检查是旧版本（低于第 {RESULT_VERSION} 版）的主文件 "
        f"{len(checks)} 份；这次最多重跑 {len(batch)} 份"
    )
    models = Counter(model for model, _, _ in checks)
    print(f"  上次用的模型：{dict(models)}")
    print(
        f"  按上次用量、这次配置的模型（{configured or '未配置'}）的列表价估"
        f"（参考，上限，命中缓存、空闲时段更便宜）：这次约 {this_run:.2f} 元，"
        f"全部约 {everything:.2f} 元"
        + ("" if priced_all and priced_run else "；有没列价的模型，没算进去")
    )
    if not args.apply:
        print("只清点，没调模型、没改数据。重跑会覆盖这些旧的 AI 截止检查结果，同意后再加 --apply")
        return 0
    if settings.role == "api":
        # 定时任务在 admin 那边，在 api 容器里看不到它那一轮的锁
        print("这个命令要在 admin 容器里跑，不能在 api 容器里跑")
        return 1
    if round_running() or round_wanted():
        print("定时任务这一轮正在跑，等它跑完再重跑（06:30、20:30 开始，一般半小时内）")
        return 1
    client = get_chat_client()
    if client is None:
        print("没有配置 AI 密钥（YOUJU_AI_API_KEY），不能重跑")
        return 1
    usage_ok = False
    try:
        with session_factory()() as session:
            report = rerun_old_deadlines(
                session,
                client,
                days=args.days,
                limit=args.limit,
                now=now,
                slot=round_slot,
                # 写库那一段每条语句等行锁最多 10 秒、整段最多 60 秒：拿着锁的时间有上限，
                # 定时任务那一轮等得起（它最多等 5 分钟）
                lock_wait=10,
                write_limit=60,
            )
    finally:
        usage_ok = _finish_ai(client, "recheck")
    print(f"重跑 {report.documents} 份文件的 AI 截止检查（模型 {client.model}）")
    print(
        f"  写进去 {report.written} 份（出错 {report.errors} 份、"
        f"正文变了没记 {report.body_changed} 份不算，下次再跑）"
    )
    if report.round_busy:
        print("  中途碰上定时任务那一轮，先停下；做完的已保存，等这一轮跑完再跑一次接着做")
    if report.write_timeout:
        print(
            "  写库那一段超过 60 秒，先停下：这一份可能写进去了，也可能没有（写进去的已是新版本、"
            "下次不再跑；没写进去的下次接着跑）；稍后再跑一次接着做"
        )
    print(
        f"  截止候选：AI 一致 {report.deadlines_agree} 条，只有规则找到 "
        f"{report.deadlines_rule_only} 条，AI 新找到 {report.deadlines_ai_only} 条（都要人工核对）"
    )
    print(
        f"  出错 {report.errors} 份（保留旧结果，下次再跑）；用量：输入 {report.prompt_tokens}、"
        f"输出 {report.completion_tokens} tokens"
    )
    if report.body_changed:
        print(f"  检查期间正文被换掉、这次没记的 {report.body_changed} 份（下次重跑）")
    if report.stopped_early:
        print("连续多份文件调用 AI 出错，提前停止（可能是服务不可用或额度用完）")
        return 1
    return 0 if usage_ok else 1


def _cmd_ai_check(args: argparse.Namespace) -> int:
    from youju.ai import get_chat_client
    from youju.ai.pipeline import run_ai_checks

    client = get_chat_client()
    if client is None:
        print("没有配置 AI 密钥（YOUJU_AI_API_KEY），跳过 AI 检查，照常用规则")
        return 0
    usage_ok = False
    try:
        with session_factory()() as session:
            report = run_ai_checks(session, client, limit=args.limit, due_first=args.due_first)
    finally:
        usage_ok = _finish_ai(client, "check")
    print(f"AI 检查 {report.documents} 份文件（模型 {client.model}）")
    if args.due_first is not None:
        print(
            f"  其中先补跑 {report.due_soon_documents} 份："
            f"有 {args.due_first} 天内截止的待核对候选、AI 还没抽过截止"
        )
    print(
        f"  截止候选：AI 一致 {report.deadlines_agree} 条，只有规则找到 "
        f"{report.deadlines_rule_only} 条，AI 新找到 {report.deadlines_ai_only} 条（都要人工核对）"
    )
    print(f"  类型：和规则一致 {report.kind_agree} 份，不一致 {len(report.kind_disagree)} 份")
    print(
        f"  出错 {report.errors} 份；用量：输入 {report.prompt_tokens}、"
        f"输出 {report.completion_tokens} tokens"
    )
    for doc_id, title, rule, ai_kind in report.kind_disagree[:20]:
        print(f"  类型不一致 #{doc_id} 规则={rule} AI={ai_kind}：{title[:60]}")
    if report.body_changed:
        print(f"  检查期间正文被换掉、这次没记的 {report.body_changed} 份（下一轮按新正文重查）")
    if report.stopped_early:
        print("连续多份文件调用 AI 出错，本轮提前停止（可能是服务不可用或额度用完）")
        return 1
    return 0 if usage_ok else 1


def _cmd_extract_conditions(args: argparse.Namespace) -> int:
    from youju.ai import get_chat_client
    from youju.conditions import run_extraction

    # 一份清单输出较长（每条带原文原句），单次请求多等一会儿
    client = get_chat_client(timeout=90.0)
    if client is None:
        print("没有配置 AI 密钥（YOUJU_AI_API_KEY），跳过申报条件抽取")
        return 0
    usage_ok = False
    try:
        with session_factory()() as session:
            report = run_extraction(session, client, limit=args.limit, due_days=args.due_days)
    finally:
        usage_ok = _finish_ai(client, "conditions")
    print(
        f"申报条件：抽取 {report.documents} 份申报通知（模型 {client.model}），"
        f"其中 {args.due_days} 天内截止的 {report.due_soon} 份排在前面"
    )
    print(
        f"  送核对 {report.lists} 份、{report.items} 条（都要人工核对、整份确认后才对外）；"
        f"没有条目的 {report.empty} 份"
    )
    reasons = "、".join(f"{k} {v}" for k, v in sorted(report.dropped_reasons.items()))
    print(f"  没通过原文核对、已丢弃 {report.dropped} 条{f'（{reasons}）' if reasons else ''}")
    if report.revived:
        print(f"  正文改回以前那一版、恢复旧清单 {report.revived} 份（明细见日志）")
    print(
        f"  出错 {report.errors} 份；用量：输入 {report.prompt_tokens}、"
        f"输出 {report.completion_tokens} tokens"
    )
    if report.stopped_early:
        print("连续多份文件调用 AI 出错，本轮提前停止（可能是服务不可用或额度用完）")
        return 1
    return 0 if usage_ok else 1


def _cmd_audit_deadlines(args: argparse.Namespace) -> int:
    from youju.ai import get_chat_client
    from youju.ai.audit import alert_text, run_audit
    from youju.alerts import send_alert

    client = get_chat_client()
    usage_ok = False
    try:
        with session_factory()() as session:
            report = run_audit(session, client, sample=args.sample)
    finally:
        usage_ok = _finish_ai(client, "audit")
    ai_part = (
        f"AI 抽查 {report.checked_by_ai} 份文件"
        if client is not None
        else "没配 AI 密钥，只做规则回查"
    )
    print(f"质检：规则回查 {report.checked_by_rules} 条已发布的截止，{ai_part}")
    print(
        f"  新发现存疑 {len(report.flagged)} 条；"
        f"AI 说有误但对不上原文、没采信 {report.unverified} 条；AI 出错 {report.errors} 份；"
        f"用量：输入 {report.prompt_tokens}、输出 {report.completion_tokens} tokens"
    )
    for deadline_id, title, note in report.flagged[:20]:
        print(f"  #{deadline_id} {title[:40]}：{note}")
    if report.stopped_early:
        print("连续多份文件调用 AI 出错，AI 抽查提前停止（规则回查已做完）")
    # 存疑和 AI 出错合成一条提醒；规则回查照常做完，所以不按任务失败退出（用量没记上除外）
    text = alert_text(report)
    if text:
        send_alert(text)
    return 0 if usage_ok else 1


def _cmd_daily_report(args: argparse.Namespace) -> int:
    from youju.ai import get_chat_client
    from youju.alerts import send_alert
    from youju.digest import (
        build_digest,
        digest_text,
        pick_for_review,
        readability_text,
        reopened_messages,
    )

    client = get_chat_client()
    usage_ok = False
    now = datetime.now(UTC)  # 日报和 AI 建议用同一个时间，跨午夜也按同一天算
    try:
        with session_factory()() as session:
            digest = build_digest(session, now=now)
            # 配了 AI 时请它从待核对的通知里挑几份建议先核对；没配或出错时日报照发
            picks = pick_for_review(session, client, now=now) if client is not None else []
    finally:
        usage_ok = _finish_ai(client, "report")
    text = digest_text(digest, picks)
    try:
        _, sync_line = _sync_contact(get_settings())
    except Exception:  # noqa: BLE001 - 查不到同步情况不能耽误日报
        sync_line = "同步：查不到本机最近一次来同步的时间"
    if sync_line:
        head, _, rest = text.partition("\n")
        text = f"{head}\n{sync_line}" + (f"\n{rest}" if rest else "")
    # 能读情况（D-097 ④）放不进同一条（群机器人一条有字节上限），紧接着另发一条；统计出错时不发
    # （主日报里已写"取不到"）
    extra = readability_text(digest)
    # 质检退回待人看的完整编号（D-135）：正文里列不下时另发一条或几条
    reopened = reopened_messages(digest)
    print(text)
    if extra:
        print(extra)
    for message in reopened:
        print(message)
    if args.dry_run:
        return 0 if usage_ok else 1
    sent = send_alert(text)
    if sent is None:
        print("未配置告警，日报未发送")
    elif sent is True and extra:
        sent = send_alert(extra)
    for message in reopened:
        if sent is True:
            sent = send_alert(message)
    return 0 if usage_ok and sent is True else 1


def _cmd_reclassify(_: argparse.Namespace) -> int:
    """按当前的标题规则重算每份文件的类型（rule_kind）、项目类别（rule_category）和筛选标签
    （rule_supports、rule_industries），并去掉标题里从列表页带进来的装饰符号、提示文字和末尾的发布日期
    （crawler/titles.py），
    只写有变化的。规则改了之后要跑一次；admin 服务每次启动时在迁移之后自动跑。"""
    if getattr(get_settings(), "public_replica", False):
        # 2.0 自建服务器：公开数据由本机算好推过来，这里不改（本机启动时会重算）
        print("这台服务器的公开数据由本机同步过来，不在这里重算类型")
        return 0
    from collections import defaultdict

    from sqlalchemy import update

    from youju.categories import doc_category
    from youju.classify import doc_kind
    from youju.crawler.titles import clean_title, without_publish_date
    from youju.title_tags import INDUSTRY_RULES, SUPPORT_RULES

    with session_factory()() as session:
        rows = session.execute(
            select(
                Document.id,
                Document.title,
                Document.publish_date,
                Document.rule_kind,
                Document.rule_category,
                Document.rule_supports,
                Document.rule_industries,
            )
        ).all()
        changed: dict[tuple[str, str, str, str], list[int]] = defaultdict(list)
        cleaned_titles: dict[int, str] = {}
        for doc_id, title, published, *stored in rows:
            cleaned = without_publish_date(clean_title(title), published)
            if cleaned != title:
                cleaned_titles[doc_id] = cleaned
            new = (
                doc_kind(cleaned),
                doc_category(cleaned),
                SUPPORT_RULES.stored(cleaned),
                INDUSTRY_RULES.stored(cleaned),
            )
            if new != tuple(stored):
                changed[new].append(doc_id)
        for (kind, category, supports, industries), ids in changed.items():
            for start in range(0, len(ids), 1000):
                session.execute(
                    update(Document)
                    .where(Document.id.in_(ids[start : start + 1000]))
                    .values(
                        rule_kind=kind,
                        rule_category=category,
                        rule_supports=supports,
                        rule_industries=industries,
                    )
                )
        # 标题清理与标签批量重算分开，避免每种标题都单发一次标签 UPDATE。
        for doc_id, title in cleaned_titles.items():
            session.execute(update(Document).where(Document.id == doc_id).values(title=title))
        updated_ids = set(cleaned_titles) | {i for ids in changed.values() for i in ids}
        session.commit()
    print(
        f"按当前规则重算文件类型、项目类别和筛选标签：共 {len(rows)} 份，更新 {len(updated_ids)} 份"
    )
    return 0


def _cmd_backup(args: argparse.Namespace) -> int:
    from youju.backup import (
        KEEP_30_DAYS,
        KEEP_30_DAYS_SERVER,
        SCOPE_USER,
        BackupError,
        backup_scope,
        dump,
        keep_policy,
        run_backup,
    )
    from youju.db import create_mysql_engine

    settings = get_settings()
    # 2.0 服务器只备用户数据，本机留最近 3 天加 4 个周日（D-129 ⑥）；云托管和以前一样
    scope, keep = backup_scope(settings), keep_policy(settings)
    what = "（只备用户数据）" if scope == SCOPE_USER else ""
    engine = create_mysql_engine(settings.database_url)
    try:
        if args.output:
            with args.output.open("wb") as out:
                counts = dump(engine, out, scope=scope)
            size = args.output.stat().st_size
            print(f"已导出到 {args.output}（{size} 字节）{what}：共 {sum(counts.values())} 条记录")
            return 0
        env = settings.cloud_env
        if not env:
            print("没有设置 YOUJU_CLOUD_ENV（云托管环境 ID），无法上传备份")
            return 1
        report = run_backup(engine, env, scope=scope, keep=keep)
    except BackupError as exc:
        print(f"备份失败：{exc}")
        return 1
    finally:
        engine.dispose()
    # 云托管的这一行和以前一字不差
    thirty = keep in (KEEP_30_DAYS, KEEP_30_DAYS_SERVER)
    old = "份 30 天前的备份" if thirty else "份旧备份（留最近 3 天和最近 4 个周日的）"
    total = sum(report.counts.values())
    print(
        f"已备份{what} {total} 条记录（{report.bytes} 字节）到 {report.path}；"
        f"删掉 {report.pruned} {old}"
    )
    return 0


# 迁移写进去的种子行（恢复会从备份里带回来）
_SEED_TABLES = frozenset({"signing_keys"})


def _clear_seed_rows(engine, scope: str = "all") -> None:
    """--fresh：刚迁移好的库里只有迁移写的种子行（signing_keys）时，先删掉它们再恢复。
    别的表只要有一行数据就不删、报错（防止把有数据的库当成空库）。只备用户数据的备份（scope=user）
    只看用户数据各表，截止日期表只看服务器自己的行（公开数据已经从本机推过来了）。"""
    from sqlalchemy import delete, func, select

    from youju.backup import BackupError, backed_up_tables, own_rows

    tables = backed_up_tables(scope)

    def rows(t):
        where = own_rows(t, scope)
        stmt = select(func.count()).select_from(t)
        return conn.scalar(stmt if where is None else stmt.where(where))

    with engine.begin() as conn:
        busy = [t.name for t in tables if t.name not in _SEED_TABLES and rows(t)]
        if busy:
            raise BackupError(f"目标库不是刚迁移好的空库（{', '.join(busy[:5])} 有数据），没有动它")
        for t in tables:
            if t.name in _SEED_TABLES:
                conn.execute(delete(t))


def _cmd_restore(args: argparse.Namespace) -> int:
    import gzip
    import json

    from youju.backup import SCOPE_USER, BackupError, restore, scope_of
    from youju.db import create_mysql_engine

    engine = create_mysql_engine(get_settings().database_url)
    report: dict = {}
    try:
        try:
            with gzip.open(args.file, "rb") as src:
                header = json.loads(src.readline() or b"null")
            scope = scope_of(header) if isinstance(header, dict) else "all"
        except (OSError, ValueError, EOFError):
            scope = "all"  # 读不出来的交给 restore 报"损坏或不完整"
        if getattr(args, "fresh", False):
            _clear_seed_rows(engine, scope)
        with args.file.open("rb") as src:
            counts = restore(engine, src, report=report)
    except BackupError as exc:
        print(f"恢复失败：{exc}")
        return 1
    finally:
        engine.dispose()
    settled = report.get("settled") or {}
    if report.get("scope") == SCOPE_USER:
        print("这份只备了用户数据；公开数据用的是本机推过来的。")
    if settled:
        print("指着的公开记录在本机那边已经删了的，照外键规则处理了（和线上本来会发生的一样）：")
        for key, (action, n) in settled.items():
            how = "这几行不要了" if action == "CASCADE" else "这一项置空"
            print(f"  {key}: {n} 行，{how}")
        print(f"已恢复 {sum(counts.values())} 条记录；没调整过的表，条数、外键和内容都和备份一致：")
    else:
        print(f"已恢复 {sum(counts.values())} 条记录，各表条数、外键和内容都和备份一致：")
    for name, count in counts.items():
        print(f"  {name}: {count}")
    return 0


def _cmd_public_snapshot(args: argparse.Namespace) -> int:
    from youju import public_snapshot
    from youju.backup import BackupError
    from youju.db import create_mysql_engine

    engine = create_mysql_engine(get_settings().database_url)
    try:
        if args.output:
            with args.output.open("wb") as out:
                counts = public_snapshot.dump(engine, out)
            size = args.output.stat().st_size
            total = sum(counts.values())
            print(f"已导出公开内容到 {args.output}（{size} 字节）：共 {total} 条记录")
            return 0
        env = get_settings().cloud_env
        if not env:
            print("没有设置 YOUJU_CLOUD_ENV（云托管环境 ID），无法上传公开快照")
            return 1
        report = public_snapshot.run(engine, env)
    except BackupError as exc:
        print(f"公开快照失败：{exc}")
        return 1
    finally:
        engine.dispose()
    print(
        f"已导出公开内容 {sum(report.counts.values())} 条记录（{report.bytes} 字节）到 "
        f"{report.path}；删掉 {report.pruned} 份 7 天前的"
    )
    return 0


def _cmd_restore_public(args: argparse.Namespace) -> int:
    from youju import public_snapshot
    from youju.backup import BackupError
    from youju.db import create_mysql_engine

    engine = create_mysql_engine(get_settings().database_url)
    try:
        with args.file.open("rb") as src:
            header = public_snapshot.read_header(src)
        with args.file.open("rb") as src:
            counts = public_snapshot.restore(engine, src)
    except (BackupError, OSError) as exc:
        print(f"导入失败：{exc}")
        return 1
    finally:
        engine.dispose()
    print(f"已导入：{public_snapshot.describe(header)}；各表条数、外键和内容都和快照一致")
    for name, count in counts.items():
        print(f"  {name}: {count}")
    return 0


def _cmd_backup_verify(args: argparse.Namespace) -> int:
    from youju import storage
    from youju.backup import BackupError, download_latest, verify
    from youju.db import create_mysql_engine

    settings = get_settings()
    if not args.file and not settings.cloud_env:
        print("没有设置 YOUJU_CLOUD_ENV（云托管环境 ID），无法下载备份")
        return 1
    engine = create_mysql_engine(settings.database_url)
    try:
        if args.file:
            with args.file.open("rb") as src:
                counts = verify(engine, src)
            path = str(args.file)
        else:
            with tempfile.TemporaryDirectory() as tmp, storage.http_client() as client:
                local = Path(tmp) / "backup.jsonl.gz"
                path = download_latest(client, settings.cloud_env, local)
                with local.open("rb") as src:
                    counts = verify(engine, src)
    except (BackupError, OSError) as exc:
        print(f"备份校验失败：{exc}")
        return 1
    finally:
        engine.dispose()
    print(f"备份校验通过：{path}，共 {sum(counts.values())} 条记录")
    for name, count in counts.items():
        print(f"  {name}: {count}")
    return 0


def _cmd_restore_drill(args: argparse.Namespace) -> int:
    from youju.restore_drill import run

    settings = get_settings()
    return run(settings.database_url, settings.cloud_env, args.file)


def _hhmm(value: str) -> str:
    """命令行参数：HH:MM（北京时间）。"""
    try:
        hour, minute = (int(part) for part in value.split(":"))
    except ValueError:
        raise argparse.ArgumentTypeError("要写成 HH:MM，比如 06:10") from None
    if not (0 <= hour < 24 and 0 <= minute < 60):
        raise argparse.ArgumentTypeError("要写成 HH:MM，比如 06:10")
    return f"{hour:02d}:{minute:02d}"


def _cmd_check_links(args: argparse.Namespace) -> int:
    from youju.link_check import BEIJING, check_links

    until = None
    if args.until:
        hour, minute = (int(part) for part in args.until.split(":"))
        today = datetime.now(BEIJING)
        until = today.replace(hour=hour, minute=minute, second=0, microsecond=0)
    with session_factory()() as session:
        counts = check_links(session, limit=args.limit, until=until)
    print(
        f"检查原网页 {counts['checked']} 份：能打开 {counts['ok']}，"
        f"第一次像是撤下了待确认 {counts['suspect']}，确认失效 {counts['gone']}"
        f"（其中网站回 200 的撤稿页、404 页 {counts['withdrawn_page']} 次），"
        f"暂时判断不了 {counts['unknown']}；该查还没轮到 {counts['left']} 份，"
        f"第一次像是撤下了、3 天还没确认的 {counts['stale_suspect']} 份"
    )
    return 0


def _cmd_archive_logs(args: argparse.Namespace) -> int:
    from youju.access_log import run_archive
    from youju.backup import BackupError
    from youju.db import create_mysql_engine

    env = get_settings().cloud_env
    if not args.output and not env:
        print("没有设置 YOUJU_CLOUD_ENV（云托管环境 ID），无法上传访问日志归档")
        return 1
    engine = create_mysql_engine(get_settings().database_url)
    try:
        report = run_archive(engine, env, output=args.output)
    except BackupError as exc:
        print(f"访问日志归档失败：{exc}")
        return 1
    finally:
        engine.dispose()
    days = "，".join(f"{day:%m-%d} {rows} 条" for day, rows in report.days.items())
    print(
        f"访问日志归档：{days or '没有要归档的'}（共 {report.bytes} 字节）；"
        f"删掉超过 190 天的暂存 {report.expired} 条、过期归档 {report.pruned} 份"
    )
    return 0


def _cmd_log_uid(args: argparse.Namespace) -> int:
    from youju.access_log import log_uid

    print(log_uid(args.openid))
    return 0


def _cmd_safety_probe(args: argparse.Namespace) -> int:
    """开放前量一量微信内容安全会不会误拦政府原文（门槛第 4 道）。只读，不写数据库。

    送检的是 AI 真正会显示的原句：先取最近做完的 AI 结果里的原句；不够数，再从最近收录、能做解读
    的通知里取像申报要点的段落（对象、条件、材料、时间、支持、方式）补上。交微信检查时带 --openid
    （这个人两小时内要访问过小程序），只打印各种结果的份数和没通过的编号，不打印文字。每份占一次
    当天的调用次数（没上架前每天 100 次，纠错也占），所以默认只查 30 份。
    只能在云托管 admin 容器里跑。"""
    import re

    from sqlalchemy import select
    from sqlalchemy.orm import defer

    from youju import wx_security
    from youju.ai import content, interpret, result_safety
    from youju.ai.skills import AI_KINDS, get_skill
    from youju.models import AdvisorTask

    if not wx_security.in_cloud(get_settings()):
        print("只能在云托管里跑：本机不调微信接口")
        return 1
    points = re.compile(r"申报|对象|条件|材料|截止|时间|支持|补助|奖励|方式|系统|报送")
    samples: list[tuple[str, str]] = []
    with session_factory()() as session:
        tasks = session.scalars(
            select(AdvisorTask)
            .options(defer(AdvisorTask.snapshot), defer(AdvisorTask.input_json))
            .where(
                AdvisorTask.kind.in_(AI_KINDS),
                AdvisorTask.status == "done",
                AdvisorTask.result_json.is_not(None),
            )
            .order_by(AdvisorTask.finished_at.desc(), AdvisorTask.id.desc())
            .limit(args.notices)
        ).all()
        for task in tasks:
            text = result_safety.result_text(task.result_json, get_skill(task.kind).result_field)
            if text.strip():
                samples.append((f"任务 {task.id}", text[: wx_security.LIMIT]))
        candidates = session.scalars(
            select(Document.id)
            .where(Document.taken_down_at.is_(None))
            .order_by(Document.first_seen_at.desc(), Document.id.desc())
            .limit(args.notices * 5)
        ).all()
        for doc_id in candidates:
            if len(samples) >= args.notices:
                break
            try:
                content.check(session, doc_id)
                loaded = content.load(session, doc_id)
            except interpret.InterpretRefusal:
                continue
            picked = [p["text"] for p in loaded.paragraphs() if points.search(p["text"])]
            text = "\n".join(picked)[: wx_security.LIMIT]
            if text.strip():
                samples.append((f"通知 {doc_id}", text))
    counts: dict[str, int] = {}
    blocked: list[str] = []
    errors = 0
    for label, text in samples[: args.notices]:
        try:
            verdict = wx_security.check_text(args.openid, text)
        except wx_security.CheckDown as exc:
            errors += 1
            print(f"{label}：检测出错（errcode {exc.errcode}）")
            if exc.errcode in (45009, 61010):
                break  # 次数用完、openid 两小时内没访问过：后面的也查不了
            continue
        key = f"{verdict.suggest}" + (f"（label {verdict.label}）" if verdict.label else "")
        counts[key] = counts.get(key, 0) + 1
        if not verdict.passed:
            blocked.append(f"{label}（{key}）")
    checked = sum(counts.values())
    summary = "、".join(f"{key} {n} 份" for key, n in sorted(counts.items())) or "没有查成的"
    print(f"查了 {checked} 份：{summary}；出错 {errors} 次")
    if blocked:
        print("没通过的：" + "，".join(blocked))
    return 0


def _cmd_triage_feedback(args: argparse.Namespace) -> int:
    from youju.ai import get_chat_client
    from youju.ai.triage import triage_feedback

    client = get_chat_client()
    usage_ok = False
    try:
        with session_factory()() as session:
            report = triage_feedback(session, client, limit=args.limit)
    finally:
        usage_ok = _finish_ai(client, "triage")
    print(
        f"纠错分诊 {report.triaged} 条，新标存疑 {report.flagged} 条"
        + ("" if client is not None else "（没配 AI 密钥，只做规则回查）")
        + f"；AI 出错 {report.errors} 次"
    )
    if report.stopped_early:
        print("连续多条调用 AI 出错，本轮提前停止，下一轮再试")
        return 1
    return 0 if usage_ok else 1


def _cmd_try_source(args: argparse.Namespace) -> int:
    from youju.ai import get_chat_client
    from youju.sources.onboard import trial, trial_fetcher

    client = get_chat_client()
    usage_ok = False
    try:
        with trial_fetcher() as fetcher:
            result = trial(args.url, fetcher, client, want_ai_rule=args.ai_rule)
    finally:
        usage_ok = _finish_ai(client, "onboard")
    print(f"抓取：{result.status}（{result.final_url}）{result.error or ''}")
    if result.status != "ok":
        return 1
    print(f"通用规则识别出 {len(result.generic)} 条：")
    for item in result.generic[:5]:
        print(f"  {item.publish_date} {item.title[:60]}")
    if result.ai_config:
        print(f"AI 写的规则 {result.ai_config} 识别出 {len(result.ai_items)} 条：")
        for item in result.ai_items[:5]:
            print(f"  {item.publish_date} {item.title[:60]}")
    elif result.ai_note:
        print(f"AI 写的规则没采用：{result.ai_note}")
    p = result.proposal
    print(
        f"登记建议：层级 {p.level or '？'}，省份 {p.province or '？'}，部门 {p.dept or '？'}，"
        f"部门全称 {p.dept_full_name or '？'}，栏目 {p.column_name or '？'}"
    )
    print('只是试跑，没有写数据库；到后台"来源接入"页确认后才接入')
    return 0 if usage_ok else 1


def _cmd_source_list_api(args: argparse.Namespace) -> int:
    """给已有来源配上（或去掉）列表接口：线上来源以库里为准（D-025），改库里的抓取配置。
    先按新配置请求一次接口（遵守 robots、限速），试跑结果过了 crawler/list_api.py 的复核和
    trial_problem 的检查、并且加了 --apply 才写入；写入时锁住这一行，试跑期间来源被改过就不写。
    最后一行是不含中文的结果摘要，方便在容器里核对。"""
    from youju.crawler.list_api import trial_api, trial_problem, valid_api_config
    from youju.sources.onboard import MIN_ITEMS, trial_fetcher

    def result(items: int, dated: int, written: bool) -> None:
        print(
            f"result: source={args.source_id} items={items} dated={dated} "
            f"written={'yes' if written else 'no'}"
        )

    with session_factory()() as session:
        source = session.get(Source, args.source_id)
        if source is None:
            print(f"没有编号为 {args.source_id} 的来源")
            return 1
        print(f"来源 #{source.id} {source.province} {source.dept_full_name} {source.column_name}")
        print(f"栏目页：{source.url}")
        before = dict(source.parser_config or {})
        print("现在的抓取配置：" + json.dumps(before, ensure_ascii=False))
        if args.clear:
            # 只去掉列表接口；没配接口的来源可能有人工写的抓取规则，这个命令不动它
            if "search_api" not in before:
                print("这个来源没有配列表接口（search_api），不用去掉")
                return 2
            config: dict[str, str] = {}
        else:
            checked = valid_api_config({"search_api": args.kind, "channel_id": args.channel})
            if checked is None:
                print("栏目编号只能是字母和数字（栏目页脚本里 var channelId = '…' 的值）")
                return 2
            config = checked
        print("改成：" + json.dumps(config, ensure_ascii=False))
        page_url, column_name = source.url, source.column_name
        session.commit()  # 试跑要访问网络，期间不占着数据库事务
        items = dated = 0
        if config:
            with trial_fetcher() as fetcher:
                trial = trial_api(page_url, config, fetcher)
            items, dated = len(trial.items), sum(1 for i in trial.items if i.publish_date)
            print(
                f"试跑接口：{trial.status}{f'（{trial.error}）' if trial.error else ''}，"
                f"识别出 {items} 条，带日期 {dated} 条；接口返回的栏目名："
                + ("、".join(trial.channel_names) or "无")
            )
            for item in trial.items[:5]:
                print(f"  {item.publish_date} {item.title[:50]}  {item.url}")
            problem = trial_problem(trial, column_name, MIN_ITEMS)
            if problem:
                print(f"{problem}；没有写入配置")
                result(items, dated, False)
                return 1
        if not args.apply:
            print("没有写数据库；核对无误后加 --apply 写入")
            result(items, dated, False)
            return 0
        locked = session.scalars(
            select(Source)
            .where(Source.id == args.source_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).one_or_none()
        if locked is None or (locked.url, locked.column_name, locked.parser_config or {}) != (
            page_url,
            column_name,
            before,
        ):
            session.rollback()
            print("试跑期间来源被改过或删除了，没有写入；请重新试跑")
            result(items, dated, False)
            return 1
        locked.parser_config = config
        session.commit()
    print("已写入：下一轮定时抓取起按新配置检查")
    result(items, dated, True)
    return 0


def _cmd_parse_lists(args: argparse.Namespace) -> int:
    from youju.ai import get_chat_client
    from youju.lists.service import parse_lists

    # 配了 AI 时，规则找不到名称列的表格请 AI 认列；没配就只用规则
    client = get_chat_client()
    usage_ok = False
    try:
        with session_factory()() as session:
            report = parse_lists(session, since=args.since, ai_client=client)
    finally:
        usage_ok = _finish_ai(client, "lists")
    print(
        f"名单文件 {report.documents}，成功解析 {report.parsed_documents}，"
        f"企业/机构条目 {report.names}，本次下载附件 {report.attachments_fetched}/200，"
        f"待下次处理附件 {report.attachments_deferred}"
    )
    if report.ai_tables_tried:
        print(
            f"规则找不到名称列、请 AI 认列的表格 {report.ai_tables_tried} 张，"
            f"AI 认出并抽到机构名称的 {report.ai_tables_found} 张"
        )
    if report.rereads or report.rereads_pending:
        print(
            f"按现在的规则重读以前没读出的名单来源 {report.rereads} 个，"
            f"留到下一轮 {report.rereads_pending} 个"
        )
    print("各类别条目数：" + ("，".join(f"{k} {v}" for k, v in report.categories.items()) or "无"))
    print("失败原因分布：" + ("，".join(f"{k} {v}" for k, v in report.failures.items()) or "无"))
    print("抽样（最多10条）：")
    for sample in report.samples:
        print(f"  {sample.title}｜{sample.name}｜{sample.status}｜{sample.url}")
    return 0 if usage_ok else 1


def _cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    uvicorn.run("youju.api.app:app", host=args.host, port=args.port)
    return 0


def _cmd_compare_lists(args: argparse.Namespace) -> int:
    from youju.compare import compare_lists, export_compare_excel, read_customer_file

    try:
        values = read_customer_file(args.file)
        with session_factory()() as session:
            report = compare_lists(session, values)
        rows = export_compare_excel(report, args.output)
    except ValueError as exc:
        print(f"名单比对失败：{exc}")
        return 1
    print(f"名单比对完成：客户 {len(report.rows)} 行，明细 {rows} 行，已写入 {args.output}")
    if report.removed:
        print("已去掉：" + "、".join(f"{r.reason} {r.value}" for r in report.removed[:10]))
    return 0


def _cmd_quality_sample(args: argparse.Namespace) -> int:
    from youju.quality import sample_csv

    with session_factory()() as session:
        data, rows = sample_csv(session, args.kind, n=args.n, seed=args.seed)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_bytes(data)
    label = "通知" if args.kind == "notices" else "名单比对"
    print(f"抽检表（{label}）已写入 {args.out}：{rows} 行（n={args.n}，seed={args.seed}）")
    return 0


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("至少 1")
    return number


def _non_negative(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("不能小于 0")
    return number


def _cmd_track_clients(args: argparse.Namespace) -> int:
    from youju.track import export_track_excel, read_customer_profiles, track_clients

    try:
        profiles = read_customer_profiles(args.file)
        with session_factory()() as session:
            report = track_clients(session, profiles)
        rows = export_track_excel(report, args.output)
    except ValueError as exc:
        print(f"客户跟进表失败：{exc}")
        return 1
    invalid = sum(client.profile.invalid_province for client in report.clients)
    print(f"客户跟进表完成：客户 {len(report.clients)} 行，明细 {rows} 行，已写入 {args.output}")
    if invalid:
        print(f"省份不支持、未查询：{invalid} 行")
    return 0


def _cmd_notify(_: argparse.Namespace) -> int:
    from youju.notify import run_notify

    with session_factory()() as session:
        counts = run_notify(session)
    print("提醒任务：" + "，".join(f"{name} {count}" for name, count in counts.items()))
    return 0


def _cmd_cleanup(_: argparse.Namespace) -> int:
    from youju.notify import run_cleanup

    with session_factory()() as session:
        counts = run_cleanup(session)
    print("按保存期限清理：" + "，".join(f"{name} {count} 条" for name, count in counts.items()))
    return 0


def _cmd_list_evidence(args: argparse.Namespace) -> int:
    """查名单站内闭环（D-088）：读名单附件、找到每条条目在原文里的那一行，只存命中行。

    不加 --apply 只看：一共多少份名单附件、这一轮该读多少份、各状态多少份，不下载。
    原网站下载不了、读不出来的记在表里按时重试，不算任务失败。"""
    from youju.lists import evidence

    with session_factory()() as session:
        if not args.apply:
            info = evidence.preview(session)
            status = "，".join(f"{k} {v}" for k, v in sorted(info["status"].items())) or "无"
            print(
                f"名单附件：一共 {info['candidates']} 份，这一轮该读 {info['due']} 份；"
                f"已读的各状态：{status}（预览，没有下载；加 --apply 才读）"
            )
            return 0
        report = evidence.refresh(session, limit=args.limit)
    if report.skipped_lock:
        print("名单附件：另一个同样的任务正在运行，本轮跳过")
        return 0
    failed = "，".join(f"{k} {v}" for k, v in sorted(report.failed.items())) or "无"
    states = "，".join(f"{k} {v}" for k, v in sorted(report.states.items())) or "无"
    stopped = (
        "；到了本轮时间上限，剩下的下一轮接着读"
        if report.out_of_time
        else "；任务锁丢了（数据库连接断开），本轮停下"
        if report.lost_lock
        else ""
    )
    print(
        f"名单附件：该读 {report.due} 份，本轮读了 {report.read} 份（其中只读了一部分的 "
        f"{report.partial} 份），复查时文件没变的 {report.unchanged} 份，读不出来的原因："
        f"{failed}；条目定位：{states}；出错 {report.errors} 份{stopped}"
    )
    return 1 if report.errors and not report.read and not report.unchanged else 0


def _cmd_cache_attachments(args: argparse.Namespace) -> int:
    """附件副本（youju/attachments.py）：申报通知近 180 天、政策近 90 天的附件
    存到对象存储 attachments/，
    清理过期的。原网站下载失败是常事，记在表里、按时重试，不算任务失败；
    对象存储出错才按失败退出（job.sh 提醒）。"""
    from youju.attachments import cache_attachments

    env = get_settings().cloud_env
    if not env:
        print("没有设置 YOUJU_CLOUD_ENV（云托管环境 ID），无法存附件副本")
        return 1
    with session_factory()() as session:
        report = cache_attachments(session, env, limit=args.limit, retry_failed=args.retry_failed)
    if report.skipped:
        print("附件副本：另一个附件任务（上一轮、手动重查或取附件文字）正在运行，本轮跳过")
        return 0
    failed = "，".join(f"{code} {n}" for code, n in report.failed.most_common()) or "无"
    print(
        f"附件副本：新登记 {report.added}，本轮下载 {report.checked}（{report.bytes} 字节），"
        f"新存或更新 {report.stored}，未变 {report.unchanged}，删掉 {report.removed}，"
        f"到期待下轮 {report.deferred}；没存成的原因：{failed}"
    )
    if report.text_only:
        print(f"只取文字、不存副本的 wps、et：{report.text_only} 个")
    print(_texts_line(report.texts))
    recheck = report.recheck
    if recheck and (recheck.checked or recheck.unreadable):
        dropped = "，".join(f"{code} {n}" for code, n in recheck.dropped.most_common()) or "无"
        print(
            f"旧规则版本的副本按新规则重查 {recheck.checked} 个：恢复提供 {recheck.kept}，"
            f"不再提供 {sum(recheck.dropped.values())}（{dropped}）；"
            f"读不到、下轮再查 {recheck.unreadable}"
        )
    if report.storage_error:
        print(report.storage_error)
        return 1
    return 0


def _texts_line(texts) -> str:
    from youju.attachment_text import REASONS

    failed = "，".join(f"{REASONS.get(c, c)} {n}" for c, n in texts.failed.most_common()) or "无"
    line = (
        f"附件文字（给 AI 用，AI 还没读）：新取 {texts.extracted}，同内容共用 {texts.reused}，"
        f"内容没变 {texts.unchanged}；取不出或下载不了：{failed}；网络等暂时问题保留 {texts.kept}；"
        f"撤下旧文字 {texts.retracted}；超出范围删掉 {texts.removed}；还没取 {texts.due}"
    )
    if texts.errors:
        line += f"；取文字这步出错 {texts.errors} 次（副本不受影响，见日志）"
    return line


def _beijing_noon(day: date | None) -> datetime | None:
    from youju.backup import BEIJING

    return (
        datetime.combine(day, datetime.min.time().replace(hour=12), tzinfo=BEIJING) if day else None
    )


def _cmd_attachment_texts(args: argparse.Namespace) -> int:
    """只取附件文字（不存副本、不访问对象存储）：每轮抓取补完详情后跑一次（deploy/round.sh），
    新附件当轮就能在小程序里站内阅读；也用来本机拿数据副本实测、手动补齐存量。
    和附件副本任务（cache-attachments）、手动重查共用一把锁：另一个正在跑时这次不取、返回 0，
    和 cache-attachments 一样（免得 job.sh 误发失败提醒；没取的下一轮或副本任务接着取）。
    取文字这步出错才返回 1。"""
    from youju.attachments import extract_texts

    with session_factory()() as session:
        report = extract_texts(
            session,
            limit=args.limit,
            now=_beijing_noon(args.now),
            retry_pending=args.retry_pending,
        )
    if report.skipped:
        print(
            "另一个附件任务正在运行（附件副本、重查或另一次取文字），这次一个也没取；定时任务下一轮再取，手动补齐请等它跑完再重跑"
        )
        print("attachment_texts skipped=1")
        return 0
    print(f"下载 {report.checked} 个（{report.bytes} 字节），这轮没轮到 {report.deferred} 个")
    print(_texts_line(report.texts))
    # 容器终端里复制出来的中文可能有乱码，以这一行为准（只有英文和数字）
    texts = report.texts
    print(
        f"attachment_texts checked={report.checked} bytes={report.bytes} "
        f"deferred={report.deferred} extracted={texts.extracted} reused={texts.reused} "
        f"unchanged={texts.unchanged} kept={texts.kept} failed={sum(texts.failed.values())} "
        f"retracted={texts.retracted} removed={texts.removed} due={texts.due} errors={texts.errors}"
    )
    return 1 if report.texts.errors else 0


def _cmd_attachment_text_report(args: argparse.Namespace) -> int:
    """附件读入第一步的实测统计（只读，见 youju/attachment_text_report.py）。"""
    from youju import attachment_text_report as atr

    now = _beijing_noon(args.now) or datetime.now(UTC)
    with session_factory()() as session:
        report = atr.build(session, now, sample=args.sample, seed=args.seed)
    if args.json:
        # 容器终端粘贴中文会出乱码：--json 全部转成 \uXXXX，复制回来再解开
        print(json.dumps(atr.as_dict(report), ensure_ascii=True))
    else:
        print(atr.render(report))
    if args.worksheet:
        args.worksheet.write_text(atr.worksheet(report), encoding="utf-8")
        # 写到标准错误：--json 时标准输出只有一份 JSON
        print(f"抽样核对表写到 {args.worksheet}", file=sys.stderr)
    return 0


def _cmd_recheck_attachments(args: argparse.Namespace) -> int:
    """按现在的规则（个人信息、图片等）重新检查对象存储里已存的附件副本，不合格的改成不提供副本、
    从对象存储删掉。规则收紧后跑一次；--dry-run 只报告不改。"""
    from youju.attachments import recheck_copies

    env = get_settings().cloud_env
    if not env:
        print("没有设置 YOUJU_CLOUD_ENV（云托管环境 ID），无法读取附件副本")
        return 1
    with session_factory()() as session:
        report = recheck_copies(session, env, dry_run=args.dry_run)
    if report.skipped:
        print("附件副本的定时任务正在运行，这次没有重查，请稍后再跑")
        return 1
    dropped = "，".join(f"{code} {n}" for code, n in report.dropped.most_common()) or "无"
    action = "（只检查，没有改动）" if args.dry_run else f"，从对象存储删掉 {report.removed} 个"
    print(
        f"附件副本重新检查：检查 {report.checked} 个，合格 {report.kept}；"
        f"不合格 {sum(report.dropped.values())} 个（{dropped}），"
        f"涉及 {report.rows} 条附件改为不提供副本{action}；读不到的 {report.unreadable} 个"
    )
    if report.storage_error:
        print(report.storage_error)
    return 1 if report.storage_error or report.unreadable else 0


def _cmd_settle_missing_copies(args: argparse.Namespace) -> int:
    """删不掉的附件副本凭对象存储清单核对（见 attachments.settle_missing_copies）。只输出个数、
    留档路径和固定说明的 JSON，不输出文件 ID。"""
    from dataclasses import asdict

    from youju.attachments import parse_listing, settle_missing_copies

    env = get_settings().cloud_env
    if not env:
        print("没有设置 YOUJU_CLOUD_ENV（云托管环境 ID），无法核对附件副本")
        return 1
    now = datetime.now(UTC)
    try:
        listing = parse_listing(sys.stdin.read(), now)
    except ValueError as exc:
        print(json.dumps({"error": f"清单不能用：{exc}"}, ensure_ascii=False))
        return 1
    with session_factory()() as session:
        report = settle_missing_copies(session, env, listing, now=now, apply=args.apply)
    print(json.dumps(asdict(report), ensure_ascii=False))
    if report.skipped:
        return 75
    return 1 if report.error else 0


def _cmd_advisor_orphans(args: argparse.Namespace) -> int:
    """批量工具结果文件巡检（见 youju/advisor_orphans.py）：对象存储里有、但没有任何记录指向的
    结果文件。默认只报个数，加 --delete 才删；只输出个数和文件编号前缀。"""
    from youju import advisor_orphans
    from youju.backup import BackupError

    settings = get_settings()
    if not settings.cloud_env:
        print("没有设置 YOUJU_CLOUD_ENV（云托管环境 ID），无法巡检结果文件")
        return 1
    try:
        with session_factory()() as session:
            report = advisor_orphans.scan(session, settings, delete=args.delete)
    except BackupError as exc:
        print(f"结果文件巡检失败，没有删除任何文件：{exc}")
        return 1
    print(report.text())
    if args.alert and report.orphans:
        from youju.alerts import send_alert

        if send_alert(report.alert_text()) is not True:
            print("提醒没有发出去")
            return 1
    return 1 if report.failed or report.blocked else 0


def _cmd_ai_eligibility(args: argparse.Namespace) -> int:
    """每份文件能不能做 AI 解读（D-075），存进 ai_eligibility 给列表行用。默认只重算最近 30 分钟
    有变化的和还没算过的（admin 每 10 分钟跑）；--all（命令 ai-eligibility-rebuild）全部重算
    （每天夜里跑；手动改过来源级别后也跑一次）。和 AI 开没开无关，开关关着也照算。"""
    from youju.ai import eligibility

    full = getattr(args, "all", False)
    wait = eligibility.FULL_WAIT if full else 0
    # 同一时间只让一个重算写：增量碰上就跳过这次；全量等不到算失败，job.sh 会提醒
    with session_factory()() as session, eligibility.writer_lock(session, wait) as got:
        if not got:
            if full:
                print("AI 解读可用性：另一个重算一直没跑完，这次全量没算")
                return 1
            print("AI 解读可用性：另一个重算还在跑，这次跳过")
            return 0
        stamp = datetime.now(UTC)
        if full:
            report = eligibility.refresh_all(session, stamp)
        else:
            report = eligibility.refresh_changed(session, stamp)
    print(f"AI 解读可用性：重算 {report['checked']} 份，结果变了 {report['changed']} 份")
    return 0


def _cmd_ai_heartbeat(_: argparse.Namespace) -> int:
    """AI 设置心跳（D-075）：admin 每分钟写一行，api 只在这里说能处理、两边设置一致时才收 AI 任务；
    两边设置对不上、api 心跳没来时提醒。单独一条定时任务，不和 advisor-run 抢锁。"""
    from youju.ai import heartbeat

    settings = get_settings()
    stamp = datetime.now(UTC)
    with session_factory()() as session:
        row = heartbeat.beat(session, settings, "admin", stamp)
        heartbeat.check_and_alert(session, settings, stamp)
        print(
            f"AI 设置心跳：admin {'能' if row.ai_enabled else '不能'}处理 AI 任务，"
            f"问这份通知{'能' if row.ask_ready else '不能'}用"
        )
    return 0


def _cmd_advisor_run(args: argparse.Namespace) -> int:
    from youju.advisor_tasks import POLL_WINDOW, run_advisor_tasks

    # admin 没开 AI 时退回的任务由 ai-heartbeat 每分钟按任务表数出来提醒（D-075），这里不发。
    # 每分钟那一轮在 POLL_WINDOW 秒里隔几秒领一次新的 AI 任务；
    # --once 只把现在排着的处理完（手动跑用）
    with session_factory()() as session:
        report = run_advisor_tasks(session, poll_window=0.0 if args.once else POLL_WINDOW)
    print("工具任务：" + "，".join(f"{name} {count}" for name, count in report.items()))
    return 0


def _cmd_rewards_reconcile(_: argparse.Namespace) -> int:
    from youju import rewards

    with session_factory()() as session:
        report = rewards.reconcile(session)
    print("奖励补发：" + "，".join(f"{name} {count}" for name, count in report.items()))
    return 1 if report["failed"] else 0


def _reward_revoke_reason(value: str) -> str:
    reason = value.strip()
    if not 6 <= len(reason) <= 100:
        raise argparse.ArgumentTypeError("收回原因须为 6–100 字")
    return reason


def _cmd_rewards_revoke(args: argparse.Namespace) -> int:
    from youju import payments, rewards

    stamp = datetime.now(UTC)
    with session_factory()() as session:
        try:
            reward, ticket = rewards.lock_reward(session, args.reward_id)
        except ValueError as exc:
            print(str(exc))
            return 1
        unused = (
            payments.unused_pass_time(ticket, stamp)
            if reward.user_id is not None and not rewards.is_revoked(reward)
            else timedelta(0)
        )
        print(f"奖励 #{reward.id}：{reward.kind}（{rewards.LABELS[reward.kind]}）")
        print(f"发放天数：{reward.granted_days}；发放时间：{reward.granted_at.isoformat()}")
        print(f"用户内部编号：{reward.user_id if reward.user_id is not None else '已注销'}")
        print(
            f"使用期：{ticket.starts_at.isoformat()} 至 {ticket.ends_at.isoformat()}"
            if ticket is not None
            else "使用期：无"
        )
        print(f"将要收回时间：{unused}（{unused.total_seconds():g} 秒）")
        if args.dry_run:
            print("演练完成，未写入")
            session.rollback()
        else:
            result = rewards.revoke(session, args.reward_id, args.reason, stamp)
            session.commit()
            print(result)
    return 0


def _refund_reason(value: str) -> str:
    reason = value.strip()
    if not 6 <= len(reason) <= 100:
        raise argparse.ArgumentTypeError("退款原因须为 6–100 字")
    return reason


def _refund_one(session, order_id: int, args, stamp, client) -> str:
    """处理一笔：打印要退多少，演练时不写入；返回 refunded（已发起）/ skipped / missing。"""
    from youju import payments, rewards

    order = payments.lock_order(session, order_id)
    if order is None:
        session.rollback()
        print(f"订单 #{order_id}：没有找到")
        return "missing"
    problem = payments.staff_refund_problem(session, order)
    ticket = payments.order_pass(session, order, lock=True)
    extra = args.extra_days or 0
    fee = order.price if args.full else payments.remaining_fee(order, ticket, stamp, extra)
    days = order.days if args.full else payments.remaining_days(order, ticket, stamp, extra)
    period = (
        f"{ticket.starts_at.isoformat()} 至 {ticket.ends_at.isoformat()}"
        + ("（已收回）" if ticket.revoked_at else "")
        if ticket
        else "无"
    )
    print(
        f"订单 #{order.id}：{payments.pass_name(order.days)}，{order.price / 100:.2f} 元，"
        f"付款 {order.paid_time.isoformat() if order.paid_time else '未确认'}；使用期 {period}"
    )
    gifts = [
        f"{gift.granted_days} 天{'（已收回）' if rewards.is_revoked(gift) else ''}"
        for gift, _ in payments.order_gifts(session, order)
        if gift.ref_type == payments.RENEWAL_REF
    ]
    if problem is None and fee <= 0:
        problem = "使用期已经用完，没有可退的金额"
    if problem is not None:
        session.rollback()
        print(f"  不退：{problem}")
        return "skipped"
    print(
        f"  {'全额退' if args.full else f'按剩余 {days} 天退'}：{fee / 100:.2f} 元"
        + (f"（含此前没补上的 {extra} 天）" if extra and not args.full else "")
        + "；"
        f"收回这一笔的使用期{'和随它送的续买 ' + '、'.join(gifts) if gifts else ''}"
    )
    # 退款不等冲红（D-074）：已开过发票的照常退，退完再按退款金额开红字发票
    reverse = payments.invoice_issued(session, order)
    if reverse:
        print("  这笔已开过发票：退款后请按退款金额开红字发票（管理台开票页选“要冲红”能看到）")
    if args.dry_run:
        session.rollback()
        return "refunded"
    payments.begin_refund(
        session, order, stamp, fee=fee, source=payments.STAFF_REFUND, note=args.reason
    )
    payments.start_refund(session, order, client, stamp)
    session.expire_all()
    order = session.get(type(order), order_id)
    print(
        f"  已发起：订单状态 {payments.STATUS_LABELS[order.status]}"
        + (f"（{order.error}）" if order.error else "")
    )
    return "refunded"


def _cmd_pay_refund(args: argparse.Namespace) -> int:
    """负责人按规则发起退款（D-070）：系统故障、停止服务按剩余天数退（--remaining），
    重复扣款、整段没法用的全额退（--full）。只退安卓、鸿蒙、电脑版微信付款的；苹果手机的请用户向
    App Store 申请。先加 --dry-run 看清楚要退哪些、退多少。"""

    from youju.config import get_settings
    from youju.models import PayOrder, WorkbenchPass
    from youju.xpay import XPayClient, wx_http

    if args.all_active and (args.full or args.extra_days):
        # 停止服务按剩余天数退（已开过发票的照样退，退完再冲红）；
        # 另算天数的要一笔一笔用 --order-id 退
        print("--all-active 只能和 --remaining 一起用，不能加 --extra-days")
        return 2
    if args.full and args.extra_days:
        print("--extra-days 只能和 --remaining 一起用（全额退不用另算天数）")
        return 2
    settings = get_settings()
    stamp = datetime.now(UTC)
    with session_factory()() as session, wx_http() as http:
        client = XPayClient(settings, http)
        if args.order_id is not None:
            ids = [args.order_id]
        else:
            # 停止服务：使用期还没用完、没退过款的订单（含提前续买、还没开始的）
            ids = list(
                session.scalars(
                    select(PayOrder.id)
                    .join(WorkbenchPass, WorkbenchPass.order_id == PayOrder.id)
                    .where(
                        PayOrder.status == "completed",
                        PayOrder.refund_status.is_(None),
                        WorkbenchPass.revoked_at.is_(None),
                        WorkbenchPass.ends_at > stamp,
                    )
                    .order_by(PayOrder.id)
                )
            )
            session.rollback()
            print(f"使用期还没用完的订单 {len(ids)} 笔")
        report = {"refunded": 0, "skipped": 0, "missing": 0}
        for order_id in ids:
            report[_refund_one(session, order_id, args, stamp, client)] += 1
    print(
        ("演练完成，未写入：可退 " if args.dry_run else "已发起退款 ")
        + f"{report['refunded']} 笔，不退 {report['skipped']} 笔"
        + (f"，没找到 {report['missing']} 笔" if report["missing"] else "")
    )
    if report["skipped"] and not args.dry_run:
        print("不退的订单请按上面的原因处理（苹果手机付款的请用户在 App Store 申请）")
    return 1 if report["missing"] else 0


def _cmd_pay_refund_due(args: argparse.Namespace) -> int:
    """负责人核实一笔苹果手机付款的订单应当退款（付费服务协议第二条第 7 项：因我们的原因不能使用、
    未成年人未经监护人同意购买等），苹果来问时就答"建议退款"；--clear 清除。
    安卓的直接用 pay-refund 退。
    最后一行只有英文和数字（Webshell 里中文可能乱码）：refund_due order=N result=marked|cleared|…"""
    from youju import payments

    stamp = datetime.now(UTC)
    with session_factory()() as session:
        result, order = payments.mark_refund_due(
            session,
            args.order_id,
            None if args.clear else args.reason,
            stamp,
            dry_run=args.dry_run,
        )
    print(
        {
            "marked": "演练：会标记为应当退款"
            if args.dry_run
            else "已标记为应当退款，苹果问询会答建议退款",
            "cleared": "演练：会清除标记" if args.dry_run else "已清除标记",
            "unchanged": "没有变化（已经是这个状态）",
            "not_ios": "不是苹果手机付过款的订单：安卓等请用 youju pay-refund 退款",
            "missing": "没找到这笔订单",
        }[result]
    )
    print(f"refund_due order={args.order_id} result={result} dry_run={int(args.dry_run)}")
    return 0 if result in ("marked", "cleared", "unchanged") else 1


def _cmd_pay_recheck(args: argparse.Namespace) -> int:
    """负责人核对一张订单：48 小时查不到付款结果已关单的、转了人工的、还在待确认的，向微信查一次，
    付了款且核验通过就开通（再通知发货），退完了记已退款，微信已关单记关单，没付款不动。
    先加 --dry-run 只看查单结果。最后一行只有英文和数字（Webshell 里中文可能乱码）：
    pay_recheck order=N result=… status=… wx_status=… dry_run=0|1"""
    from youju import payments
    from youju.config import get_settings
    from youju.xpay import XPayClient, XPayError, wx_http

    settings = get_settings()
    stamp = datetime.now(UTC)
    wx_status = "-"
    with session_factory()() as session, wx_http() as http:
        client = XPayClient(settings, http)
        order = payments.lock_order(session, args.order_id)
        if order is not None and order.error:
            # 先把订单上记的原因（转人工的原因可能是投诉）给负责人看（Codex 第 8 轮）
            label = payments.STATUS_LABELS.get(order.status, order.status)
            print(f"订单现在：{label}；原因：{order.error}")
        if order is None:
            result = "missing"
        elif order.status not in ("closed", "manual", "pending"):
            result = "skipped"
        else:
            try:
                if args.dry_run:
                    wx_status = payments.query(session, order, client).get("status", "-")
                    result = "dry_run"
                else:
                    result = payments.recheck(session, order, client, settings, stamp)
                    session.commit()
                    if order.status == "completed" and not order.goods_notified:
                        payments.provide_goods(session, order, client)
            except XPayError as exc:
                result = f"query_failed errcode={exc.code}"
        session.rollback()
        status = order.status if order is not None else "-"
    print(
        {
            "paid": "核验通过，已开通",
            "refunded": "微信那边已经退完，记成已退款、收回使用期",
            "closed": "微信已关单，记成已关闭",
            "unpaid": "微信那边还没有这笔付款，没改",
            "manual": "核验不过或状态少见，已转人工（会告警）",
            "skipped": "这笔订单不是已关闭、人工或待确认的，没动",
            "missing": "没找到这笔订单",
            "dry_run": "演练：只查了单，没改",
        }.get(result.split()[0], "查单出错，没改，稍后再试")
    )
    print(
        f"pay_recheck order={args.order_id} result={result} status={status} "
        f"wx_status={wx_status} dry_run={int(args.dry_run)}"
    )
    return 0 if result.split()[0] in ("paid", "refunded", "closed", "unpaid", "dry_run") else 1


def _cmd_pay(args: argparse.Namespace) -> int:
    from datetime import UTC, datetime, timedelta

    from youju import payments
    from youju.config import get_settings
    from youju.xpay import XPayClient, wx_http

    settings = get_settings()
    stamp = datetime.now(UTC)
    day = payments.advisor_tasks.usage_day(stamp) - timedelta(days=1)
    with session_factory()() as session:
        # 支付开关只停新下单：关闭后仍处理未完结订单；没有待办时只查本地库，不访问微信。
        if args.command == "pay-reconcile":
            if not payments.should_reconcile(session, settings, day):
                return 0
        elif not payments.has_work(session, settings):
            return 0
        # 补单、对账（定时任务跑的就是这个命令）和小程序接口用同一个客户端：
        # 系统证书库校验 https（xpay.wx_http），不另走一套证书（Codex 10/29）
        with wx_http() as http:
            client = XPayClient(settings, http)
            if args.command == "pay-reconcile":
                payments.download_reconcile(session, day, client, stamp)
            else:
                payments.run_payments(session, settings=settings, client=client, stamp=stamp)
    return 0


def _cmd_alert(args: argparse.Namespace) -> int:
    from youju.alerts import send_alert

    sent = send_alert(args.text)
    if sent is None:
        print("未配置告警，消息未发送")
    return 0 if sent is True else 1


def _cmd_alert_probe(args: argparse.Namespace) -> int:
    from youju.alerts import probe_alert

    try:
        result = probe_alert(send=args.send, probe_id=args.probe_id)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    if not result["configured"]:
        return 2
    return 1 if result["state"] == "failed" else 0


def _cmd_check_sources(args: argparse.Namespace) -> int:
    from youju.alerts import MAX_ALERT_BYTES, send_alert
    from youju.source_health import check_sources, failing_sources, is_streak_milestone

    with session_factory()() as session:
        health = check_sources(session)
        # 成功率按比例算，75 个栏目坏 3 个也达标：单个栏目一直坏着从来不提醒（湖南工信厅两个栏目
        # 10/10 起天天识别不到条目，没人发现）。早上那一轮（--streaks）另外看哪些栏目今天正好
        # 连续没抓到第 3、7、14、30 天（之后每满 30 天），各提醒一次；日报每天写"上次成功几号"。
        streaks = (
            [item for item in failing_sources(session) if is_streak_milestone(item.days)]
            if args.streaks
            else []
        )
    # 连续天数单独发：和成功率提醒拼在一起时，失败栏目多了会被群消息的字节上限截掉；
    # 一条放不下就分几条，每个到节点的栏目都列出来（不写"另有几个"，免得后面的永远轮不到）
    streak_sent = None
    if streaks:
        for text in _streak_messages(streaks, MAX_ALERT_BYTES - len("【有据】".encode())):
            log.warning("%s", text)
            result = send_alert(text)
            # 有一条没发出去就算没发出去；都没配告警地址时是 None
            streak_sent = False if result is False or streak_sent is False else result
    if health.passed:
        log.info("今天栏目检查达标：%s/%s（%.1f%%）", health.successful, health.total, health.rate)
        # 发送失败（没配告警地址不算）记为任务失败：每个节点只提醒这一次，
        # 没发出去要在任务记录里看得到
        return 1 if streak_sent is False else 0
    message = health.alert_text()
    log.warning("%s", message)
    sent = send_alert(message)
    # cron 包装器用专用码识别“详细提醒已发”，避免再发一条泛化的任务失败提醒；
    # 连续天数那条没发出去就不算"都发了"
    return 20 if args.job and sent is True and streak_sent is not False else 1


def _streak_messages(streaks: list, budget: int) -> list[str]:
    """按群消息的字节上限把到节点的栏目分成几条，每条都带开头那句；单个栏目太长时截断它自己。"""
    head = "这些栏目连续好几天没抓到，请到管理台“来源管理”看看网站是不是改版了："
    messages: list[str] = []
    lines = [head]
    for item in streaks:
        line = f"第 {item.days} 天：{item.text()}"
        room = budget - len(head.encode()) - 1
        if len(line.encode()) > room:
            line = line.encode()[: room - len("…".encode())].decode("utf-8", "ignore") + "…"
        if len("\n".join([*lines, line]).encode()) > budget:
            messages.append("\n".join(lines))
            lines = [head]
        lines.append(line)
    messages.append("\n".join(lines))
    return messages


def _cmd_job_start(args: argparse.Namespace) -> int:
    from youju.jobs import start_run

    run_id = start_run(args.job)
    if run_id is not None:
        print(run_id)
    return 0


def _cmd_job_finish(args: argparse.Namespace) -> int:
    from youju.jobs import finish_run

    finish_run(args.id, args.code)
    return 0


def _cmd_weekly_digest(args: argparse.Namespace) -> int:
    from youju import weekly
    from youju.models import DigestProfile

    stamp = weekly.now()
    reminder = args.kind == "reminder"
    weekday = stamp.astimezone(weekly.BEIJING).isoweekday()
    try:
        weekly.interval(args.kind, args.week, stamp)
        if args.scheduled and reminder and weekday < weekly.REMINDER_WEEKDAY:
            print("临期提醒每周四生成、周五到周日补跑，今天不安排")
            return 0
        with session_factory()() as session:
            stmt = select(DigestProfile).where(DigestProfile.enabled.is_(True))
            if args.profile:
                stmt = select(DigestProfile).where(DigestProfile.name == args.profile)
            if args.scheduled and not reminder:
                stmt = stmt.where(DigestProfile.weekday == weekday)
            profiles = session.scalars(stmt.order_by(DigestProfile.id)).all()
            if args.profile and not profiles:
                print("没有找到周报方案")
                return 1
            for profile in profiles:
                # 临期提醒的定时补跑只补本周还没有的，已生成（含已发布）的不覆盖。
                result = weekly.generate(
                    session,
                    profile.id,
                    args.week,
                    stamp,
                    args.kind,
                    only_missing=args.scheduled and reminder,
                )
                print(
                    f"方案 #{profile.id}：{result.reason}"
                    + (f"（{weekly.KINDS[args.kind]} #{result.issue.id}）" if result.issue else "")
                )
            if not profiles:
                print("没有需要生成的启用方案")
    except ValueError as exc:
        print(str(exc))
        return 1
    return 0


# ---- 2.0 自建服务器：公开数据同步（youju/sync/）、异地备份（youju/offsite.py） ----


def _sync_engine():
    from youju.db import create_mysql_engine

    return create_mysql_engine(get_settings().database_url)


def _cmd_sync_setup(args: argparse.Namespace) -> int:
    from youju.sync import local

    engine = _sync_engine()
    try:
        stream = local.setup(engine)
    finally:
        engine.dispose()
    print(f"本机库已建好同步变更表和 {len(local.trigger_names())} 个触发器（变更流 {stream}）")
    return 0


def _cmd_sync_server_setup(args: argparse.Namespace) -> int:
    """（服务器）建好收同步要用的进度表、把服务器自己会新建行的表的编号下限抬好。
    共用服务器上 worker 的库账号没有建表、改表权限：youju-shared.sh up 用建表迁移的账号
    先跑这一步。没配同步密钥的什么都不做。"""
    from youju.sync import server

    settings = get_settings()
    secret = settings.sync_secret.get_secret_value().strip() if settings.sync_secret else ""
    if not secret:
        print("这台不收本机的同步（没设 YOUJU_SYNC_SECRET），跳过")
        return 0
    server.ensure_state(server.get_engine())
    print("收同步的进度表已建好、编号下限已抬好")
    return 0


def _cmd_sync_push(args: argparse.Namespace) -> int:
    from youju.sync import local

    settings = get_settings()
    if not settings.sync_url and not settings.sync_secret:
        # 本机先单独跑（服务器还没买）：定时任务照常调，这里安静跳过，不算失败、不提醒
        print("还没配服务器（YOUJU_SYNC_URL），先只在本机跑，跳过推送")
        return 0
    engine = _sync_engine()
    client = None
    try:
        client = local.client_from_settings(get_settings())
        if args.mark_synced:
            cleared = local.mark_synced(engine, client)
            print(f"起步完成：清掉导入时记下的 {cleared} 条变更，服务器对上了本机的变更流")
            return 0
        if args.full:
            only = set(args.tables.split(",")) if args.tables else None
            report = local.full_push(
                engine,
                client,
                prune=not args.no_prune,
                only=only,
                force=args.force,
                dry_run=args.dry_run,
            )
            if args.dry_run:
                print(f"只数不改：服务器上多出来、全推会删的行 {report.would_delete or '没有'}")
                return 0
        else:
            report = local.push(engine, client, max_batches=args.max_batches)
    except local.SyncError as exc:
        print(f"同步失败：{exc}")
        return 1
    finally:
        if client is not None:
            client.close()
        engine.dispose()
    kept = "；".join(f"{k} {v} 行" for k, v in report.kept.items())
    print(
        f"推了 {report.batches} 批：写 {report.upserts} 行、删 {report.deletes} 行、"
        f"传附件副本 {report.blobs} 个，服务器进度 {report.applied_seq}"
        + (f"；被用户数据挡住没删的：{kept}" if kept else "")
    )
    return 0


def _cmd_sync_status(args: argparse.Namespace) -> int:
    import json as _json

    from youju.sync import local

    engine = _sync_engine()
    client = None
    try:
        settings = get_settings()
        if settings.sync_url:
            client = local.client_from_settings(settings)
        print(_json.dumps(local.status(engine, client), ensure_ascii=False, indent=2))
    except local.SyncError as exc:
        print(f"查同步状态失败：{exc}")
        return 1
    finally:
        if client is not None:
            client.close()
        engine.dispose()
    return 0


# 服务器多久没收到本机的同步要提醒（D-129，11/12）：本机每 10 分钟推一次，有没有变更都先来取状态；
# 超过 3 小时没来，多半是 Windows 电脑关机、断网、重启后没登录，或推送任务出错
SYNC_WATCH_AFTER = timedelta(hours=3)
# 同一次断开（最近一次来联系的时间没变）6 小时内只提醒一次，免得夜里每小时提醒一遍
SYNC_WATCH_REPEAT = timedelta(hours=6)
SYNC_WATCH_STATE = Path("/tmp/youju-sync-watch.json")


def _sync_contact(settings) -> tuple[datetime | None, str]:
    """（服务器）本机最近一次来同步的时间和一句说明；这台不收同步时返回 (None, "")。"""
    from youju.backup import BEIJING
    from youju.sync.server import last_contact

    if not getattr(settings, "public_replica", False):
        return None, ""
    sync_secret = getattr(settings, "sync_secret", None)
    if not (sync_secret.get_secret_value().strip() if sync_secret else ""):
        return None, ""
    engine = _sync_engine()
    try:
        last = last_contact(engine)
    finally:
        engine.dispose()
    if last is None:
        return None, "同步：还没收到过本机的同步（还没起步）"
    age = datetime.now(UTC) - last
    when = last.astimezone(BEIJING).strftime("%m-%d %H:%M")
    if age <= SYNC_WATCH_AFTER:
        minutes = max(0, int(age.total_seconds() // 60))
        return last, f"同步：本机最近一次来同步是 {when}（{minutes} 分钟前）"
    hours = int(age.total_seconds() // 3600)
    return last, (
        f"同步：服务器 {hours} 小时没收到本机的同步了（最近一次 {when}，北京时间）。"
        "看一下 Windows 电脑是不是关机、断网、重启后没登录，"
        "或推送任务出错（本机 youju sync-status）"
    )


def _cmd_sync_watch(args: argparse.Namespace) -> int:
    """（服务器，每小时）本机超过 3 小时没来同步就提醒到群里。提醒发出去（或 6 小时内已提醒过）
    退出码 20，job.sh 不再重复提醒；提醒发不出去退出码 1，由 job.sh 发通用提醒。"""
    from youju.alerts import send_alert

    settings = get_settings()
    last, line = _sync_contact(settings)
    if not line:
        print("这台不收本机的同步（没设 YOUJU_PUBLIC_REPLICA 或 YOUJU_SYNC_SECRET），跳过")
        return 0
    if last is None or datetime.now(UTC) - last <= SYNC_WATCH_AFTER:
        print(line)
        return 0
    try:
        noted = json.loads(SYNC_WATCH_STATE.read_text())
        alerted = datetime.fromisoformat(noted["alerted_at"])
        same = noted.get("last") == last.isoformat()
    except (OSError, ValueError, KeyError, TypeError):
        same, alerted = False, None
    if same and alerted is not None and datetime.now(UTC) - alerted < SYNC_WATCH_REPEAT:
        print(line + "（6 小时内提醒过，这次不再发）")
        return 20
    sent = send_alert(line)
    print(line)
    if sent is not True:
        print("提醒没发出去" if sent is False else "没配置告警，提醒没发")
        return 1
    # 记不下来就下一小时再提醒一次
    with contextlib.suppress(OSError):
        SYNC_WATCH_STATE.write_text(
            json.dumps({"last": last.isoformat(), "alerted_at": datetime.now(UTC).isoformat()})
        )
    return 20


def _cmd_sync_export(args: argparse.Namespace) -> int:
    from youju.sync import local

    engine = _sync_engine()
    try:
        counts = local.export_to_file(engine, args.output)
    finally:
        engine.dispose()
    print(f"已导出 {sum(counts.values())} 行到 {args.output}（{len(counts)} 张表）")
    return 0


def _cmd_sync_import(args: argparse.Namespace) -> int:
    from youju.sync import local

    engine = _sync_engine()
    try:
        counts = local.import_file(engine, args.file)
    except local.SyncError as exc:
        print(f"导入失败：{exc}")
        return 1
    finally:
        engine.dispose()
    print(f"已导入 {sum(counts.values())} 行（{len(counts)} 张表）；下一步 youju sync-setup")
    return 0


def _cmd_takedown_carry(args: argparse.Namespace) -> int:
    from youju import takedown_carry

    try:
        items = takedown_carry.load(args.file)
    except (OSError, takedown_carry.CarryError) as exc:
        print(f"下架清单读不了：{exc}")
        return 1
    with session_factory()() as session:
        if args.action == "check":
            report = takedown_carry.check(session, items)
            print(
                f"清单 {report.listed} 个网址：拦截表里有 {report.blocked} 个；"
                f"库里有 {report.present} 份"
                f"同网址的文件，其中对用户可见的 {len(report.visible)} 份"
            )
            for key in report.visible[:20]:
                print(f"  仍可见：{key}")
            return 1 if report.visible else 0
        if getattr(get_settings(), "public_replica", False):
            print("这台服务器的公开数据由本机同步过来：在本机跑 apply，下架状态随同步过来")
            return 1
        if args.origin == "emergency":
            if any(item.emergency is None for item in items):
                print("这份清单不是服务器 emergency-carry 打印的（每行要有紧急下架的编号）")
                return 1
            # 服务器紧急下架带回来的：文件本机都有，只正式下架，不写拦截表；操作人带上编号
            report = takedown_carry.apply(
                session,
                items,
                block=False,
                note=takedown_carry.EMERGENCY_NOTE,
                operator=takedown_carry.emergency_operator,
            )
            print(
                f"清单 {report.listed} 个网址：本机库里有 {report.found} 份，"
                f"这次整组下架 {report.taken_down} 份，原来就不可见 {report.already_hidden} 份；"
                f"本机没有的 {report.listed - report.found} 个"
            )
            return 0
        if any(item.emergency is not None for item in items):
            # 带编号的是服务器 emergency-carry 打印的紧急下架清单：按搬家的应用会写拦截表、
            # 操作人对不上编号（服务器上撤不掉）
            print(
                "这是紧急下架的清单：要加 --origin emergency"
                "（本机 carry-takedowns.sh 加 emergency）"
            )
            return 1
        report = takedown_carry.apply(session, items)
    print(
        f"清单 {report.listed} 个网址：拦截表新加 {report.blocks_added} 个；"
        f"本机库里有 {report.found} 份同网址的文件，这次整组下架 {report.taken_down} 份，"
        f"原来就不可见 {report.already_hidden} 份"
    )
    return 0


def _cmd_emergency_takedown(args: argparse.Namespace) -> int:
    from sqlalchemy.exc import OperationalError

    from youju import emergency_takedown as urgent

    if args.action in ("add", "lift", "settle") and not getattr(
        get_settings(), "public_replica", False
    ):
        print("紧急下架只在服务器（公开数据由本机同步过来的那台）上用；本机在核对台下架")
        return 1
    if args.action in ("find", "add", "lift") and not args.target:
        print("要给文件编号（find 也可以给网址或标题里的字）")
        return 1
    doc_id = 0
    if args.action in ("add", "lift"):
        if not (args.target.isascii() and args.target.isdigit()) or int(args.target) <= 0:
            print("文件编号要是正整数（先用 find 找）")
            return 1
        doc_id = int(args.target)
    note = args.note
    if args.note_stdin and args.action in ("add", "lift"):
        # 服务器脚本在提示里问说明，经标准输入给：不进命令历史、不出现在进程列表里
        note = sys.stdin.read()
    with session_factory()() as session:
        try:
            if args.action == "find":
                found = urgent.find(session, args.target)
                for line in urgent.describe_found(found):
                    print(line)
                more = "（只列最新的 20 份）" if len(found) >= urgent.FIND_LIMIT else ""
                print(f"找到 {len(found)} 份{more}")
                return 0
            if args.action == "add":
                rows = urgent.add(
                    session, doc_id, reason=args.reason or "", note=note, operator=args.by
                )
                print(
                    f"已紧急下架文件 #{doc_id}（归并组里 {len(rows)} 份一起不对外）。"
                    "小程序最晚约 2 分钟看不到（服务器首页快照和小程序缓存各最多 60 秒）。"
                    "只管服务器：电脑恢复后尽快带回本机（手册第八节），本机的周报草稿在带回前还会有它"
                )
                return 0
            if args.action == "lift":
                count, visible = urgent.lift(session, doc_id, note=note, operator=args.by)
                state = (
                    "现在对外可见"
                    if visible
                    else "仍不对外（本机正式下架着：要在本机核对台恢复上架）"
                )
                print(f"已撤销文件 #{doc_id} 所在组的 {count} 条紧急下架；这份文件{state}")
                return 0
            if args.action == "list":
                rows = urgent.records(session, include_lifted=args.all)
                for line in urgent.describe_records(rows, notes=args.notes):
                    print(line)
                what = "紧急下架记录" if args.all else "紧急下架着的"
                print(f"{what} {len(rows)} 行（归并组里每份一行）")
                return 0
            if args.action == "export":
                for line in urgent.export_lines(session):
                    print(line)
                return 0
            count = urgent.settle(session)
            print(f"本机已经接手、自动撤销的紧急下架 {count} 条")
            return 0
        except urgent.EmergencyError as exc:
            print(f"没有做：{exc}")
            return 1
        except OperationalError as exc:
            # 1205 锁等待超时、1213 死锁：同步正在写（紧急下架和同步写入排同一队）
            if getattr(exc.orig, "args", (None,))[0] in (1205, 1213):
                again = "（说明要重新输入）" if args.action in ("add", "lift") else ""
                print(f"没有做：同步正在写，过一会儿再试{again}")
                return 1
            raise


def _cmd_export_fetch(args: argparse.Namespace) -> int:
    from youju import cloudrun_fetch, storage

    try:
        with storage.http_client() as client:
            report = cloudrun_fetch.fetch(client, args.url, args.sha256, args.dir)
    except (cloudrun_fetch.FetchError, ValueError, OSError) as exc:
        print(f"没下载：{exc}")
        return 1
    for prefix in sorted(set(report.fetched) | set(report.skipped)):
        print(
            f"  {prefix} 新下载 {report.fetched.get(prefix, 0)} 个，"
            f"已有跳过 {report.skipped.get(prefix, 0)} 个"
        )
    print(
        f"共新下载 {report.bytes} 字节；整库备份 {report.backup or '没下好'}；"
        f"下架清单 {report.takedowns} 个网址；交易记录 {sum(report.pay_records.values())} 条；"
        f"超过 190 天没导入的日志 {report.expired_logs} 个"
    )
    for path, reason in report.failed[:20]:
        print(f"  没下好：{path}（{reason}）")
    if report.failed:
        print(f"FETCH INCOMPLETE failed={len(report.failed)}（重跑这条命令只下没下好的）")
        return 1
    print("FETCH OK")
    return 0


def _cmd_archive_export(args: argparse.Namespace) -> int:
    from youju import cloudrun_fetch
    from youju.backup import BackupError

    try:
        reports, notes = cloudrun_fetch.archive_export(get_settings(), args.dir)
    except (BackupError, cloudrun_fetch.FetchError) as exc:
        print(f"存档失败：{exc}")
        return 1
    for note in notes:
        print(note)
    for report in reports:
        print(
            f"已加密存到本机存储和异地：{report.target}"
            f"（{report.bytes} 字节，{report.expires} 到期删）"
        )
    return 0


def _cmd_archive_prune(args: argparse.Namespace) -> int:
    from youju import offsite
    from youju.alerts import send_alert
    from youju.backup import BackupError

    settings = get_settings()
    code = 0
    # 云托管删库期限的提醒先单独发：后面删到期存档出错也不耽误它。没发出去（告警没配或发送失败）
    # 任务按失败退出，任务记录里看得到，免得错过期限
    reminder = offsite.cloudrun_reminder_for(settings)
    if reminder:
        print(reminder)
        if send_alert(reminder) is not True:
            print("这条提醒没发出去（告警没配好或发送失败）：任务按失败退出")
            code = 1
    try:
        report = offsite.prune_archive(settings)
    except BackupError as exc:
        print(f"删到期存档失败：{exc}")
        return 1
    for item in report.deleted:
        print(f"已删到期存档：{item}")
    print(
        f"到期存档删了 {len(report.deleted)} 个，没到期的 {report.kept} 个"
        "（记录在 archive/deletions.jsonl）"
    )
    return code


def _cmd_cloudrun_gone(args: argparse.Namespace) -> int:
    from youju import offsite
    from youju.backup import BackupError

    try:
        path = offsite.record_cloudrun_gone(get_settings(), args.how)
    except BackupError as exc:
        print(f"没记下：{exc}")
        return 1
    print(f"已记下云托管的数据库删了（{args.how}）：{path}；archive-prune 不再提醒")
    return 0


def _cmd_offsite_backup(args: argparse.Namespace) -> int:
    from youju import offsite
    from youju.backup import BackupError

    try:
        report = offsite.run(get_settings())
    except BackupError as exc:
        print(f"异地备份失败：{exc}")
        return 1
    print(
        f"已把 {report.source} 加密后传到异地（{report.bytes} 字节）；删掉 {report.pruned} 份过期的"
    )
    return 0


def _cmd_offsite_pull(args: argparse.Namespace) -> int:
    from youju import offsite
    from youju.backup import BackupError

    settings = get_settings()
    if not (settings.offsite_s3_access_key and settings.offsite_s3_secret_key):
        print("还没配异地备份的下载密钥（YOUJU_OFFSITE_S3_*），跳过")
        return 0
    try:
        report = offsite.pull(get_settings())
    except BackupError as exc:
        print(f"拉异地备份失败：{exc}")
        return 1
    print(
        f"本机已有最新的加密备份 {report.target}（这次下了 {report.bytes} 字节）；"
        f"删掉 {report.pruned} 份过期的"
    )
    return 0


def _cmd_uptime_check(args: argparse.Namespace) -> int:
    """从服务器外面（2.0 的本机）每 5 分钟看一次服务器的 /health：连续 2 次不通就提醒到群里，
    恢复了再说一声；状态记在 --state 文件里（同一次故障只提醒一次）。提醒真发出去了才记成
    "已提醒"：发送失败或没配告警，下一次照样发；恢复的消息没发出去也一样，下次检查通过时再发。
    发送失败不一定没送到（比如机器人收到了、回包超时）：那样会多发一次"不通"，或者下一次就恢复了时
    群里收不到"恢复了"——宁可多发一次，不能整次故障都没人知道。退出码只看服务器通不通。"""
    import json as _json

    import httpx

    from youju.alerts import send_alert

    url = args.url.rstrip("/") + "/health"
    healthy, reason = True, ""
    # 接口服务和定时任务服务各看一次（Caddy 把 /health/worker 转给 worker 的 /health）
    for path, name in (("/health", "接口"), ("/health/worker", "定时任务")):
        try:
            response = httpx.get(args.url.rstrip("/") + path, timeout=10, trust_env=False)
            ok = response.status_code == 200 and response.json().get("status") == "ok"
            if not ok:
                healthy, reason = False, f"{name} HTTP {response.status_code}"
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            healthy, reason = False, f"{name} {type(exc).__name__}"
        if not healthy:
            break
    try:
        noted = _json.loads(args.state.read_text(encoding="utf-8"))
        # 文件被改坏了（不是字典、次数不是数）也当作没有记录：不然一不通就崩，整次故障都不提醒
        fails = max(0, int(noted.get("fails", 0)))
        state = {"fails": fails, "alerted": noted.get("alerted") is True}
    except (OSError, ValueError, TypeError, AttributeError, OverflowError):
        state = {"fails": 0, "alerted": False}
    sent = True  # 这次要发的提醒发出去了没有（不用发时算发了）
    if healthy:
        if state["alerted"]:
            sent = send_alert(f"服务器恢复了：{url} 健康检查通过")
        # 恢复的消息没发出去：群里最后看到的还是"不通"，留着"已提醒"，下次检查通过时再发
        state = {"fails": 0, "alerted": state["alerted"] and sent is not True}
    else:
        state["fails"] += 1
        if state["fails"] >= 2 and not state["alerted"]:
            sent = send_alert(f"服务器连续 {state['fails']} 次健康检查不通（{reason}）：{url}")
            state["alerted"] = sent is True
    args.state.write_text(_json.dumps(state), encoding="utf-8")
    print(f"{url}：{'正常' if healthy else '不通（' + reason + '）'}")
    if sent is False:
        print("提醒没发出去，下次再发")
    elif sent is None:
        print("没配置告警，提醒没发（配好以后照常提醒）")
    return 0 if healthy else 1


def _cmd_storage_export(args: argparse.Namespace) -> int:
    from youju import storage_move
    from youju.backup import BackupError

    env = get_settings().cloud_env
    if not env:
        print("没有设置 YOUJU_CLOUD_ENV")
        return 1
    prefixes = tuple(args.prefix) if args.prefix else storage_move.DEFAULT_PREFIXES
    try:
        if args.output:
            report = storage_move.export(env, args.output, prefixes, since_days=args.since_days)
        else:
            report = storage_move.export_and_upload(env, prefixes, since_days=args.since_days)
    except BackupError as exc:
        print(f"导出失败：{exc}")
        return 1
    print(f"已导出 {report.files}（{report.bytes} 字节，跳过 {report.skipped} 个）")
    print(f"导出包：{report.output}")
    return 0


def _cmd_storage_import(args: argparse.Namespace) -> int:
    from youju import storage_move
    from youju.backup import BackupError

    try:
        report = storage_move.import_archive(args.file)
    except (BackupError, OSError) as exc:
        print(f"导入失败：{exc}")
        return 1
    print(
        f"已导入 {report.files}（{report.bytes} 字节，已有或不合规跳过 {report.skipped} 个，"
        f"内容不一样用包里的覆盖 {report.replaced} 个）"
    )
    if report.unreadable:
        print(
            f"有 {len(report.unreadable)} 个已有文件读不出来，没覆盖、原文件留着，要人看："
            + "、".join(report.unreadable[:20])
        )
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="youju", description="有据数据底座命令行")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("db-upgrade", help="把数据库迁移到最新结构").set_defaults(func=_cmd_db_upgrade)

    from youju.govsites.cli import register as register_coverage

    register_coverage(sub)

    p = sub.add_parser("import-sources", help="从全国来源清单 CSV 导入来源")
    p.add_argument("--csv", type=Path, help="默认 docs/数据来源/全国来源清单_P0_v1.csv")
    p.add_argument(
        "--only-new",
        action="store_true",
        help="库里已有的网址一律不碰（全国覆盖分批上线用，不改已经在收的来源）",
    )
    p.add_argument("--dry-run", action="store_true", help="只数一数、列出库里已有的网址，不写库")
    p.set_defaults(func=_cmd_import_sources)

    p = sub.add_parser("crawl", help="检查来源列表页，发现新条目")
    p.add_argument("--source-id", type=int, action="append", help="只检查指定来源，可重复")
    p.add_argument("--province", help="只检查某个省份（国家级来源填“国家”）")
    p.add_argument("--limit", type=int, help="最多检查多少个来源")
    p.add_argument("--workers", type=int, help="同时抓取的网站数")
    p.add_argument("--include-disabled", action="store_true", help="也检查未启用的来源")
    p.add_argument(
        "--skip-blocked",
        action="store_true",
        help="跳过网站明确拒绝过的来源（防护拦截、robots 禁止）",
    )
    p.set_defaults(func=_cmd_crawl)

    p = sub.add_parser("fetch-details", help="抓取尚无详情或到期重试的政府文件")
    p.add_argument("--limit", type=int, default=50, help="最多处理多少份文件，默认 50")
    p.add_argument("--source-id", type=int, help="只处理指定来源")
    p.add_argument("--workers", type=int, help="同时抓取的网站数")
    p.add_argument("--since", type=date.fromisoformat, help="只处理此发布日期以来的文件")
    p.add_argument(
        "--notices-only", action="store_true", help="只处理标题含申报/征集/推荐/遴选/认定的文件"
    )
    p.set_defaults(func=_cmd_fetch_details)

    p = sub.add_parser(
        "backfill-titles",
        help="用详情页的完整标题补全列表页截断的历史标题（默认只预览，加 --apply 才写入）",
    )
    p.add_argument("--apply", action="store_true", help="写入；不加只预览")
    p.add_argument("--limit", type=int, default=500, help="最多处理多少份，默认 500")
    p.add_argument("--source-id", type=int, help="只处理指定来源")
    p.add_argument("--since", type=date.fromisoformat, help="只处理此发布日期以来的文件")
    p.add_argument("--after-id", type=int, help="只处理编号大于此值的文件（分批时接着上一批）")
    p.add_argument("--workers", type=int, help="同时抓取的网站数")
    p.set_defaults(func=_cmd_backfill_titles)

    p = sub.add_parser(
        "rescan-list-details",
        help="一次性：重抓还没读出企业名的名单详情，补上按新规则才认得出的附件"
        "（默认只预览，加 --apply 才写入）",
    )
    p.add_argument("--apply", action="store_true", help="写入（只追加新认出的附件）；不加只预览")
    p.add_argument("--limit", type=int, default=200, help="最多检查多少份，默认 200")
    p.add_argument(
        "--host-suffix",
        action="append",
        help="只查这些网站后缀（如 .henan.gov.cn，可重复）；默认是附件文件服务器服务的省份",
    )
    p.set_defaults(func=_cmd_rescan_list_details)

    p = sub.add_parser(
        "refetch-redacted",
        help="一次性：重抓被旧的正文脱敏规则吞了字（邮箱、座机前面的截止日期、单位名）的文件详情"
        "（默认只预览，加 --apply 才写入）",
    )
    p.add_argument("--apply", action="store_true", help="写入（只改正文）；不加只预览")
    p.add_argument(
        "--count",
        action="store_true",
        help="只统计有多少份要重新打开看（只读，不打开网页；要把正文全过一遍，2 万份约 1 分钟）",
    )
    p.add_argument("--limit", type=int, help="最多检查多少份，默认 200（带 --ids、--batch 时不看）")
    which = p.add_mutually_exclusive_group()
    which.add_argument("--after-id", type=int, help="只处理编号大于此值的文件（分批时接着上一批）")
    which.add_argument(
        "--ids",
        type=_id_list,
        help="只处理这几份（逗号隔开，不看 --limit）：重试没打开的，编号见输出的 retry 那一行",
    )
    p.add_argument(
        "--batch",
        help="写入时必带：照抄这一批预览那一行的 batch=…（写入命令就是预览那条加"
        " --apply --batch …）；只写预览过的那一批，这一批的文件或正文和预览时不一样就什么都不做",
    )
    p.add_argument("--workers", type=int, help="同时抓取的网站数")
    p.set_defaults(func=_cmd_refetch_redacted)

    p = sub.add_parser(
        "refetch-bodies",
        help="一次性：重新打开原网页，按现在的规则重取正文，换掉混进网页导航等字样的正文"
        "（默认只预览，加 --apply 才写入）",
    )
    p.add_argument(
        "--host", action="append", help="只查这个网站（主机名，如 kjt.hubei.gov.cn，可重复）"
    )
    p.add_argument("--source-id", type=int, action="append", help="只查这个来源（可重复）")
    p.add_argument(
        "--apply",
        action="store_true",
        help="写入（换正文和抓取时间，删掉按旧正文做的后台 AI 复查、下一轮重查）；不加只预览",
    )
    p.add_argument(
        "--include-changed",
        action="store_true",
        help="不只是去掉开头结尾网页字样的（原网页改过、以前没取到正文）也换；先看预览再加",
    )
    p.add_argument("--limit", type=int, default=200, help="最多检查多少份，默认 200")
    p.add_argument("--after-id", type=int, help="只查编号大于此值的（分批时接着上一批）")
    p.add_argument("--workers", type=int, help="同时抓取的网站数")
    p.add_argument(
        "--survey",
        action="store_true",
        help="只读、不联网：按来源数正文带网页字样（当前位置、扫一扫、打印等）的份数，挑要重抓的网站",
    )
    p.set_defaults(func=_cmd_refetch_bodies)

    p = sub.add_parser("extract-deadlines", help="从已抓取正文生成待核对截止候选")
    p.add_argument("--since", type=date.fromisoformat, help="只处理此发布日期以来的文件")
    p.set_defaults(func=_cmd_extract_deadlines)
    p = sub.add_parser("deadline-excerpts", help="只读检查截止摘录来源与拦下原因")
    p.add_argument("--sample", type=int, default=50)
    p.set_defaults(func=_cmd_deadline_excerpts)

    p = sub.add_parser("deadline-verify-queue", help="生成截止核对清单")
    p.add_argument("--days", type=int, default=7, choices=range(8))
    p.add_argument("--out", type=Path)
    p.set_defaults(func=_cmd_deadline_verify_queue)
    p = sub.add_parser("deadline-verify-apply", help="校验并写回截止核对结果")
    p.add_argument("file", type=Path)
    p.add_argument("--apply", action="store_true")
    p.set_defaults(func=_cmd_deadline_verify_apply)

    p = sub.add_parser("deadline-verify-auto", help="自动核对规则和 AI 一致的截止")
    p.add_argument("--apply", action="store_true")
    p.add_argument(
        "--in-round",
        action="store_true",
        help="只由 round.sh 传：这一轮已经拿着每轮任务的锁；手工跑不要传（会先拿锁，拿不到就跳过）",
    )
    p.set_defaults(func=_cmd_deadline_verify_auto)
    p = sub.add_parser("deadline-verify-sample", help="生成独立抽查清单")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--rate", type=float, default=0.05)
    p.add_argument("--min", dest="minimum", type=int, default=5)
    p.add_argument("--seed", type=int)
    p.add_argument("--out", type=Path)
    p.set_defaults(func=_cmd_deadline_verify_sample)
    p = sub.add_parser("deadline-verify-spotcheck", help="独立抽查，默认演练")
    p.add_argument("file", type=Path)
    p.add_argument("--apply", action="store_true")
    p.set_defaults(func=_cmd_deadline_verify_spotcheck)

    p = sub.add_parser("deadline-verify-stats", help="只读统计截止核对结果")
    p.add_argument("--since", type=date.fromisoformat, help="按北京时间核对日期起算（含当天）")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_deadline_verify_stats)

    sub.add_parser(
        "repost-groups",
        help="把同一份部里通知的各地版本归成转发组（待人工确认；所有组必须人工确认）",
    ).set_defaults(func=_cmd_repost_groups)

    p = sub.add_parser("extract-fields", help="从申报通知正文生成支持方式和申报对象候选")
    p.add_argument("--since", type=date.fromisoformat, help="只处理此发布日期以来的文件")
    p.set_defaults(func=_cmd_extract_fields)

    p = sub.add_parser("ai-check", help="AI 做类型判断和截止抽取，和规则互相印证（没配密钥时跳过）")
    p.add_argument("--limit", type=int, default=300, help="本轮最多检查多少份文件")
    p.add_argument(
        "--due-first",
        type=_non_negative,
        metavar="DAYS",
        help="先补跑 DAYS 天内截止的待核对候选所在的文件（AI 还没抽过截止的），再查其他文件；"
        "合计不超过 --limit。只写 AI 记录，不改候选的核对状态",
    )
    p.set_defaults(func=_cmd_ai_check)

    p = sub.add_parser(
        "ai-recheck-deadlines",
        help="旧版本的 AI 截止检查重跑一遍（新结果覆盖旧结果、不删数据）；"
        "不加 --apply 只清点、估费用",
    )
    p.add_argument("--days", type=_positive, default=90, help="只重跑近多少天发布的文件（默认 90）")
    p.add_argument("--limit", type=_positive, default=300, help="这次最多重跑多少份（默认 300）")
    p.add_argument(
        "--apply", action="store_true", help="真的调模型重跑；会覆盖线上已有的 AI 截止检查结果"
    )
    p.set_defaults(func=_cmd_ai_recheck_deadlines)

    p = sub.add_parser(
        "extract-conditions",
        help="后台模型从申报通知正文抽申报条件（每条带原文引用），送核对台；没配密钥时跳过",
    )
    p.add_argument("--limit", type=int, default=60, help="本轮最多抽取多少份通知")
    p.add_argument(
        "--due-days",
        type=_non_negative,
        default=30,
        metavar="DAYS",
        help="DAYS 天内截止的通知排在前面先抽（默认 30）",
    )
    p.set_defaults(func=_cmd_extract_conditions)

    p = sub.add_parser(
        "audit-deadlines",
        help="质检已发布的截止日期：规则回查全部，配了 AI 时再抽查一部分；存疑的提醒到群里",
    )
    p.add_argument("--sample", type=int, default=20, help="AI 本次最多抽查多少份文件")
    p.set_defaults(func=_cmd_audit_deadlines)

    sub.add_parser(
        "reclassify",
        help="按当前标题规则重算类型、项目类别和筛选标签（规则改了之后跑；admin 启动时自动跑）",
    ).set_defaults(func=_cmd_reclassify)

    p = sub.add_parser("backup", help="备份数据库：导出整库，上传到云托管对象存储，保留 30 天")
    p.add_argument("--output", type=Path, help="只导出到本机这个文件，不上传")
    p.set_defaults(func=_cmd_backup)

    p = sub.add_parser(
        "check-links",
        help="检查近 90 天文件的原网页还能不能打开（近 30 天的每天查；撤下的在小程序里提示）",
    )
    p.add_argument(
        "--limit", type=int, default=3000, help="这次最多检查几份（输出里还没轮到的不是 0 就调大）"
    )
    p.add_argument(
        "--until",
        type=_hhmm,
        help="北京时间 HH:MM 起不再开始新的检查（今天的这个时刻，已经过了就一份也不查）；"
        "不带就是开始后 60 分钟",
    )
    p.set_defaults(func=_cmd_check_links)

    p = sub.add_parser("backup-verify", help="只读校验最新备份的完整性和迁移版本")
    p.add_argument("--file", type=Path, help="校验本机备份文件，不从对象存储下载")
    p.set_defaults(func=_cmd_backup_verify)

    p = sub.add_parser("restore-drill", help="在临时库演练备份恢复，结束后删除临时库")
    p.add_argument("--file", type=Path, help="使用本机备份文件，不从对象存储下载")
    p.set_defaults(func=_cmd_restore_drill)

    p = sub.add_parser(
        "restore", help="把备份文件恢复到当前数据库（要已迁移到同一版本、而且是空的）"
    )
    p.add_argument("file", type=Path, help="备份文件（.jsonl.gz）")
    p.add_argument(
        "--fresh",
        action="store_true",
        help="目标是刚迁移好的空库：先删掉迁移写的种子行（别的表有数据就拒绝）",
    )
    p.set_defaults(func=_cmd_restore)

    p = sub.add_parser(
        "public-snapshot",
        help="公开内容快照：只导出通知、正文、附件文字、名单等公开内容（不含用户数据、密钥、日志），"
        "给本机测试用。自建以后在电脑上用 --output 导出成文件；不带 --output 是云托管时的做法"
        "（上传到对象存储 public-snapshots/，保留 7 天）",
    )
    p.add_argument("--output", type=Path, help="只导出到本机这个文件，不上传")
    p.set_defaults(func=_cmd_public_snapshot)

    p = sub.add_parser(
        "restore-public",
        help="把公开内容快照导入当前数据库（本机测试用；要已迁移到快照的版本、公开内容表是空的）",
    )
    p.add_argument("file", type=Path, help="公开快照文件（youju-public-日期.jsonl.gz）")
    p.set_defaults(func=_cmd_restore_public)

    p = sub.add_parser(
        "archive-logs", help="把之前每天的访问日志归档到云托管对象存储，保留 190 天，删掉过期的"
    )
    p.add_argument("--output", type=Path, help="只写到本机这个目录，不上传")
    p.set_defaults(func=_cmd_archive_logs)

    p = sub.add_parser(
        "log-uid", help="算出某个 openid 在访问日志里的用户编号（查某个用户的日志用）"
    )
    p.add_argument("openid")
    p.set_defaults(func=_cmd_log_uid)

    p = sub.add_parser(
        "safety-probe",
        help="开放前量一量微信内容安全会不会误拦政府原文（只读，只能在云托管 admin 容器里跑）",
    )
    p.add_argument("--openid", required=True, help="两小时内访问过小程序的人（一般是创始人自己）")
    p.add_argument("--notices", type=int, default=30, choices=range(1, 91), metavar="1-90")
    p.set_defaults(func=_cmd_safety_probe)

    p = sub.add_parser(
        "triage-feedback",
        help="纠错分诊：用规则和 AI 复查纠错对应文件已发布的截止日期（纠错内容不发给 AI）",
    )
    p.add_argument("--limit", type=int, default=50, help="本轮最多分诊多少条纠错")
    p.set_defaults(func=_cmd_triage_feedback)

    p = sub.add_parser(
        "try-source", help="试跑一个栏目网址：抓一次列表页、识别条目、给出登记建议（不写数据库）"
    )
    p.add_argument("url", help="政府网站栏目列表页网址（域名以 .gov.cn 结尾）")
    p.add_argument("--ai-rule", action="store_true", help="通用规则识别出来了也让 AI 写抓取规则")
    p.set_defaults(func=_cmd_try_source)

    p = sub.add_parser(
        "source-list-api",
        help="给已有来源配上或去掉列表接口（列表由页面脚本从公开接口取数时用）；"
        "先试跑一次接口，加 --apply 才写入",
    )
    p.add_argument("source_id", type=int, help="来源编号")
    which = p.add_mutually_exclusive_group(required=True)
    which.add_argument("--channel", help="栏目编号：栏目页脚本里 var channelId = '…' 的值")
    which.add_argument("--clear", action="store_true", help="去掉列表接口，改回抓栏目页")
    p.add_argument(
        "--kind",
        default="hunan_search",
        choices=["hunan_search"],
        help="接口种类，默认 hunan_search",
    )
    p.add_argument("--apply", action="store_true", help="写入；不加只试跑")
    p.set_defaults(func=_cmd_source_list_api)

    p = sub.add_parser(
        "parse-lists",
        help="补详情并解析政府名单表格和附件（单次最多200个附件，另按现在的规则最多重读100个）",
    )
    p.add_argument(
        "--since",
        type=date.fromisoformat,
        default=date(2026, 7, 1),
        help="发布日期起点，默认2026-07-01",
    )
    p.set_defaults(func=_cmd_parse_lists)

    p = sub.add_parser("compare-lists", help="把客户名单与公开名单数据逐家比对并导出 Excel")
    p.add_argument("file", type=Path, help="客户名单文件（.xlsx 或 .csv）")
    p.add_argument("-o", "--output", type=Path, required=True, help="输出 Excel 文件")
    p.set_defaults(func=_cmd_compare_lists)

    p = sub.add_parser(
        "quality-sample", help="生成数据质量抽检表（CSV）：抽样并先做程序核对，其余由人工看"
    )
    p.add_argument("--kind", choices=("notices", "compare"), required=True, help="通知或名单比对")
    p.add_argument("--n", type=_positive, default=200, help="抽多少条，默认 200")
    p.add_argument("--seed", type=int, default=1, help="抽样种子，同一种子同一份结果，默认 1")
    p.add_argument("--out", type=Path, required=True, help="输出 CSV 文件")
    p.set_defaults(func=_cmd_quality_sample)

    p = sub.add_parser("track-clients", help="按客户画像生成多客户在报项目跟进表")
    p.add_argument("file", type=Path, help="客户画像文件（.xlsx 或 .csv）")
    p.add_argument("-o", "--output", type=Path, required=True, help="输出 Excel 文件")
    p.set_defaults(func=_cmd_track_clients)

    sub.add_parser("report", help="打印来源健康和条目统计").set_defaults(func=_cmd_report)
    p = sub.add_parser("weekly-digest", help="生成固定模板政策周报或临期提醒草稿，供人工复制发布")
    p.add_argument("--profile", help="方案名称；未指定时生成全部启用方案")
    p.add_argument(
        "--kind",
        choices=("weekly", "reminder"),
        default="weekly",
        help="weekly：周报（默认）；reminder：临期提醒，列出未来 7 天内截止且已核对的申报通知",
    )
    p.add_argument(
        "--week",
        type=date.fromisoformat,
        help="统计周的周一，例如 2026-09-28；临期提醒只能是本周周一，留空即本周",
    )
    p.add_argument(
        "--scheduled",
        action="store_true",
        help="仅生成今天安排的方案（供定时任务用）；临期提醒周四至周日运行，本周已生成的跳过",
    )
    p.set_defaults(func=_cmd_weekly_digest)
    p = sub.add_parser(
        "daily-report",
        help="运维日报：运行情况、待办和 AI 用量发到群里，配了 AI 时附上建议先核对的通知",
    )
    p.add_argument("--dry-run", action="store_true", help="只打印，不发到群里")
    p.set_defaults(func=_cmd_daily_report)
    sub.add_parser(
        "notify", help="发送一次性订阅提醒；未设置 YOUJU_SEND_WX_MESSAGES=true 时只演练"
    ).set_defaults(func=_cmd_notify)
    sub.add_parser(
        "cleanup", help="按保存期限删除埋点、纠错和已用完的订阅授权；旧的奖励资格凭据一律删除"
    ).set_defaults(func=_cmd_cleanup)
    sub.add_parser("rewards-reconcile", help="补发漏掉的截止线索奖励").set_defaults(
        func=_cmd_rewards_reconcile
    )
    p = sub.add_parser("rewards-revoke", help="收回一笔奖励的未用时间（开关关闭后仍可运行）")
    p.add_argument("--reward-id", type=int, required=True, help="奖励流水编号")
    p.add_argument(
        "--reason",
        type=_reward_revoke_reason,
        required=True,
        help="收回原因，6–100 字；用户能在自己的奖励记录里看到这句话",
    )
    p.add_argument("--dry-run", action="store_true", help="只打印，不写入")
    p.set_defaults(func=_cmd_rewards_revoke)
    sub.add_parser("pay-run", help="支付补单、退款及发货通知（关闭后处理未完结订单）").set_defaults(
        func=_cmd_pay
    )
    sub.add_parser(
        "pay-reconcile", help="前一天支付日账单对账（关闭后只在那天有本地订单时对账）"
    ).set_defaults(func=_cmd_pay)
    p = sub.add_parser(
        "pay-refund",
        help="负责人按规则退款：系统故障或停止服务按剩余天数退，重复扣款全额退（开关关闭后仍可运行）",
    )
    which = p.add_mutually_exclusive_group(required=True)
    which.add_argument("--order-id", type=int, help="订单编号（用户订单页上的订单号）")
    which.add_argument(
        "--all-active", action="store_true", help="停止服务：使用期还没用完的所有订单"
    )
    how = p.add_mutually_exclusive_group(required=True)
    how.add_argument("--remaining", action="store_true", help="按剩余天数退（不足一天按一天）")
    how.add_argument("--full", action="store_true", help="全额退")
    p.add_argument(
        "--reason", type=_refund_reason, required=True, help="退款原因，6–100 字，记在订单上"
    )
    p.add_argument(
        "--extra-days",
        type=int,
        choices=range(0, 91),
        metavar="0-90",
        help="此前因系统故障不能用、又没有延长补上的天数，核实后加进去一起退"
        "（只对 --order-id --remaining 有用）",
    )
    p.add_argument("--dry-run", action="store_true", help="只打印要退哪些、退多少，不写入")
    p.set_defaults(func=_cmd_pay_refund)
    p = sub.add_parser(
        "pay-refund-due",
        help="核实一笔苹果手机付款的订单应当退款（苹果问询照它答建议退款）；--clear 清除"
        "（开关关闭后仍可运行）",
    )
    p.add_argument("--order-id", type=int, required=True, help="订单编号（用户订单页上的订单号）")
    mark = p.add_mutually_exclusive_group(required=True)
    mark.add_argument(
        "--reason",
        type=_refund_reason,
        help="核实的原因，6–100 字，记在订单上"
        "（只写情形，如“系统故障三天不能用”，不写姓名、证件号、联系方式）",
    )
    mark.add_argument("--clear", action="store_true", help="清除标记")
    p.add_argument("--dry-run", action="store_true", help="只打印，不写入")
    p.set_defaults(func=_cmd_pay_refund_due)
    p = sub.add_parser(
        "pay-recheck",
        help="核对一张已关闭（48 小时查不到付款结果）、人工或待确认的订单：向微信查一次，"
        "付了款就开通、退完了记已退款（开关关闭后仍可运行）",
    )
    p.add_argument("--order-id", type=int, required=True, help="订单编号（用户订单页上的订单号）")
    p.add_argument("--dry-run", action="store_true", help="只查单、打印微信那边的状态，不写入")
    p.set_defaults(func=_cmd_pay_recheck)
    p = sub.add_parser(
        "advisor-run",
        help="处理顾问技能包任务（开关关闭时跳过）；AI 任务在 50 秒里每隔 3 秒领一次新的",
    )
    p.add_argument("--once", action="store_true", help="只把现在排着的处理完就退出，不等新任务")
    p.set_defaults(func=_cmd_advisor_run)
    sub.add_parser(
        "ai-heartbeat", help="写 admin 的 AI 设置心跳；两个服务设置不一致时提醒（D-075）"
    ).set_defaults(func=_cmd_ai_heartbeat)
    sub.add_parser(
        "ai-eligibility",
        help="重算最近 30 分钟有变化的文件能不能做 AI 解读（D-075，列表行的按钮用）",
    ).set_defaults(func=_cmd_ai_eligibility, all=False)
    sub.add_parser(
        "ai-eligibility-rebuild",
        help="全部文件重算能不能做 AI 解读（每天夜里；手动改过来源级别后也跑一次）",
    ).set_defaults(func=_cmd_ai_eligibility, all=True)
    p = sub.add_parser(
        "cache-attachments",
        help="下载申报通知近 180 天、政策近 90 天的附件存到对象存储，供小程序直接打开；"
        "清理过期的副本",
    )
    p.add_argument("--limit", type=int, default=100, help="本轮最多下载几个（1–500，默认 100）")
    p.add_argument("--retry-failed", action="store_true", help="没存成的不等重试时间，本轮就重试")
    p.set_defaults(func=_cmd_cache_attachments)
    p = sub.add_parser(
        "list-evidence",
        help="查名单站内闭环：读名单附件，找到每条条目在原文里的那一行（只存命中行）；"
        "不加 --apply 只看份数",
    )
    p.add_argument("--limit", type=int, default=30, help="本轮最多读几份（默认 30）")
    p.add_argument("--apply", action="store_true", help="真正下载、读取、写入（不加只看份数）")
    p.set_defaults(func=_cmd_list_evidence)
    p = sub.add_parser(
        "attachment-texts",
        help="只取附件文字（站内阅读用，不存副本、不访问对象存储）：还没取过的补取（新的先取），"
        "清理超出范围的；每轮抓取补完详情后跑一次，另一个附件任务正在跑时这次跳过（不算失败）",
    )
    p.add_argument("--limit", type=int, default=200, help="本轮最多下载几个（1–2000，默认 200）")
    p.add_argument(
        "--now",
        type=date.fromisoformat,
        help="按这一天算候选范围（本机用旧数据副本实测时用，默认今天）",
    )
    p.add_argument("--retry-pending", action="store_true", help="上次网络等暂时问题没取到的也重试")
    p.set_defaults(func=_cmd_attachment_texts)
    p = sub.add_parser(
        "attachment-text-report",
        help="附件读入第一步的实测统计（只读）：各格式能读的比例、原因、超过 2.4 万字的份数、抽样",
    )
    p.add_argument("--now", type=date.fromisoformat, help="按这一天算候选范围（默认今天）")
    p.add_argument("--sample", type=int, default=30, help="抽几份申报通知（默认 30）")
    p.add_argument("--seed", type=int, default=20261020, help="抽样的随机种子（固定才能复现）")
    p.add_argument(
        "--json", action="store_true", help="输出 JSON（中文转成 \\uXXXX，容器终端里用）"
    )
    p.add_argument("--worksheet", type=Path, help="把抽样核对表（Markdown）写到这个文件")
    p.set_defaults(func=_cmd_attachment_text_report)
    p = sub.add_parser(
        "recheck-attachments",
        help="按现在的规则重新检查已存的附件副本，不合格的不再提供并从对象存储删掉（规则收紧后跑一次）",
    )
    p.add_argument("--dry-run", action="store_true", help="只检查、报告，不改表、不删文件")
    p.set_defaults(func=_cmd_recheck_attachments)
    p = sub.add_parser(
        "settle-missing-copies",
        help="从标准输入读对象存储清单（scripts/attachment_listing.py 生成），核对删不掉、"
        "清单里也没有的附件副本；加 --apply 才留档并结算",
    )
    p.add_argument("--apply", action="store_true", help="照常删除，证据齐全的留档后结算")
    p.set_defaults(func=_cmd_settle_missing_copies)
    p = sub.add_parser(
        "advisor-orphans",
        help="巡检批量工具的结果文件：找出对象存储里有、但没有任何记录指向的；"
        "默认只报个数，加 --delete 才删",
    )
    p.add_argument(
        "--delete", action="store_true", help="删掉找到的文件（删不掉的记进待删表，清理会重试）"
    )
    p.add_argument(
        "--alert",
        action="store_true",
        help="找到时发一条提醒到群里（给定时任务用，可和 --delete 同用）",
    )
    p.set_defaults(func=_cmd_advisor_orphans)

    p = sub.add_parser("alert", help="发送一条定时任务文本提醒")
    p.add_argument("text", help="提醒正文")
    p.set_defaults(func=_cmd_alert)

    p = sub.add_parser("alert-probe", help="只读检查告警配置；显式--send才发受控测试消息")
    p.add_argument("--send", action="store_true", help="向已配置的接收端提交一条验收消息")
    p.add_argument("--probe-id", help="可选的验收标记（6至64位字母、数字、下划线或连字符）")
    p.set_defaults(func=_cmd_alert_probe)

    p = sub.add_parser("check-sources", help="检查今天（北京时间零点起）全部启用栏目的成功率")
    p.add_argument("--job", action="store_true", help=argparse.SUPPRESS)
    p.add_argument(
        "--streaks",
        action="store_true",
        help="另外提醒今天正好连续没抓到第 3、7、14、30 天（之后每满 30 天）的栏目（只给早轮用）",
    )
    p.set_defaults(func=_cmd_check_sources)

    p = sub.add_parser("sync-setup", help="（本机）建同步变更表和触发器，可以重复执行")
    p.set_defaults(func=_cmd_sync_setup)
    p = sub.add_parser(
        "sync-server-setup",
        help="（服务器）建好收同步的进度表、抬好编号下限（要建表权限；up 用迁移的账号跑，可重复）",
    )
    p.set_defaults(func=_cmd_sync_server_setup)
    p = sub.add_parser("sync-push", help="（本机）把公开数据的变更推到服务器")
    p.add_argument("--full", action="store_true", help="整表全推一遍，再删掉服务器上多出来的行")
    p.add_argument("--no-prune", action="store_true", help="全推时不删服务器上多出来的行")
    p.add_argument("--tables", help="全推时只推这几张表（逗号分隔）")
    p.add_argument("--mark-synced", action="store_true", help="起步导入后：把服务器进度设成本机的")
    p.add_argument("--max-batches", type=int, default=None, help="这次最多推几批")
    p.add_argument("--dry-run", action="store_true", help="全推时只数服务器上多出来的行，不改")
    p.add_argument("--force", action="store_true", help="全推要删很多行时也照删（先 --dry-run）")
    p.set_defaults(func=_cmd_sync_push)
    p = sub.add_parser("sync-status", help="同步状态：待推的变更、两边各表条数差")
    p.set_defaults(func=_cmd_sync_status)
    p = sub.add_parser("sync-watch", help="（服务器）本机超过 3 小时没来同步就提醒到群里")
    p.set_defaults(func=_cmd_sync_watch)
    p = sub.add_parser("sync-export", help="（服务器）导出同步的表，给本机起步导入")
    p.add_argument("--output", type=Path, required=True)
    p.set_defaults(func=_cmd_sync_export)
    p = sub.add_parser("sync-import", help="（本机）导入服务器导出的文件（同步的表要是空的）")
    p.add_argument("--file", type=Path, required=True)
    p.set_defaults(func=_cmd_sync_import)
    p = sub.add_parser(
        "takedown-carry",
        help="（首发前搬家，D-127）apply：把云托管上已下架的网址写进拦截表、本机同网址的文件整组下架；"
        "check：只读，看清单里的网址还有没有对用户可见的文件",
    )
    p.add_argument("action", choices=["apply", "check"])
    p.add_argument(
        "--file", type=Path, required=True, help="云托管导出脚本给的下架清单（JSON Lines）"
    )
    p.add_argument(
        "--origin",
        choices=["d127", "emergency"],
        default="d127",
        help="清单从哪来：d127 云托管导出（写拦截表）；emergency 服务器紧急下架导出"
        "（emergency-takedown export，只正式下架本机已有的，不写拦截表）",
    )
    p.set_defaults(func=_cmd_takedown_carry)
    p = sub.add_parser(
        "emergency-takedown",
        help="（服务器）电脑不在线时紧急下架：find 找文件；add 下架（整组不对外）；lift 撤销；"
        "list 看记录；export 写成下架清单带回本机；settle 本机接手的自动撤销（每小时）",
    )
    p.add_argument("action", choices=["find", "add", "lift", "list", "export", "settle"])
    p.add_argument("target", nargs="?", default="", help="文件编号；find 也可以是网址或标题里的字")
    p.add_argument(
        "--reason",
        help="add 的原因：complaint 侵权投诉、authority 主管部门要求、error 内容有误、other 其他",
    )
    p.add_argument("--note", default="", help="说明（最多 300 字；不带回本机）")
    p.add_argument(
        "--note-stdin", action="store_true", help="说明从标准输入读（服务器脚本在提示里问）"
    )
    p.add_argument("--by", default="", help="操作人（不写记作“服务器命令行”）")
    p.add_argument("--all", action="store_true", help="list 连撤销了的一起列")
    p.add_argument("--notes", action="store_true", help="list 显示说明（默认不显示）")
    p.set_defaults(func=_cmd_emergency_takedown)
    p = sub.add_parser(
        "archive-export",
        help="（首发前搬家，D-127）把下载好的整库备份、交易记录分别用 age 公钥加密，"
        "存到本机存储和异地 archive/，到期日写进文件名（整库 30 天，交易记录 3650 天）",
    )
    p.add_argument("--dir", type=Path, required=True, help="export-fetch 下载到的目录")
    p.set_defaults(func=_cmd_archive_export)
    p = sub.add_parser(
        "archive-prune",
        help="（服务器，每天）删掉 archive/ 下到期的存档（本机存储和异地），"
        "记进 archive/deletions.jsonl",
    )
    p.set_defaults(func=_cmd_archive_prune)
    p = sub.add_parser(
        "cloudrun-gone",
        help="（首发前搬家，D-127）记下云托管里的数据库已经删了（注销环境或手动删），"
        "archive-prune 不再提醒",
    )
    p.add_argument("--how", required=True, choices=["deregistered", "deleted"])
    p.set_defaults(func=_cmd_cloudrun_gone)
    p = sub.add_parser(
        "export-fetch",
        help="（首发前搬家，D-127）按云托管导出的清单下载：日志、附件副本进存储，"
        "整库备份和下架清单进 --dir",
    )
    p.add_argument(
        "--url",
        default=os.environ.get("YOUJU_EXPORT_URL", ""),
        help="清单的下载链接；不写就读环境变量 YOUJU_EXPORT_URL"
        "（youju-shared.sh 这样传，链接不进命令行）",
    )
    p.add_argument("--sha256", required=True, help="清单的 SHA-256")
    p.add_argument(
        "--dir", type=Path, required=True, help="放整库备份、下架清单的目录（只有 root 能进）"
    )
    p.set_defaults(func=_cmd_export_fetch)
    p = sub.add_parser("offsite-backup", help="（服务器）把当天的整库备份加密后传到异地存储")
    p.set_defaults(func=_cmd_offsite_backup)
    p = sub.add_parser("offsite-pull", help="（本机）把异地最新的加密备份下到本机再留一份")
    p.set_defaults(func=_cmd_offsite_pull)
    p = sub.add_parser("storage-export", help="（切换）把对象存储里要搬的文件打成一个包")
    p.add_argument("--prefix", action="append", help="只导出这个前缀（可写多次）")
    p.add_argument("--output", type=Path, help="写到本机这个文件；不写就传回对象存储 exports/")
    p.add_argument("--since-days", type=int, help="只搬这么多天以内的（整库备份用，如 7）")
    p.set_defaults(func=_cmd_storage_export)
    p = sub.add_parser("storage-import", help="（切换）把导出包按原路径写进现在的存储")
    p.add_argument("--file", type=Path, required=True)
    p.set_defaults(func=_cmd_storage_import)
    p = sub.add_parser("uptime-check", help="（本机）从外面看服务器的 /health，不通就提醒")
    p.add_argument("--url", required=True, help="服务器地址，如 https://api.example.com")
    p.add_argument("--state", type=Path, default=Path(tempfile.gettempdir()) / "youju-uptime.json")
    p.set_defaults(func=_cmd_uptime_check)

    p = sub.add_parser("serve", help="启动 API 服务")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.set_defaults(func=_cmd_serve)

    from youju.jobs import JOB_NAMES

    p = sub.add_parser("job-start", help="记录定时任务开始（记账失败不阻断任务）")
    p.add_argument("job", choices=JOB_NAMES)
    p.set_defaults(func=_cmd_job_start)
    p = sub.add_parser("job-finish", help="记录定时任务结束")
    p.add_argument("id", type=int)
    p.add_argument("code", type=int)
    p.set_defaults(func=_cmd_job_finish)

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # 本项目的日志一律按 INFO 输出到容器日志：basicConfig 在已有日志处理器时什么都不做，这里单独设
    logging.getLogger("youju").setLevel(logging.INFO)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
