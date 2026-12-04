"""跨进程结果契约 + 调度接入：IDB 优先、AX 回落、@@RESULT@@ 解析。

历史教训：靠 stdout 日志正则解析提取结果，已两次因措辞改动导致 17:10 门控漏补扫。
本文件钉死：
  1. _parse_result_line：取最后一个 '@@RESULT@@ ' 行的 JSON；缺失/损坏 → None（回落正则）
  2. 结构化与正则两条路径对同一份输出给出相同 stats（aborted → failed ≥ 1）
  3. update_knowledge_base：IDB 命中则不启 AX 子进程；三种回落形态各走对的模式
     - 缓存不可用 / 未刷新 / IDB 异常 → AX 完整模式
     - 缓存窗口外仍有积压（fallback_needed）→ AX 补扫（--stop-on-known --known-before）
"""
import json
from datetime import datetime
from unittest.mock import MagicMock

import pytest

import ima_ax_extractor
import ima_idb_extractor
import ima_incremental_update as inc
from ima_ax_extractor import _load_db_titles_norm, normalize_title_for_compare
from ima_common import init_database, normalize_url
from ima_idb_extractor import ExtractResult

_REAL_RUN = ima_idb_extractor.run

KB = "AI"
AX_OK = {"new": 3, "skipped": 1, "failed": 0, "deleted": 0, "aborted": False,
         "scroll_failures": 0}
AX_LINES_OK = ["  本次新增: 3 篇", "  本次跳过: 1 篇", "  本次失败: 0 篇"]


def _result_line(payload):
    return inc.RESULT_PREFIX + json.dumps(payload, ensure_ascii=False)


def test_result_prefix_single_sourced():
    """AX / IDB 提取器与调度侧共用 ima_common.RESULT_PREFIX。

    三处各写各的字面量时，任何一处漂移都会让调度侧静默解析不到结果行
    （只剩正则兜底，措辞一改就漏计）。
    """
    import ima_ax_extractor
    import ima_common
    assert ima_common.RESULT_PREFIX == "@@RESULT@@ "
    assert inc.RESULT_PREFIX == ima_ax_extractor.RESULT_PREFIX \
        == ima_idb_extractor.RESULT_PREFIX == ima_common.RESULT_PREFIX


def _fake_proc(stdout, rc=0):
    proc = MagicMock()
    proc.stdout = iter(stdout)
    proc.returncode = rc
    return proc


def _env(monkeypatch, *, idb, ax_stdout=None, ax_rc=0, popen_side_effect=None,
         ima_ready=True, nav_ok=True):
    """update_knowledge_base 的封闭环境：不碰 IMA、不读真实 IDB、不起真实子进程。

    idb：ExtractResult（恒定返回）/ 异常实例（run 抛出）/ 可调用 / 序列（逐次返回，
    用于「首读陈旧 → 重新导航 → 重读」）。
    返回记录器 {"run", "popen", "window", "ensure", "nav"}，供断言调用参数。
    """
    ensure = MagicMock(return_value=ima_ready)
    window = MagicMock(return_value={"pid": 1, "window_id": 1, "bounds": {}})
    nav = MagicMock(return_value=nav_ok)
    monkeypatch.setattr(inc, "activate_ima", lambda: None)
    monkeypatch.setattr(inc, "ensure_ima_ready", ensure)
    monkeypatch.setattr(inc, "get_ima_main_window", window)
    monkeypatch.setattr(inc, "navigate_to_kb", nav)
    monkeypatch.setattr(inc.time, "sleep", lambda _s: None)
    if isinstance(idb, (BaseException, list)):
        run = MagicMock(side_effect=idb)
    elif callable(idb):
        run = MagicMock(side_effect=idb)
    else:
        run = MagicMock(return_value=idb)
    monkeypatch.setattr(ima_idb_extractor, "run", run)
    popen = (MagicMock(side_effect=popen_side_effect) if popen_side_effect is not None
             else MagicMock(return_value=_fake_proc(ax_stdout or [], ax_rc)))
    monkeypatch.setattr(inc.subprocess, "Popen", popen)
    return {"run": run, "popen": popen, "window": window, "ensure": ensure, "nav": nav}


STALE = ExtractResult(source="ax", fallback_needed=True, stale_cache=True)
ABSENT = ExtractResult(source="ax", fallback_needed=True)


def _ax_cmd(rec):
    return rec["popen"].call_args.args[0]


def _log_text():
    return inc.LOG_FILE.read_text(encoding="utf-8")


# ==================== _parse_result_line ====================

class TestParseResultLine:
    def test_takes_last_result_line(self):
        out = ("噪声\n"
               + _result_line({"new": 1, "skipped": 0, "failed": 0}) + "\n"
               "中间输出\n"
               + _result_line({"new": 5, "skipped": 2, "failed": 0}) + "\n")
        assert inc._parse_result_line(out) == {"new": 5, "skipped": 2, "failed": 0}

    def test_result_line_need_not_be_physically_last(self):
        """stderr 合并进流：告警/traceback 可能排在结果行之后。"""
        out = _result_line({"new": 2}) + "\nsys:1: ResourceWarning: unclosed\n"
        assert inc._parse_result_line(out) == {"new": 2}

    def test_absent_returns_none(self):
        assert inc._parse_result_line("\n".join(AX_LINES_OK)) is None
        assert inc._parse_result_line("") is None

    def test_corrupt_json_returns_none(self):
        assert inc._parse_result_line("@@RESULT@@ {\"new\": 3,") is None

    def test_corrupt_last_does_not_reuse_earlier(self):
        """最后一次结果损坏 → None（走正则兜底），不拿旧结果冒充最终态。"""
        out = (_result_line({"new": 1}) + "\n" + "@@RESULT@@ {\"new\": 5")
        assert inc._parse_result_line(out) is None

    def test_non_object_payload_returns_none(self):
        assert inc._parse_result_line("@@RESULT@@ [1, 2]") is None
        assert inc._parse_result_line("@@RESULT@@ null") is None

    def test_prefix_must_start_the_line(self):
        assert inc._parse_result_line("  回显 @@RESULT@@ {\"new\": 9}") is None

    def test_tolerates_whitespace_and_crlf(self):
        assert inc._parse_result_line("@@RESULT@@   {\"new\": 1}  \r\n") == {"new": 1}


# ==================== 结构化 → stats ====================

class TestStatsFromResult:
    def test_maps_counts_and_ignores_extra_fields(self):
        stats = inc._stats_from_result({**AX_OK, "new": 4, "failed": 2})
        assert stats == {"new": 4, "skipped": 1, "failed": 2}

    def test_aborted_arms_failed(self):
        """wedge 优雅中止（exit 0、failed=0）必须抬到 ≥1，武装 17:10 补扫门控。"""
        stats = inc._stats_from_result({**AX_OK, "new": 0, "skipped": 0, "aborted": True})
        assert stats == {"new": 0, "skipped": 0, "failed": 1}

    def test_aborted_with_failures_not_double_counted(self):
        stats = inc._stats_from_result({**AX_OK, "failed": 2, "aborted": True})
        assert stats["failed"] == 2

    def test_missing_key_returns_none(self):
        assert inc._stats_from_result({"new": 1, "skipped": 0}) is None

    @pytest.mark.parametrize("bad", ["3", 3.5, True, None, [3]])
    def test_non_int_counts_return_none(self, bad):
        assert inc._stats_from_result({**AX_OK, "new": bad}) is None

    def test_idb_shaped_payload_maps_the_same(self):
        payload = ExtractResult(new=7, skipped=2, failed=1).to_dict()
        assert inc._stats_from_result(payload) == {"new": 7, "skipped": 2, "failed": 1}


class TestStructuredMatchesRegex:
    """同一份输出，结构化与正则两条路径必须给出相同 stats（双保险的前提）。"""

    @pytest.mark.parametrize("lines,payload", [
        (["  本次新增: 4 篇", "  本次跳过: 2 篇", "  本次失败: 0 篇"],
         {"new": 4, "skipped": 2, "failed": 0, "aborted": False}),
        (["  本次新增: 3 篇", "  本次跳过: 1 篇", "  本次失败: 2 篇"],
         {"new": 3, "skipped": 1, "failed": 2, "aborted": False}),
        (["  ❌ IMA AX 树已脱落且自愈无效，中止本库提取（已提取文章照常进入保存阶段）",
          "  本次新增: 5 篇", "  本次跳过: 0 篇", "  本次失败: 0 篇"],
         {"new": 5, "skipped": 0, "failed": 0, "aborted": True}),
        (["  中止本库提取", "  本次新增: 1 篇", "  本次跳过: 0 篇", "  本次失败: 2 篇"],
         {"new": 1, "skipped": 0, "failed": 2, "aborted": True}),
        (["  ❌ 滚动能力缺失（screenshot_context_missing 同签名连败且重启自愈无效），"
          "中止本库提取：纯树模式下坐标兜底滚动永久失败",
          "  本次新增: 0 篇", "  本次跳过: 0 篇", "  本次失败: 0 篇"],
         {"new": 0, "skipped": 0, "failed": 0, "aborted": True,
          "abort_reason": "scroll_capability"}),
    ], ids=["全成功", "部分失败", "wedge中止零失败", "wedge中止有失败", "滚动能力熔断"])
    def test_same_stats(self, lines, payload):
        stdout = "\n".join(lines)
        assert inc._stats_from_result(payload) == inc._parse_extractor_stats(stdout)


# ==================== update_knowledge_base：IDB 优先 ====================

class TestIdbFirst:
    def test_idb_hit_never_spawns_ax_subprocess(self, temp_db, monkeypatch):
        init_database()
        rec = _env(monkeypatch, idb=ExtractResult(new=3, skipped=5))
        stats = inc.update_knowledge_base(KB)
        assert stats == {"new": 3, "skipped": 5, "failed": 0}
        rec["popen"].assert_not_called()
        rec["window"].assert_not_called()          # IDB 路径不需要 IMA 窗口句柄

    def test_idb_run_gets_process_start_as_fresh_since(self, temp_db, monkeypatch):
        """新鲜度锚点 = 本进程启动时刻：覆盖「IMA 启动时自动刷新」与「导航刷新」两种情形。"""
        init_database()
        rec = _env(monkeypatch, idb=ExtractResult(new=0, skipped=9))
        inc.update_knowledge_base(KB)
        kwargs = rec["run"].call_args.kwargs
        assert kwargs["fresh_since"] == inc.RUN_STARTED_AT
        assert kwargs["wait_seconds"] == inc.IDB_SETTLE_SECONDS      # 首读：短预算
        assert kwargs.get("dry_run", False) is False
        rec["ensure"].assert_called_once()

    def test_idb_entry_failures_counted_without_ax(self, temp_db, monkeypatch):
        init_database()
        rec = _env(monkeypatch, idb=ExtractResult(new=1, skipped=2, failed=2))
        stats = inc.update_knowledge_base(KB)
        assert stats == {"new": 1, "skipped": 2, "failed": 2}
        rec["popen"].assert_not_called()
        assert "有 2 篇提取失败" in _log_text()

    def test_idb_stdout_relayed_to_log_with_grep_anchors(self, temp_db, monkeypatch, capsys):
        """进程内 IDB 输出逐行进日志文件（与 AX 子进程输出同等待遇），并合成 grep 锚点行。"""
        init_database()

        def fake_run(kb, **_kw):
            print("📚 IDB 快速提取（AI）...")
            print("  缓存命中: abc · 缓存更新于 12-04 09:54（刚刚）")
            print("")
            return ExtractResult(new=3, skipped=5)
        _env(monkeypatch, idb=fake_run)
        inc.update_knowledge_base(KB)
        text = _log_text()
        assert "  📚 IDB 快速提取（AI）..." in text
        assert "  缓存命中: abc" in text
        assert "  本次新增: 3 篇" in text
        assert "  本次跳过: 5 篇" in text
        assert "  本次失败: 0 篇" in text
        assert "✅ AI 更新完成: 新增 3, 跳过 5" in text
        assert capsys.readouterr().out == ""           # 非 TTY 不回显（与 log() 一致）


# ==================== 回落形态一：缓存不可用 / 未刷新 / IDB 异常 ====================

class TestFallbackFullAx:
    @pytest.mark.parametrize("idb,renavigates", [
        (ABSENT, True),
        (STALE, True),
        (RuntimeError("decoder bug on weird data"), False),     # 异常：不折腾导航，直接回落
    ], ids=["缓存不可用", "缓存未刷新", "IDB异常"])
    def test_runs_ax_in_default_mode(self, temp_db, monkeypatch, idb, renavigates):
        """重新导航后缓存依旧不可用/未刷新 → AX 完整模式。"""
        init_database()
        rec = _env(monkeypatch, idb=idb, ax_stdout=AX_LINES_OK + [_result_line(AX_OK)])
        stats = inc.update_knowledge_base(KB)
        assert stats == {"new": 3, "skipped": 1, "failed": 0}
        cmd = _ax_cmd(rec)
        assert cmd[cmd.index("--src") + 1] == KB
        assert "--stop-on-known" not in cmd          # 没有可依赖的「已入库」基线
        assert "--known-before" not in cmd
        rec["window"].assert_called_once()
        assert rec["nav"].call_count == (1 if renavigates else 0)

    def test_stale_cache_is_logged_loudly(self, temp_db, monkeypatch):
        init_database()
        _env(monkeypatch, idb=ExtractResult(source="ax", fallback_needed=True,
                                            stale_cache=True),
             ax_stdout=[_result_line(AX_OK)])
        inc.update_knowledge_base(KB)
        text = _log_text()
        assert "未刷新" in text and "回落 AX 提取器" in text

    def test_idb_exception_is_logged_and_falls_back(self, temp_db, monkeypatch):
        init_database()
        _env(monkeypatch, idb=RuntimeError("decoder bug"), ax_stdout=[_result_line(AX_OK)])
        stats = inc.update_knowledge_base(KB)
        assert stats["failed"] == 0
        text = _log_text()
        assert "IDB 提取异常" in text and "decoder bug" in text

    def test_ensure_ima_ready_failure_skips_everything(self, temp_db, monkeypatch):
        init_database()
        rec = _env(monkeypatch, idb=ExtractResult(new=9), ima_ready=False)
        stats = inc.update_knowledge_base(KB)
        assert stats == {"new": 0, "skipped": 0, "failed": 1}
        rec["run"].assert_not_called()               # 导航都没成功：缓存必然没刷新，不读
        rec["popen"].assert_not_called()
        assert "无法确认在 AI 知识库，跳过" in _log_text()


# ==================== 回落形态二：缓存窗口外仍有积压 → 补扫 ====================

class TestForcedRenavigation:
    """缓存未刷新时先救一把：主动再点一次侧边栏导航（实测会触发 IMA 重拉并重写
    blob），再读盘；仍不新鲜才回落 AX。

    背景（2026-12-04 实跑）：IMA 本就停在目标库页面时 ensure_ima_ready 不导航，
    blob 未重写——彼时直接判陈旧回落 AX，而那份缓存其实只有 1 分钟旧。AX 一上去就
    撞 wedge、连重启 5 次；同一轮里走 IDB 的库 0.08s 完成。误报的代价极高。
    """

    def test_stale_then_fresh_uses_idb_without_ax(self, temp_db, monkeypatch):
        init_database()
        rec = _env(monkeypatch, idb=[STALE, ExtractResult(new=2, skipped=7)],
                   ax_stdout=[_result_line(AX_OK)])
        stats = inc.update_knowledge_base(KB)
        assert stats == {"new": 2, "skipped": 7, "failed": 0}
        rec["popen"].assert_not_called()
        rec["nav"].assert_called_once_with(KB, allow_restart=False)
        assert rec["run"].call_count == 2
        first, second = (c.kwargs for c in rec["run"].call_args_list)
        assert first["wait_seconds"] == inc.IDB_SETTLE_SECONDS
        assert second["wait_seconds"] == inc.IDB_REFRESH_TIMEOUT
        assert second["fresh_since"] == inc.RUN_STARTED_AT
        text = _log_text()
        assert "重新导航" in text and "缓存已刷新" in text

    def test_log_is_in_chronological_order(self, temp_db, monkeypatch):
        """每次读盘的输出随即落日志：决策行必须排在其依据之后（不能因果倒置）。"""
        init_database()

        def run_stub(_kb, **_kw):
            if run_stub.calls == 0:
                run_stub.calls += 1
                print("首读输出")
                return STALE
            print("重读输出")
            return ExtractResult(new=1)
        run_stub.calls = 0
        _env(monkeypatch, idb=run_stub)
        inc.update_knowledge_base(KB)
        text = _log_text()
        order = [text.index(marker) for marker in
                 ("首读输出", "未刷新（IMA 可能", "重新点击侧边栏导航", "重读输出",
                  "缓存已刷新，采用")]
        assert order == sorted(order)

    def test_absent_cache_also_renavigates(self, temp_db, monkeypatch):
        """该库压根没有 blob（首读等满预算）：同样先重新导航再判。"""
        init_database()
        rec = _env(monkeypatch, idb=[ABSENT, ExtractResult(new=1)])
        stats = inc.update_knowledge_base(KB)
        assert stats == {"new": 1, "skipped": 0, "failed": 0}
        rec["nav"].assert_called_once()
        rec["popen"].assert_not_called()

    def test_fresh_cache_does_not_renavigate(self, temp_db, monkeypatch):
        init_database()
        rec = _env(monkeypatch, idb=ExtractResult(new=0, skipped=9))
        inc.update_knowledge_base(KB)
        rec["nav"].assert_not_called()
        assert rec["run"].call_count == 1

    def test_still_stale_after_renavigation_falls_back_to_ax(self, temp_db, monkeypatch):
        init_database()
        rec = _env(monkeypatch, idb=[STALE, STALE], ax_stdout=[_result_line(AX_OK)])
        stats = inc.update_knowledge_base(KB)
        assert stats == {"new": 3, "skipped": 1, "failed": 0}
        assert "--stop-on-known" not in _ax_cmd(rec)
        text = _log_text()
        assert "仍未刷新" in text and "回落 AX 提取器" in text

    def test_failed_renavigation_skips_second_read(self, temp_db, monkeypatch):
        """重新导航都没成功：不必再等一轮刷新预算，直接回落 AX。"""
        init_database()
        rec = _env(monkeypatch, idb=[STALE], nav_ok=False, ax_stdout=[_result_line(AX_OK)])
        stats = inc.update_knowledge_base(KB)
        assert stats == {"new": 3, "skipped": 1, "failed": 0}
        assert rec["run"].call_count == 1
        assert "重新导航失败" in _log_text()

    def test_second_read_exception_falls_back_to_ax(self, temp_db, monkeypatch):
        init_database()
        rec = _env(monkeypatch, idb=[STALE, RuntimeError("boom on re-read")],
                   ax_stdout=[_result_line(AX_OK)])
        stats = inc.update_knowledge_base(KB)
        assert stats == {"new": 3, "skipped": 1, "failed": 0}


class TestFallbackRescan:
    def test_runs_ax_rescan_and_sums_with_idb(self, temp_db, monkeypatch):
        init_database()
        ax = {**AX_OK, "new": 2, "skipped": 4}
        rec = _env(monkeypatch, idb=ExtractResult(new=50, skipped=0, fallback_needed=True),
                   ax_stdout=[_result_line(ax)])
        stats = inc.update_knowledge_base(KB)
        assert stats == {"new": 52, "skipped": 4, "failed": 0}
        cmd = _ax_cmd(rec)
        assert "--stop-on-known" in cmd
        cutoff = cmd[cmd.index("--known-before") + 1]
        assert datetime.strptime(cutoff, "%Y-%m-%d %H:%M:%S")

    @pytest.mark.parametrize("ax_failed, expected", [(0, 2), (1, 3)],
                             ids=["补扫全成功", "补扫也有失败"])
    def test_rescan_keeps_idb_entry_failures(self, temp_db, monkeypatch,
                                             ax_failed, expected):
        """IDB 逐篇入库失败必须并入合计：补扫成功时不能把该库报成 0 失败，否则
        17:10 门控不补扫（2026-12-04 Max 评审 M-1）。"""
        init_database()
        _env(monkeypatch,
             idb=ExtractResult(new=50, skipped=0, failed=2, fallback_needed=True),
             ax_stdout=[_result_line({**AX_OK, "failed": ax_failed})])
        assert inc.update_knowledge_base(KB) == {
            "new": 53, "skipped": 1, "failed": expected}

    def test_known_before_captured_before_idb_inserts(self, temp_db, monkeypatch):
        """cutoff 必须取在 IDB 入库**之前**——否则 IDB 刚写入的行会被补扫当成「此前已入库」。

        用受控时钟而非真实时间断言先后：真实时间按秒截断，同秒内先后颠倒也测不出。
        """
        init_database()
        state = {"idb_ran": False}

        def fake_run(_kb, **_kw):
            state["idb_ran"] = True
            return ExtractResult(new=1, fallback_needed=True)

        def controlled_clock():
            return "2099-01-01 00:00:00" if state["idb_ran"] else "2000-01-01 00:00:00"
        monkeypatch.setattr(inc, "_utc_timestamp", controlled_clock)
        rec = _env(monkeypatch, idb=fake_run, ax_stdout=[_result_line(AX_OK)])
        inc.update_knowledge_base(KB)
        cmd = _ax_cmd(rec)
        assert cmd[cmd.index("--known-before") + 1] == "2000-01-01 00:00:00"

    def test_rescan_abort_arms_gate(self, temp_db, monkeypatch):
        init_database()
        aborted = {**AX_OK, "new": 0, "skipped": 0, "aborted": True}
        _env(monkeypatch, idb=ExtractResult(new=50, fallback_needed=True),
             ax_stdout=[_result_line(aborted)])
        stats = inc.update_knowledge_base(KB)
        assert stats == {"new": 50, "skipped": 0, "failed": 1}
        assert "✅ AI 更新完成: 新增 50, 跳过 0" in _log_text()

    @pytest.mark.parametrize("popen,rc", [
        (MagicMock(side_effect=OSError("spawn failed")), None),
        (None, -9),
        (None, 1),
    ], ids=["启动失败", "预算超杀", "非零退出"])
    def test_ax_failure_after_idb_insert_keeps_new_and_fails_kb(self, temp_db, monkeypatch,
                                                                popen, rc):
        """IDB 已落库的条目保留（它们是真的），同时计知识库失败以触发 17:10 补扫。"""
        init_database()
        rec = _env(monkeypatch, idb=ExtractResult(new=50, skipped=2, fallback_needed=True),
                   ax_rc=rc or 0, popen_side_effect=popen and popen.side_effect)
        stats = inc.update_knowledge_base(KB)
        assert stats == {"new": 50, "skipped": 2, "failed": 1}

    def test_ax_failure_without_idb_insert_is_plain_failure(self, temp_db, monkeypatch):
        init_database()
        _env(monkeypatch, idb=ExtractResult(source="ax", fallback_needed=True),
             popen_side_effect=OSError("spawn failed"))
        assert inc.update_knowledge_base(KB) == {"new": 0, "skipped": 0, "failed": 1}


# ==================== 进程内端到端：真实 IDB run + 真实 DB + 补扫 cutoff ====================

class TestRescanCutoffEndToEnd:
    def test_cutoff_excludes_idb_inserted_rows_for_real(self, temp_db, tmp_path, monkeypatch):
        """不桩 ima_idb_extractor.run：合成 blob → 真实入库 → 传给 AX 的 cutoff 回代
        _load_db_titles_norm(before=…) 时，恰好只剩入库前的旧行。

        钉的是跨模块的时间戳契约：IDB 行的 extracted_at 由 SQLite CURRENT_TIMESTAMP
        （UTC）生成，cutoff 由 Python 生成，两者字符串比较的「此前/本轮」分界必须在
        真实执行下成立——单测里两边都是桩时测不到。
        """
        import sqlite3
        from tests.idb_builder import build_kb_blob

        init_database()
        kb_id = "7362981897726918"
        old_url = "https://mp.weixin.qq.com/s?__biz=MzE&mid=900&idx=1&sn=old"
        with sqlite3.connect(temp_db) as conn:
            conn.execute(
                "INSERT INTO articles (url, title, knowledge_base, status, extracted_at)"
                " VALUES (?, '此前已入库的旧文', 'AI', 'success', '2026-12-01 10:00:00')",
                (normalize_url(old_url),))
        arts = [(f"新文{i}", f"https://mp.weixin.qq.com/s?__biz=MzE&mid={i}&idx=1&sn=s{i}",
                 1796000000000 + i * 1000, "发布时间: 2026年11月30日 19:44") for i in range(3)]
        d = tmp_path / "chrome-extension_ext_0.indexeddb.blob" / "1" / "04"
        d.mkdir(parents=True)
        (d / "1041").write_bytes(build_kb_blob(kb_id, KB, arts, is_end=False))
        monkeypatch.setattr(ima_idb_extractor, "IDB_BLOB_ROOT", tmp_path)

        ax_stub = {**AX_OK, "new": 0}                                   # AX 桩零新增：合计里只有 IDB 的
        rec = _env(monkeypatch, idb=ExtractResult(), ax_stdout=[_result_line(ax_stub)])
        monkeypatch.setattr(ima_idb_extractor, "run", _REAL_RUN)      # 换回真实 run
        stats = inc.update_knowledge_base(KB)

        assert stats == {"new": 3, "skipped": ax_stub["skipped"], "failed": 0}
        with sqlite3.connect(temp_db) as conn:                               # 确为真实入库
            rows = conn.execute("SELECT title, published_date FROM articles"
                                " ORDER BY id").fetchall()
        assert rows == [("此前已入库的旧文", None), ("新文0", "261130"),
                        ("新文1", "261130"), ("新文2", "261130")]
        cmd = _ax_cmd(rec)
        assert "--stop-on-known" in cmd                                       # 全新且未取完 → 补扫
        cutoff = cmd[cmd.index("--known-before") + 1]

        all_titles = _load_db_titles_norm()
        pre_existing = _load_db_titles_norm(before=cutoff)
        assert {normalize_title_for_compare(t) for t in ("新文0", "新文1", "新文2",
                                                         "此前已入库的旧文")} == all_titles
        assert pre_existing == {normalize_title_for_compare("此前已入库的旧文")}


# ==================== AX 输出解析：结构化优先，正则兜底 ====================

class TestAxOutputParsing:
    def test_without_result_line_falls_back_to_regex(self, temp_db, monkeypatch):
        init_database()
        _env(monkeypatch, idb=ExtractResult(source="ax", fallback_needed=True),
             ax_stdout=["  本次新增: 2 篇", "  本次跳过: 9 篇", "  本次失败: 1 篇"])
        assert inc.update_knowledge_base(KB) == {"new": 2, "skipped": 9, "failed": 1}

    def test_corrupt_result_line_falls_back_to_regex(self, temp_db, monkeypatch):
        init_database()
        _env(monkeypatch, idb=ExtractResult(source="ax", fallback_needed=True),
             ax_stdout=AX_LINES_OK + ['@@RESULT@@ {"new": 3,'])
        assert inc.update_knowledge_base(KB) == {"new": 3, "skipped": 1, "failed": 0}

    def test_result_line_wins_over_conflicting_regex(self, temp_db, monkeypatch):
        """两路不一致时以结构化为准（日志措辞不再影响计数）。"""
        init_database()
        _env(monkeypatch, idb=ExtractResult(source="ax", fallback_needed=True),
             ax_stdout=["  本次新增: 99 篇"] + [_result_line({**AX_OK, "new": 7})])
        assert inc.update_knowledge_base(KB)["new"] == 7

    def test_abort_marker_without_result_line_still_arms_gate(self, temp_db, monkeypatch):
        """旧版提取器（无结果行）的 wedge 中止锚点仍被正则兜底识别。"""
        init_database()
        _env(monkeypatch, idb=ExtractResult(source="ax", fallback_needed=True),
             ax_stdout=["  ❌ 自愈预算耗尽，中止本库提取", "  本次新增: 5 篇",
                        "  本次跳过: 0 篇", "  本次失败: 0 篇"])
        assert inc.update_knowledge_base(KB)["failed"] == 1


# ==================== 干跑 ====================

class TestDryRun:
    def test_reads_idb_only_and_reports_would_new(self, temp_db, monkeypatch):
        init_database()
        rec = _env(monkeypatch, idb=ExtractResult(new=4, skipped=6, dry_run=True))
        stats = inc.update_knowledge_base(KB, dry_run=True)
        assert stats == {"new": 4, "skipped": 6, "failed": 0}
        rec["popen"].assert_not_called()
        rec["ensure"].assert_not_called()            # 干跑不导航（现状）
        kwargs = rec["run"].call_args.kwargs
        assert kwargs["dry_run"] is True
        assert kwargs["fresh_since"] is None         # 没导航就没有「应已刷新」的前提
        assert "[DRY RUN]" in _log_text() and "将新增 4 篇" in _log_text()

    def test_cache_unavailable_reports_zero_without_failure(self, temp_db, monkeypatch):
        init_database()
        rec = _env(monkeypatch, idb=ExtractResult(source="ax", fallback_needed=True,
                                                  dry_run=True))
        stats = inc.update_knowledge_base(KB, dry_run=True)
        assert stats == {"new": 0, "skipped": 0, "failed": 0}
        rec["popen"].assert_not_called()
        assert "回落 AX" in _log_text()

    def test_never_writes_db(self, temp_db, monkeypatch):
        import sqlite3
        init_database()
        _env(monkeypatch, idb=ExtractResult(new=4, skipped=6, dry_run=True))
        inc.update_knowledge_base(KB, dry_run=True)
        with sqlite3.connect(temp_db) as conn:
            assert conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 0


# ==================== run 级滚动能力熔断（调度侧） ====================

class TestRunLevelScrollCapabilityDead:
    """AX 以 scroll_capability 中止 → 本轮其余库不再启 AX 子进程。

    机器级能力缺失（屏幕录制 TCC / 驱动）对所有库同等成立；每库 2 分钟自愈
    风暴纯浪费。failed=1 语义保留：17:10 门控与下轮照常重试（进程重启后
    标志自然复位，滚动能力恢复即自动回到正常路径）。
    """

    def test_abort_reason_skips_ax_for_later_kbs(self, temp_db, monkeypatch):
        init_database()
        monkeypatch.setattr(inc, "_AX_SCROLL_CAPABILITY_DEAD", False)
        dead = {**AX_OK, "new": 0, "skipped": 0, "aborted": True,
                "abort_reason": "scroll_capability"}
        rec = _env(monkeypatch, idb=ExtractResult(source="ax", fallback_needed=True),
                   ax_stdout=[_result_line(dead)])
        s1 = inc.update_knowledge_base(KB)
        assert s1 == {"new": 0, "skipped": 0, "failed": 1}

        s2 = inc.update_knowledge_base("Andrew")
        assert rec["popen"].call_count == 1          # 第二库未启 AX 子进程
        assert s2 == {"new": 0, "skipped": 0, "failed": 1}
        assert "跳过 AX 提取器" in _log_text()

    def test_no_reason_ax_still_runs_for_later_kbs(self, temp_db, monkeypatch):
        """常规脱落中止（无 abort_reason）不得触发 run 级熔断——那是库级瞬时态。"""
        init_database()
        monkeypatch.setattr(inc, "_AX_SCROLL_CAPABILITY_DEAD", False)
        aborted = {**AX_OK, "new": 0, "aborted": True}
        rec = _env(monkeypatch, idb=ExtractResult(source="ax", fallback_needed=True),
                   ax_stdout=[_result_line(aborted)])
        inc.update_knowledge_base(KB)
        inc.update_knowledge_base("Andrew")
        assert rec["popen"].call_count == 2

    def test_log_anchor_without_result_line_also_sets_flag(self, temp_db, monkeypatch):
        """结果行缺失 / 损坏 → 走正则兜底：滚动能力熔断的日志锚同样要置 run 级标志，
        否则其余库会各自重演自愈风暴（2026-12-04 Max 评审 M-3）。"""
        init_database()
        monkeypatch.setattr(inc, "_AX_SCROLL_CAPABILITY_DEAD", False)
        rec = _env(monkeypatch, idb=ExtractResult(source="ax", fallback_needed=True),
                   ax_stdout=["  ❌ 滚动能力缺失（screenshot_context_missing 同签名连败且"
                              "重启自愈无效），中止本库提取：纯树模式下坐标兜底滚动永久失败",
                              "  本次新增: 0 篇", "  本次跳过: 0 篇", "  本次失败: 0 篇"])
        assert inc.update_knowledge_base(KB) == {"new": 0, "skipped": 0, "failed": 1}
        inc.update_knowledge_base("Andrew")
        assert rec["popen"].call_count == 1          # 第二库未再启 AX 子进程
        assert "跳过 AX 提取器" in _log_text()

    def test_stats_from_result_passes_abort_reason(self):
        stats = inc._stats_from_result({"new": 1, "skipped": 0, "failed": 0,
                                        "aborted": True,
                                        "abort_reason": "scroll_capability"})
        assert stats["abort_reason"] == "scroll_capability"
        # 无 reason 的结果不添键（与既有四键消费方零摩擦）
        assert "abort_reason" not in (inc._stats_from_result(
            {"new": 1, "skipped": 0, "failed": 0}) or {})
