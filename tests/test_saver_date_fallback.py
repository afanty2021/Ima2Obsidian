"""保存器日期三级兜底：页面真日期 > DB 日期（IDB 提取器写入） > 今日。

背景：IDB 快速提取器在提取阶段把文章发布日期写进 articles.published_date
（命中率约 96%）。保存器此前完全不读该字段，页面 #publish_time 取不到时
直接「按今日命名兜底」并覆盖 DB——提取阶段拿到的真实日期就此丢失。

优先级（用户确认）：页面真日期 > DB 日期 > 今日。save_one_article 的
(status, date_str) 二元组契约不变（TestSaveOneArticleTupleContract 钉死）。
"""
import sqlite3
from datetime import datetime
from unittest.mock import patch

import pytest

import ima_obsidian_saver as sv
from ima_common import init_database


@pytest.fixture
def vault(tmp_path, monkeypatch):
    v = tmp_path / "Vault"
    (v / "Clippings").mkdir(parents=True)
    monkeypatch.setattr(sv, "VAULT_DIR", v)
    monkeypatch.setattr(sv, "CLIPPINGS_DIR", v / "Clippings")
    # 落盘轮询预算：须 >0，否则 `while time.time() < deadline` 一次都不进
    monkeypatch.setattr(sv, "WAIT_CLIP_TOTAL", 2.0)
    # main() 启动即触达的系统调用（AppNap / Chrome JS 开关）一律桩掉，用例不得碰真实系统
    monkeypatch.setattr(sv, "ensure_appnap_disabled", lambda: True)
    monkeypatch.setattr(sv, "ensure_chrome_js_enabled", lambda *_a: True)
    return v


ARTICLE = {"id": 1, "url": "https://mp.weixin.qq.com/s/x", "title": "测试文章", "kb": "AI"}
BROWSER = {"app": "Google Chrome", "shortcut_mods": ["option", "shift"]}


class _FakeClock:
    """单调假时钟：sleep 推进时间，落盘轮询循环必进且必停（不依赖真实等待）。"""

    def __init__(self):
        self.now = 1_000_000.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(float(seconds), 0.25)


def _patch_browser(date_from_snapshot, date_from_content=None):
    """桩掉浏览器交互链；页面日期与文件内容日期可分别控制。"""
    today = datetime.now().strftime("%y%m%d")
    return patch.multiple(
        sv,
        open_url=lambda *_a: None,
        wait_page_ready=lambda *_a, **_k: 0,
        read_page_snapshot=lambda *_a, **_k: {"title": "测试", "text": "正文",
                                               "publish_time": date_from_snapshot},
        handle_verify_page=lambda *_a, **_k: False,
        extract_publish_date_js=lambda *_a, **_k: None,
        activate_browser=lambda *_a: None,
        trigger_quick_clip=lambda *_a: None,
        close_tab=lambda *_a, **_k: None,
        get_frontmost_app=lambda: "Google Chrome",
        _reprobe_add_button=lambda: False,
        time=_FakeClock(),
        # find_and_rename 按标题匹配返回（是否成功, 实际用于命名的日期）
        find_and_rename_in_vault=lambda title, date_str, *_a, **_k: (
            (True, date_from_content) if date_from_content is not None else (True, date_str)),
        # dry-run 路径不走；保留原函数避免被 extract_publish_date 依赖
        extract_publish_date=lambda *_a, **_k: today,
    )


class TestGetUnsavedArticles:
    def test_includes_published_date(self, temp_db):
        init_database()
        with sqlite3.connect(temp_db) as conn:
            conn.execute(
                "INSERT INTO articles (url, title, knowledge_base, status, published_date)"
                " VALUES (?,?,?,?,?)",
                ("https://mp.weixin.qq.com/s/with-date", "t", "AI", "success", "261130"))
            conn.execute(
                "INSERT INTO articles (url, title, knowledge_base, status)"
                " VALUES (?,?,?,?)",
                ("https://mp.weixin.qq.com/s/no-date", "t2", "AI", "success"))
        rows = sv.get_unsaved_articles(10)
        by_url = {r["url"]: r for r in rows}
        assert by_url["https://mp.weixin.qq.com/s/with-date"]["published_date"] == "261130"
        assert by_url["https://mp.weixin.qq.com/s/no-date"]["published_date"] is None

    def test_filtered_by_kb_still_includes_published_date(self, temp_db):
        init_database()
        with sqlite3.connect(temp_db) as conn:
            conn.execute(
                "INSERT INTO articles (url, title, knowledge_base, status, published_date)"
                " VALUES (?,?,?,?,?)",
                ("https://mp.weixin.qq.com/s/kb-date", "t", "Invest", "success", "250101"))
        rows = sv.get_unsaved_articles(10, "Invest")
        assert rows[0]["published_date"] == "250101"


class TestSaveOneArticleDateFallback:
    def test_page_date_wins_over_db_date(self, vault):
        article = dict(ARTICLE, published_date="250101")
        with _patch_browser("2026年11月30日 19:44"):
            status, date_str = sv.save_one_article(article, BROWSER)
        assert (status, date_str) == ("saved", "261130")

    def test_db_date_used_when_page_date_missing(self, vault, capsys):
        article = dict(ARTICLE, published_date="250304")
        with _patch_browser(None):
            status, date_str = sv.save_one_article(article, BROWSER)
        assert (status, date_str) == ("saved", "250304")
        assert "发布日期(DB 提取缓存)" in capsys.readouterr().out

    def test_today_when_both_missing(self, vault):
        article = dict(ARTICLE, published_date=None)
        with _patch_browser(None):
            status, date_str = sv.save_one_article(article, BROWSER)
        assert status == "saved"
        assert date_str == datetime.now().strftime("%y%m%d")

    def test_no_db_date_key_treated_as_missing(self, vault):
        """旧调用方的 article 字典没有 published_date 键 → 走今日兜底。"""
        with _patch_browser(None):
            status, date_str = sv.save_one_article(dict(ARTICLE), BROWSER)
        assert date_str == datetime.now().strftime("%y%m%d")

    def test_invalid_db_date_format_ignored(self, vault):
        """DB 里的脏值（非 6 位 YYMMDD）不得用于命名。"""
        article = dict(ARTICLE, published_date="not-a-date")
        with _patch_browser(None):
            status, date_str = sv.save_one_article(article, BROWSER)
        assert date_str == datetime.now().strftime("%y%m%d")

    def test_content_date_still_overrides_everything(self, vault):
        """剪藏文件内容里的日期优先级最高（现状不变）：覆盖页面日期与 DB 日期。"""
        article = dict(ARTICLE, published_date="250304")
        with _patch_browser("2026年11月30日 19:44", date_from_content="240101"):
            status, date_str = sv.save_one_article(article, BROWSER)
        assert date_str == "240101"

    def test_content_date_overrides_db_date(self, vault):
        article = dict(ARTICLE, published_date="250304")
        with _patch_browser(None, date_from_content="240101"):
            status, date_str = sv.save_one_article(article, BROWSER)
        assert date_str == "240101"

    def test_tuple_contract_unchanged(self, vault):
        article = dict(ARTICLE, published_date="250304")
        with _patch_browser(None):
            result = sv.save_one_article(article, BROWSER)
        assert isinstance(result, tuple) and len(result) == 2


class TestMarkSavedPreservesDbDate:
    """main() 落库：date_str 为今日兜底值时传 None，避免 COALESCE 覆盖 DB 真实日期。

    save_one_article 的二元组不携带「是否兜底值」，裁决放在 published_date_for_mark：
    date_str == 今日 且 DB 另有合法日期 ⇒ None。
    """

    def _decide(self, date_str, db_date):
        article = {"id": 1, "published_date": db_date}
        return sv.published_date_for_mark(date_str, article)

    def test_real_date_passed_through(self):
        assert self._decide("261130", "250101") == "261130"

    def test_today_fallback_yields_none_when_db_has_real_date(self):
        today = datetime.now().strftime("%y%m%d")
        assert self._decide(today, "250304") is None

    def test_today_fallback_keeps_today_when_db_empty(self):
        today = datetime.now().strftime("%y%m%d")
        assert self._decide(today, None) == today

    def test_today_fallback_keeps_today_when_db_is_also_today(self):
        today = datetime.now().strftime("%y%m%d")
        assert self._decide(today, today) == today

    def test_invalid_db_date_not_preserved(self):
        today = datetime.now().strftime("%y%m%d")
        assert self._decide(today, "garbage") == today
        assert self._decide(today, "261399") == today      # 6 位但非真实日历日
        assert self._decide(today, 261130) == today         # 非字符串（SQLite 类型漂移）

    def test_none_date_str_yields_none(self):
        assert sv.published_date_for_mark(None, {"published_date": "250304"}) is None

    def test_missing_db_date_key_tolerated(self):
        """旧调用方的 article 字典没有 published_date 键。"""
        today = datetime.now().strftime("%y%m%d")
        assert sv.published_date_for_mark("261130", {"id": 1}) == "261130"
        assert sv.published_date_for_mark(today, {"id": 1}) == today


class TestMainDoesNotClobberDbDate:
    def _run_main(self, temp_db, monkeypatch, vault, db_date, page_date):
        """跑 saver main() 一篇；返回 (落库的 published_date, 文件名日期)。"""
        import sys
        init_database()
        with sqlite3.connect(temp_db) as conn:
            conn.execute("DELETE FROM articles")
            conn.execute(
                "INSERT INTO articles (id, url, title, knowledge_base, status, published_date)"
                " VALUES (1,'https://mp.weixin.qq.com/s/x','测试文章','AI','success',?)",
                (db_date,))
        monkeypatch.setattr(sys, "argv", ["ima_obsidian_saver.py", "--skip-reclaim",
                                          "--skip-preflight"])
        monkeypatch.setattr(sv, "get_stats", lambda *_a: {"total": 1, "saved": 0,
                                                           "unsaved": 1, "deleted": 0})
        monkeypatch.setattr(sv, "MAX_SAVE_PER_RUN", 1)
        with _patch_browser(page_date), \
             patch.object(sv.sys, "exit", lambda code=0: None):
            sv.main()
        with sqlite3.connect(temp_db) as conn:
            row = conn.execute("SELECT published_date, obsidian_saved FROM articles WHERE id=1").fetchone()
        return row

    def test_page_date_missing_keeps_db_date(self, temp_db, monkeypatch, vault):
        row = self._run_main(temp_db, monkeypatch, vault, db_date="250304", page_date=None)
        assert row == ("250304", 1)

    def test_page_date_present_overrides_db_date(self, temp_db, monkeypatch, vault):
        row = self._run_main(temp_db, monkeypatch, vault, db_date="250304",
                             page_date="2026年11月30日 19:44")
        assert row == ("261130", 1)

    def test_no_dates_anywhere_falls_back_to_today(self, temp_db, monkeypatch, vault):
        """DB 空 + 页面空：沿用现状——今日兜底值照写（文件也以今日命名）。"""
        row = self._run_main(temp_db, monkeypatch, vault, db_date=None, page_date=None)
        assert row == (datetime.now().strftime("%y%m%d"), 1)
