from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext

from youju.models import Base


def test_migrations_match_models(db_engine) -> None:
    """迁移脚本建出的表结构必须和模型定义一致，防止改了模型忘记写迁移。"""
    with db_engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == []


def _versions(conn) -> list[str]:
    from sqlalchemy import text

    return sorted(conn.scalars(text("SELECT version_num FROM alembic_version")))


def _set_versions(conn, versions: list[str]) -> None:
    """alembic_version 一行一个迁移号（主键）：整表换掉再逐行写回，代码有多个 head 时也成立。"""
    from sqlalchemy import text

    conn.execute(text("DELETE FROM alembic_version"))
    for version in versions:
        conn.execute(text("INSERT INTO alembic_version (version_num) VALUES (:v)"), {"v": version})


def _code_heads() -> list[str]:
    from alembic.script import ScriptDirectory

    from youju.migrations import alembic_config

    from .conftest import TEST_DB_URL

    return sorted(ScriptDirectory.from_config(alembic_config(TEST_DB_URL)).get_heads())


def test_upgrade_skips_when_the_database_is_ahead_of_the_code(db_engine) -> None:
    """库里的迁移号这版代码不认识（刚把 admin 回退到旧版本）：不迁移、不报错，返回两边的迁移号；
    原来 alembic 报"找不到这个版本"，启动脚本直接退出，回退的 admin 起不来。"""
    from youju.migrations import AheadOfCode, upgrade

    from .conftest import TEST_DB_URL

    with db_engine.begin() as conn:
        saved = _versions(conn)
        _set_versions(conn, ["9999_future"])
    try:
        assert upgrade(TEST_DB_URL) == AheadOfCode(
            unknown=["9999_future"], known=[], code_heads=_code_heads()
        )
        with db_engine.connect() as conn:
            assert _versions(conn) == ["9999_future"]
    finally:
        with db_engine.begin() as conn:
            _set_versions(conn, saved)
    # 恢复后照常：已是最新结构，什么也不做
    assert upgrade(TEST_DB_URL) is None
    with db_engine.connect() as conn:
        assert _versions(conn) == saved == _code_heads()


def test_upgrade_reports_known_heads_when_heads_are_mixed(db_engine) -> None:
    """库里有两个迁移号、一个这版代码认识、一个不认识：一样不迁移，提醒里两个都写出来。"""
    from youju.migrations import upgrade

    from .conftest import TEST_DB_URL

    with db_engine.begin() as conn:
        saved = _versions(conn)
        _set_versions(conn, [*saved, "9999_future"])
    try:
        ahead = upgrade(TEST_DB_URL)
        assert ahead is not None
        assert (ahead.unknown, ahead.known, ahead.code_heads) == (
            ["9999_future"],
            saved,
            _code_heads(),
        )
        with db_engine.connect() as conn:
            assert _versions(conn) == sorted([*saved, "9999_future"])
    finally:
        with db_engine.begin() as conn:
            _set_versions(conn, saved)
    assert upgrade(TEST_DB_URL) is None


def test_db_upgrade_alerts_and_still_succeeds_when_the_database_is_ahead(monkeypatch, capsys):
    from youju import alerts, cli, migrations

    ahead = migrations.AheadOfCode(unknown=["0099"], known=["0032"], code_heads=["0032"])
    monkeypatch.setattr(migrations, "upgrade", lambda: ahead)
    sent = []
    monkeypatch.setattr(alerts, "send_alert", lambda message: sent.append(message) or True)
    assert cli.main(["db-upgrade"]) == 0
    assert len(sent) == 1
    assert "0099" in sent[0] and "比这版代码新" in sent[0] and "这版代码最新是 0032" in sent[0]
    assert "库里另有这版代码认识的迁移版本 0032" in sent[0]
    assert "没有迁移" in capsys.readouterr().out
    # 提醒没发出去、甚至直接出异常：也照常返回成功（启动脚本 set -e，失败就起不来了）
    monkeypatch.setattr(alerts, "send_alert", lambda message: False)
    assert cli.main(["db-upgrade"]) == 0

    def boom(message):
        raise RuntimeError("机器人地址配错了")

    monkeypatch.setattr(alerts, "send_alert", boom)
    assert cli.main(["db-upgrade"]) == 0
    # 平常（库不比代码新）：不提醒
    monkeypatch.setattr(migrations, "upgrade", lambda: None)
    monkeypatch.setattr(alerts, "send_alert", lambda message: sent.append(message) or True)
    assert cli.main(["db-upgrade"]) == 0 and len(sent) == 1


def test_repost_signals_database_downgrade_and_upgrade(db_engine):
    from alembic import command
    from alembic.script import ScriptDirectory
    from sqlalchemy import inspect, text

    from youju.migrations import alembic_config

    from .conftest import TEST_DB_URL

    config = alembic_config(TEST_DB_URL)
    try:
        # 0054 接在哪个版本后面（合并时随 main 改 down_revision，测试不用跟着改）
        command.downgrade(
            config, ScriptDirectory.from_config(config).get_revision("0054").down_revision
        )
        assert "repost_signals" not in inspect(db_engine).get_table_names()
        # 迁移前已有的文件：升级时补一行"处理过"的标记（同步据此放行，不然老文件会被扣住）
        with db_engine.begin() as conn:
            conn.execute(text("SET FOREIGN_KEY_CHECKS = 0"))
            conn.execute(text("DELETE FROM documents"))
            conn.execute(text("SET FOREIGN_KEY_CHECKS = 1"))
            conn.execute(
                text(
                    "INSERT INTO sources (level, province, dept, dept_full_name, column_name, url,"
                    " fetch_mode, enabled, parser_config, rights_level, health,"
                    " consecutive_failures) VALUES ('省级', '陕西', '工信', '陕西省工信厅',"
                    " '通知公告', 'https://migr.example.gov.cn/tzgg/', 'static', 1, '{}',"
                    " 1, 'unknown', 0)"
                )
            )
            source_id = conn.execute(text("SELECT LAST_INSERT_ID()")).scalar()
            for n in (1, 2):
                conn.execute(
                    text(
                        "INSERT INTO documents (source_id, url, url_key, title, first_seen_at,"
                        " last_seen_at, is_baseline, status) VALUES (:s, :u, :k, '迁移前的文件',"
                        " UTC_TIMESTAMP(6), UTC_TIMESTAMP(6), 0, 'discovered')"
                    ),
                    {"s": source_id, "u": f"https://migr.example.gov.cn/{n}", "k": f"migr/{n}"},
                )
            # 模拟上回升级建了表、补到一半就断了：表已在、第 1 份已有行，这次重跑不报错、不重复
            first = conn.execute(text("SELECT MIN(id) FROM documents")).scalar()
            Base.metadata.tables["repost_signals"].create(conn)
            conn.execute(
                text(
                    "INSERT INTO repost_signals (document_id, cited, body_forward, has_body,"
                    " grouped_at, computed_at) VALUES (:d, JSON_ARRAY('x'), 0, 0,"
                    " '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
                ),
                {"d": first},
            )
    finally:
        command.upgrade(config, "head")
    assert "repost_signals" in inspect(db_engine).get_table_names()
    with db_engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT s.cited, s.has_body, s.body_at, s.grouped_at FROM repost_signals s"
                " JOIN documents d ON d.id = s.document_id WHERE d.url_key LIKE 'migr/%'"
            )
        ).all()
    assert len(rows) == 2  # 每份一行，没有重复
    assert all(not r.has_body and r.body_at is None and r.grouped_at is not None for r in rows)
    # 断之前补的那行原样留着，新补的那行正文信号是空的
    assert sorted(str(r.cited).replace(" ", "") for r in rows) == ['["x"]', "[]"]


def test_repost_auto_checks_database_downgrade_and_upgrade(db_engine):
    from alembic import command
    from sqlalchemy import inspect

    from youju.migrations import alembic_config

    from .conftest import TEST_DB_URL

    config = alembic_config(TEST_DB_URL)
    try:
        command.downgrade(config, "0054")
        assert "repost_auto_checks" not in inspect(db_engine).get_table_names()
        command.upgrade(config, "0055")
        assert "repost_auto_checks" in inspect(db_engine).get_table_names()
    finally:
        command.upgrade(config, "heads")
