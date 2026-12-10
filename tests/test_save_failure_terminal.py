"""连续 empty_clip 保存失败的终态机制（2026-12-09 评审 I-3）。

背景：近空/空壳失败按文章确定性复现——队列 id 升序无重试上限，一篇卡死 =
每个时槽都告警（调度器 exit 1）、17:10 兜底槽见残留必重跑、每轮烧剪藏预算。
机制：empty_clip 失败计数入 saver_failures 表（record_empty_clip_failure），
连续达 SAVE_FAILURE_TERMINAL_AFTER(3) → 全部待保存查询移出（saver
get_unsaved_articles/get_stats 与 update 侧 count_unsaved_articles 同口径），
运行开始时打印醒目清单 + 恢复 SQL；保存成功/删除清零（clear_save_failure），
reclaim 救回同样清零（复查 F-3：commit 成功后按救回 id 清行）。
只计 empty_clip：popup_missing/file_not_found 是环境问题，换轮自愈不推向终态。

隔离：全部走 temp_db（conftest 已 patch 全模块 DB_FILE）+ init_database 建表，
vault 指向 tmp——不触碰生产库与真实 vault。
"""
import sqlite3

import pytest

import ima_incremental_update as upd
import ima_obsidian_saver as saver
import reclaim_clippings
from ima_common import SAVE_FAILURE_TERMINAL_AFTER, init_database

ARTICLE = {"id": 1, "url": "https://mp.weixin.qq.com/s?__biz=B&mid=M&idx=1&sn=T1",
           "title": "终态测试文章甲", "kb": "AI", "published_date": None}


@pytest.fixture
def one_unsaved(temp_db):
    """temp DB + 一篇未保存文章（自增 id=1）"""
    init_database()
    con = sqlite3.connect(temp_db)
    con.execute(
        "INSERT INTO articles (url, title, knowledge_base, status, obsidian_saved) "
        "VALUES (?,?,?,?,?)",
        (ARTICLE["url"], ARTICLE["title"], "AI", "success", 0),
    )
    con.commit()
    con.close()


def _queued_ids():
    return {a["id"] for a in saver.get_unsaved_articles(10)}


class TestFailureCounter:
    def test_counts_consecutive_and_insert_or_update_paths(self, one_unsaved):
        assert saver.record_empty_clip_failure(1) == 1   # INSERT 分支
        assert saver.record_empty_clip_failure(1) == 2   # UPDATE 分支
        # 第二篇文章独立计数
        con = sqlite3.connect(saver.DB_FILE)
        con.execute("INSERT INTO articles (url, title, knowledge_base, status, obsidian_saved) "
                    "VALUES ('https://mp.weixin.qq.com/s?__biz=B&mid=M&idx=1&sn=T2', "
                    "'终态测试文章乙', 'AI', 'success', 0)")
        con.commit()
        con.close()
        assert saver.record_empty_clip_failure(2) == 1

    def test_below_threshold_still_queued(self, one_unsaved):
        for _ in range(SAVE_FAILURE_TERMINAL_AFTER - 1):
            saver.record_empty_clip_failure(1)
        assert _queued_ids() == {1}
        stats = saver.get_stats()
        assert stats["unsaved"] == 1 and stats["terminal"] == 0
        assert upd.count_unsaved_articles() == 1
        assert saver.get_terminal_save_failures() == []

    def test_at_threshold_excluded_from_every_queue_query(self, one_unsaved):
        for _ in range(SAVE_FAILURE_TERMINAL_AFTER):
            assert saver.record_empty_clip_failure(1) < SAVE_FAILURE_TERMINAL_AFTER + 1
        # saver 队列（全库与 --kb 两种口径）
        assert _queued_ids() == set()
        assert saver.get_unsaved_articles(10, kb="AI") == []
        # stats 与 update 侧残留计数同口径
        stats = saver.get_stats()
        assert stats["unsaved"] == 0 and stats["terminal"] == 1
        assert upd.count_unsaved_articles() == 0
        assert upd.count_unsaved_articles("AI") == 0
        # 终态清单（醒目日志数据源）
        rows = saver.get_terminal_save_failures()
        assert [(r[0], r[1], r[2], r[3]) for r in rows] == \
            [(1, "终态测试文章甲", "AI", SAVE_FAILURE_TERMINAL_AFTER)]
        assert rows[0][4]  # last_failed_at 有值

    def test_clear_on_success_requeues(self, one_unsaved):
        for _ in range(SAVE_FAILURE_TERMINAL_AFTER):
            saver.record_empty_clip_failure(1)
        assert _queued_ids() == set()
        saver.clear_save_failure(1)
        assert _queued_ids() == {1}
        con = sqlite3.connect(saver.DB_FILE)
        n = con.execute("SELECT COUNT(*) FROM saver_failures").fetchone()[0]
        con.close()
        assert n == 0


class TestMainLoopWiring:
    """main 循环接线：empty_clip 失败计数/终态提升打印、成功清零。浏览器栈全桩，
    save_one_article 桩返回 (status, date) 并按需写 _LAST_FAILURE_SIGNATURE。"""

    def _run_main(self, monkeypatch, tmp_path, status_sig):
        vault = tmp_path / "Vault"
        (vault / "Clippings").mkdir(parents=True, exist_ok=True)  # 同用例多轮运行复用
        monkeypatch.setattr(saver, "VAULT_DIR", vault)
        monkeypatch.setattr(saver, "CLIPPINGS_DIR", vault / "Clippings")
        monkeypatch.setattr(saver, "ensure_appnap_disabled", lambda: True)
        monkeypatch.setattr(saver, "ensure_chrome_js_enabled", lambda *a, **k: True)
        monkeypatch.setattr(saver, "preflight_clipper_env", lambda *a, **k: True)

        status, date_str, sig = status_sig

        def _save(article_, cfg, mode=None, dry_run=False, target_folder=None,
                  human_verify_window=0.0):
            saver._LAST_FAILURE_SIGNATURE = sig
            return status, date_str

        monkeypatch.setattr(saver, "save_one_article", _save)
        monkeypatch.setattr(saver, "get_unsaved_articles", lambda *a, **k: [dict(ARTICLE)])
        monkeypatch.setattr("sys.argv", ["ima_obsidian_saver.py", "--skip-reclaim",
                                         "--skip-preflight", "--kb", "AI", "--des", "AI"])
        saver.main()

    def test_empty_clip_failures_count_and_promote_to_terminal(self, one_unsaved, tmp_path, monkeypatch, capsys):
        # 第 1、2 次：计数不终态（全败退出码 1 的契约不变）
        for _ in (1, 2):
            with pytest.raises(SystemExit) as ei:
                self._run_main(monkeypatch, tmp_path, ("failed", None, "empty_clip"))
            assert ei.value.code == 1
            out = capsys.readouterr().out
            assert "已连续" not in out and "移出待保存队列" not in out
        con = sqlite3.connect(saver.DB_FILE)
        n = con.execute("SELECT consecutive FROM saver_failures WHERE article_id=1").fetchone()[0]
        con.close()
        assert n == 2
        # 第 3 次：达阈值，终态提升打印 + 恢复 SQL
        with pytest.raises(SystemExit) as ei:
            self._run_main(monkeypatch, tmp_path, ("failed", None, "empty_clip"))
        assert ei.value.code == 1
        out = capsys.readouterr().out
        assert "已连续 3 次 empty_clip 失败" in out
        assert "DELETE FROM saver_failures WHERE article_id=1;" in out
        con = sqlite3.connect(saver.DB_FILE)
        n = con.execute("SELECT consecutive FROM saver_failures WHERE article_id=1").fetchone()[0]
        con.close()
        assert n == SAVE_FAILURE_TERMINAL_AFTER

    def test_environment_signature_not_counted(self, one_unsaved, tmp_path, monkeypatch, capsys):
        """popup_missing（环境问题）不计数——终态只对确定性失败成立"""
        with pytest.raises(SystemExit):
            self._run_main(monkeypatch, tmp_path, ("failed", None, "popup_missing"))
        capsys.readouterr()
        con = sqlite3.connect(saver.DB_FILE)
        n = con.execute("SELECT COUNT(*) FROM saver_failures").fetchone()[0]
        con.close()
        assert n == 0

    def test_save_clears_counter_and_marks_saved(self, one_unsaved, tmp_path, monkeypatch, capsys):
        saver.record_empty_clip_failure(1)
        saver.record_empty_clip_failure(1)
        self._run_main(monkeypatch, tmp_path, ("saved", "260101", "unknown"))
        out = capsys.readouterr().out
        assert "移出队列" not in out
        con = sqlite3.connect(saver.DB_FILE)
        saved = con.execute("SELECT obsidian_saved FROM articles WHERE id=1").fetchone()[0]
        n = con.execute("SELECT COUNT(*) FROM saver_failures").fetchone()[0]
        con.close()
        assert saved == 1
        assert n == 0  # 计数行清零

    def test_deleted_clears_counter(self, one_unsaved, tmp_path, monkeypatch, capsys):
        saver.record_empty_clip_failure(1)
        self._run_main(monkeypatch, tmp_path, ("deleted", None, "unknown"))
        con = sqlite3.connect(saver.DB_FILE)
        n = con.execute("SELECT COUNT(*) FROM saver_failures").fetchone()[0]
        con.close()
        assert n == 0

    def test_terminal_only_queue_lists_before_early_return(self, one_unsaved, tmp_path, monkeypatch, capsys):
        """复查 F-1：队列只剩终态文章（unsaved==0 走早退）时，醒目清单是移出后
        唯一的自动信号，必须在早退之前照常打印——清单原放在保存主流程里，
        早退路径永远轮不到它"""
        for _ in range(SAVE_FAILURE_TERMINAL_AFTER):
            saver.record_empty_clip_failure(1)
        # _run_main 的 save 桩不会被调到：unsaved==0 在「本次处理」之前早退
        self._run_main(monkeypatch, tmp_path, ("saved", None, "unknown"))
        out = capsys.readouterr().out
        assert "以下文章连续 ≥3 次保存失败（empty_clip）" in out
        assert "id=1 [AI] 终态测试文章甲" in out
        assert "DELETE FROM saver_failures WHERE article_id=<id>;" in out
        assert "本次处理" not in out  # 确证走的是早退路径


class TestReclaimRescueClearsCounter:
    """复查 F-3：reclaim --apply 救回（回收滞留文件标 saved）也必须清失败计数——
    否则残留行让醒目清单/terminal 统计永远挂着已救回的文章。"""

    def test_apply_rescue_clears_failure_rows(self, temp_db, tmp_path, monkeypatch):
        init_database()
        con = sqlite3.connect(temp_db)
        con.execute(
            "INSERT INTO articles (url, title, knowledge_base, status, obsidian_saved) "
            "VALUES (?,?,?,?,?)",
            (ARTICLE["url"], ARTICLE["title"], "AI", "success", 0),
        )
        # N-3（12-10 复查）对照文章：同为终态但**无滞留文件**（不会被救回）——
        # 钉住 DELETE 的 WHERE 范围：救回清行只许清被救回的 id，不许清全表
        con.execute(
            "INSERT INTO articles (url, title, knowledge_base, status, obsidian_saved) "
            "VALUES (?,?,?,?,?)",
            ("https://mp.weixin.qq.com/s?__biz=B&mid=M&idx=1&sn=T2",
             "终态测试文章乙", "AI", "success", 0),
        )
        con.commit()
        con.close()
        for _ in range(SAVE_FAILURE_TERMINAL_AFTER):
            saver.record_empty_clip_failure(1)
            saver.record_empty_clip_failure(2)
        assert saver.get_stats()["terminal"] == 2  # 前置：双终态

        vault = tmp_path / "Vault"
        clip = vault / "Clippings"
        (vault / "AI").mkdir(parents=True)
        clip.mkdir(parents=True)
        (clip / "终态测试文章甲.md").write_text("正文\n*2026年1月2日 10:00*\n",
                                                encoding="utf-8")
        monkeypatch.setattr("reclaim_clippings.VAULT_DIR", vault)
        monkeypatch.setattr("reclaim_clippings.CLIPPINGS_DIR", clip)
        monkeypatch.setattr("ima_obsidian_saver.VAULT_DIR", vault)
        monkeypatch.setattr("ima_obsidian_saver.CLIPPINGS_DIR", clip)
        monkeypatch.setattr("sys.argv", ["reclaim_clippings.py", "--apply"])

        assert reclaim_clippings.main() == 0

        # 文件救回 + DB 标 saved + 被救回行清零；对照文章行必须原样保留
        assert (vault / "AI" / "260102 终态测试文章甲.md").exists()
        con = sqlite3.connect(temp_db)
        saved = con.execute("SELECT obsidian_saved FROM articles WHERE id=1").fetchone()[0]
        unsaved2 = con.execute("SELECT obsidian_saved FROM articles WHERE id=2").fetchone()[0]
        kept = con.execute("SELECT consecutive FROM saver_failures WHERE article_id=2").fetchone()
        n = con.execute("SELECT COUNT(*) FROM saver_failures").fetchone()[0]
        con.close()
        assert saved == 1
        assert unsaved2 == 0                       # 对照文章未被救回
        assert kept == (SAVE_FAILURE_TERMINAL_AFTER,)  # 对照行原样保留（WHERE 范围）
        assert n == 1                              # 全表只剩对照行
        stats = saver.get_stats()
        assert stats["terminal"] == 1
        assert stats["unsaved"] == 0               # 对照文章同为终态，队列口径本就排除它
