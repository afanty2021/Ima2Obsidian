"""wedge 轻量复活梯级（Phase 2）回归测试。

覆盖（task-3 简报清单 1/2/3/4/5/8/9/10）：
- 轻量优先：_heal_wedge 先走 _LIGHT_REVIVE_RUNGS（R0=session 标签轮换），
  成功即原位续走且同设窄宽限 heal_resume_grace=page+1（评审 C1：重解析页
  全为本轮已处理卡时不得触发「本页无进展」假停）；
- 梯级全败回落重启自愈，同一 wedge 双记账（1 轻 + 1 重，评审 I3）；
- 双轨预算独立：轻量 20 次耗尽后第 21 次 wedge 直走重启路径（计入重启
  预算、不再烧轻量预算）；
- 复活成功校验含 KB 漂移守卫（复活到别的库判失败、落到下一 rung）；
- rotate_cua_session 契约（start_session 命令形状 + CUA_SESSION 写回 +
  _ELEMENT_TOKENS 清空）；
- 梯级按序依次尝试、中途成功即止（胜出位置列表驱动）；
- 0.8 回滚态 rotate 抛异常 → 该 rung 跳过不炸，回落重启兜底；
- 胜出日志含 rung 名与耗时秒数（可观测性，评审 I2）；
- 前置复核可观测（评审 I1）：读不到 bail / 瞬时自愈原位续走（评审 M1，
  校验未过仍回落）/ 全败打分 rung 失败阶段 + 总耗时；
- 空树形态（element_count=0）与仅菜单栏形态同为脱落判定输入（M5：
  EMPTY_TREE_STATE 经本套件真实消费）。

桩点接缝（与 Task 2 实现锁定）：
1. 轻量路径的前置复核/成功校验读走 ima_ax_extractor.run_cua_call(tool,
   params, timeout=10)（有界直读，非 get_window_state）——成功路径按序喂
   [复核读=脱落形态, 校验读=健康形态] 两个 get_window_state 形状的返回；
2. 页循环读窗走 get_window_state（states.pop(0) 队列，与既有 wedge 用例
   同模式）；滚动探测点走 run_cua_call(timeout=10)（评审 M2）；
3. rotate_cua_session 经 from-import 入 extractor 命名空间，在
   ima_ax_extractor 侧 stub（清单 5 另在 ima_common 侧测真实实现）；
4. _LIGHT_REVIVE_RUNGS 按调用时全局查找，monkeypatch 替换整表驱动梯级行为；
5. conftest _stub_ima_restart autouse 默认 restart_ima=False——需要断言
   回落路径的用例显式覆盖为计数桩（返回 True）。
"""
import asyncio
import json
import re
import sqlite3

import ima_common
import ima_ax_extractor
from tests.ax_fixtures import (
    EMPTY_TREE_STATE,
    HEALTHY_MD,
    HEALTHY_STATE,
    WEDGED_MD,
    WEDGED_STATE,
)

# 复活后重枚举出的主窗句柄（桩 rung 的返回值 / _heal_and_refresh 的刷新源；
# 真实 R0 不换窗口身份、直接返回传入句柄——终审 I-1 后无机身内重枚举）
NEW_HANDLE = {"pid": 9, "window_id": 9, "bounds": {"width": 1512, "height": 949}}


def _patch_light_walk(monkeypatch, *, max_pages, states, light_reads, pages, urls):
    """轻量复活用例的公共装具。返回 (calls, parsed, light_calls)。

    - states：get_window_state 队列（页循环读窗）；
    - light_reads：run_cua_call 有界直读队列（轻量前置复核/成功校验），
      打 _light_probe 标记供 parse 桩区分——校验读的 parse 只需非空占位，
      不消耗页队列；
    - pages：页循环 parse 队列；urls：extract_url_ax 迭代器；
    - calls：restart/navigate/rotate 计数（conftest 的 restart_ima=False
      autouse 在此显式覆盖为「计数 + True」）。
    """
    import ima_incremental_update

    calls = {"restart": 0, "navigate": 0, "rotate": 0}
    parsed = []
    light_calls = []

    monkeypatch.setattr(ima_ax_extractor, "MAX_PAGES", max_pages)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_CLICK_LOAD", 0)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_AFTER_CLOSE", 0)
    monkeypatch.setattr(ima_ax_extractor, "WAIT_SCROLL", 0)
    monkeypatch.setattr(ima_ax_extractor, "close_all_article_tabs", lambda: 0)
    monkeypatch.setattr(ima_ax_extractor, "_kb_visible_in_any_window", lambda _kb: True)
    monkeypatch.setattr(ima_ax_extractor, "activate_ima", lambda: None)
    monkeypatch.setattr(ima_ax_extractor, "cmd_w_close", lambda **_kw: None)
    # 滚动默认 None（「是否滚动未知」不计 burst 失败）；滚动探测用例自行覆盖
    monkeypatch.setattr(ima_ax_extractor, "scroll_down", lambda *_a: None)
    monkeypatch.setattr(ima_ax_extractor.time, "sleep", lambda _s: None)
    monkeypatch.setattr(ima_ax_extractor, "get_window_state",
                        lambda _p, _w: states.pop(0))

    def fake_parse(state, _kb):
        if state.get("_light_probe"):
            # 轻量成功校验的 parse 只需证明健康树上有文章卡（非空）
            return [{"element_index": 90, "title": "轻量复活校验占位文章标题"}]
        parsed.append(1)
        return pages.pop(0)

    monkeypatch.setattr(ima_ax_extractor, "parse_articles_from_tree", fake_parse)
    monkeypatch.setattr(ima_ax_extractor, "get_ima_main_window",
                        lambda: dict(NEW_HANDLE))
    monkeypatch.setattr(ima_ax_extractor, "click_element",
                        lambda _p, _w, _e: True)
    monkeypatch.setattr(ima_ax_extractor, "extract_url_ax",
                        lambda *_a: next(urls))
    monkeypatch.setattr(ima_ax_extractor, "extract_title_ax", lambda: None)

    def fake_run_cua_call(tool, params, timeout=30):
        st = dict(light_reads.pop(0))
        st["_light_probe"] = True
        light_calls.append({"tool": tool, "params": params, "timeout": timeout})
        return st

    monkeypatch.setattr(ima_ax_extractor, "run_cua_call", fake_run_cua_call)
    monkeypatch.setattr(ima_ax_extractor, "rotate_cua_session",
                        lambda _label: calls.update(rotate=calls["rotate"] + 1))
    monkeypatch.setattr(
        ima_incremental_update, "restart_ima",
        lambda: calls.update(restart=calls["restart"] + 1) or True)
    monkeypatch.setattr(
        ima_incremental_update, "navigate_to_kb",
        lambda kb, allow_restart=True:
            calls.update(navigate=calls["navigate"] + 1) or True)
    return calls, parsed, light_calls


def test_light_revive_success_in_place(temp_db, monkeypatch, capsys):
    """清单1：R0 复核=脱落、校验=健康 → 轻量胜出原位续走，不回落重启。

    评审 C1 修复本体必须钉死：轻量复活同设窄宽限 heal_resume_grace=page+1
    ——复活后首个新增页必须观察到宽限在档并解除（宽限未设时该日志不可能
    出现，旧稿「无宽限日志」断言作废）。
    """
    from ima_common import init_database

    init_database()
    pages = [[{"element_index": 1, "title": "轻量复活后续走的新文章标题足够长"}]]
    states = [dict(WEDGED_STATE), dict(WEDGED_STATE), dict(HEALTHY_STATE)]
    light_reads = [dict(WEDGED_STATE), dict(HEALTHY_STATE)]
    urls = iter(["https://mp.weixin.qq.com/s/light-revive-then-save"])

    calls, parsed, light_calls = _patch_light_walk(
        monkeypatch, max_pages=2, states=states, light_reads=light_reads,
        pages=pages, urls=urls)

    asyncio.run(ima_ax_extractor.extract_articles(1, 1, "AI"))

    out = capsys.readouterr().out
    # 轻量胜出：R0、记账 1/20、原位续走（日志锚点）
    assert "轻量复活 [R0]" in out
    assert "1/20" in out
    assert "原位续走" in out
    assert calls["rotate"] == 1          # 真实 R0 梯级（session 标签轮换）被执行
    # 不回落重启
    assert calls["restart"] == 0 and calls["navigate"] == 0
    # 直读接缝：成功路径恰好两个 get_window_state 形状读——复核与校验都落在
    # 当前句柄（R0 不换窗口身份、无机身内重枚举，终审 I-1），均有界 10s；
    # 复活成功后的句柄刷新（→ NEW_HANDLE）由 _heal_and_refresh 统一负责，
    # 不经直读接缝
    assert len(light_calls) == 2
    assert all(c["tool"] == "get_window_state" for c in light_calls)
    assert all(c["timeout"] == 10 for c in light_calls)
    assert [(c["params"]["pid"], c["params"]["window_id"])
            for c in light_calls] == [(1, 1), (1, 1)]
    assert light_reads == []             # 无多余直读
    # 走库继续：复活后重解析页的新文章正常入库
    with sqlite3.connect(temp_db) as conn:
        saved = {row[0] for row in conn.execute("SELECT url FROM articles")}
    assert "https://mp.weixin.qq.com/s/light-revive-then-save" in saved
    # C1：轻量同设窄宽限——复活后首个新增页宽限在档并解除
    assert "自愈续走已到达新增内容，解除宽限" in out
    assert "本页无进展" not in out
    assert len(parsed) == 1


def test_light_revive_fail_falls_back_to_restart(temp_db, monkeypatch, capsys):
    """清单2：梯级全 None → 回落重启自愈；宽限照设；双预算各自 +1。"""
    from ima_common import init_database

    init_database()
    pages = [[{"element_index": 1, "title": "回落重启后续走的新文章标题足够长"}]]
    # P1 页首双读均脱落 → wedge#1（梯级全败 → 回落重启）→ P2 页首双读均脱落
    # → wedge#2（梯级胜出）→ P3 健康走库
    states = [dict(WEDGED_STATE), dict(WEDGED_STATE),
              dict(WEDGED_STATE), dict(WEDGED_STATE),
              dict(HEALTHY_STATE)]
    light_reads = [dict(WEDGED_STATE),      # wedge#1 前置复核（脱落，过）→ rung None
                   dict(WEDGED_STATE),      # wedge#2 前置复核（脱落，过）
                   dict(HEALTHY_STATE)]     # wedge#2 成功校验（健康）
    urls = iter(["https://mp.weixin.qq.com/s/fallback-restart-save"])
    attempts = {"n": 0}

    calls, parsed, _ = _patch_light_walk(
        monkeypatch, max_pages=3, states=states, light_reads=light_reads,
        pages=pages, urls=urls)

    def flaky_rung(_pid, _wid, _kb):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return None
        return NEW_HANDLE["pid"], NEW_HANDLE["window_id"]

    flaky_rung.rung_label = "R0"
    monkeypatch.setattr(ima_ax_extractor, "_LIGHT_REVIVE_RUNGS", [flaky_rung])

    asyncio.run(ima_ax_extractor.extract_articles(1, 1, "AI"))

    out = capsys.readouterr().out
    assert "轻量复活梯级全部无效，回落重启自愈" in out
    assert calls["restart"] == 1 and calls["navigate"] == 1
    assert "AX 脱落自愈 1/5" in out        # 重启预算 +1
    # 双记账（评审 I3）：梯级全败的同一 wedge = 1 轻 + 1 重——wedge#2 的轻量
    # 复活日志计数必须是 2/20（首败已烧掉 1 次轻量预算）
    assert "轻量复活 [R0]" in out and "2/20" in out
    # 回落重启照设宽限
    assert "自愈续走已到达新增内容，解除宽限" in out
    with sqlite3.connect(temp_db) as conn:
        saved = {row[0] for row in conn.execute("SELECT url FROM articles")}
    assert "https://mp.weixin.qq.com/s/fallback-restart-save" in saved
    assert len(parsed) == 1


def test_light_revive_budget_independent(temp_db, monkeypatch, capsys):
    """清单3：轻量预算 20 耗尽后第 21 次 wedge 直走重启路径。

    - 计入重启预算（wedge_restarts +1）、不再烧轻量预算（无第 21 次 rung 尝试）；
    - 钉死梯级全败的双记账语义（同一 wedge = 1 轻 + 1 重，评审 I3）：
      wedge#1 全败烧 1 轻 + 1 重，wedge#2 日志计数 2/20 证明首败已记账。
    """
    from ima_common import init_database

    init_database()
    assert ima_ax_extractor.MAX_LIGHT_REVIVES_PER_KB == 20  # 本用例依赖默认预算
    pages = [[{"element_index": 1, "title": "预算耗尽直走重启后续走的新文章标题足够长"}]]
    # 21 个 wedge 页（各消耗页首双读）：#1 梯级全败、#2..#20 轻量成功、
    # #21 轻量预算耗尽直走重启；第 22 页健康走库
    states = [dict(WEDGED_STATE) for _ in range(42)] + [dict(HEALTHY_STATE)]
    light_reads = ([dict(WEDGED_STATE)]                       # wedge#1 复核（rung None，无校验读）
                   + [dict(WEDGED_STATE), dict(HEALTHY_STATE)] * 19)  # wedge#2..#20 复核+校验
    urls = iter(["https://mp.weixin.qq.com/s/budget-independent-save"])
    attempts = {"n": 0}

    calls, parsed, _ = _patch_light_walk(
        monkeypatch, max_pages=22, states=states, light_reads=light_reads,
        pages=pages, urls=urls)

    def rung(_pid, _wid, _kb):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return None
        return NEW_HANDLE["pid"], NEW_HANDLE["window_id"]

    rung.rung_label = "R0"
    monkeypatch.setattr(ima_ax_extractor, "_LIGHT_REVIVE_RUNGS", [rung])

    asyncio.run(ima_ax_extractor.extract_articles(1, 1, "AI"))

    out = capsys.readouterr().out
    # 第 21 次 wedge 不再烧轻量预算：rung 总尝试 = 1 败 + 19 胜 = 20
    assert attempts["n"] == 20
    assert "21/20" not in out
    assert "20/20" in out                 # 第 20 次轻量复活恰好用满预算
    # 计入重启预算：wedge#1 全败回落 + wedge#21 预算耗尽直走 = 2 次
    assert calls["restart"] == 2
    assert "AX 脱落自愈 2/5" in out
    assert "轻量复活梯级全部无效，回落重启自愈" in out
    # 双记账 wedge#1：1 轻（败）+ 1 重——wedge#2 日志计数 2/20 钉死首败已记账
    assert "2/20" in out
    # 第 22 页健康走库：重启路径照设宽限并解除、文章入库
    assert "自愈续走已到达新增内容，解除宽限" in out
    with sqlite3.connect(temp_db) as conn:
        saved = {row[0] for row in conn.execute("SELECT url FROM articles")}
    assert "https://mp.weixin.qq.com/s/budget-independent-save" in saved
    assert len(parsed) == 1


def test_light_revive_kb_drift_guard(temp_db, monkeypatch, capsys):
    """清单4：复活后窗口不在目标 KB → 判失败，落到下一 rung。"""
    from ima_common import init_database

    init_database()
    pages = [[{"element_index": 1, "title": "漂移守卫判败后续走的新文章标题足够长"}]]
    states = [dict(WEDGED_STATE), dict(WEDGED_STATE), dict(HEALTHY_STATE)]
    light_reads = [dict(WEDGED_STATE),    # 前置复核（脱落，过）
                   dict(HEALTHY_STATE),   # rung RX 校验（健康但 KB 漂移 → 判失败）
                   dict(HEALTHY_STATE)]   # rung RY 校验（健康且在目标 KB → 胜出）
    urls = iter(["https://mp.weixin.qq.com/s/kb-drift-guard-save"])
    rung_order = []

    calls, _, _ = _patch_light_walk(
        monkeypatch, max_pages=2, states=states, light_reads=light_reads,
        pages=pages, urls=urls)

    def rung_drift(_pid, _wid, _kb):
        rung_order.append("RX")
        return (8, 8)                     # 机械成功，但复活到的窗口不在目标 KB

    rung_drift.rung_label = "RX"

    def rung_ok(_pid, _wid, _kb):
        rung_order.append("RY")
        return NEW_HANDLE["pid"], NEW_HANDLE["window_id"]

    rung_ok.rung_label = "RY"
    monkeypatch.setattr(ima_ax_extractor, "_LIGHT_REVIVE_RUNGS",
                        [rung_drift, rung_ok])
    # KB 三态：首次（RX 校验）明确 False；其余（RY 校验 + 走库守卫）True
    kb_calls = {"n": 0}

    def kb_check(_kb):
        kb_calls["n"] += 1
        return False if kb_calls["n"] == 1 else True

    monkeypatch.setattr(ima_ax_extractor, "_kb_visible_in_any_window", kb_check)

    asyncio.run(ima_ax_extractor.extract_articles(1, 1, "AI"))

    out = capsys.readouterr().out
    assert rung_order == ["RX", "RY"]     # 判失败后落到下一 rung
    assert "轻量复活 [RX] 后窗口不在 'AI'，判失败" in out
    assert "轻量复活 [RY]" in out and "原位续走" in out
    assert calls["restart"] == 0
    with sqlite3.connect(temp_db) as conn:
        saved = {row[0] for row in conn.execute("SELECT url FROM articles")}
    assert "https://mp.weixin.qq.com/s/kb-drift-guard-save" in saved


def test_rotate_cua_session(monkeypatch):
    """清单5：标签写回全局 CUA_SESSION + _ELEMENT_TOKENS 清空 + start_session 命令形状。"""
    captured = []
    monkeypatch.setattr(ima_common, "run_cua",
                        lambda args, timeout=30: captured.append(args) or "")
    monkeypatch.setattr(ima_common, "CUA_SESSION", "ima-old-label")
    monkeypatch.setattr(ima_common, "_ELEMENT_TOKENS",
                        {(1, 1): {5: "tok-stale", 6: "tok-stale-2"}})

    ima_common.rotate_cua_session("ima-42-7")

    # 主动换标签 = start_session（官方钦定复活/建会话路径），payload 是 JSON 编码
    assert captured == [["call", "start_session",
                         json.dumps({"session": "ima-42-7"})]]
    assert ima_common.CUA_SESSION == "ima-42-7"
    # 旧 session 的 token 已全废：注册表必须清空
    assert ima_common._ELEMENT_TOKENS == {}


def test_light_revive_rungs_tried_in_order(temp_db, monkeypatch, capsys):
    """清单8：梯级顺序列表驱动——rung 依次尝试、中途成功即止。

    胜出位置取 0/1/2 三种：胜出前的 rung 全部被尝试且失败，胜出者之后的
    rung 不得被调用（一个用例函数内三段独立走库，保持全套件计数契约）。
    """
    from ima_common import init_database

    init_database()
    for winner in (0, 1, 2):
        rung_order = []

        def make_rung(label, mode):
            def rung(_pid, _wid, _kb):
                rung_order.append(label)
                if mode == "win":
                    return NEW_HANDLE["pid"], NEW_HANDLE["window_id"]
                return None

            rung.rung_label = label
            return rung

        rungs = ([make_rung(f"R{i}", "fail") for i in range(winner)]
                 + [make_rung(f"R{winner}", "win")]
                 + [make_rung(f"R{i}", "fail") for i in range(winner + 1, 3)])

        pages = [[{"element_index": 1,
                   "title": f"梯级顺序胜出{winner}后续走的文章标题足够长"}]]
        states = [dict(WEDGED_STATE), dict(WEDGED_STATE), dict(HEALTHY_STATE)]
        light_reads = [dict(WEDGED_STATE), dict(HEALTHY_STATE)]
        urls = iter([f"https://mp.weixin.qq.com/s/rung-order-{winner}"])

        calls, _, _ = _patch_light_walk(
            monkeypatch, max_pages=2, states=states, light_reads=light_reads,
            pages=pages, urls=urls)
        monkeypatch.setattr(ima_ax_extractor, "_LIGHT_REVIVE_RUNGS", rungs)

        asyncio.run(ima_ax_extractor.extract_articles(1, 1, "AI"))
        out = capsys.readouterr().out

        assert rung_order == [f"R{i}" for i in range(winner + 1)], (
            f"winner={winner}: 胜出前的 rung 依次尝试、胜出后即止，"
            f"实际顺序 {rung_order}")
        assert f"轻量复活 [R{winner}]" in out and "原位续走" in out
        assert calls["restart"] == 0
        with sqlite3.connect(temp_db) as conn:
            saved = {row[0] for row in conn.execute("SELECT url FROM articles")}
        assert f"https://mp.weixin.qq.com/s/rung-order-{winner}" in saved


def test_light_revive_r0_rotate_exception_skips_rung(temp_db, monkeypatch, capsys):
    """清单9：0.8 回滚态——rotate_cua_session 抛异常 → R0 跳过不炸，回落重启续走。"""
    from ima_common import init_database

    init_database()
    pages = [[{"element_index": 1, "title": "回滚态跳过R0后续走的新文章标题足够长"}]]
    states = [dict(WEDGED_STATE), dict(WEDGED_STATE), dict(HEALTHY_STATE)]
    light_reads = [dict(WEDGED_STATE)]    # 前置复核（过）→ R0 内部抛异常，无校验读
    urls = iter(["https://mp.weixin.qq.com/s/rollback-r0-skip-save"])

    calls, _, light_calls = _patch_light_walk(
        monkeypatch, max_pages=2, states=states, light_reads=light_reads,
        pages=pages, urls=urls)

    def boom(_label):
        raise RuntimeError("cua-driver failed: unknown command start_session")

    monkeypatch.setattr(ima_ax_extractor, "rotate_cua_session", boom)

    # 异常被 rung 级捕获：提取流程不被炸穿
    asyncio.run(ima_ax_extractor.extract_articles(1, 1, "AI"))

    out = capsys.readouterr().out
    assert "轻量复活 [R0] 异常，跳过该 rung" in out
    assert "轻量复活梯级全部无效，回落重启自愈" in out
    assert calls["restart"] == 1
    assert len(light_calls) == 1           # 仅前置复核读，异常后无校验读
    with sqlite3.connect(temp_db) as conn:
        saved = {row[0] for row in conn.execute("SELECT url FROM articles")}
    assert "https://mp.weixin.qq.com/s/rollback-r0-skip-save" in saved


def test_light_revive_log_contains_rung_and_elapsed(temp_db, monkeypatch, capsys):
    """清单10：复活日志含 rung 名与耗时秒数（可观测性钉死，评审 I2）。"""
    from ima_common import init_database

    init_database()
    pages = [[{"element_index": 1, "title": "日志可观测续走的新文章标题足够长"}]]
    states = [dict(WEDGED_STATE), dict(WEDGED_STATE), dict(HEALTHY_STATE)]
    light_reads = [dict(WEDGED_STATE), dict(HEALTHY_STATE)]
    urls = iter(["https://mp.weixin.qq.com/s/log-observability-save"])

    calls, _, _ = _patch_light_walk(
        monkeypatch, max_pages=2, states=states, light_reads=light_reads,
        pages=pages, urls=urls)

    asyncio.run(ima_ax_extractor.extract_articles(1, 1, "AI"))

    out = capsys.readouterr().out
    m = re.search(r"轻量复活 \[R0\] (\d+\.\d+)s（1/20，原位续走）", out)
    assert m, f"复活日志须含 rung 名与耗时秒数，输出尾部: {out[-400:]}"
    assert float(m.group(1)) >= 0.0
    assert calls["rotate"] == 1            # 真实 R0 梯级被执行
    assert calls["restart"] == 0


def test_light_revive_precheck_bail_read_fail_logged(temp_db, monkeypatch, capsys):
    """评审 I1：前置复核读不到窗口（run_cua_call None）→ bail 须落日志且
    梯级一次都不跑——生产判读要能区分「R0 没跑」与「R0 跑了仍死」。"""
    from ima_common import init_database

    init_database()
    pages = [[{"element_index": 1, "title": "复核读不到bail后续走的新文章标题足够长"}]]
    # wedge#1 前置复核读 None → bail 回落重启；wedge#2 轻量胜出；页3 健康
    states = [dict(WEDGED_STATE), dict(WEDGED_STATE),
              dict(WEDGED_STATE), dict(WEDGED_STATE),
              dict(HEALTHY_STATE)]
    light_reads = [None,                         # wedge#1 前置复核（读不到）
                   dict(WEDGED_STATE),            # wedge#2 前置复核（脱落，过）
                   dict(HEALTHY_STATE)]           # wedge#2 成功校验
    urls = iter(["https://mp.weixin.qq.com/s/precheck-readfail-save"])

    calls, _, _ = _patch_light_walk(
        monkeypatch, max_pages=3, states=states, light_reads=light_reads,
        pages=pages, urls=urls)

    def fake_run_cua_call(tool, params, timeout=30):
        st = light_reads.pop(0)
        if st is None:
            return None
        st = dict(st)
        st["_light_probe"] = True
        return st

    monkeypatch.setattr(ima_ax_extractor, "run_cua_call", fake_run_cua_call)

    asyncio.run(ima_ax_extractor.extract_articles(1, 1, "AI"))

    out = capsys.readouterr().out
    assert "轻量复活前置复核读不到窗口" in out
    assert "梯级未跑" in out
    # wedge#1 未跑 R0（无 rotate），wedge#2 胜出恰好 1 次
    assert calls["rotate"] == 1
    assert calls["restart"] == 1


def test_light_revive_precheck_transient_heal_recovers_in_place(temp_db, monkeypatch, capsys):
    """评审 M1：前置复核树已瞬时自愈 → 校验过即原位续走，不再白重启。

    复核健康（element_count=500）+ KB 在位 + 解析非空 → precheck 胜出：
    零 rung 执行、零重启、宽限照设照解除（C1 语义同享）、文章照常入库。"""
    from ima_common import init_database

    init_database()
    pages = [[{"element_index": 1, "title": "瞬时自愈原位续走的新文章标题足够长"}]]
    # 页1 双读脱落 → wedge → precheck 复核读健康（瞬时自愈）→ 页1 重读健康走库
    states = [dict(WEDGED_STATE), dict(WEDGED_STATE), dict(HEALTHY_STATE)]
    light_reads = [dict(HEALTHY_STATE)]
    urls = iter(["https://mp.weixin.qq.com/s/precheck-transient-heal-save"])

    calls, parsed, _ = _patch_light_walk(
        monkeypatch, max_pages=2, states=states, light_reads=light_reads,
        pages=pages, urls=urls)

    asyncio.run(ima_ax_extractor.extract_articles(1, 1, "AI"))

    out = capsys.readouterr().out
    assert "轻量复活前置复核树已瞬时自愈（element_count=500）" in out
    assert "轻量复活 [precheck]" in out and "原位续走" in out
    assert calls["rotate"] == 0          # 一个 rung 都没跑
    assert calls["restart"] == 0         # 不再白付重启
    # C1：precheck 胜出同设窄宽限——首个新增页解除
    assert "自愈续走已到达新增内容，解除宽限" in out
    with sqlite3.connect(temp_db) as conn:
        saved = {row[0] for row in conn.execute("SELECT url FROM articles")}
    assert "https://mp.weixin.qq.com/s/precheck-transient-heal-save" in saved
    assert len(parsed) == 1


def test_light_revive_precheck_transient_heal_but_verify_fails(temp_db, monkeypatch, capsys):
    """评审 M1：瞬时自愈但校验未过（KB 漂移）→ 不误走 precheck 直通，
    落日志「校验未过」后回落重启。"""
    from ima_common import init_database

    init_database()
    pages = [[{"element_index": 1, "title": "自愈校验未过回落重启的新文章标题足够长"}]]
    # wedge#1 precheck 健康 + KB False → bail 回落重启；wedge#2 常规 R0 胜出
    states = [dict(WEDGED_STATE), dict(WEDGED_STATE),
              dict(WEDGED_STATE), dict(WEDGED_STATE),
              dict(HEALTHY_STATE)]
    light_reads = [dict(HEALTHY_STATE),       # wedge#1 前置复核（健康）
                   dict(WEDGED_STATE),        # wedge#2 前置复核（脱落，过）
                   dict(HEALTHY_STATE)]       # wedge#2 成功校验
    urls = iter(["https://mp.weixin.qq.com/s/precheck-verify-fail-save"])

    calls, _, _ = _patch_light_walk(
        monkeypatch, max_pages=3, states=states, light_reads=light_reads,
        pages=pages, urls=urls)
    # KB 三态：wedge#1 precheck 校验（首次）明确 False；其余（wedge#2 R0
    # 校验 + 走库守卫）True
    kb_calls = {"n": 0}

    def kb_check(_kb):
        kb_calls["n"] += 1
        return False if kb_calls["n"] == 1 else True

    monkeypatch.setattr(ima_ax_extractor, "_kb_visible_in_any_window", kb_check)

    asyncio.run(ima_ax_extractor.extract_articles(1, 1, "AI"))

    out = capsys.readouterr().out
    assert "轻量复活前置复核树非脱落形态（element_count=500）但校验未过" in out
    assert "轻量复活 [precheck]" not in out   # 校验未过不得误走 precheck 直通
    assert calls["restart"] == 1          # 校验未过照回落重启
    assert calls["rotate"] == 1           # wedge#2 走常规 R0
    assert "轻量复活 [R0]" in out


def test_light_revive_precheck_low_element_count_falls_back_to_restart(temp_db, monkeypatch, capsys):
    """评审 I-1：前置复核读到 1..99 半死树（非空非菜单栏，且 KB 守卫与
    parse 非空均过）仍不得误走 precheck 原位续走——须与 rung 成功判据同构
    校验 element_count > 100，不过即回落重启，防下一页命中低元素静默 break。"""
    from ima_common import init_database

    init_database()
    pages = [[{"element_index": 1, "title": "半死树回落重启后续走的新文章标题足够长"}]]
    half_dead = {"element_count": 50, "tree_markdown": HEALTHY_MD}
    # wedge#1 precheck=50 元素（校验未过 → 回落重启）；wedge#2 常规 R0 胜出
    states = [dict(WEDGED_STATE), dict(WEDGED_STATE),
              dict(WEDGED_STATE), dict(WEDGED_STATE),
              dict(HEALTHY_STATE)]
    light_reads = [dict(half_dead),           # wedge#1 前置复核（element_count=50 <= 100）
                   dict(WEDGED_STATE),        # wedge#2 前置复核（脱落，过）
                   dict(HEALTHY_STATE)]       # wedge#2 成功校验
    urls = iter(["https://mp.weixin.qq.com/s/precheck-low-count-save"])

    calls, _, _ = _patch_light_walk(
        monkeypatch, max_pages=3, states=states, light_reads=light_reads,
        pages=pages, urls=urls)

    asyncio.run(ima_ax_extractor.extract_articles(1, 1, "AI"))

    out = capsys.readouterr().out
    assert "轻量复活前置复核树非脱落形态（element_count=50）但校验未过" in out
    assert "轻量复活 [precheck]" not in out
    assert calls["restart"] == 1
    assert calls["rotate"] == 1
    assert "轻量复活 [R0]" in out
    with sqlite3.connect(temp_db) as conn:
        saved = {row[0] for row in conn.execute("SELECT url FROM articles")}
    assert "https://mp.weixin.qq.com/s/precheck-low-count-save" in saved


def test_light_revive_precheck_empty_tree_form_proceeds_to_rungs(temp_db, monkeypatch, capsys):
    """M5：空树形态（element_count=0，2026-10-02 实证）是脱落判定输入之一
    ——前置复核须放行 rung（R0 胜出），不得误判「瞬时自愈」走 precheck。"""
    from ima_common import init_database

    init_database()
    pages = [[{"element_index": 1, "title": "空树形态放行rung后续走的新文章标题足够长"}]]
    states = [dict(WEDGED_STATE), dict(WEDGED_STATE), dict(HEALTHY_STATE)]
    light_reads = [dict(EMPTY_TREE_STATE),   # 前置复核：空树（脱落形态，放行）
                   dict(HEALTHY_STATE)]       # R0 成功校验
    urls = iter(["https://mp.weixin.qq.com/s/empty-tree-precheck-save"])

    calls, _, _ = _patch_light_walk(
        monkeypatch, max_pages=2, states=states, light_reads=light_reads,
        pages=pages, urls=urls)

    asyncio.run(ima_ax_extractor.extract_articles(1, 1, "AI"))

    out = capsys.readouterr().out
    assert "轻量复活 [R0]" in out and "原位续走" in out
    assert "瞬时自愈" not in out            # 不得误走 precheck 直通
    assert calls["rotate"] == 1
    assert calls["restart"] == 0
    with sqlite3.connect(temp_db) as conn:
        saved = {row[0] for row in conn.execute("SELECT url FROM articles")}
    assert "https://mp.weixin.qq.com/s/empty-tree-precheck-save" in saved


def test_light_revive_all_fail_summary_per_rung_stage(temp_db, monkeypatch, capsys):
    """评审 I1：梯级全败须打分 rung 失败阶段 + 总耗时——不同 rung 死在
    不同校验（无新句柄 / 复活后树仍不健康）都能从日志分辨。"""
    from ima_common import init_database

    init_database()
    pages = [[{"element_index": 1, "title": "全败明细日志后续走的新文章标题足够长"}]]
    # wedge#1 全败回落重启；wedge#2 轻量胜出；页3 健康
    states = [dict(WEDGED_STATE), dict(WEDGED_STATE),
              dict(WEDGED_STATE), dict(WEDGED_STATE),
              dict(HEALTHY_STATE)]
    light_reads = [dict(WEDGED_STATE),       # wedge#1 前置复核（脱落，过）
                   dict(WEDGED_STATE),       # wedge#1 R1 校验读（仍脱落 → 判败）
                   dict(WEDGED_STATE),       # wedge#2 前置复核
                   dict(HEALTHY_STATE)]      # wedge#2 成功校验
    urls = iter(["https://mp.weixin.qq.com/s/allfail-detail-save"])

    calls, _, _ = _patch_light_walk(
        monkeypatch, max_pages=3, states=states, light_reads=light_reads,
        pages=pages, urls=urls)

    def r_none(_pid, _wid, _kb):
        return None                          # 死在「无新句柄」

    r_none.rung_label = "R0"

    def r_unhealthy(_pid, _wid, _kb):
        return NEW_HANDLE["pid"], NEW_HANDLE["window_id"]   # 机械成功，校验读仍脱落

    r_unhealthy.rung_label = "R1"
    monkeypatch.setattr(ima_ax_extractor, "_LIGHT_REVIVE_RUNGS",
                        [r_none, r_unhealthy])

    asyncio.run(ima_ax_extractor.extract_articles(1, 1, "AI"))

    out = capsys.readouterr().out
    m = re.search(r"轻量复活梯级全败（总耗时 (\d+\.\d+)s）：(.*)", out)
    assert m, f"全败须打总耗时与明细，输出尾部: {out[-400:]}"
    detail = m.group(2)
    # wedge#1 明细：R0 无新句柄、R1 复活后树仍不健康（两道不同校验可分辨）
    assert "[R0]无新句柄" in detail
    assert "[R1]复活后树仍不健康" in detail
    assert calls["restart"] == 1             # 全败回落重启
    assert "轻量复活梯级全部无效，回落重启自愈" in out   # 回落锚点行保留
