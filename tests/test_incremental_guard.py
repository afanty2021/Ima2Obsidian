"""第三轮 #1/#2: incremental_update 入口守卫的真实测试

第二轮的测试手抄 main 逻辑、用截断 stdout 把 bug 藏住了。这一版直接调 main()，
并复刻真实 extractor 行为（守卫通过 → 后续步骤失败 → exit 1）。
"""
import contextlib
import sqlite3
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

import ima_incremental_update
from ima_common import init_database, verify_urls_canonical
from ima_incremental_update import update_knowledge_base, main


def _insert_non_canonical(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO articles (url, title, knowledge_base, status) VALUES (?,?,?,?)",
        ("https://mp.weixin.qq.com/s?sn=S&idx=1&mid=M&__biz=B&scene=1",
         "T", "AI", "success"),
    )
    conn.commit()
    conn.close()


class TestMainEntryGuardCallsRealMain:
    """真正调 main()，覆盖入口预检的 init_database() 与 verify_urls_canonical() 顺序"""

    def test_main_aborts_on_unmigrated_db(self, temp_db, tmp_path, monkeypatch):
        """DB 含未规范 URL 时，main 应在入口预检 sys.exit(1)

        防回归锁：守卫逻辑若被移到循环后或被 try 吞掉，main 会进
        update_knowledge_base → 真实 IMA 激活/导航/extractor 子进程，
        测试会挂数十分钟。故全部 IMA 副作用也 mock，任何调用都视为失败。
        """
        # 隔离 LOCK/LOG 文件
        monkeypatch.setattr("ima_incremental_update.LOCK_FILE", tmp_path / "l.lock")
        monkeypatch.setattr("ima_incremental_update.LOG_FILE", tmp_path / "l.log")
        init_database()
        _insert_non_canonical(temp_db)

        monkeypatch.setattr("sys.argv", ["ima_incremental_update.py", "--kb", "AI"])
        monkeypatch.setattr("ima_incremental_update.ensure_daemon", lambda: True)
        # 环境快照读真实 Chrome 配置，测试内 mock 保持封闭
        monkeypatch.setattr("ima_incremental_update.save_snapshot_and_report_drift",
                            lambda *a, **kw: ([], {}))
        # 防回归：守卫失效时 main 会跑到这些函数，必须 mock 让其快速失败
        sentinel = AssertionError("守卫失效：main 进入 IMA 自动化路径")
        monkeypatch.setattr("ima_incremental_update.activate_ima",
                            lambda *a, **kw: (_ for _ in ()).throw(sentinel))
        monkeypatch.setattr("ima_incremental_update.update_knowledge_base",
                            lambda *a, **kw: (_ for _ in ()).throw(sentinel))

        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 1, "未迁移 DB 应 exit 1"

    def test_main_does_not_crash_on_fresh_db(self, temp_db, tmp_path, monkeypatch):
        """fresh DB（schema 不存在）上 main 必须先 init_database 再守卫，不能崩

        回归 #2：第二轮的入口预检漏了 init_database()，
        fresh DB 上 verify_urls_canonical 抛 'no such table: articles'。
        """
        monkeypatch.setattr("ima_incremental_update.LOCK_FILE", tmp_path / "l.lock")
        monkeypatch.setattr("ima_incremental_update.LOG_FILE", tmp_path / "l.log")
        # 不调 init_database，让 temp_db 是空文件
        assert not Path(temp_db).exists() or Path(temp_db).stat().st_size == 0

        monkeypatch.setattr("sys.argv", ["ima_incremental_update.py", "--kb", "AI"])
        monkeypatch.setattr("ima_incremental_update.ensure_daemon", lambda: True)
        # 环境快照读真实 Chrome 配置，测试内 mock 保持封闭
        monkeypatch.setattr("ima_incremental_update.save_snapshot_and_report_drift",
                            lambda *a, **kw: ([], {}))

        with patch("ima_incremental_update.update_knowledge_base",
                   return_value={"new": 0, "skipped": 0, "failed": 0}):
            try:
                main()
            except SystemExit as e:
                assert _schema_exists(temp_db), \
                    f"exit {e.code} 但 schema 未建——main 在 init_database 前就崩了"
            else:
                assert _schema_exists(temp_db), \
                    "main return 但 schema 未建——init_database 没跑"

    def test_main_succeeds_on_canonical_db(self, temp_db, tmp_path, monkeypatch):
        """已规范 DB 上 main 应能正常进入主循环（非 dry-run）"""
        monkeypatch.setattr("ima_incremental_update.LOCK_FILE", tmp_path / "l.lock")
        monkeypatch.setattr("ima_incremental_update.LOG_FILE", tmp_path / "l.log")
        init_database()
        monkeypatch.setattr("sys.argv", ["ima_incremental_update.py", "--kb", "AI"])
        monkeypatch.setattr("ima_incremental_update.ensure_daemon", lambda: True)
        # 环境快照读真实 Chrome 配置，测试内 mock 保持封闭
        monkeypatch.setattr("ima_incremental_update.save_snapshot_and_report_drift",
                            lambda *a, **kw: ([], {}))

        with patch("ima_incremental_update.update_knowledge_base",
                   return_value={"new": 0, "skipped": 0, "failed": 0}):
            try:
                main()
            except SystemExit as e:
                assert e.code != 1, "已规范 DB 不应 exit 1"

    def test_reclaim_runs_once_for_multiple_knowledge_bases(self, temp_db, tmp_path, monkeypatch):
        """同一轮增量更新中，多个 KB 只允许首个 saver 执行 reclaim。"""
        monkeypatch.setattr("ima_incremental_update.LOCK_FILE", tmp_path / "l.lock")
        monkeypatch.setattr("ima_incremental_update.LOG_FILE", tmp_path / "l.log")
        monkeypatch.setattr("ima_incremental_update.WAIT_BETWEEN_KB", 0)
        init_database()

        monkeypatch.setattr(
            "sys.argv", ["ima_incremental_update.py", "--kb", "AI", "Invest"],
        )
        monkeypatch.setattr("ima_incremental_update.ensure_daemon", lambda: True)
        # 环境快照读真实 Chrome 配置，测试内 mock 保持封闭
        monkeypatch.setattr("ima_incremental_update.save_snapshot_and_report_drift",
                            lambda *a, **kw: ([], {}))
        monkeypatch.setattr(
            "ima_incremental_update.update_knowledge_base",
            lambda _kb, _dry_run: {"new": 1, "skipped": 0, "failed": 0},
        )
        monkeypatch.setattr(
            "ima_incremental_update.subprocess.Popen",
            lambda *args, **kwargs: type("Caffeinate", (), {"terminate": lambda self: None})(),
        )

        calls = []

        def fake_save(kb_name, dry_run=False, run_reclaim=True, save_budget=None, human_in_loop=False):
            calls.append((kb_name, run_reclaim))
            return {"saved": 0, "failed": 0, "started": True}

        monkeypatch.setattr("ima_incremental_update.save_to_obsidian", fake_save)
        main()

        assert calls == [("AI", True), ("Invest", False)]

    def test_save_to_obsidian_passes_skip_reclaim(self, temp_db, tmp_path, monkeypatch):
        """关闭 reclaim 时，saver 子进程必须收到 --skip-reclaim。"""
        from ima_incremental_update import save_to_obsidian

        monkeypatch.setattr("ima_incremental_update.ensure_obsidian_ready", lambda: True)

        class FakeStream:
            def readline(self):
                return ""

            def close(self):
                pass

        class FakeProcess:
            stdout = FakeStream()
            stderr = FakeStream()
            returncode = 0

            def wait(self, timeout=None):
                return 0

        commands = []

        def fake_popen(cmd, **_kwargs):
            commands.append(cmd)
            return FakeProcess()

        monkeypatch.setattr("ima_incremental_update.subprocess.Popen", fake_popen)

        result = save_to_obsidian("AI", run_reclaim=False)

        assert result == {"saved": 0, "failed": 0, "deleted": 0, "started": True}
        assert "--skip-reclaim" in commands[0]

    def test_failed_saver_does_not_consume_reclaim_for_next_kb(self, temp_db, tmp_path, monkeypatch):
        """首个 saver 未启动时，后续 KB 仍必须执行 reclaim。"""
        monkeypatch.setattr("ima_incremental_update.LOCK_FILE", tmp_path / "l.lock")
        monkeypatch.setattr("ima_incremental_update.LOG_FILE", tmp_path / "l.log")
        monkeypatch.setattr("ima_incremental_update.WAIT_BETWEEN_KB", 0)
        init_database()
        monkeypatch.setattr(
            "sys.argv", ["ima_incremental_update.py", "--kb", "AI", "Invest"],
        )
        monkeypatch.setattr("ima_incremental_update.ensure_daemon", lambda: True)
        # 环境快照读真实 Chrome 配置，测试内 mock 保持封闭
        monkeypatch.setattr("ima_incremental_update.save_snapshot_and_report_drift",
                            lambda *a, **kw: ([], {}))
        monkeypatch.setattr(
            "ima_incremental_update.update_knowledge_base",
            lambda _kb, _dry_run: {"new": 1, "skipped": 0, "failed": 0},
        )
        monkeypatch.setattr(
            "ima_incremental_update.subprocess.Popen",
            lambda *args, **kwargs: type("Caffeinate", (), {"terminate": lambda self: None})(),
        )

        calls = []

        def fake_save(kb_name, dry_run=False, run_reclaim=True, save_budget=None, human_in_loop=False):
            calls.append((kb_name, run_reclaim))
            return {"saved": 0, "failed": 1, "started": False} if kb_name == "AI" \
                else {"saved": 0, "failed": 0, "started": True}

        monkeypatch.setattr("ima_incremental_update.save_to_obsidian", fake_save)
        with pytest.raises(SystemExit) as exc_info:
            main()

        assert exc_info.value.code == 1
        assert calls == [("AI", True), ("Invest", True)]


def _idb_unavailable(monkeypatch):
    """声明「IDB 缓存不可用」，逼 update_knowledge_base 走 AX 子进程路径。

    调度接入 IDB 后 AX 成了回落路径；这些用例测的正是 AX 子进程的失败分支，须
    显式桩掉 ima_idb_extractor.run——否则会真跑 run()（隔离目录下等满刷新超时
    才回落），既慢又让用例含义依赖「空目录恰好等于不可用」。
    """
    import ima_idb_extractor
    import ima_incremental_update as inc
    monkeypatch.setattr(ima_idb_extractor, "run", lambda *_a, **_k: ima_idb_extractor.ExtractResult(
        source="ax", fallback_needed=True))
    # 缓存不可用时调度侧会先主动再导航一次触发刷新；这些用例不测导航
    monkeypatch.setattr(inc, "navigate_to_kb", lambda *_a, **_k: True)


def _schema_exists(db_path):
    """确认 articles 表已建"""
    conn = sqlite3.connect(db_path)
    try:
        c = conn.cursor()
        c.execute("SELECT 1 FROM articles LIMIT 1")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


class TestExtractorFailureHandling:
    """extractor exit 1 时不应有任何基于 stdout 子串的"短路"判定

    回归 #1：第二轮的 stdout 检测子串 'URL 规范化自检' 同时命中守卫-通过行
    '✅ URL 规范化自检通过'，导致 extractor 守卫通过后任何 exit 1（daemon 挂、
    窗口丢、AX<100）都被误判为守卫触发 → main 跳过剩余 KB → 静默漏存。
    """

    def test_extractor_exit1_with_guard_pass_line_does_not_abort(self, temp_db, monkeypatch):
        """真实 extractor 行为：守卫通过必打 '✅ URL 规范化自检通过'，之后若
        daemon 挂/AX<100 也会 exit 1。绝不能因此跳过剩余 KB。"""
        init_database()
        _idb_unavailable(monkeypatch)

        # 流式改造后走 Popen（stdout 逐行读）：模拟 exit 1 的提取器输出
        fake_proc = MagicMock()
        fake_proc.stdout = iter([
            "✅ 数据库: ima_articles.db (已有 100 篇)",
            "✅ URL 规范化自检通过",
            "❌ cua-driver daemon 未运行",
        ])
        fake_proc.returncode = 1

        with patch("ima_incremental_update.subprocess.Popen", return_value=fake_proc), \
             patch("ima_incremental_update.activate_ima"), \
             patch("ima_incremental_update.ensure_ima_ready", return_value=True), \
             patch("ima_incremental_update.get_ima_main_window",
                   return_value={"pid": 1, "window_id": 1, "bounds": {}}):
            stats = update_knowledge_base("AI", dry_run=False)

        # 关键不变式：update_knowledge_base 不应在返回的 stats 里塞任何"建议跳过剩余 KB"
        # 的标记字段——入口预检已先拦截真正的守卫失败，子进程的 stdout 检测只会误伤。
        # 用 'failed' 字段做唯一可观测失败信号（main 不会据此跳过其他 KB）。
        for forbidden_key in ("abort_remaining", "skip_remaining", "guard_triggered"):
            assert forbidden_key not in stats, \
                f"不应返回 {forbidden_key}（入口预检已替代）；stats={stats}"
        assert stats["failed"] == 1, "应当作为普通失败计数"
        # main 据此 stats 不会跳过下个 KB（验证 stats 里没有让 main 短路的字段）


class TestExtractorStreamingBranches:
    """流式改造（Popen + threading.Timer 预算）的异常分支"""

    @contextlib.contextmanager
    def _flow_patches(self, monkeypatch):
        _idb_unavailable(monkeypatch)
        with patch("ima_incremental_update.activate_ima"), \
             patch("ima_incremental_update.ensure_ima_ready", return_value=True), \
             patch("ima_incremental_update.get_ima_main_window",
                   return_value={"pid": 1, "window_id": 1, "bounds": {}}):
            yield

    def test_budget_kill_returncode_minus9_counts_failed(self, temp_db, monkeypatch):
        """3600s 预算强杀（SIGKILL → returncode=-9）→ 计知识库失败，不抛异常"""
        init_database()
        fake_proc = MagicMock()
        fake_proc.stdout = iter(["✅ URL 规范化自检通过", "  识别到 5 篇文章"])
        fake_proc.returncode = -9

        with self._flow_patches(monkeypatch), \
             patch("ima_incremental_update.subprocess.Popen", return_value=fake_proc), \
             patch("ima_incremental_update.threading.Timer") as fake_timer:
            stats = update_knowledge_base("AI", dry_run=False)

        assert stats == {"new": 0, "skipped": 0, "failed": 1}
        # 预算看门狗确实启动过（start 在 Timer(...) 的返回实例上调用）
        fake_timer.return_value.start.assert_called_once()
        # -9 专属分支的超时诊断日志（通用 exit≠0 分支不产生它）——
        # 删掉 -9 elif 分支本断言即红，防止测试退化为只锁约定
        assert "已强制终止" in ima_incremental_update.LOG_FILE.read_text(
            encoding="utf-8")

    def test_popen_spawn_failure_counts_failed(self, temp_db, monkeypatch):
        """Popen 启动失败（如 python 缺失）→ 计知识库失败，不抛异常"""
        init_database()
        with self._flow_patches(monkeypatch), \
             patch("ima_incremental_update.subprocess.Popen",
                   side_effect=OSError("spawn failed")):
            stats = update_knowledge_base("AI", dry_run=False)

        assert stats["failed"] == 1
