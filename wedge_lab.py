#!/usr/bin/env python3
"""
wedge_lab.py — wedge（ima 主窗 AX 树脱落）载体判定与秒级复活梯级诊断实验

wedge 轻量复活计划 Phase 1 / Task 1 的一次性实验脚本，交互式手动运行：

    python3 wedge_lab.py --kb AI --cycles 3

实验协议（需求文档：
.superpowers/sdd/2026-10-16-wedge-light-revival-plan/task-1-brief.md）：

  Step 1  环境：daemon 未运行则拉起（CUA_DRIVER_RS_PERMISSIONS_GATE=0，复用
          ima_incremental_update.ensure_daemon）；launch_ima() + navigate_to_kb(kb)；
          记录健康基线 element_count 与形态
  Step 2  诱发循环：复用走库卡循环（click_element 首个已知卡 -> extract_url_ax
          读 URL（仅读，不入库）-> cmd_w_close 关标签页）；关页后每 0.5s 轮询主窗
          state 共 10s，记录 wedge 发生延迟与形态（空树=element_count 0 /
          仅菜单栏=ax_tree_menu_bar_only）。轮询走本脚本自备短超时读 _state()
          （cua_call("get_window_state", {...}, timeout=2)）
  Step 3  复活梯级（每个 wedge 周期依次试，任一成功即停）：每级后每 1s 轮询共 10s；
          成功判据 = element_count>100 且非仅菜单栏形态 且 parse_articles_from_tree
          能识别出文章
            R0 换新 cua session（直接检验 driver session 缓存假说）
            R1 hide+show（osascript System Events，仅交互式实验语境）
            R2 AXMinimized 往返（osascript System Events，仅交互式实验语境）
            R4 restart_ima + navigate（对照组，兼周期间恢复手段）
  Step 4  差分诊断：每级执行前后各一次 System Events 浅层读数。SE 有数而 driver
          读 0/仅菜单栏 → driver 缓存问题（R0 应有效）；两者一致为死 → 系统级
          （R1/R2 方向）。System Events AX 走独立通道，不受 cua session 影响
  Step 5  重复 --cycles 个 wedge 周期（R4 恢复健康后继续诱发），输出汇总表
  Step 6  结论裁剪 Phase 2，写入 wedge_lab.log 尾部 + stdout

契约与边界：
  - 零写库：只处理「标题已存在于 DB」的卡（预检跳过新卡与 dead 卡）；
    extract_url_ax 仅读 URL；绝不调用 save_article；对 DB 只做 SELECT
    （_load_db_titles_norm / url_exists）
  - 本脚本自身写盘仅 wedge_lab.log。复用的 launch_ima / navigate_to_kb /
    restart_ima 等既有接口会照旧向 incremental_update.log 追加日志、幂等写 ima
    的 NSAppSleepDisabled defaults（属既有接口行为，非本脚本新增写库）
  - 退出兜底：任何退出路径保证 ima 可用（不健康则 R4 重启 + 回库）；daemon 若为
    本脚本拉起，结束时退出（复用 cleanup 语义，只退 daemon 不动 GUI 应用）
  - osascript 仅用于 R1/R2/差分读数（交互式实验语境；生产通道门槛见 Step 6 结论）
  - Python 3.9 兼容；stdlib + 既有项目模块，无新依赖
  - 已单独 commit 留档（计划 Task 1 Step 7 经同意分支，不进生产路径）

注意：实验期间请勿操作键鼠（cliclick 全局按键与 cua-driver 点击会相互干扰）。
"""

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import ima_common
from ima_common import (
    cua_call, run_cua, is_daemon_running, DAEMON_PROC_PATTERN,
    get_ima_main_window, remember_window_elements, load_dead_titles,
)
import ima_ax_extractor as axe
import ima_incremental_update as upd

# ==================== 配置（数值逐字采用 brief） ====================

LOG_PATH = Path(__file__).parent / "wedge_lab.log"

STATE_TIMEOUT = 2           # brief Step 2：短超时读 timeout=2（秒）
POLL_WEDGE_INTERVAL = 0.5   # brief Step 2：关页后每 0.5s 轮询
POLL_WEDGE_TOTAL = 10.0     # brief Step 2：共 10s
POLL_RUNG_INTERVAL = 1.0    # brief Step 3：每级后每 1s 轮询
POLL_RUNG_TOTAL = 10.0      # brief Step 3：共 10s

# brief Step 4 原文脚本：System Events 浅层读数（独立 AX 通道，不受 cua session 影响）
SE_COUNT_SCRIPT = ('tell application "System Events" to tell process "ima.copilot" '
                   'to count UI elements of window 1')


# ==================== 日志 ====================

_T0 = time.time()


def log(msg=""):
    """逐事件时间线：相对秒 + 墙钟，同时写 wedge_lab.log 与 stdout（双通道一致）。"""
    line = "[+{:8.3f}s {}] {}".format(
        time.time() - _T0, datetime.now().strftime("%H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError as e:
        print("[!] wedge_lab.log 写入失败: {}".format(e), file=sys.stderr, flush=True)


# ==================== 短超时读与形态判定 ====================

def _state(pid, window_id, session=None, timeout=STATE_TIMEOUT):
    """wedge_lab 自备短超时读（brief Step 2 指定；形状照抄 ima_ax_extractor.
    get_window_state :316-327：include_screenshot=False，成功即
    remember_window_elements 刷新 token 注册表）。

    超时机制（已核实）：ima_common.cua_call(tool, params, timeout=30) 的 timeout
    形参直接透传底层 subprocess.run（ima_common.py:95/:112），无需另起进程实现；
    本处 timeout=2——生产读默认 30s，脱落态单次读挂满是常态，「0.5s 间隔」若走
    生产读法会变 5 分钟级（评审 I5）。subprocess 超时以 TimeoutExpired 抛出，
    此处捕获归类。session 显式传入时不被 cua_call 的 setdefault 覆盖
    （R0 换 session 读数依赖这一点）。

    返回 (state_dict 或 None, err 描述或 None)。"""
    params = {"pid": pid, "window_id": window_id, "include_screenshot": False}
    if session is not None:
        params["session"] = session
    try:
        out = cua_call("get_window_state", params, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "timeout({}s)".format(timeout)
    except RuntimeError as e:
        code = ima_common.driver_error_code(e)
        if code:
            return None, "driver_err[{}]".format(code)
        return None, "driver_err:{}".format(str(e)[:80])
    try:
        st = json.loads(out)
    except ValueError:
        return None, "bad_json"
    remember_window_elements(pid, window_id, st)
    return st, None


def wedge_form(state):
    """wedge 形态判定：'empty_tree'（element_count 0）/ 'menu_bar_only'
    （ax_tree_menu_bar_only）/ None（非脱落）。state 为 None（读失败）时无法判定，
    返回 None——调用方需另行处理读失败与形态的区分。"""
    if state is None:
        return None
    if state.get("element_count", 0) == 0:
        return "empty_tree"
    if axe.ax_tree_menu_bar_only(state.get("tree_markdown", "")):
        return "menu_bar_only"
    return None


def describe(state, err):
    """把一次读数压缩成人读描述（时间线采样行用）。"""
    if state is None:
        return "read_failed({})".format(err)
    cnt = state.get("element_count", 0)
    form = wedge_form(state)
    if form:
        return "{}(cnt={})".format(form, cnt)
    if cnt <= 100:
        return "low_count({})".format(cnt)
    return "healthy(cnt={})".format(cnt)


def check_health(state, kb):
    """brief Step 3 成功判据：element_count>100 且非仅菜单栏形态 且
    parse_articles_from_tree 能识别出文章。返回 (ok, detail, first_card_title)。"""
    if state is None:
        return False, "state=None", None
    form = wedge_form(state)
    if form:
        return False, form, None
    cnt = state.get("element_count", 0)
    if cnt <= 100:
        return False, "cnt={}".format(cnt), None
    arts = axe.parse_articles_from_tree(state, kb)
    if not arts:
        return False, "cnt={} 但解析 0 卡".format(cnt), None
    return True, "cnt={} articles={}".format(cnt, len(arts)), arts[0]["title"]


def _main_window_light():
    """轻量主窗枚举：list_windows + ima 进程名（is_ima_app_name）+ 最大面积。

    不复用 ima_common.get_ima_main_window 的场合（脱落态）：后者对每个候选做
    _is_article_tab_window（内部 get_window_state 走 cua_call 默认 30s 超时，
    ima_common.py:512-528），脱落态单窗候选会把枚举拖成 30s+，污染 R0 的 ~1s
    量级计时。梯级开始前文章标签页已被 cmd_w_close 关闭，无排除需求。健康语境
    （Step 1 基线 / R4 之后）仍用生产版 get_ima_main_window（正确排除文章窗口）。"""
    try:
        wins = json.loads(run_cua(["list_windows"])).get("windows", [])
    except Exception as e:
        log("  [!] list_windows 失败: {}".format(e))
        return None
    cands = [w for w in wins
             if ima_common.is_ima_app_name(w.get("app_name", ""))
             and (w.get("bounds") or {}).get("height", 0) > 400]
    if not cands:
        return None
    return max(cands, key=lambda w: (w.get("bounds") or {}).get("width", 0)
               * (w.get("bounds") or {}).get("height", 0))


# ==================== System Events 差分读数（Step 4） ====================

def osascript(script, timeout=5):
    """跑一段 osascript，返回 (stdout_stripped 或 None, err 描述或 None)。"""
    try:
        r = subprocess.run(["osascript", "-e", script],
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "timeout"
    if r.returncode != 0:
        return None, (r.stderr or "").strip()[:120] or "exit {}".format(r.returncode)
    return r.stdout.strip(), None


def se_reading():
    """System Events 浅层读数：count UI elements of window 1。
    返回 (int 或 None, err 或 None)。SE 通道读失败（如 TCC 拒绝）返回 None。"""
    val, err = osascript(SE_COUNT_SCRIPT)
    if err is not None:
        return None, err
    try:
        return int(val), None
    except (TypeError, ValueError):
        return None, "non-integer: {}".format((val or "")[:40])


def interpret(se_val, driver_state):
    """Step 4 判读：SE 有数而 driver 读 0/仅菜单栏 → driver 侧（session 缓存假说，
    R0 应有效）；两者一致为死 → 系统级（R1/R2 方向）。

    driver_state 四态：dead（0/仅菜单栏形态）/ alive / unreadable（读失败——
    2s 超时 / driver_err，形态未知）/ no_window（CG 层无 ima 窗口）。读失败
    ≠「读 0/仅菜单栏」形态：把读失败并入 driver_dead 会在 SE 有数时被过度
    归因为「driver 侧问题（缓存假说方向）」——挂死型读超时单列悬置，不参与
    载体归因（评审 Important #2）。"""
    if se_val is None:
        return "SE 不可读，本轮对照缺失（判读悬置）"
    if driver_state == "unreadable":
        return "driver 读超时/读失败（挂死型，形态未知）→ 判读悬置（不归因 driver 侧）"
    if driver_state == "no_window":
        return "CG 层无 ima 窗口 → 判读悬置"
    if driver_state == "alive":
        return "driver 健康（SE={}）".format(se_val)
    # driver_state == "dead"
    if se_val > 0:
        return "SE 有数而 driver 死 → driver 侧问题（session 缓存假说方向，R0 应有效）"
    return "SE 与 driver 一致为死 → 系统级 AX 脱落（R1/R2 方向）"


def differential(tag):
    """差分读数：System Events 浅层计数 + 同刻 driver 短超时读，判读脱落载体。
    driver 侧分四态（见 interpret）：dead / alive / unreadable（读失败，形态未知，
    悬置）/ no_window。返回 (se_val 或 None, driver_state)。"""
    w = _main_window_light()
    if w:
        st, err = _state(w["pid"], w["window_id"])
        form = wedge_form(st)
        drv_desc = describe(st, err)
        if form is not None:
            driver_state = "dead"
        elif st is None:
            driver_state = "unreadable"
        else:
            driver_state = "alive"
    else:
        driver_state = "no_window"
        drv_desc = "no_ima_window"
    se_val, se_err = se_reading()
    se_desc = str(se_val) if se_val is not None else "ERR({})".format(se_err)
    log("  [diff:{}] SE={} driver={} → {}".format(
        tag, se_desc, drv_desc, interpret(se_val, driver_state)))
    return se_val, driver_state


# ==================== 轮询（Step 2 / Step 3） ====================

def poll_wedge(pid, window_id,
               interval=POLL_WEDGE_INTERVAL, total=POLL_WEDGE_TOTAL):
    """Step 2 轮询：关页后每 interval 秒短超时读主窗共 total 秒。
    返回 (form 或 None, latency_s 或 None, samples, wedge 绝对时刻或 None)。"""
    t0 = time.time()
    deadline = t0 + total
    samples = []
    while True:
        st, err = _state(pid, window_id)
        form = wedge_form(st)
        samples.append("+{:.2f}s {}".format(time.time() - t0, describe(st, err)))
        if form:
            return form, time.time() - t0, samples, time.time()
        if time.time() >= deadline:
            return None, None, samples, None
        time.sleep(interval)


def poll_health(pid, window_id, kb, session=None,
                interval=POLL_RUNG_INTERVAL, total=POLL_RUNG_TOTAL):
    """Step 3 轮询：每 interval 秒短超时读共 total 秒；判据见 check_health
    （brief：各级标注的 ~1s/~3s 为健康态下限，脱落态读时延另计——本函数记录
    实际墙钟耗时）。返回 (ok, poll_elapsed, detail, first_card, samples)。"""
    t0 = time.time()
    deadline = t0 + total
    samples = []
    while True:
        st, err = _state(pid, window_id, session=session)
        ok, detail, first = check_health(st, kb)
        samples.append("+{:.1f}s {}".format(time.time() - t0, describe(st, err)))
        if ok:
            return True, time.time() - t0, detail, first, samples
        if time.time() >= deadline:
            return False, time.time() - t0, detail, first, samples
        time.sleep(interval)


# ==================== 诱发循环（Step 2） ====================

def scroll_one_page(pid, window_id):
    """滚动一「页」：对齐提取器翻页节奏（10 连发 scroll_down(3)，间隔 0.1s + 2s 等待）。"""
    for _ in range(10):
        axe.scroll_down(pid, window_id, 3)
        time.sleep(0.1)
    time.sleep(axe.WAIT_SCROLL)


def pick_known(articles, db_titles, dead_titles):
    """取首张「标题已在 DB 且非 dead 标记」的卡（零写库预检：新卡一律跳过）。"""
    for a in articles or []:
        norm = axe.normalize_title_for_compare(a.get("title"))
        if norm and norm in db_titles and norm not in dead_titles:
            return a
    return None


def read_for_parse(pid, window_id):
    """解析用读窗：先 2s 短超时（健康态通常远小于 2s，且防脱落态 30s 挂满）；
    仅当「非脱落但树不完整 / 读失败」才回退生产读 axe.get_window_state
    （30s 上限，健康态语义）。脱落形态直接返回，交调用方按 carryover 处理。"""
    st, _err = _state(pid, window_id)
    if st is not None:
        if wedge_form(st) or st.get("element_count", 0) > 100:
            return st
    return axe.get_window_state(pid, window_id)


def induce_wedge(cycle, args, db_titles, dead_titles):
    """Step 2 诱发循环：click 首个已知卡 -> extract_url_ax（仅读不入库）->
    cmd_w_close，关页后每 0.5s 短超时读共 10s。返回 wedge 信息 dict 或 None
    （None = 无法诱发 / 无法继续）。

    延迟计量双锚点：poll 起点（cmd_w_close 返回后，其内部已含 ~1.5s 的
    WAIT_AFTER_CLOSE 沉降与校验读）与关页动作前（t_close0，含 cmd_w_close 全程）。
    cmd_w_close 的内部校验读（extract_url_ax）在脱落态可被 30s 读拖长——其耗时
    本身是 wedge 信号，单独记录。"""
    w = get_ima_main_window()
    if not w:
        log("  诱发：未找到 IMA 主窗（get_ima_main_window=None）")
        return None
    pid, wid = w["pid"], w["window_id"]
    first_top = None

    def _carryover(st, stage):
        form = wedge_form(st) or "read_failed"
        log("  诱发：{} 时主窗已处脱落态（{}）→ 记为 carryover wedge（延迟不可测）".format(
            stage, form))
        return {"form": form, "latency": None, "lat_close": None, "pid": pid,
                "wid": wid, "first_top": first_top, "clicked": None,
                "attempt": 0, "carryover": True}

    # 记录顶部首卡并滚一页离开顶部——使「复活后首卡对照」可判读滚动是被保留
    # 还是被 R1/R2 重置回顶（不滚则恒在顶部，该观测恒空转，服务 C1）
    st = read_for_parse(pid, wid)
    if st is not None:
        if wedge_form(st):
            return _carryover(st, "周期初始读")
        arts = axe.parse_articles_from_tree(st, args.kb)
        if arts:
            first_top = arts[0]["title"]
            log("  顶部首卡: '{}'".format(first_top))
    log("  滚动一页离开顶部（使复活后首卡对照可判读）...")
    scroll_one_page(pid, wid)

    # 有界寻卡：当前页起最多 6 页内找「已知标题」卡
    card = None
    for step in range(6):
        st = read_for_parse(pid, wid)
        if st is None:
            log("  寻卡读失败（{}/6），重试".format(step + 1))
            continue
        if wedge_form(st):
            return _carryover(st, "寻卡中（{}/6）".format(step + 1))
        arts = axe.parse_articles_from_tree(st, args.kb)
        card = pick_known(arts, db_titles, dead_titles)
        if card is not None:
            log("  已知卡就位: '{}'（寻卡 {}/6，本页解析 {} 张）".format(
                card["title"][:50], step + 1, len(arts)))
            break
        if not arts:
            log("  本页解析 0 张卡（{}/6），周期中止".format(step + 1))
            return None
        log("  本页无已知卡，再滚一页（{}/6）".format(step + 1))
        scroll_one_page(pid, wid)
    if card is None:
        log("  [!] 6 页内找不到已知标题卡（零写库约束不可点新卡），周期中止")
        return None

    # 开合循环：每次开一张已知卡，关页后轮询 10s；未脱落再开（上限 --max-cards）
    for attempt in range(1, args.max_cards + 1):
        st = read_for_parse(pid, wid)
        if st is None:
            log("  [{}] 开卡前读失败（非确认脱落），重试".format(attempt))
            continue
        if wedge_form(st):
            return _carryover(st, "第 {} 次开卡前".format(attempt))
        arts = axe.parse_articles_from_tree(st, args.kb)
        card = pick_known(arts, db_titles, dead_titles)
        if card is None:
            log("  [{}] 当前可视区无已知卡（解析 {} 张），跳过本次尝试".format(
                attempt, len(arts)))
            continue
        title, elem = card["title"], card["element_index"]
        log("  [{}] 开合卡片: '{}' (element {})".format(attempt, title[:50], elem))

        # 对齐提取器走库节奏：前台化后点击（launchd 后台点击常不生效）
        axe.activate_ima()
        if not axe.click_element(pid, wid, elem):
            log("  [{}] 点击失败，重试下一轮".format(attempt))
            continue
        time.sleep(axe.WAIT_CLICK_LOAD)

        # 读 URL（仅记录，不入库；url_exists 只读，用于核对零写库前提）
        t_extract0 = time.time()
        url = axe.extract_url_ax(pid, wid)
        extract_dur = time.time() - t_extract0
        if url:
            log("  [{}] URL（仅读不入库, 耗时 {:.1f}s）: {} | DB 已有: {}".format(
                attempt, extract_dur, url[:80], axe.url_exists(url)))
        else:
            log("  [{}] 未读到 URL（点击可能未生效；耗时 {:.1f}s），照常关页观察".format(
                attempt, extract_dur))

        # 关标签页（cliclick Cmd+W 通道 + 内部校验）
        t_close0 = time.time()
        closed = axe.cmd_w_close(article_url=url)
        close_dur = time.time() - t_close0
        log("  [{}] cmd_w_close={} 耗时 {:.1f}s（内部校验读在脱落态可被拖长，耗时是信号）".format(
            attempt, closed, close_dur))

        form, lat, samples, t_wedge = poll_wedge(pid, wid)
        for s in samples:
            log("    wedge-poll " + s)
        if form:
            lat_close = (t_wedge - t_close0) if t_wedge else None
            log("  [OK] wedge 触发: 形态={} 延迟: 轮询起 {:.1f}s / 关页动作起 {:.1f}s（第 {} 次开合）".format(
                form, lat, lat_close if lat_close is not None else -1.0, attempt))
            return {"form": form, "latency": lat, "lat_close": lat_close,
                    "pid": pid, "wid": wid, "first_top": first_top,
                    "clicked": title, "attempt": attempt, "carryover": False}
        log("  [{}] 开合后 {:.0f}s 内未脱落，再开一卡".format(attempt, POLL_WEDGE_TOTAL))

    log("  [!] 诱发失败：{} 次开合均未触发 wedge（可加 --max-cards 重试）".format(
        args.max_cards))
    return None


# ==================== 复活梯级（Step 3 + Step 4） ====================

def _adopt_session(label, pid, wid):
    """R0 成功后的生产语义移植：换 session 后沿用新标签（后续所有 cua_call 经
    ima_common.CUA_SESSION 注入自动走新 session——cua_call 每次调用时读取该模块
    全局，运行期可换）。附带旧 session 复测：旧仍死 = driver 按 session 缓存
    假说的直接证据；旧也活 = 系统级恢复（缓存假说被证伪方向）。"""
    old = ima_common.CUA_SESSION
    st_old, err_old = _state(pid, wid, session=old)
    log("  [diff:R0-cache] 旧 session '{}' 复测 → {}（仍死=缓存假说成立；同时活=系统级恢复）".format(
        old, describe(st_old, err_old)))
    ima_common.CUA_SESSION = label
    # 换 session 后旧 token 全废（生产 rotate_cua_session 同语义）：整表清空，
    # 仅本窗口由下方新 session 重读重建——其他窗口的残留 token 不得跨
    # session 存活（评审 M4）
    ima_common._ELEMENT_TOKENS.clear()
    log("  R0 成功：后续所有读写切换到新 session '{}'（生产 R0 同此语义）".format(label))
    # 上面旧 session 的读会覆盖 (pid,wid) 的 token 注册表；用新 session 重读一次
    # 恢复注册，保证后续点击的 token 与当前 session 快照一致
    _state(pid, wid)


def rung_r0(cycle):
    """R0 换新 session：直接检验 driver session 缓存假说（fab34eb 证明 driver 按
    session 缓存窗口/元素快照）。start_session 的参数是 JSON 串——对齐
    ima_common.cua_call 的底层调用形状 run_cua(["call", tool, json.dumps(params)])。
    枚举用 _main_window_light（脱落态下生产枚举会被 30s 读拖长，见其 docstring）。"""
    label = "lab-{}".format(cycle)
    log("  R0: start_session '{}' + 重新枚举主窗...".format(label))
    try:
        run_cua(["call", "start_session", json.dumps({"session": label})])
    except Exception as e:
        log("  R0 start_session 失败: {}".format(e))
        return None
    w = _main_window_light()
    if not w:
        log("  R0: 枚举主窗失败")
        return None
    log("  R0: 枚举到主窗 pid={} wid={}".format(w["pid"], w["window_id"]))
    return {"pid": w["pid"], "wid": w["window_id"], "session": label}


def rung_r1(wedge):
    """R1 hide+show：osascript System Events 强制窗口卸载/重映射（~3s）。
    osascript 仅限交互式实验语境（生产通道门槛见 Step 6 结论）。"""
    log("  R1: hide -> 1s -> show -> 1s ...")
    show_script = ('tell application "System Events" to tell process "ima.copilot" '
                   'to set visible to true')
    _, e_hide = osascript(
        'tell application "System Events" to tell process "ima.copilot" '
        'to set visible to false')
    time.sleep(1)
    _, e_show = osascript(show_script)
    time.sleep(1)
    if e_hide or e_show:
        log("  R1 osascript 失败: hide err={} show err={}".format(e_hide, e_show))
        if e_show:
            osascript(show_script)  # best-effort：窗口可能停在隐藏态，恢复可见
        return None
    return {"pid": wedge["pid"], "wid": wedge["wid"], "session": None}


def rung_r2(wedge):
    """R2 最小化往返：System Events set AXMinimized true -> 1s -> false -> 1s（~3s）。
    osascript 仅限交互式实验语境（同 R1）。"""
    log("  R2: AXMinimized true -> 1s -> false -> 1s ...")
    s_true = ('tell application "System Events" to tell process "ima.copilot" '
              'to set value of attribute "AXMinimized" of window 1 to true')
    s_false = ('tell application "System Events" to tell process "ima.copilot" '
               'to set value of attribute "AXMinimized" of window 1 to false')
    _, e1 = osascript(s_true)
    time.sleep(1)
    _, e2 = osascript(s_false)
    time.sleep(1)
    if e1 or e2:
        log("  R2 osascript 失败: min err={} restore err={}".format(e1, e2))
        if e2:
            osascript(s_false)  # best-effort：恢复非最小化
        return None
    return {"pid": wedge["pid"], "wid": wedge["wid"], "session": None}


def rung_r4(kb):
    """R4 重启对照组（已知有效，~30-50s），兼周期间恢复手段与退出兜底。
    内部对齐 extractor 自愈链（_heal_wedge）：restart -> navigate ->
    close_all_article_tabs（新进程若恢复会话标签页，先清掉防误配对）。"""
    log("  R4: restart_ima + navigate_to_kb('{}') ...".format(kb))
    upd._NAV_RESTARTS_THIS_RUN = 0  # 对齐 upd.main() 每 run 重置 nav restart 预算
    try:
        if not upd.restart_ima():
            log("  R4: restart_ima 失败（launch 超时）")
            return None
        if not upd.navigate_to_kb(kb):
            log("  R4: navigate_to_kb 失败")
            return None
    except Exception as e:
        log("  R4 异常: {}".format(e))
        return None
    leftover = axe.close_all_article_tabs()
    if leftover:
        log("  R4: 清理重启后残留标签页 {} 个（对齐 extractor 自愈链）".format(leftover))
    w = get_ima_main_window()  # 健康态：生产枚举（正确排除文章窗口）
    if not w:
        log("  R4: 未找到主窗")
        return None
    return {"pid": w["pid"], "wid": w["window_id"], "session": None}


def run_ladder(cycle, kb, wedge):
    """Step 3+4：R0→R1→R2→R4 依次试，任一成功即停本轮梯级；每级执行前后各做
    一次 System Events 差分读数。返回 (胜者名 或 None, 各级记录列表)。"""
    records = []
    for rung in ("R0", "R1", "R2", "R4"):
        log("---- 梯级 {} ----".format(rung))
        se_before, _drv_b = differential("pre-" + rung)
        t0 = time.time()
        if rung == "R0":
            handle = rung_r0(cycle)
        elif rung == "R1":
            handle = rung_r1(wedge)
        elif rung == "R2":
            handle = rung_r2(wedge)
        else:
            handle = rung_r4(kb)
        apply_elapsed = time.time() - t0
        if handle is None:
            log("  {} 动作失败（{:.1f}s）→ 判失败，进下一级".format(rung, apply_elapsed))
            records.append({"name": rung, "ok": False,
                            "total_elapsed": apply_elapsed,
                            "detail": "apply_failed", "se_before": se_before,
                            "se_after": None, "first_card": None})
            continue
        ok, poll_elapsed, detail, first_card, samples = poll_health(
            handle["pid"], handle["wid"], kb, session=handle.get("session"))
        for s in samples:
            log("    rung-poll " + s)
        # R1/R2 的机制假说恰是「窗口卸载/重映射」：hide+show / AXMinimized 往返可能
        # 改变窗口的驱动侧身份，判定轮询若绑定诱发时的旧 (pid,wid) 会全程 read_failed
        # 而误判该级失败（假阴性污染 Step 6 裁剪输入，错误推向 [R0] 或退守方案）。
        # 判定失败时用轻量重枚举复核一次再定胜负；「旧句柄读失败而新句柄健康」=
        # 窗口身份变化，是重映射假说的直接证据，如实入日志。先轮询旧句柄再复核
        # （而非动作后直接换新句柄轮询）正是为保留这份对照。R0/R4 路径本身已是
        # 重枚举（评审 Important #1）。
        if not ok and rung in ("R1", "R2"):
            w2 = _main_window_light()
            if w2:
                identity_changed = ((w2["pid"], w2["window_id"])
                                    != (handle["pid"], handle["wid"]))
                st2, err2 = _state(w2["pid"], w2["window_id"])
                ok2, detail2, first2 = check_health(st2, kb)
                log("  {} 判定失败 → 轻量重枚举复核（窗口身份{}: pid={} wid={}）: {}".format(
                    rung, "已变" if identity_changed else "未变",
                    w2["pid"], w2["window_id"],
                    "健康 [{}]（复核翻案）".format(detail2) if ok2
                    else describe(st2, err2)))
                if ok2:
                    ok = True
                    detail = "{}（重枚举复核翻案，窗口身份{}）".format(
                        detail2, "已变" if identity_changed else "未变")
                    first_card = first2
                    samples.append("+recheck 复核翻案: {}".format(detail2))
            else:
                log("  {} 判定失败 → 轻量重枚举也未找到 ima 窗口，维持失败".format(rung))
        total_elapsed = time.time() - t0
        se_after, _drv_a = differential("post-" + rung)
        if rung == "R0" and ok:
            _adopt_session(handle["session"], handle["pid"], handle["wid"])
        log("  {} [{}] 总耗时 {:.1f}s（动作 {:.1f}s + 判定轮询 {:.1f}s）: {}".format(
            rung, "OK" if ok else "FAIL", total_elapsed, apply_elapsed,
            poll_elapsed, detail))
        if first_card:
            log("  {} 复活后首卡: '{}'".format(rung, first_card))
        records.append({"name": rung, "ok": ok, "total_elapsed": total_elapsed,
                        "detail": detail, "se_before": se_before,
                        "se_after": se_after, "first_card": first_card})
        if ok:
            return rung, records
    return None, records


# ==================== 周期与结论（Step 5 + Step 6） ====================

def run_cycle(cycle, args, db_titles, dead_titles):
    """一个 wedge 周期：诱发（Step 2）→ 梯级（Step 3/4）→ 小结。"""
    log("")
    log("=" * 60)
    log("周期 {}/{}: 诱发 wedge -> 复活梯级".format(cycle, args.cycles))
    log("=" * 60)
    ind = induce_wedge(cycle, args, db_titles, dead_titles)
    if ind is None:
        return None
    differential("wedge-detected")
    winner, records = run_ladder(cycle, args.kb, ind)

    log("---- 周期 {} 小结 ----".format(cycle))
    if ind.get("carryover"):
        log("  诱发: carryover（周期开始前已脱落，延迟不可测）")
    else:
        log("  诱发: {} 次开合, 延迟 {:.1f}s（轮询起）/ {:.1f}s（关页动作起）, 形态={}".format(
            ind["attempt"], ind["latency"] or 0.0, ind["lat_close"] or -1.0,
            ind["form"]))
    log("  顶部首卡='{}' 点击卡='{}'".format(ind["first_top"] or "?", ind["clicked"] or "?"))
    for rec in records:
        log("  {}: {} {:.1f}s SE(前->后)={}->{} {}".format(
            rec["name"], "OK" if rec["ok"] else "X", rec["total_elapsed"],
            rec["se_before"], rec["se_after"], rec["detail"]))
    log("  胜者: {}".format(winner or "无（全败，含 R4）"))
    return {"cycle": cycle, "winner": winner, "latency": ind["latency"],
            "lat_close": ind["lat_close"], "form": ind["form"],
            "carryover": bool(ind.get("carryover")), "first_top": ind["first_top"],
            "clicked": ind["clicked"], "records": records}


def conclude(results):
    """Step 6：汇总表 + 结论裁剪 Phase 2（本函数的输出即 wedge_lab.log 尾部）。"""
    log("")
    log("=" * 60)
    log("Step 6: 结论裁剪 Phase 2")
    log("=" * 60)
    log("汇总表（每周期：触发延迟 / 形态 / 各 rung 成败与耗时 / SE 差分）：")
    for r in results:
        parts = []
        for rec in r["records"]:
            parts.append("{} {} {:.1f}s SE={}->{}".format(
                rec["name"], "OK" if rec["ok"] else "X",
                rec["total_elapsed"], rec["se_before"], rec["se_after"]))
        lat = "carryover" if r["carryover"] else "{:.1f}s".format(r["latency"] or 0.0)
        log("  周期{}: 延迟={} 形态={} | {} | 胜者={}".format(
            r["cycle"], lat, r["form"], " | ".join(parts), r["winner"] or "无"))

    log("复活前后首卡对照（判读 R1/R2 滚动位置「真保留」还是「重置回顶」，服务 C1）：")
    for r in results:
        win_rec = None
        if r["winner"]:
            win_rec = next((x for x in r["records"] if x["name"] == r["winner"]), None)
        after = (win_rec or {}).get("first_card")
        clicked, top = r.get("clicked"), r.get("first_top")
        if after is None:
            verdict = "胜者复活后未解析出首卡（不可判）"
        elif clicked and after == clicked:
            verdict = "滚动保留（复活后首卡 == 点击卡）"
        elif top and after == top:
            verdict = "重置回顶（复活后首卡 == 顶部首卡）"
        else:
            verdict = "其他位置（既非点击卡也非顶部首卡）"
        log("  周期{}: 顶部='{}' 点击='{}' 复活后='{}' → {}".format(
            r["cycle"], (top or "?")[:30], (clicked or "?")[:30],
            (after or "?")[:30], verdict))

    total = len(results)
    r0 = sum(1 for r in results if r["winner"] == "R0")
    r1 = sum(1 for r in results if r["winner"] == "R1")
    r2 = sum(1 for r in results if r["winner"] == "R2")
    r4 = sum(1 for r in results if r["winner"] == "R4")
    allfail = sum(1 for r in results if r["winner"] is None)
    log("命中统计: R0={}/{} R1={} R2={} R4={} 全败={}".format(
        r0, total, r1, r2, r4, allfail))

    if total == 0:
        conclusion = ("无有效周期，无法裁剪——检查是否需要更多开合次数（--max-cards）"
                      "或更大 --cycles 后重跑")
    elif total >= 3 and r0 >= 2 and r0 * 3 >= total * 2:
        conclusion = ("R0 命中 {}/{}（≥2/3）→ 生产梯级 = [R0]（+R1 备用）").format(r0, total)
    elif r1 > 0 or r2 > 0:
        def _hits(name):
            return sum(1 for r in results if r["winner"] == name)

        def _mean_elapsed(name):
            ts = [x["total_elapsed"] for r in results for x in r["records"]
                  if x["name"] == name and x["ok"]]
            return sum(ts) / len(ts) if ts else float("inf")

        cands = [n for n in ("R1", "R2") if _hits(n) > 0]
        cands.sort(key=lambda n: (-_hits(n), _mean_elapsed(n)))
        conclusion = (
            "R1/R2 命中 → 生产梯级 = [{}, R0]（按胜出排序：命中数降序、平手按平均"
            "复活耗时升序）。且过通道门槛：R1/R2 生产实现必须改走 cliclick 键"
            "（Cmd+H 隐藏 / Cmd+M 最小化，与生产 cmd-W 同通道）或先在 launchd 语境"
            "验证 osascript 可用——交互式实验通过 ≠ launchd 通过（osascript 回退代码"
            "自述仅交互式可用 ima_ax_extractor.py:637-638，launchd 读 AX 有 -25211 "
            "实证 :458，评审 I1）".format(cands[0]))
    elif r4 + allfail == total:
        conclusion = ("轻量复活全败，仅 R4（重启）有效 → 触发退守方案（计划 Task 4 末尾）："
                      "Phase 2 只做滚动探测 + restart 提速")
    else:
        conclusion = ("样本不足（<3 周期）或混合结果无法按既定规则裁剪"
                      "（R0={} R1={} R2={} R4={} 全败={} / 共{}），"
                      "请补跑 ≥3 周期或人工研判 wedge_lab.log 后再定 Phase 2 梯级").format(
            r0, r1, r2, r4, allfail, total)
    log("结论: {}".format(conclusion))


# ==================== 退出兜底 ====================

def ensure_ima_usable(kb):
    """退出兜底（brief 末尾要求）：任何退出路径保证 ima 可用——不健康则 R4
    （重启 + 回库）。需要 daemon（navigate 依赖），调用方先确保 daemon 在运行。

    判「不健康」后先 close_all_article_tabs 清残留标签页再复核一次，仍不健康
    才 R4：文章窗面积可与主窗相近甚至更大，Ctrl+C 落在开卡后/关页前时健康
    主窗会被残留文章窗遮蔽（轻量枚举按面积选大 → 解析 0 卡 → 误判不健康 →
    触发不必要的 R4）（评审 Important #3）。"""
    log("---- 退出兜底: 确保 ima 可用 ----")

    def _probe():
        w = _main_window_light()
        if not w:
            return False, "no_window", None
        st, _err = _state(w["pid"], w["window_id"])
        return check_health(st, kb)

    try:
        ok, detail, _first = _probe()
        if ok:
            log("ima 健康（{}），无需恢复".format(detail))
            return
        log("ima 探测不健康（{}）→ 先清理残留文章标签页再复核（防文章窗遮蔽主窗）...".format(detail))
        try:
            closed = axe.close_all_article_tabs()
            if closed:
                log("退出兜底：已关闭 {} 个残留文章标签页".format(closed))
        except Exception as e:
            log("退出兜底：清理残留标签页异常（继续复核）: {}".format(e))
        ok2, detail2, _first2 = _probe()
        if ok2:
            log("清页后复核: 健康（{}），无需 R4".format(detail2))
            return
        log("ima 仍不健康（{}）→ R4 兜底（重启 + 回库 '{}'）...".format(detail2, kb))
        handle = rung_r4(kb)
        if handle:
            st, _err = _state(handle["pid"], handle["wid"])
            ok3, detail3, _first3 = check_health(st, kb)
            log("恢复复核: {}（{}）".format("健康" if ok3 else "仍不健康", detail3))
        else:
            log("[!] R4 兜底失败——请手动打开 ima 并进入 '{}' 知识库".format(kb))
    except Exception as e:
        log("[!] 退出兜底异常: {}".format(e))


def shutdown_daemon():
    """daemon 收尾：复用 ima_incremental_update.cleanup_gui_apps 的 daemon 段语义
    （ima_incremental_update._shutdown_daemon：pgrep 正则锚定探活 + pkill，
    正则单源 ima_common.DAEMON_PROC_PATTERN）。
    只退 daemon，不动 GUI 应用——实验契约要求退出时 ima 保持可用态。"""
    pattern = DAEMON_PROC_PATTERN
    try:
        probe = subprocess.run(["pgrep", "-f", pattern], capture_output=True)
        if probe.returncode != 0:
            log("收尾：cua-driver 未在运行，跳过")
            return
        result = subprocess.run(["pkill", "-f", pattern], capture_output=True)
        if result.returncode != 0:
            log("收尾：退出 cua-driver 失败 rc={}".format(result.returncode))
        else:
            log("收尾：已退出 cua-driver 守护进程（本实验拉起的）")
    except (subprocess.TimeoutExpired, OSError) as e:
        log("收尾：退出 cua-driver 失败: {}".format(e))


# ==================== 主流程 ====================

def record_baseline(kb):
    """Step 1 健康基线：element_count 与形态。"""
    w = get_ima_main_window()
    if not w:
        log("[!] 基线：未找到主窗")
        return None
    st = axe.get_window_state(w["pid"], w["window_id"])
    if st is None:
        log("[!] 基线：读窗失败")
        return None
    arts = axe.parse_articles_from_tree(st, kb)
    log("健康基线: pid={} wid={} element_count={} 形态={} 解析卡数={} 首卡='{}'".format(
        w["pid"], w["window_id"], st.get("element_count", 0),
        wedge_form(st) or "健康", len(arts), arts[0]["title"] if arts else ""))
    return {"count": st.get("element_count", 0),
            "first": arts[0]["title"] if arts else None}


def parse_args():
    parser = argparse.ArgumentParser(
        description=("wedge 诊断实验（Phase 1 一次性）：判定 ima 主窗 AX 脱落载体并测试 "
                     "R0(换 cua session)/R1(hide+show)/R2(AXMinimized 往返) 秒级复活梯级，"
                     "R4(重启)作对照。产出 wedge_lab.log。实验期间请勿操作键鼠。"),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    parser.add_argument("--kb", default="AI",
                        help="目标知识库（须已有该库的文章记录供已知卡预检）")
    parser.add_argument("--cycles", type=int, default=3,
                        help="wedge 周期数（≥3 才能按 2/3 规则裁剪）")
    parser.add_argument("--max-cards", type=int, default=8,
                        help="每周期最多开合卡片次数（诱发 wedge 的尝试上限）")
    return parser.parse_args()


def main():
    args = parse_args()
    log("=" * 60)
    log("wedge_lab 启动: kb='{}' cycles={} max_cards={}".format(
        args.kb, args.cycles, args.max_cards))
    log("日志: {}（逐事件时间线；结论在尾部）".format(LOG_PATH))
    log("实验期间请勿操作键鼠；Ctrl+C 中断也会走退出兜底（ima 保可用）。")
    log("=" * 60)

    daemon_pre = is_daemon_running()
    we_own_daemon = not daemon_pre
    if not daemon_pre:
        log("cua-driver daemon 未运行，拉起（CUA_DRIVER_RS_PERMISSIONS_GATE=0，"
            "复用 ima_incremental_update.ensure_daemon）...")
        if not upd.ensure_daemon():
            log("[FATAL] daemon 启动失败，实验中止")
            return 1
        log("[OK] daemon 已由本脚本拉起（结束时将收尾退出）")
    else:
        log("cua-driver daemon 已在运行（复用，结束时不动它）")

    try:
        # ---- Step 1: 环境 ----
        log("---- Step 1: 环境（launch_ima + navigate_to_kb）----")
        if not upd.launch_ima():
            log("[FATAL] launch_ima 失败")
            return 1
        upd._NAV_RESTARTS_THIS_RUN = 0  # 对齐 upd.main() 每 run 重置
        if not upd.navigate_to_kb(args.kb):
            log("[FATAL] 导航到 '{}' 失败".format(args.kb))
            return 1
        leftover = axe.close_all_article_tabs()
        if leftover:
            log("清理走库前残留文章标签页 {} 个".format(leftover))
        record_baseline(args.kb)

        try:
            db_titles = axe._load_db_titles_norm()  # 只读 SELECT
        except Exception as e:
            log("[FATAL] DB 标题加载失败（{}）：实验需要已有文章记录的 ima_articles.db".format(e))
            return 1
        dead_titles = load_dead_titles()  # 只读
        log("预检: DB 已知标题 {} 个 / dead 标记 {} 个（只读；本实验零写库）".format(
            len(db_titles), len(dead_titles)))

        # ---- Step 2+3+5: 逐周期诱发 + 梯级 ----
        results = []
        for cycle in range(1, args.cycles + 1):
            r = run_cycle(cycle, args, db_titles, dead_titles)
            if r is None:
                log("[!] 周期 {} 无法继续，提前收束（已完成 {} 个周期）".format(
                    cycle, len(results)))
                break
            results.append(r)

        # ---- Step 6: 结论（写入 wedge_lab.log 尾部）----
        conclude(results)
        return 0
    finally:
        try:
            if not is_daemon_running():
                log("退出兜底前发现 daemon 不在运行，临时拉起以执行恢复...")
                if upd.ensure_daemon():
                    we_own_daemon = True
            ensure_ima_usable(args.kb)
        except Exception as e:
            log("[!] 退出兜底异常: {}".format(e))
        finally:
            if we_own_daemon and is_daemon_running():
                shutdown_daemon()
            log("wedge_lab 结束。完整时间线与结论见 {}".format(LOG_PATH))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n[!] 用户中断（Ctrl+C）——退出兜底已在 main 的 finally 中执行；"
              "时间线见 wedge_lab.log", flush=True)
        sys.exit(130)
