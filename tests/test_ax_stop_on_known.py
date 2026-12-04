"""AX 提取器适配回归：--stop-on-known 补扫模式 / @@RESULT@@ 结构化结果 /
save_article 可选 published_date。

stop_on_known 是 IDB 回落补扫专用模式：IDB 已把缓存里 50 条落库后，AX 只需
往下扫到「遇到已入库文章」即停。默认关闭，现有行为不变（对照 test_ax_wedge_guard）。
"""
import asyncio
import json
import sqlite3

import pytest

import ima_ax_extractor
import ima_incremental_update
from ima_ax_extractor import (_load_db_titles_norm, extract_articles,
                                normalize_title_for_compare, save_article, url_exists)
from ima_common import init_database, normalize_url
from tests.ax_fixtures import HEALTHY_STATE


def _walk(monkeypatch, *, pages, states=None, max_pages=10, stop_on_known=False,
          urls=(), kb_visible=True, known_before=None, old_titles=None):
    """最小走库装具：每页解析结果按序弹出，返回 (result, parsed_pages, calls)。

    pages：首元素若为 set 视为 db_titles（库内归一化标题），其余为每页解析结果，
    耗尽即 IndexError（精确钉死「解析了几页」）。
    states：读窗状态队列；**耗尽后持续返回最后一个状态**——走库每页读窗 1~2 次
    （首读/激活重读）、自愈还会多读，装具不要求用例手算读窗次数；只有需要精确
    队列的 wedge 用例才显式传入。默认恒为健康树。
    urls：extract_url_ax 的返回值序列（耗尽即 StopIteration——用例须给足）。
    kb_visible：_kb_visible_in_any_window 的固定返回（False = 窗口已离开目标库）。
    old_titles：_load_db_titles_norm(before=…) 的固定返回——「此前已入库」的标题集
    （补扫停止判定用）；缺省等于 db_titles（等价于不带 known_before）。

    装具桩掉全部外部触点（cua-driver 点击 / AXDocument 读取 / 重启导航），
    保证走库测试绝不触达真实 IMA。
    """
    pages = list(pages)
    states = list(states) if states is not None else [dict(HEALTHY_STATE)]
    parsed, calls = [], {"restart": 0}
    db_titles = set(pages.pop(0)) if pages and isinstance(pages[0], set) else set()
    url_iter = iter(urls)

    # temp_db 夹具只把 DB_FILE 指向空文件；走库收尾的 get_stats() 会查库，
    # 须先建表。由装具统一负责，用例不必各自记得调。
    init_database()

    def next_state(*_a):
        return states.pop(0) if len(states) > 1 else dict(states[0])

    monkeypatch.setattr(ima_ax_extractor, "MAX_PAGES", max_pages)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_CLICK_LOAD", 0)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_AFTER_CLOSE", 0)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_SCROLL", 0)
    monkeypatch.setattr(ima_ax_extractor, "close_all_article_tabs", lambda: 0)
    monkeypatch.setattr(ima_ax_extractor, "_kb_visible_in_any_window", lambda _kb: kb_visible)
    monkeypatch.setattr(ima_ax_extractor, "activate_ima", lambda: None)
    monkeypatch.setattr(ima_ax_extractor, "cmd_w_close", lambda **_kw: None)
    monkeypatch.setattr(ima_ax_extractor, "scroll_down", lambda *_a: None)
    monkeypatch.setattr(ima_ax_extractor.time, "sleep", lambda _s: None)
    monkeypatch.setattr(ima_ax_extractor, "get_window_state", next_state)
    pre_existing = db_titles if old_titles is None else old_titles
    monkeypatch.setattr(ima_ax_extractor, "_load_db_titles_norm",
                        lambda **kw: pre_existing if kw.get("before") else db_titles)
    monkeypatch.setattr(ima_ax_extractor, "parse_articles_from_tree",
                        lambda _state, _kb: parsed.append(1) or pages.pop(0))
    monkeypatch.setattr(ima_ax_extractor, "get_ima_main_window",
                        lambda: {"pid": 1, "window_id": 1, "bounds": {}})
    monkeypatch.setattr(ima_ax_extractor, "click_element",
                        lambda _p, _w, _e: True)
    monkeypatch.setattr(ima_ax_extractor, "extract_url_ax",
                        lambda *_a: next(url_iter))
    monkeypatch.setattr(ima_ax_extractor, "extract_title_ax", lambda: None)
    monkeypatch.setattr(ima_ax_extractor, "run_cua_call", lambda *_a, **_k: None)
    # 卡间脱落探测走独立通道 _read_main_window_md：本套用例不涉及卡间脱落，
    # 恒返回健康 md（相关场景见 test_ax_wedge_guard 的参数化用例）
    monkeypatch.setattr(ima_ax_extractor, "_read_main_window_md",
                        lambda: dict(states[0]).get("tree_markdown", ""))
    monkeypatch.setattr(ima_incremental_update, "restart_ima",
                        lambda: calls.update(restart=calls["restart"] + 1) or True)
    monkeypatch.setattr(ima_incremental_update, "navigate_to_kb",
                        lambda kb, allow_restart=True: True)

    result = asyncio.run(extract_articles(1, 1, "AI", stop_on_known=stop_on_known,
                                          known_before=known_before))
    return result, parsed, calls


def _p(*titles):
    return [{"element_index": i + 1, "title": t} for i, t in enumerate(titles)]


# ==================== stop_on_known ====================

class TestStopOnKnown:
    def test_stops_immediately_on_first_all_known_page(self, temp_db, monkeypatch):
        """补扫模式：首页标题全在库 → 立即停，不再滚动确认第二页。"""
        known = {"已知文章甲", "已知文章乙"}
        result, parsed, _ = _walk(
            monkeypatch, stop_on_known=True,
            pages=[known, _p("已知文章甲", "已知文章乙"), _p("已知文章丙")],
        )
        assert len(parsed) == 1
        assert result["aborted"] is False

    def test_default_mode_still_needs_two_known_pages(self, temp_db, monkeypatch):
        """默认模式行为不变：连续两页全已知才停。"""
        known = {"已知文章甲", "已知文章乙", "已知文章丙"}
        result, parsed, _ = _walk(
            monkeypatch, stop_on_known=False,
            pages=[known, _p("已知文章甲", "已知文章乙"), _p("已知文章丙")],
        )
        assert len(parsed) == 2

    def test_walks_past_unknown_pages_until_known(self, temp_db, monkeypatch):
        """补扫：先遇到新文页照常入库，再遇到全已知页即停。"""
        known = {"旧文章一", "旧文章二"}
        pages = [known,
                 _p("全新文章一的标题足够长以通过幻影校验"),   # 新文 → 入库
                 _p("旧文章一", "旧文章二"),                  # 全已知 → 停
                 _p("不该被解析的页面")]
        result, parsed, _ = _walk(monkeypatch, stop_on_known=True, pages=pages,
                                  urls=["https://mp.weixin.qq.com/s/brand-new-1"])
        assert result["new"] == 1
        assert len(parsed) == 2           # 第 3 页不该被解析
        assert url_exists("https://mp.weixin.qq.com/s/brand-new-1")

    def test_logs_reason(self, temp_db, monkeypatch, capsys):
        known = {"已知文章甲"}
        _walk(monkeypatch, stop_on_known=True,
              pages=[known, _p("已知文章甲")])
        assert "补扫模式：本页所有标题均已在库" in capsys.readouterr().out


# ==================== 补扫：越过本轮 IDB 刚入库的条目 ====================

class TestStopOnKnownRescan:
    """补扫的真实形态。

    IDB 回落补扫时，缓存里那 50 条**已经落库**——普通「全已知即停」会在第 1 页就停，
    补扫等于空转。known_before（IDB 入库前的 UTC 时刻）把停止判定里的「已入库」收窄
    为「此前已入库」：整页都是本轮刚写入的条目 → 只滚动不点击继续向下；整页均为此前
    已入库 → 才停。
    """

    FRESH = ["新文0", "新文1", "新文2", "新文3"]
    OLD = ["旧文0", "旧文1", "旧文2"]
    BEFORE = "2026-12-04 09:00:00"

    def test_stops_at_first_page_of_pre_existing_titles(self, temp_db, monkeypatch):
        pages = [set(self.FRESH + self.OLD), _p(*self.FRESH[:2]), _p(*self.FRESH[2:]),
                 _p(*self.OLD[:2]), _p("不该被解析的页面")]
        result, parsed, _ = _walk(monkeypatch, stop_on_known=True, known_before=self.BEFORE,
                                  old_titles=set(self.OLD), pages=pages)
        assert len(parsed) == 3          # 第 3 页（全旧文）触发停止，第 4 页不再解析
        assert result["aborted"] is False

    def test_without_cutoff_stops_on_first_all_known_page(self, temp_db, monkeypatch):
        """不带 known_before 的补扫（Task 3 语义不变）：首页全已知即停。"""
        pages = [set(self.FRESH + self.OLD), _p(*self.FRESH[:2]), _p("不该被解析的页面")]
        _, parsed, _ = _walk(monkeypatch, stop_on_known=True, known_before=None,
                             old_titles=set(self.OLD), pages=pages)
        assert len(parsed) == 1

    def test_mixed_known_page_without_unknowns_continues(self, temp_db, monkeypatch):
        """本轮新入库 + 此前已入库混排且无未知候选：不算「整页此前已入库」，继续翻页。"""
        pages = [set(self.FRESH + self.OLD), _p("新文0", "旧文0"), _p("旧文1", "新文1"),
                 _p("旧文2", "旧文0"), _p("不该被解析的页面")]
        _, parsed, _ = _walk(monkeypatch, stop_on_known=True, known_before=self.BEFORE,
                             old_titles=set(self.OLD), pages=pages)
        assert len(parsed) == 3

    def test_walks_older_unknown_then_stops(self, temp_db, monkeypatch):
        """越过新鲜区后遇到更早的漏网文章照常入库，再到整页旧文才停。"""
        init_database()
        old0_url = "https://mp.weixin.qq.com/s/old-0"
        assert save_article(old0_url, "旧文0", "AI") is True          # 已知卡：靠 URL 判已存在
        leaked = "更早漏网的文章标题足够长以通过幻影校验"
        pages = [set(self.FRESH + self.OLD), _p(*self.FRESH[:2]), _p(leaked, "旧文0"),
                 _p("旧文1", "旧文2"), _p("不该被解析的页面")]
        result, parsed, _ = _walk(monkeypatch, stop_on_known=True, known_before=self.BEFORE,
                                  old_titles=set(self.OLD), pages=pages,
                                  urls=["https://mp.weixin.qq.com/s/older-leak", old0_url])
        assert result["new"] == 1 and result["skipped"] == 1
        assert len(parsed) == 3
        assert url_exists("https://mp.weixin.qq.com/s/older-leak")

    def test_logs_continue_and_stop(self, temp_db, monkeypatch, capsys):
        pages = [set(self.FRESH + self.OLD), _p(*self.FRESH[:2]), _p(*self.OLD[:2])]
        _walk(monkeypatch, stop_on_known=True, known_before=self.BEFORE,
              old_titles=set(self.OLD), pages=pages)
        out = capsys.readouterr().out
        assert "继续向下补扫" in out
        assert "补扫模式：本页所有标题均已在库，停止补扫" in out
        assert "补扫提前停止" not in out          # 走到正常停止点，不该有降级告警


class TestStopOnKnownMismatchWarning:
    """标题系统性失配时补扫的降级必须可见（2026-12-04 Max 评审 M-4）。

    形态：AX 卡片标题与库内标题对不上 → 每页都有「未知候选」，点开却全部已在库。
    补扫会在缓存窗口内停住（窗口外的更早条目本轮未覆盖），且不计失败、不触发
    17:10 补扫。走查行为不变（无法离线验证），但两处早停都必须打显式告警。
    """

    DB_TITLE = "库内标题与列表标题对不上"
    KNOWN = ("https://mp.weixin.qq.com/s/known-a", "https://mp.weixin.qq.com/s/known-b")
    BEFORE = "2026-12-04 09:00:00"

    def _seed(self):
        init_database()
        for u in self.KNOWN:
            assert save_article(u, self.DB_TITLE, "AI") is True

    def _pages(self, n):
        """n 页失配页：每页 2 个「列表标题」（预检判未知），URL 却均已入库。
        URL 交替给：launchd 形态下页面标题读不到，幻影校验退化为「与上一篇不同」。"""
        pages = [_p(f"列表标题{p}-甲", f"列表标题{p}-乙") for p in range(n)]
        urls = [self.KNOWN[i % 2] for i in range(2 * n)]
        return pages, urls

    def test_consecutive_seen_stop_warns_in_rescan_mode(self, temp_db, monkeypatch, capsys):
        """主场景：第 2 页即触发「连续 N 篇已存在」早停（早于 3 页零新增熔断）。"""
        self._seed()
        pages, urls = self._pages(5)
        result, parsed, _ = _walk(
            monkeypatch, stop_on_known=True, known_before=self.BEFORE,
            old_titles={self.DB_TITLE}, pages=[{self.DB_TITLE}, *pages], urls=urls)
        assert len(parsed) == 2
        assert (result["new"], result["skipped"], result["aborted"]) == (0, 4, False)
        out = capsys.readouterr().out
        assert "可能已全部提取" in out                    # 停在「连续已存在」早停
        assert "补扫提前停止" in out

    def test_zero_new_fuse_warns_in_rescan_mode(self, temp_db, monkeypatch, capsys):
        self._seed()
        # 放宽「连续已存在」早停，让零新增熔断先到
        monkeypatch.setattr(ima_ax_extractor, "MAX_CONSECUTIVE_SEEN", 5)
        pages, urls = self._pages(5)
        result, parsed, _ = _walk(
            monkeypatch, stop_on_known=True, known_before=self.BEFORE,
            old_titles={self.DB_TITLE}, pages=[{self.DB_TITLE}, *pages], urls=urls[:6])
        assert len(parsed) == 3
        assert (result["new"], result["aborted"]) == (0, False)
        out = capsys.readouterr().out
        assert "连续 3 页有候选但零新增" in out           # 停在零新增熔断
        assert "补扫提前停止" in out

    def test_default_mode_keeps_old_logs_without_warning(self, temp_db, monkeypatch, capsys):
        """非补扫模式不加告警：这两个早停在那边是既有的正常收尾。"""
        self._seed()
        pages, urls = self._pages(5)
        _walk(monkeypatch, stop_on_known=False,
              pages=[{self.DB_TITLE}, *pages], urls=urls)
        out = capsys.readouterr().out
        assert "可能已全部提取" in out
        assert "补扫提前停止" not in out


class TestLoadDbTitlesBefore:
    """_load_db_titles_norm(before=…)：只取 extracted_at 早于该时刻的行。"""

    def test_before_filter_excludes_fresh_rows(self, temp_db):
        init_database()
        with sqlite3.connect(temp_db) as conn:
            conn.executemany(
                "INSERT INTO articles (url, title, knowledge_base, status, extracted_at)"
                " VALUES (?,?,?,'success',?)", [
                    ("https://mp.weixin.qq.com/s/old1", "旧文一", "AI", "2026-12-01 10:00:00"),
                    ("https://mp.weixin.qq.com/s/new1", "新文一", "AI", "2026-12-04 09:00:05"),
                    ("https://mp.weixin.qq.com/s/edge", "同秒文", "AI", "2026-12-04 09:00:00"),
                ])
        cutoff = "2026-12-04 09:00:00"
        assert _load_db_titles_norm(before=cutoff) == {normalize_title_for_compare("旧文一")}
        assert _load_db_titles_norm() == {
            normalize_title_for_compare(t) for t in ("旧文一", "新文一", "同秒文")}

    def test_null_extracted_at_counts_as_pre_existing(self, temp_db):
        init_database()
        with sqlite3.connect(temp_db) as conn:
            conn.execute("INSERT INTO articles (url, title, knowledge_base, status, extracted_at)"
                         " VALUES ('https://mp.weixin.qq.com/s/legacy','遗留文','AI','success',NULL)")
        assert _load_db_titles_norm(before="2026-12-04 09:00:00") == {
            normalize_title_for_compare("遗留文")}


# ==================== @@RESULT@@ / aborted ====================

class TestExtractResult:
    def test_returns_stats_dict(self, temp_db, monkeypatch):
        result, _, _ = _walk(monkeypatch, pages=[{"甲"}, _p("甲"), _p("甲")])
        for key in ("new", "skipped", "failed", "deleted", "aborted", "scroll_failures"):
            assert key in result, f"缺字段 {key}"
        assert result["aborted"] is False

    def test_empty_tree_unhealed_sets_aborted(self, temp_db, monkeypatch):
        """空树且自愈无效 → aborted=True（conftest 默认 restart_ima=False）。"""
        from tests.ax_fixtures import EMPTY_TREE_STATE
        states = [dict(EMPTY_TREE_STATE), dict(EMPTY_TREE_STATE)] * 6
        result, _, _ = _walk(monkeypatch, pages=[set()], states=states)
        assert result["aborted"] is True

    def test_menubar_unhealed_sets_aborted(self, temp_db, monkeypatch):
        from tests.ax_fixtures import WEDGED_STATE
        states = [dict(WEDGED_STATE), dict(WEDGED_STATE)] * 6
        result, _, _ = _walk(monkeypatch, pages=[set()], states=states)
        assert result["aborted"] is True

    def test_kb_drift_sets_aborted(self, temp_db, monkeypatch):
        result, _, _ = _walk(monkeypatch, pages=[{"甲"}, _p("甲")], kb_visible=False)
        assert result["aborted"] is True

    def test_normal_completion_not_aborted(self, temp_db, monkeypatch):
        result, _, _ = _walk(monkeypatch,
                             pages=[{"甲", "乙"}, _p("甲", "乙"), _p("甲", "乙")])
        assert result["aborted"] is False

    def test_aborted_flag_matches_log_anchor(self, temp_db, monkeypatch, capsys):
        """不变量：aborted 标志 ⇔ 日志出现「中止本库提取」锚点。

        两者由同一 _abort() 写入，杜绝「打了锚点没置位」或反之的不一致。
        """
        from tests.ax_fixtures import WEDGED_STATE
        states = [dict(WEDGED_STATE), dict(WEDGED_STATE)] * 6
        result, _, _ = _walk(monkeypatch, pages=[set()], states=states)
        out = capsys.readouterr().out
        assert result["aborted"] is ("中止本库提取" in out)

    def test_no_abort_log_when_not_aborted(self, temp_db, monkeypatch, capsys):
        _walk(monkeypatch, pages=[{"甲"}, _p("甲"), _p("甲")])
        assert "中止本库提取" not in capsys.readouterr().out


class TestCliResultLine:
    def _run_main(self, monkeypatch, temp_db, result, *extra_argv):
        """跑 AX 提取器 main()，把走库换成返回 result 的桩。返回 (seen_kwargs)。"""
        import sys
        import ima_common
        seen = {}
        monkeypatch.setattr(sys, "argv",
                            ["ima_ax_extractor.py", "--src", "AI", *extra_argv])
        monkeypatch.setattr(ima_ax_extractor, "init_database", lambda: None)
        monkeypatch.setattr(ima_ax_extractor, "get_stats", lambda: {"total": 0, "kb_count": 0})
        # main() 内部是 `from ima_common import verify_urls_canonical`，patch 源模块
        monkeypatch.setattr(ima_common, "verify_urls_canonical", lambda: [])
        monkeypatch.setattr(ima_ax_extractor, "is_daemon_running", lambda: True)
        monkeypatch.setattr(ima_ax_extractor, "activate_ima", lambda: None)
        monkeypatch.setattr(ima_ax_extractor.time, "sleep", lambda _s: None)
        monkeypatch.setattr(ima_ax_extractor, "get_ima_main_window",
                            lambda: {"pid": 1, "window_id": 1, "bounds": {}})
        monkeypatch.setattr(ima_ax_extractor, "_verify_kb_or_exit", lambda _kb: None)
        monkeypatch.setattr(ima_ax_extractor, "get_window_state",
                            lambda _p, _w: dict(HEALTHY_STATE))
        monkeypatch.setattr(ima_ax_extractor, "parse_articles_from_tree",
                            lambda _s, _kb: [{"element_index": 1, "title": "某文章"}])

        async def fake_extract(_p, _w, _kb, stop_on_known=False, known_before=None):
            seen["stop_on_known"] = stop_on_known
            seen["known_before"] = known_before
            return dict(result)
        monkeypatch.setattr(ima_ax_extractor, "extract_articles", fake_extract)
        asyncio.run(ima_ax_extractor.main())
        return seen

    def _payload(self, capsys):
        lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
        assert lines[-1].startswith("@@RESULT@@ "), lines[-1]
        return json.loads(lines[-1][len("@@RESULT@@ "):])

    def test_main_prints_result_line_last(self, temp_db, monkeypatch, capsys):
        result = {"new": 3, "skipped": 1, "failed": 0, "deleted": 0,
                  "aborted": False, "scroll_failures": 0}
        self._run_main(monkeypatch, temp_db, result)
        assert self._payload(capsys) == result

    def test_main_aborted_result(self, temp_db, monkeypatch, capsys):
        result = {"new": 0, "skipped": 0, "failed": 0, "deleted": 0,
                  "aborted": True, "scroll_failures": 0}
        self._run_main(monkeypatch, temp_db, result)
        assert self._payload(capsys)["aborted"] is True

    def test_stop_on_known_flag_default_false(self, temp_db, monkeypatch, capsys):
        seen = self._run_main(
            monkeypatch, temp_db,
            {"new": 0, "skipped": 0, "failed": 0, "deleted": 0,
             "aborted": False, "scroll_failures": 0})
        assert seen["stop_on_known"] is False

    def test_stop_on_known_flag_parsed(self, temp_db, monkeypatch, capsys):
        """--stop-on-known 透传到 extract_articles。"""
        seen = self._run_main(
            monkeypatch, temp_db,
            {"new": 0, "skipped": 0, "failed": 0, "deleted": 0,
             "aborted": False, "scroll_failures": 0},
            "--stop-on-known")
        assert seen["stop_on_known"] is True

    def test_known_before_flag_parsed(self, temp_db, monkeypatch, capsys):
        """--known-before 透传到 extract_articles（与 --stop-on-known 独立）。"""
        seen = self._run_main(
            monkeypatch, temp_db,
            {"new": 0, "skipped": 0, "failed": 0, "deleted": 0,
             "aborted": False, "scroll_failures": 0},
            "--stop-on-known", "--known-before", "2026-12-04 09:00:00")
        assert seen["known_before"] == "2026-12-04 09:00:00"

    def test_known_before_default_none(self, temp_db, monkeypatch, capsys):
        seen = self._run_main(
            monkeypatch, temp_db,
            {"new": 0, "skipped": 0, "failed": 0, "deleted": 0,
             "aborted": False, "scroll_failures": 0})
        assert seen["known_before"] is None

    @pytest.mark.parametrize("bad", ["2026-12-04T09:00:00", "2026-12-04", "now", ""])
    def test_known_before_malformed_exits_2(self, temp_db, monkeypatch, capsys, bad):
        """格式必须与 SQLite CURRENT_TIMESTAMP 一致（字符串比较的前提），否则拒绝启动。"""
        with pytest.raises(SystemExit) as ei:
            self._run_main(
                monkeypatch, temp_db,
                {"new": 0, "skipped": 0, "failed": 0, "deleted": 0,
                 "aborted": False, "scroll_failures": 0},
                "--stop-on-known", "--known-before", bad)
        assert ei.value.code == 2
        assert "--known-before" in capsys.readouterr().err


# ==================== save_article published_date ====================

class TestSaveArticlePublishedDate:
    def test_writes_published_date(self, seeded_db):
        url = "https://mp.weixin.qq.com/s/with-date-001"
        assert save_article(url, "标题", "AI", published_date="261130") is True
        with sqlite3.connect(seeded_db) as conn:
            assert conn.execute(
                "SELECT published_date FROM articles WHERE url=?",
                (normalize_url(url),)).fetchone()[0] == "261130"

    def test_default_none_keeps_null(self, seeded_db):
        """不传 published_date → NULL（现有调用点行为不变）。"""
        url = "https://mp.weixin.qq.com/s/no-date-002"
        save_article(url, "标题", "AI")
        with sqlite3.connect(seeded_db) as conn:
            assert conn.execute(
                "SELECT published_date FROM articles WHERE url=?",
                (normalize_url(url),)).fetchone()[0] is None

    def test_existing_row_not_overwritten(self, seeded_db):
        """INSERT OR IGNORE：已入库行不被新的 published_date 覆盖。"""
        url = "https://mp.weixin.qq.com/s/keep-old-003"
        save_article(url, "原标题", "AI", published_date="250101")
        save_article(url, "新标题", "AI", published_date="261202")
        with sqlite3.connect(seeded_db) as conn:
            assert conn.execute(
                "SELECT title, published_date FROM articles WHERE url=?",
                (normalize_url(url),)).fetchone() == ("原标题", "250101")

    def test_non_wechat_still_rejected_with_date(self, seeded_db):
        assert save_article("https://github.com/x", "t", "AI", published_date="261130") is False
        assert not url_exists("https://github.com/x")
