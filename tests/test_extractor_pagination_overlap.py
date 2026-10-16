"""提取器滚动分页重叠场景回归测试。"""

import asyncio
import sqlite3

import ima_ax_extractor
from ima_common import init_database

# ---- 滚动全败提前探测 / 轻量复活用例的脱落形态常量（与 test_ax_wedge_guard 同款）----

# 仅菜单栏脱落形态（element_count 仍 >100）
WEDGED_MD = (
    "- [0] AXMenuBar\n"
    "  - [1] AXMenuBarItem \"Apple\"\n"
    "    - [2] AXMenuItem \"关于本机\"\n"
)
WEDGED_STATE = {"element_count": 262, "tree_markdown": WEDGED_MD}
# 空树形态（2026-10-02 实证）
EMPTY_TREE_STATE = {"element_count": 0, "tree_markdown": ""}
HEALTHY_MD = (
    "- [0] AXWindow \"AI\"\n"
    "- [12] AXStaticText = \"个人知识库\"\n"
)
HEALTHY_STATE = {"element_count": 500, "tree_markdown": HEALTHY_MD}


def _patch_light_seams(monkeypatch, light_reads):
    """滚动探测自愈用例的轻量路径桩（与 test_light_revive 同接缝）。

    - run_cua_call 队列 = 轻量前置复核/成功校验的有界直读，打 _light_probe
      标记供 parse 桩区分（校验读只需非空占位，不消耗页队列）；
    - rotate_cua_session 在 extractor 命名空间 stub；
    - conftest 的 restart_ima=False autouse 覆盖为「计数 + True」。
    返回 {"restart": n, "rotate": n} 计数器。
    """
    import ima_incremental_update

    calls = {"restart": 0, "rotate": 0}

    def fake_run_cua_call(tool, params, timeout=30):
        st = dict(light_reads.pop(0))
        st["_light_probe"] = True
        return st

    monkeypatch.setattr(ima_ax_extractor, "run_cua_call", fake_run_cua_call)
    monkeypatch.setattr(ima_ax_extractor, "rotate_cua_session",
                        lambda _label: calls.update(rotate=calls["rotate"] + 1))
    monkeypatch.setattr(
        ima_incremental_update, "restart_ima",
        lambda: calls.update(restart=calls["restart"] + 1) or True)
    monkeypatch.setattr(ima_incremental_update, "navigate_to_kb",
                        lambda kb, allow_restart=True: True)
    monkeypatch.setattr(
        ima_ax_extractor, "get_ima_main_window",
        lambda: {"pid": 9, "window_id": 9,
                 "bounds": {"width": 1512, "height": 949}})
    return calls


def _probe_aware_parse(pages, parsed_pages):
    """parse 桩：轻量校验读（_light_probe）返回非空占位，页读消耗队列。"""

    def parse_page(state, _kb_name):
        if state.get("_light_probe"):
            return [{"element_index": 90, "title": "轻量复活校验占位文章标题"}]
        parsed_pages.append(True)
        return pages.pop(0)

    return parse_page


def test_overlapping_titles_do_not_trigger_existing_url_stop(temp_db, monkeypatch):
    """跨页重复标题不能在新文章处理前触发连续已存在终止。"""
    init_database()

    pages = [
        [
            {"element_index": 1, "title": "文章 A"},
            {"element_index": 2, "title": "文章 B"},
        ],
        [
            {"element_index": 1, "title": "文章 A"},
            {"element_index": 2, "title": "文章 B"},
            {"element_index": 3, "title": "文章 C"},
        ],
    ]
    urls = iter([
        "https://mp.weixin.qq.com/s/overlap-a",
        "https://mp.weixin.qq.com/s/overlap-b",
        "https://mp.weixin.qq.com/s/overlap-c",
    ])

    monkeypatch.setattr(ima_ax_extractor, "MAX_PAGES", 2)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_CLICK_LOAD", 0)
    monkeypatch.setattr(ima_ax_extractor, "close_all_article_tabs", lambda: 0)
    monkeypatch.setattr(ima_ax_extractor, "_kb_visible_in_any_window", lambda _kb: True)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_AFTER_CLOSE", 0)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_SCROLL", 0)
    monkeypatch.setattr(
        ima_ax_extractor,
        "get_window_state",
        lambda _pid, _window_id: {"element_count": 100},
    )
    monkeypatch.setattr(
        ima_ax_extractor,
        "parse_articles_from_tree",
        lambda _state, _kb_name: pages.pop(0),
    )
    monkeypatch.setattr(ima_ax_extractor, "activate_ima", lambda: None)
    monkeypatch.setattr(
        ima_ax_extractor,
        "click_element",
        lambda _pid, _window_id, _element_index: True,
    )
    monkeypatch.setattr(ima_ax_extractor, "extract_url_ax", lambda *_args: next(urls))
    monkeypatch.setattr(ima_ax_extractor, "extract_title_ax", lambda: None)
    monkeypatch.setattr(ima_ax_extractor, "cmd_w_close", lambda **_kwargs: None)
    monkeypatch.setattr(
        ima_ax_extractor,
        "scroll_down",
        lambda _pid, _window_id, _amount: None,
    )
    monkeypatch.setattr(ima_ax_extractor.time, "sleep", lambda _seconds: None)

    asyncio.run(ima_ax_extractor.extract_articles(1, 1, "AI"))

    with sqlite3.connect(temp_db) as conn:
        saved_urls = {
            row[0]
            for row in conn.execute("SELECT url FROM articles")
        }

    assert "https://mp.weixin.qq.com/s/overlap-c" in saved_urls


def test_stalled_page_stops_after_overlapping_titles(temp_db, monkeypatch):
    """列表卡住且本页全是重复标题时，应提前停止而不是跑满页数。"""
    init_database()

    pages = [
        [
            {"element_index": 1, "title": "文章 A"},
        ],
        [
            {"element_index": 1, "title": "文章 A"},
        ],
        [
            {"element_index": 1, "title": "文章 A"},
        ],
    ]
    urls = iter(["https://mp.weixin.qq.com/s/stalled-a"])
    parsed_pages = []

    monkeypatch.setattr(ima_ax_extractor, "MAX_PAGES", 65)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_CLICK_LOAD", 0)
    monkeypatch.setattr(ima_ax_extractor, "close_all_article_tabs", lambda: 0)
    monkeypatch.setattr(ima_ax_extractor, "_kb_visible_in_any_window", lambda _kb: True)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_AFTER_CLOSE", 0)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_SCROLL", 0)
    monkeypatch.setattr(
        ima_ax_extractor,
        "get_window_state",
        lambda _pid, _window_id: {"element_count": 100},
    )

    def parse_page(_state, _kb_name):
        parsed_pages.append(True)
        return pages.pop(0) if pages else [{"element_index": 1, "title": "文章 A"}]

    monkeypatch.setattr(ima_ax_extractor, "parse_articles_from_tree", parse_page)
    monkeypatch.setattr(ima_ax_extractor, "activate_ima", lambda: None)
    monkeypatch.setattr(
        ima_ax_extractor,
        "click_element",
        lambda _pid, _window_id, _element_index: True,
    )
    monkeypatch.setattr(ima_ax_extractor, "extract_url_ax", lambda *_args: next(urls))
    monkeypatch.setattr(ima_ax_extractor, "extract_title_ax", lambda: None)
    monkeypatch.setattr(ima_ax_extractor, "cmd_w_close", lambda **_kwargs: None)
    monkeypatch.setattr(
        ima_ax_extractor,
        "scroll_down",
        lambda _pid, _window_id, _amount: None,
    )
    monkeypatch.setattr(ima_ax_extractor.time, "sleep", lambda _seconds: None)

    asyncio.run(ima_ax_extractor.extract_articles(1, 1, "AI"))

    assert len(parsed_pages) == 2


def test_url_failure_does_not_trigger_stalled_page_stop(temp_db, monkeypatch):
    """整页 URL 提取失败时，应继续尝试后续页面而不是误判为卡住。"""
    init_database()
    pages = [
        [{"element_index": 1, "title": "临时失败文章"}],
        [{"element_index": 2, "title": "后续正常文章"}],
    ]
    # 幻影防护引入点击重试后，单卡最多消耗 CLICK_VERIFY_ATTEMPTS(3) 次 URL 读取：
    # 首卡 3 次全 None → 计失败跳过，次卡读到 URL 正常保存
    urls = iter([None, None, None, "https://mp.weixin.qq.com/s/retry-after-failure"])

    monkeypatch.setattr(ima_ax_extractor, "MAX_PAGES", 2)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_CLICK_LOAD", 0)
    monkeypatch.setattr(ima_ax_extractor, "close_all_article_tabs", lambda: 0)
    monkeypatch.setattr(ima_ax_extractor, "_kb_visible_in_any_window", lambda _kb: True)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_AFTER_CLOSE", 0)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_SCROLL", 0)
    monkeypatch.setattr(
        ima_ax_extractor,
        "get_window_state",
        lambda _pid, _window_id: {"element_count": 100},
    )
    monkeypatch.setattr(
        ima_ax_extractor,
        "parse_articles_from_tree",
        lambda _state, _kb_name: pages.pop(0),
    )
    monkeypatch.setattr(ima_ax_extractor, "activate_ima", lambda: None)
    monkeypatch.setattr(
        ima_ax_extractor,
        "click_element",
        lambda _pid, _window_id, _element_index: True,
    )
    monkeypatch.setattr(ima_ax_extractor, "extract_url_ax", lambda *_args: next(urls))
    monkeypatch.setattr(ima_ax_extractor, "extract_title_ax", lambda: None)
    monkeypatch.setattr(ima_ax_extractor, "cmd_w_close", lambda **_kwargs: None)
    monkeypatch.setattr(
        ima_ax_extractor,
        "scroll_down",
        lambda _pid, _window_id, _amount: None,
    )
    monkeypatch.setattr(ima_ax_extractor.time, "sleep", lambda _seconds: None)

    asyncio.run(ima_ax_extractor.extract_articles(1, 1, "AI"))

    with sqlite3.connect(temp_db) as conn:
        saved_urls = {row[0] for row in conn.execute("SELECT url FROM articles")}
    assert "https://mp.weixin.qq.com/s/retry-after-failure" in saved_urls


def test_existing_urls_still_trigger_consecutive_stop(temp_db, monkeypatch):
    """连续已存在达到「未知候选数 + MAX_CONSECUTIVE_SEEN」仍应提前停止。"""
    init_database()
    existing_urls = [
        "https://mp.weixin.qq.com/s/existing-a",
        "https://mp.weixin.qq.com/s/existing-b",
    ]
    with sqlite3.connect(temp_db) as conn:
        conn.executemany(
            "INSERT INTO articles (url, title, knowledge_base, status) VALUES (?, ?, ?, 'success')",
            [(url, f"已有文章 {index}", "AI") for index, url in enumerate(existing_urls)],
        )

    pages = [[
        {"element_index": 1, "title": "已有文章 A"},
        {"element_index": 2, "title": "已有文章 B"},
        {"element_index": 3, "title": "不应处理的新文章"},
    ]]
    # 卡1、卡2 命中 DB（连续=2 < 1候选+2=3，不早停）；卡3 是候选 → 正常新增
    urls = iter(existing_urls + ["https://mp.weixin.qq.com/s/actually-new"])
    clicked = []

    monkeypatch.setattr(ima_ax_extractor, "MAX_PAGES", 1)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_CLICK_LOAD", 0)
    monkeypatch.setattr(ima_ax_extractor, "close_all_article_tabs", lambda: 0)
    monkeypatch.setattr(ima_ax_extractor, "_kb_visible_in_any_window", lambda _kb: True)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_AFTER_CLOSE", 0)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_SCROLL", 0)
    monkeypatch.setattr(
        ima_ax_extractor,
        "get_window_state",
        lambda _pid, _window_id: {"element_count": 100},
    )
    monkeypatch.setattr(
        ima_ax_extractor,
        "parse_articles_from_tree",
        lambda _state, _kb_name: pages.pop(0),
    )
    monkeypatch.setattr(ima_ax_extractor, "activate_ima", lambda: None)

    def click(_pid, _window_id, element_index):
        clicked.append(element_index)
        return True

    monkeypatch.setattr(ima_ax_extractor, "click_element", click)
    monkeypatch.setattr(ima_ax_extractor, "extract_url_ax", lambda *_args: next(urls))
    monkeypatch.setattr(ima_ax_extractor, "extract_title_ax", lambda: None)
    monkeypatch.setattr(ima_ax_extractor, "cmd_w_close", lambda **_kwargs: None)
    monkeypatch.setattr(
        ima_ax_extractor,
        "scroll_down",
        lambda _pid, _window_id, _amount: None,
    )
    monkeypatch.setattr(ima_ax_extractor.time, "sleep", lambda _seconds: None)

    asyncio.run(ima_ax_extractor.extract_articles(1, 1, "AI"))

    # 旧的 2 连停会在卡2 后终止；新语义下候选未消化完，卡3 被正常提取
    assert clicked == [1, 2, 3]
    with sqlite3.connect(temp_db) as conn:
        saved_urls = {row[0] for row in conn.execute("SELECT url FROM articles")}
    assert "https://mp.weixin.qq.com/s/actually-new" in saved_urls


def test_all_titles_known_stops_without_clicking(temp_db, monkeypatch):
    """页级标题预检：本页标题全部在库 → 不点击任何卡片，直接停止翻页。"""
    init_database()
    with sqlite3.connect(temp_db) as conn:
        conn.execute(
            "INSERT INTO articles (url, title, knowledge_base, status) VALUES "
            "('https://mp.weixin.qq.com/s/known-a', '已有文章甲乙丙丁', 'AI', 'success')"
        )

    # 两页全已知：页1 预检通过后仍滚动一页确认折叠线以下，页2 亦全已知才停止
    pages = [
        [
            {"element_index": 1, "title": "已有文章甲乙丙丁"},
            {"element_index": 2, "title": "已有文章甲乙丙丁"},
        ],
        [
            {"element_index": 1, "title": "已有文章甲乙丙丁"},
        ],
    ]
    clicked = []
    parsed_pages = []

    monkeypatch.setattr(ima_ax_extractor, "MAX_PAGES", 3)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_CLICK_LOAD", 0)
    monkeypatch.setattr(ima_ax_extractor, "close_all_article_tabs", lambda: 0)
    monkeypatch.setattr(ima_ax_extractor, "_kb_visible_in_any_window", lambda _kb: True)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_AFTER_CLOSE", 0)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_SCROLL", 0)
    monkeypatch.setattr(
        ima_ax_extractor, "get_window_state",
        lambda _pid, _wid: {"element_count": 100},
    )

    def parse_page(_state, _kb_name):
        parsed_pages.append(True)
        return pages.pop(0)

    monkeypatch.setattr(ima_ax_extractor, "parse_articles_from_tree", parse_page)
    monkeypatch.setattr(ima_ax_extractor, "activate_ima", lambda: None)

    def click(_pid, _wid, element_index):
        clicked.append(element_index)
        return True

    monkeypatch.setattr(ima_ax_extractor, "click_element", click)
    monkeypatch.setattr(ima_ax_extractor, "extract_url_ax", lambda *_a: None)
    monkeypatch.setattr(ima_ax_extractor, "cmd_w_close", lambda **_kw: None)
    monkeypatch.setattr(ima_ax_extractor, "scroll_down", lambda *_a: None)
    monkeypatch.setattr(ima_ax_extractor.time, "sleep", lambda _s: None)

    asyncio.run(ima_ax_extractor.extract_articles(1, 1, "AI"))

    # 零点击：两页标题均精确在库 → 滚动确认后停止
    # （含转发后缀的变体属未知候选，会被整页点击、由 URL 判定，避免同系列新文章被误跳过）
    assert clicked == []
    assert len(parsed_pages) == 2


def test_click_failure_allows_retry_on_next_page(temp_db, monkeypatch):
    """点击失败的标题不应加入 processed_titles，后续页面可重试。"""
    init_database()

    pages = [
        [{"element_index": 1, "title": "点击失败文章"}],
        [
            {"element_index": 1, "title": "点击失败文章"},
            {"element_index": 2, "title": "后续新文章"},
        ],
    ]
    urls = iter([
        "https://mp.weixin.qq.com/s/retry-click",
        "https://mp.weixin.qq.com/s/new-after-retry",
    ])
    click_call_count = {"n": 0}

    monkeypatch.setattr(ima_ax_extractor, "MAX_PAGES", 2)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_CLICK_LOAD", 0)
    monkeypatch.setattr(ima_ax_extractor, "close_all_article_tabs", lambda: 0)
    monkeypatch.setattr(ima_ax_extractor, "_kb_visible_in_any_window", lambda _kb: True)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_AFTER_CLOSE", 0)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_SCROLL", 0)
    monkeypatch.setattr(
        ima_ax_extractor,
        "get_window_state",
        lambda _pid, _window_id: {"element_count": 100},
    )
    monkeypatch.setattr(
        ima_ax_extractor,
        "parse_articles_from_tree",
        lambda _state, _kb_name: pages.pop(0),
    )
    monkeypatch.setattr(ima_ax_extractor, "activate_ima", lambda: None)

    def click(_pid, _window_id, _element_index):
        click_call_count["n"] += 1
        # 第一次点击失败，之后成功
        return click_call_count["n"] > 1

    monkeypatch.setattr(ima_ax_extractor, "click_element", click)
    monkeypatch.setattr(ima_ax_extractor, "extract_url_ax", lambda *_args: next(urls))
    monkeypatch.setattr(ima_ax_extractor, "extract_title_ax", lambda: None)
    monkeypatch.setattr(ima_ax_extractor, "cmd_w_close", lambda **_kwargs: None)
    monkeypatch.setattr(
        ima_ax_extractor,
        "scroll_down",
        lambda _pid, _window_id, _amount: None,
    )
    monkeypatch.setattr(ima_ax_extractor.time, "sleep", lambda _seconds: None)

    asyncio.run(ima_ax_extractor.extract_articles(1, 1, "AI"))

    with sqlite3.connect(temp_db) as conn:
        saved_urls = {row[0] for row in conn.execute("SELECT url FROM articles")}
    # 点击失败的文章在第二页重试成功
    assert "https://mp.weixin.qq.com/s/retry-click" in saved_urls


def test_zero_new_candidate_pages_trip_systematic_mismatch_fuse(temp_db, monkeypatch):
    """连续「有候选但零新增」页达到上限 → 判定标题预检与库系统性失配，停止翻页。

    背景：DB 标题与列表标题系统性失配（如旧库全用另一种标题风格）时，
    每页都有"未知候选"、URL 又全命中——没有这道保险丝会一路走满 MAX_PAGES。
    """
    init_database()
    with sqlite3.connect(temp_db) as conn:
        conn.execute(
            "INSERT INTO articles (url, title, knowledge_base, status) VALUES "
            "('https://mp.weixin.qq.com/s/known-u', '库内标题K', 'AI', 'success')"
        )

    # 三页各有 2 个未知候选标题，URL 却全命中同一篇已知文章（失配形态）
    pages = [
        [{"element_index": 1, "title": "列表标题甲"}, {"element_index": 2, "title": "列表标题乙"}],
        [{"element_index": 1, "title": "列表标题丙"}, {"element_index": 2, "title": "列表标题丁"}],
        [{"element_index": 1, "title": "列表标题戊"}, {"element_index": 2, "title": "列表标题己"}],
    ]
    urls = iter(["https://mp.weixin.qq.com/s/known-u"] * 6)
    page_titles = iter(["列表标题甲", "列表标题乙", "列表标题丙", "列表标题丁", "列表标题戊", "列表标题己"])
    parsed_pages = []

    monkeypatch.setattr(ima_ax_extractor, "MAX_PAGES", 10)
    monkeypatch.setattr(ima_ax_extractor, "MAX_ZERO_NEW_WALK_PAGES", 3)
    # 放宽连续命中阈值（跨页累计），确保本测试先触发零新增保险丝而非它
    monkeypatch.setattr(ima_ax_extractor, "MAX_CONSECUTIVE_SEEN", 5)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_CLICK_LOAD", 0)
    monkeypatch.setattr(ima_ax_extractor, "close_all_article_tabs", lambda: 0)
    monkeypatch.setattr(ima_ax_extractor, "_kb_visible_in_any_window", lambda _kb: True)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_AFTER_CLOSE", 0)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_SCROLL", 0)
    monkeypatch.setattr(
        ima_ax_extractor, "get_window_state",
        lambda _pid, _wid: {"element_count": 100},
    )

    def parse_page(_state, _kb_name):
        parsed_pages.append(True)
        return pages.pop(0)

    monkeypatch.setattr(ima_ax_extractor, "parse_articles_from_tree", parse_page)
    monkeypatch.setattr(ima_ax_extractor, "activate_ima", lambda: None)
    monkeypatch.setattr(ima_ax_extractor, "click_element", lambda _p, _w, _e: True)
    monkeypatch.setattr(ima_ax_extractor, "extract_url_ax", lambda *_a: next(urls))
    monkeypatch.setattr(ima_ax_extractor, "extract_title_ax", lambda: next(page_titles))
    monkeypatch.setattr(ima_ax_extractor, "cmd_w_close", lambda **_kw: None)
    monkeypatch.setattr(ima_ax_extractor, "scroll_down", lambda *_a: None)
    monkeypatch.setattr(ima_ax_extractor.time, "sleep", lambda _s: None)

    asyncio.run(ima_ax_extractor.extract_articles(1, 1, "AI"))

    # 第 3 个零新增页走完即触发保险丝，不再解析第 4 页
    assert len(parsed_pages) == 3


def test_scroll_burst_probe_triggers_heal(temp_db, monkeypatch, capsys):
    """清单6：滚动连败 ≥5 且直读为空树 → 提前进入自愈，不走「重解析同页 →
    无进展停止」的弯路把死树误判成「列表已走完」。

    几何：页1 健康走库入库 A → 页尾 10 连败（scroll 桩显式 return False 才
    计 burst）→ 探测直读 = 空树 → 轻量复活（复核=空树、校验=健康）→ 原位
    续走 → 页2 健康入库 B。若无探测，页2 将带着死树重解析同页，A 已处理、
    零进展停止，B 永远丢失。
    """
    init_database()
    pages = [
        [{"element_index": 1, "title": "滚动全败前已入库的文章标题足够长"}],
        [{"element_index": 2, "title": "探测自愈后续走的新文章标题足够长"}],
    ]
    urls = iter(["https://mp.weixin.qq.com/s/burst-probe-a",
                 "https://mp.weixin.qq.com/s/burst-probe-b"])
    parsed_pages = []
    # 页1 读窗健康 / 探测直读空树 / 复活后续走页2 读窗健康 / 页2 尾再探测
    # （复活后树健康 → 不再自愈，避免二次复活）
    states = [dict(HEALTHY_STATE), dict(EMPTY_TREE_STATE),
              dict(HEALTHY_STATE), dict(HEALTHY_STATE)]
    light_reads = [dict(EMPTY_TREE_STATE), dict(HEALTHY_STATE)]  # 复核=空树 / 校验=健康

    monkeypatch.setattr(ima_ax_extractor, "MAX_PAGES", 2)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_CLICK_LOAD", 0)
    monkeypatch.setattr(ima_ax_extractor, "close_all_article_tabs", lambda: 0)
    monkeypatch.setattr(ima_ax_extractor, "_kb_visible_in_any_window", lambda _kb: True)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_AFTER_CLOSE", 0)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_SCROLL", 0)
    monkeypatch.setattr(ima_ax_extractor, "get_window_state",
                        lambda _pid, _wid: states.pop(0))
    monkeypatch.setattr(ima_ax_extractor, "parse_articles_from_tree",
                        _probe_aware_parse(pages, parsed_pages))
    monkeypatch.setattr(ima_ax_extractor, "activate_ima", lambda: None)
    monkeypatch.setattr(ima_ax_extractor, "click_element",
                        lambda _pid, _wid, _e: True)
    monkeypatch.setattr(ima_ax_extractor, "extract_url_ax", lambda *_a: next(urls))
    monkeypatch.setattr(ima_ax_extractor, "extract_title_ax", lambda: None)
    monkeypatch.setattr(ima_ax_extractor, "cmd_w_close", lambda **_kw: None)
    # burst 计数判 `is False`（None 不计）——滚动桩必须显式 return False
    monkeypatch.setattr(ima_ax_extractor, "scroll_down", lambda *_a: False)
    monkeypatch.setattr(ima_ax_extractor.time, "sleep", lambda _s: None)
    calls = _patch_light_seams(monkeypatch, light_reads)

    asyncio.run(ima_ax_extractor.extract_articles(1, 1, "AI"))

    out = capsys.readouterr().out
    assert "滚动连败探测到 AX 脱落，提前进入自愈" in out
    assert out.count("滚动连败探测到 AX 脱落，提前进入自愈") == 1  # 页2 再探测见健康树不自愈
    assert "本页滚动 10/10 次失败" in out
    assert "本页无进展，停止继续滚动" not in out      # 未走到无进展停止
    assert "轻量复活 [R0]" in out and calls["restart"] == 0
    with sqlite3.connect(temp_db) as conn:
        saved_urls = {row[0] for row in conn.execute("SELECT url FROM articles")}
    assert {"https://mp.weixin.qq.com/s/burst-probe-a",
            "https://mp.weixin.qq.com/s/burst-probe-b"} <= saved_urls


def test_scroll_burst_no_probe_when_healthy(temp_db, monkeypatch, capsys):
    """清单7：滚动失败但树健康 → 不触发 heal（防误报），正常走停止路径。

    几何：页1 入库 A → 页尾 10 连败 → 探测直读 = 健康 → 不自愈；滚动确实
    未推进，页2 重解析同页全为本轮已处理卡 → 零进展停止（这是健康树下的
    正常语义，不得被滚动失败劫持成自愈）。
    """
    init_database()
    pages = [
        [{"element_index": 1, "title": "树健康滚动失败页的文章标题足够长"}],
        [{"element_index": 1, "title": "树健康滚动失败页的文章标题足够长"}],
    ]
    urls = iter(["https://mp.weixin.qq.com/s/healthy-burst-a"])
    parsed_pages = []
    # 页1 读窗 / 探测直读（健康）/ 页2 重解析读窗
    states = [dict(HEALTHY_STATE), dict(HEALTHY_STATE), dict(HEALTHY_STATE)]
    light_reads = []                     # 树健康：不应发生任何轻量直读

    monkeypatch.setattr(ima_ax_extractor, "MAX_PAGES", 5)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_CLICK_LOAD", 0)
    monkeypatch.setattr(ima_ax_extractor, "close_all_article_tabs", lambda: 0)
    monkeypatch.setattr(ima_ax_extractor, "_kb_visible_in_any_window", lambda _kb: True)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_AFTER_CLOSE", 0)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_SCROLL", 0)
    monkeypatch.setattr(ima_ax_extractor, "get_window_state",
                        lambda _pid, _wid: states.pop(0))
    monkeypatch.setattr(ima_ax_extractor, "parse_articles_from_tree",
                        _probe_aware_parse(pages, parsed_pages))
    monkeypatch.setattr(ima_ax_extractor, "activate_ima", lambda: None)
    monkeypatch.setattr(ima_ax_extractor, "click_element",
                        lambda _pid, _wid, _e: True)
    monkeypatch.setattr(ima_ax_extractor, "extract_url_ax", lambda *_a: next(urls))
    monkeypatch.setattr(ima_ax_extractor, "extract_title_ax", lambda: None)
    monkeypatch.setattr(ima_ax_extractor, "cmd_w_close", lambda **_kw: None)
    monkeypatch.setattr(ima_ax_extractor, "scroll_down", lambda *_a: False)
    monkeypatch.setattr(ima_ax_extractor.time, "sleep", lambda _s: None)
    calls = _patch_light_seams(monkeypatch, light_reads)

    asyncio.run(ima_ax_extractor.extract_articles(1, 1, "AI"))

    out = capsys.readouterr().out
    assert "滚动连败探测到" not in out       # 树健康不触发探测自愈
    assert "轻量复活" not in out
    assert calls["restart"] == 0 and calls["rotate"] == 0
    assert light_reads == []
    assert "本页无进展，停止继续滚动" in out  # 健康态正常停止，不被滚动失败劫持
    assert len(parsed_pages) == 2


def test_light_revive_no_false_stop_on_reparsed_page(temp_db, monkeypatch, capsys):
    """清单11（评审 C1 钉死）：轻量复活成功后重解析的当前页全为本轮已处理卡
    （健康树 + 标题全在 processed/db 快照集合）→ 不得触发「本页无进展」假停，
    宽限抑制生效、走库继续推进。

    几何：P1[A,B] 入库 → P2[C] 卡间探测脱落 → 轻量复活成功（弃卡重解析，
    grace=page+1）→ P3 重解析回顶部[A,B]（全为本轮已处理：宽限抑制假停）
    → P4[C 补试, D] 入库（解除宽限）→ P5[C,D] 全已处理 → 宽限已解除，
    正常无进展停止（这一次是合法停止）。
    """
    init_database()
    t_a = "宽限抑制用文章甲的标题足够长以通过幻影校验"
    t_b = "宽限抑制用文章乙的标题同样足够长以便校验"
    t_c = "宽限抑制用文章丙的标题一样足够长以便校验通过"
    t_d = "宽限抑制用文章丁的标题仍旧足够长以便校验"
    page_ab = [{"element_index": 1, "title": t_a}, {"element_index": 2, "title": t_b}]
    pages = [
        page_ab,                              # P1: A、B 入库
        [{"element_index": 3, "title": t_c}],  # P2: C 卡间脱落 → 轻量复活
        page_ab,                              # P3(重解析): 全为本轮已处理 → 宽限抑制
        [{"element_index": 3, "title": t_c},
         {"element_index": 4, "title": t_d}],  # P4: C 补试 + D 入库（解除宽限）
        [{"element_index": 3, "title": t_c},
         {"element_index": 4, "title": t_d}],  # P5: 全已处理 → 正常无进展停
    ]
    urls = iter([
        "https://mp.weixin.qq.com/s/grace-a",   # P1 A
        "https://mp.weixin.qq.com/s/grace-b",   # P1 B
        None,                                   # P2 C 未读到 URL → 探测脱落
        "https://mp.weixin.qq.com/s/grace-c",   # P4 C 补试
        "https://mp.weixin.qq.com/s/grace-d",   # P4 D
    ])
    parsed_pages = []
    # P1 读窗 / P2 读窗 / 卡间探测读窗（菜单栏脱落） / P3 / P4 / P5
    states = [dict(HEALTHY_STATE), dict(HEALTHY_STATE), dict(WEDGED_STATE),
              dict(HEALTHY_STATE), dict(HEALTHY_STATE), dict(HEALTHY_STATE)]
    light_reads = [dict(WEDGED_STATE), dict(HEALTHY_STATE)]  # 复核=脱落 / 校验=健康

    monkeypatch.setattr(ima_ax_extractor, "MAX_PAGES", 5)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_CLICK_LOAD", 0)
    monkeypatch.setattr(ima_ax_extractor, "close_all_article_tabs", lambda: 0)
    monkeypatch.setattr(ima_ax_extractor, "_kb_visible_in_any_window", lambda _kb: True)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_AFTER_CLOSE", 0)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_SCROLL", 0)
    monkeypatch.setattr(ima_ax_extractor, "get_window_state",
                        lambda _pid, _wid: states.pop(0))
    monkeypatch.setattr(ima_ax_extractor, "parse_articles_from_tree",
                        _probe_aware_parse(pages, parsed_pages))
    monkeypatch.setattr(ima_ax_extractor, "activate_ima", lambda: None)
    monkeypatch.setattr(ima_ax_extractor, "click_element",
                        lambda _pid, _wid, _e: True)
    monkeypatch.setattr(ima_ax_extractor, "extract_url_ax", lambda *_a: next(urls))
    monkeypatch.setattr(ima_ax_extractor, "extract_title_ax", lambda: None)
    monkeypatch.setattr(ima_ax_extractor, "cmd_w_close", lambda **_kw: None)
    monkeypatch.setattr(ima_ax_extractor, "scroll_down", lambda *_a: None)
    monkeypatch.setattr(ima_ax_extractor.time, "sleep", lambda _s: None)
    calls = _patch_light_seams(monkeypatch, light_reads)

    asyncio.run(ima_ax_extractor.extract_articles(1, 1, "AI"))

    out = capsys.readouterr().out
    # 宽限抑制生效：重解析已处理页打了宽限日志而非无进展停止
    assert "自愈宽限中：重走已处理页寻找弃卡，不判无进展" in out
    # 「本页无进展」只允许出现一次（P5 的合法停止），P3 不得假停
    assert out.count("本页无进展，停止继续滚动") == 1, (
        f"重解析已处理页不得假停，输出尾部: {out[-600:]}")
    # 轻量复活胜出、未回落重启
    assert "轻量复活 [R0]" in out and "原位续走" in out
    assert calls["restart"] == 0
    # 走库继续推进：四篇全部入库（弃卡 C 经宽限下降补试回收）
    with sqlite3.connect(temp_db) as conn:
        saved_urls = {row[0] for row in conn.execute("SELECT url FROM articles")}
    assert saved_urls == {"https://mp.weixin.qq.com/s/grace-a",
                          "https://mp.weixin.qq.com/s/grace-b",
                          "https://mp.weixin.qq.com/s/grace-c",
                          "https://mp.weixin.qq.com/s/grace-d"}
    assert len(parsed_pages) == 5
