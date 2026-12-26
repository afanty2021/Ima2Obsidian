#!/usr/bin/env python3
"""
IMA 增量更新脚本 — 每日自动提取新增文章并保存到 Obsidian

支持多个知识库批量处理，自动跳过已存在文章。
提取完成后自动调用 Obsidian 保存器。

使用:
  python3 ima_incremental_update.py                    # 更新所有知识库
  python3 ima_incremental_update.py --kb AI Python     # 只更新指定知识库
  python3 ima_incremental_update.py --dry-run          # 预览模式
  python3 ima_incremental_update.py --no-save          # 只提取，不保存到 Obsidian
  python3 ima_incremental_update.py --scheduled        # launchd 定时入口：
                                                       #   17 点后的触发先做前置判断
                                                       #   （无残留且当天已全成功则跳过）
"""

import argparse
import contextlib
import fcntl
import io
import json
import os
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# 导入公共模块
import ima_common
from ima_common import (
    CUA_DRIVER, IMA_APP_NAME, is_daemon_running, DAEMON_PROC_PATTERN,
    cua_call, cua_click, cua_element_action, cua_bring_to_front,
    element_token_for, remember_window_elements,
    ensure_ima_appnap_disabled,
    save_snapshot_and_report_drift,
    get_ima_main_window, ensure_appnap_disabled,
    get_save_wall_cooldown_remaining, RESULT_PREFIX,
    screen_lock_status,
)

# 提取器子进程总预算（秒）：到点强杀（threading.Timer），防止病态场景拖穿夜窗
EXTRACTOR_BUDGET_SECONDS = 3600

# IDB 快速路径的缓存新鲜度：导航触发 IMA 重拉列表并重写 IndexedDB blob（blob 文件名
# 是递增序号而非内容哈希，mtime 即「本轮是否刷新」的可靠信号），只采用「本进程启动
# 以来重写过」的 blob。锚点取进程启动而非导航时刻：IMA 被本进程拉起时会自动刷新
# 上次停留的库，那次刷新发生在该库的导航之前，同样是有效的新鲜数据。
#   - IDB_SETTLE_SECONDS：首读预算（导航返回时 blob 通常已落盘，零等待）；
#   - 未刷新 → 主动再点一次侧边栏导航（ensure_ima_ready 在 IMA 本就停在该库页面时
#     不导航；实测再点一次会触发重拉），重读预算 IDB_REFRESH_TIMEOUT；
#   - 仍不刷新（写入慢 / IMA 行为变更）→ 不采用缓存，回落 AX。
# 未刷新的缓存可能缺最新条目（真实发生过：12-03 导航失败的库 blob 停在 12-01），
# 宁多花一次导航也不能静默漏提。
IDB_SETTLE_SECONDS = 2.0
IDB_REFRESH_TIMEOUT = 10.0
RUN_STARTED_AT = time.time()
# run 级滚动能力熔断：AX 以 abort_reason="scroll_capability" 中止（screenshot_
# context_missing 同签名连败且重启自愈无效——授权/驱动级缺失对所有库同等成立）
# 后置位，本轮其余库直接跳过 AX 子进程，不再每库烧约 2 分钟自愈风暴。进程级
# 状态：下轮 / 17:10 门控自然复位，滚动能力恢复即回到正常路径。
_AX_SCROLL_CAPABILITY_DEAD = False

# 整轮增量更新的保存预算（跨知识库共享）：风控按账号计，一轮 5 库各开 N 页与
# 单库开 5N 页等价。2026-09-27 积压日单库连开 ~13 页即触墙，正常日全轮 ~5-15 页
# 无碍。原取 12 与 saver 侧 MAX_SAVE_PER_RUN 同步；2026-12-11 用户拍板双双调 36
# （12-10 生产实证当日新增 44 > 消化 24、垫底库连槽轮不到）；用尽后剩余库本轮
# 跳过保存（提取照常），下一时槽/次日自动续消化。
SAVE_BUDGET_PER_UPDATE = 36

# ==================== 配置 ====================

# 要监控的知识库列表
KNOWLEDGE_BASES = [
    "AI",
    "Invest",
    "英语教与学",
    "Andrew",
    "皮皮鲁的知识库",
]

LOG_FILE = Path(__file__).parent / "incremental_update.log"
LOCK_FILE = Path(__file__).parent / "incremental_update.lock"
LOG_MAX_BYTES = 2 * 1024 * 1024  # 日志文件最大 2MB
# 最近一次真实运行的结果落盘（17:10 兜底槽前置判断用；dry-run 不写）。
# 用状态文件而非解析日志：日志会轮转，且手动 dry-run 的汇总行会污染解析口径。
RUN_STATE_FILE = Path(__file__).parent / "last_incremental_run.json"

WAIT_BETWEEN_KB = 5.0  # 知识库之间等待时间


# ==================== 日志 ====================

def rotate_log_if_needed():
    """日志文件超过阈值时轮转，保留旧日志为 .1 后缀"""
    try:
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > LOG_MAX_BYTES:
            backup = LOG_FILE.with_suffix(".log.1")
            if backup.exists():
                backup.unlink()
            LOG_FILE.rename(backup)
    except OSError:
        pass


def log(message: str, print_too: bool = True):
    """写入日志文件"""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    log_line = f"[{timestamp}] {message}"
    # 只在交互模式（TTY）下输出到 stdout，避免与 launchd 重定向重复
    if print_too and sys.stdout.isatty():
        print(log_line)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(log_line + "\n")


# ==================== cua-driver ====================

# 纯树读窗参数：项目从不消费截图（提取/导航只解析 tree_markdown 与 elements，
# saver 本就显式关闭）；0.31 起截图走屏幕录制 TCC——换 App 身份会失效，
# 纯树模式把依赖收窄到辅助功能一项（2026-10-01 迁移实测可用）
TREE_ONLY = {"include_screenshot": False}


def start_daemon() -> bool:
    """启动 cua-driver daemon"""
    log("启动 cua-driver daemon...")
    try:
        # 0.31 起 serve 默认有 TCC 权限门（缺授权会开系统设置等用户点击，
        # 无人值守会永久挂起）。旁路启动门：辅助功能（硬依赖）仍按调用级
        # 校验，缺失时报错走正常告警链；屏幕录制本项目不需要（纯树模式）
        env = dict(os.environ)
        env.setdefault("CUA_DRIVER_RS_PERMISSIONS_GATE", "0")
        subprocess.Popen(
            [CUA_DRIVER, "serve"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=env,
        )
        # 等待 daemon 启动：进程存在后，再做一次握手确认 IPC socket 就绪
        for i in range(10):
            time.sleep(1)
            if is_daemon_running():
                try:
                    ima_common.run_cua(["list_windows"], timeout=10)
                    log("✅ cua-driver daemon 已就绪")
                    return True
                except RuntimeError:
                    log(f"  daemon 进程已存在，等待 IPC socket 就绪...")
                    continue
        log("⚠️  cua-driver daemon 启动超时")
        return False
    except Exception as e:
        log(f"❌ 启动 cua-driver daemon 失败: {e}")
        return False


# 本轮运行是否由本进程亲手拉起 cua-driver daemon。cua-driver 不常驻内存
# （2026-12-26 用户确认，launchd 自启已禁用），交互式（TTY）收尾虽然不强退
# GUI 应用，但 daemon 不是用户在用的应用——本轮亲手拉起的仍要收掉，
# 否则手动 `python3 ima_incremental_update.py --kb X` 跑完就留一个没人收的
# daemon。复用用户自己起的 daemon 时为 False，不动它。
_DAEMON_OWNED_BY_THIS_RUN = False


def ensure_daemon() -> bool:
    """确保 cua-driver daemon 正在运行"""
    global _DAEMON_OWNED_BY_THIS_RUN
    if is_daemon_running():
        return True
    _DAEMON_OWNED_BY_THIS_RUN = start_daemon()
    return _DAEMON_OWNED_BY_THIS_RUN


def is_ima_running() -> bool:
    """检查 IMA 是否正在运行"""
    try:
        result = subprocess.run(
            ["pgrep", "-x", "ima.copilot"],
            capture_output=True, text=True, timeout=5
        )
        return result.returncode == 0
    except Exception:
        return False


def launch_ima():
    """启动 IMA 应用"""
    log("启动 IMA 应用...")
    # 先写 NSAppSleepDisabled 再 open：新进程自带标志（后台 AX 不被系统回收，
    # 防提取中途 AX 脱落成仅菜单栏）。已设置时函数内 no-op 无日志。
    ensure_ima_appnap_disabled(quiet_restart_hint=True)
    subprocess.run(
        ["open", "-a", "ima.copilot"],
        capture_output=True, timeout=10
    )
    # 等待应用启动
    for i in range(30):  # 最多等待 30 秒
        time.sleep(1)
        if is_ima_running():
            log("✅ IMA 已启动")
            wait_for_ax_ready()  # 硬等待窗口 AX 树渲染就绪再导航
            return True
    log("⚠️  IMA 启动超时")
    return False


def restart_ima():
    """重启 IMA 重置窗口位置（窗口 off-screen 时调用）。

    Electron 窗口偶发被移到屏幕外（is_on_screen=False），cua-driver 读不到窗口 AX 内容
    致导航全失败。osascript/pyobjc/cua-driver drag 均无法程序化移回（标题栏屏幕外
    drag 拖不到、AXUIElementCreateApplication 看不到 Electron 窗口），重启 IMA 可重置
    到屏幕内（实测 IMA 不记异常位置 y<0，重启后 y≥0）。"""
    log("  重启 IMA 重置窗口位置...")
    subprocess.run(["osascript", "-e", 'tell application "ima.copilot" to quit'],
                   capture_output=True, timeout=5)
    time.sleep(4)
    return launch_ima()


# nav 级 restart_ima 兜底的 run 级预算（fix/saver-restart-ima-fallback code review #3
# 原为「单次 run 最多 1 次」布尔标志；2026-10-02 放宽为计数 + 总量封顶）。
# 背景：10/2 21:11 轮（全机重启后 33 分钟）主窗原位 AX 死亡一轮三现，Invest 用掉
# run 级唯一预算后 Andrew/皮皮鲁 结构性失救——「restart 救得了先 wedge 的库、救不了
# 后面的」纯队列顺序伪象。改为每 KB 最多 1 次兜底 restart（递归 allow_restart=False
# 已天然保证单条导航链不重复走兜底）+ 每 run 总量 MAX_NAV_RESTARTS_PER_RUN 封顶——
# 多库连坏时依然有界（每次 restart ≈ 30s + 5 attempts ≈ 64s，3 次封顶 ≈ 5 分钟），
# 耗尽后该库 return False 留待下轮 launchd 重扫。屏外 y<-50 前置复位（本函数开头）
# 同走本计数、同受封顶（10/2 评审 Important：原实现漏计，单链最多 1 次未计 +
# 1 次已计）。提取器侧 _heal_wedge 有独立 5 次/库预算，不占本计数。
# main() 入口 reset 保证每次运行独立。
MAX_NAV_RESTARTS_PER_RUN = 3
_NAV_RESTARTS_THIS_RUN = 0


def wait_for_ax_ready(min_elements: int = 5, timeout: int = 12) -> bool:
    """
    硬等待 IMA 窗口 AX 树就绪（AXStaticText 元素数超过阈值）

    在启动 IMA 后调用，持续轮询主窗口 AX 树，
    直到 AXStaticText 数量 >= min_elements 或超时。
    阈值口径与 navigate_to_kb 的完整性判断一致（AXStaticText >= 5）。

    timeout 默认 12s：2026-08-27 起生产日志显示该等待每天烧满旧预算 30s 超时降级，
    而降级路径（导航→提取）随后全部正常——说明"达标才继续"在本环境从不达成，
    等更久只是白等。预算从 30 压到 12 只省等，不改变任何后续行为。

    返回: True 表示就绪，False 表示超时（调用方应降级为原行为，不阻断）
    """
    import re

    deadline = time.time() + timeout
    log(f"等待 IMA 窗口 AX 树就绪（阈值 {min_elements} 个元素，超时 {timeout}秒）...")

    while time.time() < deadline:
        window = get_ima_main_window()
        if not window:
            time.sleep(1)
            continue
        # 窗口不在当前 Space 时 AX 读不到内容（只有菜单栏，0 个 AXStaticText），
        # osascript activate 无法跨 Space 拉窗口，须用 bring_to_front 切回当前 Space。
        if not window.get("is_on_screen", True):
            log("  ⚠️  窗口不在屏幕 (is_on_screen=False)，bring_to_front 拉到当前 Space...")
            if not cua_bring_to_front(window["pid"], window["window_id"]):
                log("  bring_to_front 失败")
            time.sleep(2)
        try:
            state_result = cua_call(
                "get_window_state",
                {"pid": window["pid"], "window_id": window["window_id"], **TREE_ONLY},
                timeout=10,  # 单次探测限时，避免一次阻塞吃满整个等待预算
            )
            state = json.loads(state_result)
            # 读即注册：维持全项目「每次读窗后 token 映射换代」不变量（评审 #4）
            remember_window_elements(window["pid"], window["window_id"], state)
            md = state.get("tree_markdown", "")
            count = len(re.findall(r'AXStaticText', md))
            if count >= min_elements:
                log(f"✅ AX 树就绪（{count} 个元素）")
                return True
        except Exception as e:
            log(f"  AX 树探测异常，重试中: {e}")
        time.sleep(1)

    log(f"⚠️  AX 树就绪等待超时（{timeout}秒内未达 {min_elements} 个元素），降级继续")
    return False


def get_ax_window_title() -> str:
    """
    用 cua-driver AX API 读取 IMA 主窗口标题

    Electron 应用（IMA）的窗口标题对 System Events 不可靠（冷启动后常读空），
    AX API 能稳定读到 AXWindow 标题。供导航判断使用。

    返回: 窗口标题字符串（如 "AI - ima.copilot"），失败返回 ""
    """
    import re
    try:
        window = get_ima_main_window()
        if not window:
            return ""
        state_result = cua_call(
            "get_window_state",
            {"pid": window["pid"], "window_id": window["window_id"], **TREE_ONLY},
            timeout=10,
        )
        state = json.loads(state_result)
        # 读即注册：get_ax_window_title 在导航判断里高频调用，漏注册会让
        # 其后任何点击拿到换代前的 token（max 评审 #4）
        remember_window_elements(window["pid"], window["window_id"], state)
        md = state.get("tree_markdown", "")
        m = re.search(r'AXWindow "([^"]*)"', md)
        return m.group(1) if m else ""
    except Exception:
        return ""


def is_on_kb_list(kb_name: str) -> bool:
    """
    可靠判断当前是否在目标知识库的【文章列表页】（而非文章详情页）。

    旧判断 `kb_name in title` 对短名（如 "AI"）假阳性：文章详情页标题常含 "AI"
    （如"让 AI 每次都…"），会被误判为已在 AI 知识库。新判断要求标题含 KB 名
    **且** 当前是列表页（parse_articles_from_tree 能解析出文章卡片；详情页为 0）。
    """
    title = get_ax_window_title()
    if not title or kb_name not in title:
        return False
    window = get_ima_main_window()
    if not window:
        return False
    try:
        from ima_ax_extractor import get_window_state, parse_articles_from_tree
        state = get_window_state(window["pid"], window["window_id"])
        cards = parse_articles_from_tree(state, kb_name) if state else []
        return len(cards) > 0
    except Exception:
        return False


def wake_screen():
    """轻量唤醒屏幕（应对显示器休眠）

    与 ima_common.wake_display 职责相近，但不要合并。caffeinate 会阻塞到
    -t 到点才退出，这里的 timeout 与 -t 同为 5 秒，所以第一段实际总是
    TimeoutExpired 被 except 吞掉，其后的发键（左方向键）从未执行；改用
    wake_display（超时 +5 秒、正常返回）会让那段休眠的发键复活，交互式
    运行时会往用户正在用的前台应用发键。
    """
    try:
        subprocess.run(
            ["caffeinate", "-u", "-t", "5"],
            capture_output=True, timeout=5
        )
        time.sleep(1)
        subprocess.run(
            ["osascript", "-e", 'tell application "System Events" to key code 123'],
            capture_output=True, timeout=5
        )
        time.sleep(1)
    except Exception:
        pass


def activate_ima():
    """激活 IMA 应用，如果未运行则启动"""
    if not is_ima_running():
        launch_ima()

    wake_screen()

    # app activate + AX set frontmost 双管齐下：launchd 后台 osascript 'activate' 对
    # Electron app(ima.copilot) 间歇失效（AX 树仅菜单栏/0 元素），追加 AX 底层设前台。
    # 5s 超时必须吞（2026-09-16 error log 两条 traceback 即此处炸整轮）；激活
    # 失败由调用方 AX 探测兜底，不致命
    for _osa_cmd in (
        'tell application "ima.copilot" to activate',
        'tell application "System Events" to tell process "ima.copilot" to set frontmost to true',
    ):
        try:
            subprocess.run(["osascript", "-e", _osa_cmd],
                           capture_output=True, timeout=5)
        except subprocess.TimeoutExpired:
            log("  ⚠️ osascript activate 超时（降级继续）")
    time.sleep(2)


def navigate_to_kb(kb_name: str, max_attempts: int = 5, allow_restart: bool = True) -> bool:
    """
    通过 cua-driver 自动导航到指定知识库

    在侧边栏找到知识库名称并点击切换，支持多次尝试和滚动查找。
    使用 scroll 工具定向滚动侧边栏区域。

    Args:
        kb_name: 目标知识库名称
        max_attempts: 导航尝试次数（循环次数，与 restart 守卫解耦）
        allow_restart: 是否允许所有 attempts 失败后强制 restart_ima 兜底。
            递归调用传 False 防无限递归（替代旧版 max_attempts=1 守卫，解决
            max_attempts 参数双重含义问题——code review #5）。

    返回: True 表示成功导航
    """
    # 声明 global 才能在函数内读写模块级 nav restart 预算计数（原 code review #3）
    global _NAV_RESTARTS_THIS_RUN

    import re

    # 修复 #2：记录最后一次 AX 探测的 AXStaticText 数，用于兜底区分根因
    # - 窗口未渲染（launchd GUI session 隔离）：AXStaticText < 5（仅菜单栏）→ restart 有效
    # - 窗口正常渲染但找不到 KB：AXStaticText ≥ 5（完整 IMA UI）→ restart 无效，跳过
    last_ax_text_count = 0

    window = get_ima_main_window()
    if not window:
        log("❌ 未找到 IMA 窗口，无法导航")
        return False

    # 窗口不在屏幕的两种情况分别处理（bring_to_front 对 is_on_screen=False 有效，但对 y<0 屏外无效）：
    # - is_on_screen=False（窗口在别的 Space/隐藏）：bring_to_front 用 NSRunningApplication.activate
    #   切 Space 拉前台，保持页面状态（实测 AXStaticText 0→92）。
    # - y<-50（窗口被移到屏外，同 Space）：bring_to_front 只 activate 不移动窗口位置，须 restart_ima
    #   quit+relaunch 重置 y≥0（osascript/drag 无法程序化移回 Electron 窗口，见 restart_ima docstring）。
    # 两步顺序执行（非 if/elif 互斥）：is_on_screen=False 且 y<-50 的组合情况，须先 bring_to_front
    # 切回 Space、再复查 y 走 restart_ima——否则若用 elif，y<-50 在 is_on_screen=False 时永远得不到复位。
    if not window.get("is_on_screen", True):
        log(f"⚠️  IMA 窗口不在屏幕 (is_on_screen=False)，bring_to_front 拉到前台...")
        if cua_bring_to_front(window["pid"], window["window_id"]):
            time.sleep(2)
            window = get_ima_main_window()
            if not window:
                log("❌ bring_to_front 后仍未找到 IMA 窗口")
                return False
        else:
            log("⚠️  bring_to_front 失败，继续尝试原窗口")

    # 复查最新窗口的 y（bring_to_front 切回 Space 可能暴露离屏 y），独立 if 非 elif，
    # 覆盖 is_on_screen=False 且 y<-50 的组合情况。restart_ima 包 try 对齐 bring_to_front 的 fail-soft。
    if window and window.get("bounds", {}).get("y", 0) < -50:
        if _NAV_RESTARTS_THIS_RUN >= MAX_NAV_RESTARTS_PER_RUN:
            # 屏外复位同走 nav restart 预算（10/2 评审 Important：原实现漏计，
            # 单链最多 1 次未计 + 1 次已计；AX 死亡与屏外几何常并发）——预算
            # 耗尽时不再 restart，继续用原窗口（后续 AX 探测自会失败并走失败链）
            log(f"⚠️  IMA 窗口在屏幕外 (bounds.y={window.get('bounds', {}).get('y')}) "
                f"但本 run restart 预算已耗尽（{MAX_NAV_RESTARTS_PER_RUN}），继续尝试原窗口")
        else:
            _NAV_RESTARTS_THIS_RUN += 1
            log(f"⚠️  IMA 窗口在屏幕外 (bounds.y={window.get('bounds', {}).get('y')})，"
                f"restart_ima 重置窗口位置（本 run 第 {_NAV_RESTARTS_THIS_RUN}/"
                f"{MAX_NAV_RESTARTS_PER_RUN} 次）...")
            try:
                restart_ima()
            except Exception as e:
                log(f"⚠️  restart_ima 失败: {e}，继续尝试原窗口")
        window = get_ima_main_window()
        if not window:
            log("❌ restart_ima 后仍未找到 IMA 窗口")
            return False

    pid = window["pid"]
    window_id = window["window_id"]

    # 先找到侧边栏滚动区域（AXScrollArea），用于定向滚动
    sidebar_elem = None

    for attempt in range(1, max_attempts + 1):
        log(f"导航尝试 {attempt}/{max_attempts}...")

        # 激活窗口确保 AX Tree 完整（activate + AX set frontmost，应对 launchd 后台 activate 间歇失效）。
        # osascript 5s 超时必须吞（2026-09-16 error log 两条 traceback 即此处炸整轮；
        # IMA 忙时 activate 会挂满预算）——激活失败由后续 AX 探测兜底，不致命
        for _osa_cmd in (
            'tell application "ima.copilot" to activate',
            'tell application "System Events" to tell process "ima.copilot" to set frontmost to true',
        ):
            try:
                subprocess.run(["osascript", "-e", _osa_cmd],
                               capture_output=True, timeout=5)
            except subprocess.TimeoutExpired:
                log("  ⚠️ osascript activate 超时（降级继续）")
        time.sleep(2)

        # 获取窗口状态（读取即登记该快照的元素 token，供后续点击换 0.31 路径）
        state = json.loads(cua_call("get_window_state",
                                    {"pid": pid, "window_id": window_id, **TREE_ONLY}))
        remember_window_elements(pid, window_id, state)
        md = state.get("tree_markdown", "")

        # 验证 AX Tree 是否包含窗口内容（未激活时只有菜单栏）
        static_text_count = len(re.findall(r'AXStaticText', md))
        last_ax_text_count = static_text_count  # 修复 #2：记录首次探测值
        if static_text_count < 5:
            log(f"  ⚠️  AX Tree 不完整（仅 {static_text_count} 个元素），窗口可能未激活或不在当前 Space...")
            # 重新检查窗口可见性——入口检查后窗口可能脱离当前 Space（Electron 启动中
            # 窗口状态变化 / launchd 后台 activate 间歇失效），osascript activate 无法跨
            # Space 拉窗口，须用 bring_to_front（NSRunningApplication.activate）切回。
            fresh_window = get_ima_main_window()
            if fresh_window and not fresh_window.get("is_on_screen", True):
                log(f"  ⚠️  窗口不在屏幕 (is_on_screen=False)，bring_to_front 拉到当前 Space...")
                if not cua_bring_to_front(fresh_window["pid"], fresh_window["window_id"]):
                    log("  ⚠️  bring_to_front 失败")
                time.sleep(2)
            time.sleep(3)
            # 再次获取
            state = json.loads(cua_call("get_window_state",
                                        {"pid": pid, "window_id": window_id, **TREE_ONLY}))
            remember_window_elements(pid, window_id, state)
            md = state.get("tree_markdown", "")
            static_text_count = len(re.findall(r'AXStaticText', md))
            last_ax_text_count = static_text_count  # 修复 #2：二次重试也更新（最后一次探测为准）
            if static_text_count < 5:
                log(f"  ⚠️  AX Tree 仍不完整（{static_text_count} 个元素），跳过本次尝试")
                continue

        # 首次尝试时定位侧边栏滚动区域
        if sidebar_elem is None:
            for line in md.split("\n"):
                m = re.search(r'\[(\d+)\] AXScrollArea', line)
                if m:
                    sidebar_elem = int(m.group(1))
                    break

        # 对话页适配：重启 IMA 后可能在默认对话页（侧边栏"问问ima"/"我的copilot"特征，
        # 无 KB 列表），点击顶部导航"知识库"按钮(AXButton 含"知识库")到 KB 列表页，再找目标 KB。
        if '问问ima' in md or '我的copilot' in md:
            nav_btn = None
            for nav_line in md.split("\n"):
                if 'AXButton' in nav_line and '知识库' in nav_line:
                    m_nav = re.search(r'\[(\d+)\]', nav_line)
                    if m_nav:
                        nav_btn = int(m_nav.group(1))
                        break
            if nav_btn is not None:
                log(f"  检测到对话页，点击'知识库'导航按钮 (element {nav_btn}) 到列表页...")
                try:
                    cua_click(pid, window_id, nav_btn)
                except Exception as e:
                    # 点击路径的 TimeoutExpired/RuntimeError 都不得炸整轮：
                    # 降级继续（下面的重读+注册仍执行），本尝试失败留给下一轮
                    log(f"  ⚠️ 导航按钮点击失败（降级，留待下轮重试）: {e}")
                time.sleep(3)
                # 重读后必须立即刷新 token 注册表：0.31 语义下新快照取代旧快照、
                # 旧 token 全部退役——漏注册会让随后的 KB 入口点击拿 stale token
                # 被拒、回退 element_index 又被 0.31 硬拒（invalid_arguments），
                # RuntimeError 直接炸掉整轮无人值守运行（重启 IMA 后落在对话页
                # 是自愈链的常态入口，评审 Critical #1）
                state = json.loads(cua_call("get_window_state",
                                            {"pid": pid, "window_id": window_id,
                                             **TREE_ONLY}))
                remember_window_elements(pid, window_id, state)
                md = state.get("tree_markdown", "")
                # 修复 #2：对话页导航后重新探测也更新 last_ax_text_count（覆盖此分支的最后探测）
                last_ax_text_count = len(re.findall(r'AXStaticText', md))

        # 在全文查找知识库名称的 element_index
        # 匹配多种 AX 类型：AXStaticText, AXButton, AXLink 等
        elem_idx = None
        # 第一遍：完全匹配（优先匹配侧边栏知识库入口，避免误点含关键词的文章卡片）
        for line in md.split("\n"):
            m = re.search(
                r'\[(\d+)\] (?:AXStaticText|AXButton|AXLink|AXRow) = "' + re.escape(kb_name) + r'"',
                line
            )
            if m:
                elem_idx = int(m.group(1))
                break
        # 第二遍：包含匹配（仅当完全匹配未命中，知识库名可能带前缀/后缀）
        # 短名（如 "AI"）的包含匹配易误命中文章标题/链接（如"人人会AI-智能体"），
        # 故只接受短文本（KB 入口名通常 ≤ KB名+8 字符），跳过长文章标题。
        if elem_idx is None:
            for line in md.split("\n"):
                m = re.search(
                    r'\[(\d+)\] (?:AXStaticText|AXButton|AXLink|AXRow) = "(.*' + re.escape(kb_name) + r'.*)"',
                    line
                )
                if m:
                    text_val = m.group(2)
                    if len(text_val) <= len(kb_name) + 8:
                        elem_idx = int(m.group(1))
                        break

        if elem_idx is not None:
            log(f"  找到知识库 '{kb_name}' (element {elem_idx})，点击...")
            clicked_ok = False
            try:
                cua_click(pid, window_id, elem_idx)
                clicked_ok = True
            except Exception as e:
                # 同导航按钮：点击失败（含 TimeoutExpired）降级为本尝试失败，
                # 交给 attempt 循环重读重试，绝不炸整轮无人值守运行
                log(f"  ⚠️ KB 入口点击失败（降级，留待下轮重试）: {e}")
            if clicked_ok:
                title = ""
                for wait in range(8):
                    time.sleep(2.5)
                    title = get_ax_window_title()
                    if is_on_kb_list(kb_name):
                        log(f"  ✅ 已导航到 {kb_name} 知识库（列表页验证通过）")
                        time.sleep(2)
                        return True
                    if wait < 7:
                        log(f"    等待页面加载... ({(wait+1)*2.5}秒) 标题: '{title}'")

                log(f"  ⚠️  点击后未到达 {kb_name} 列表页，标题: '{title}'")
        else:
            log(f"  ⚠️  在侧边栏未找到知识库 '{kb_name}'")
            log(f"  尝试滚动侧边栏...")
            try:
                # 使用 scroll 工具定向滚动侧边栏（参数形状与提取器 scroll_down 一致）；
                # 有侧边栏元素时走双模（token 优先 0.31+ / index 回退 ≤0.8）
                scroll_extra = {"direction": "down", "amount": 3}
                if sidebar_elem is not None:
                    cua_element_action(
                        "scroll", pid, window_id,
                        element_index=sidebar_elem,
                        element_token=element_token_for(pid, window_id, sidebar_elem),
                        extra=scroll_extra,
                    )
                else:
                    cua_call("scroll", {"pid": pid, "window_id": window_id, **scroll_extra})
                time.sleep(1.5)
            except Exception as e:
                log(f"    滚动失败: {e}")

    log(f"❌ 导航到 '{kb_name}' 失败（已尝试 {max_attempts} 次）")

    # 兜底：所有导航尝试失败——可能是 bring_to_front 在 launchd 后台跑时未生效
    # （NSRunningApplication.activate 不在用户 GUI session 中），窗口仍未渲染。
    # 强制 restart_ima（quit + relaunch 重置窗口 + 强制渲染），再递归一次重试。
    #
    # PR review 4 项修复 + 2026-10-02 预算放宽：
    # - #1: restart_ima 单独 try/except，递归调用移到 try 外——避免递归内 run_cua/
    #       json.loads 抛异常被误归因为「restart_ima 兜底失败」
    # - #2: 兜底条件精确化——只在窗口未渲染（last_ax_text_count < min_elements）时才
    #       restart，避免无差别 quit。窗口正常渲染时 quit 无效（KB 名错/UI 改版/cua-driver bug）
    #       且交互运行时会丢失用户未保存的 IMA 状态。
    # - #3: 预算原为单次 run 内最多 restart 一次（布尔标志）；2026-10-02 起放宽为
    #       每 KB 最多 1 次（递归 allow_restart=False 天然保证）+ run 总量
    #       MAX_NAV_RESTARTS_PER_RUN 封顶——单 run 多库 AX 死亡不再结构性失救后位库
    # - #4: 检查 restart_ima() 返回值——launch 失败（30s 内未启动）直接 return False，
    #       不再递归（避免无意义等待）
    # - #5: 用 allow_restart 参数（递归传 False）替代 max_attempts>1 守卫——
    #       解耦「循环次数」与「是否允许兜底」双重含义
    min_elements = 5  # 与 attempts 完整性判断一致（navigate 内 static_text_count < min_elements 判断）
    if (allow_restart and _NAV_RESTARTS_THIS_RUN < MAX_NAV_RESTARTS_PER_RUN
            and last_ax_text_count < min_elements):
        _NAV_RESTARTS_THIS_RUN += 1
        log(f"⚠️  {max_attempts} 次导航尝试都失败，最后一次 AX 探测仅 {last_ax_text_count} 个元素"
            f"（窗口未渲染，疑似 launchd GUI session 隔离），强制 restart_ima 自愈"
            f"（本 run 第 {_NAV_RESTARTS_THIS_RUN}/{MAX_NAV_RESTARTS_PER_RUN} 次）...")
        try:
            restart_ok = restart_ima()  # 内部已调 launch_ima（含 wait_for_ax_ready 等渲染就绪）
        except Exception as e:
            log(f"⚠️  restart_ima 异常: {e}")
            return False
        # 修复 #4：restart_ima 后 IMA 未启动则放弃递归
        if not restart_ok:
            log("⚠️  restart_ima 后 IMA 未在 30s 内启动，放弃重试")
            return False
        # 修复 #1：递归在 try 外——递归内异常不会再被误归因为 restart 失败
        return navigate_to_kb(kb_name, max_attempts=max_attempts, allow_restart=False)

    if allow_restart:
        # 修复 #2：窗口渲染正常但导航失败——restart 无效（KB 名错/UI 改版/cua-driver bug）
        # 交互运行时 quit 会丢失用户未保存状态，故不重启；launchd 后台跑也不必（无人值守时无状态可丢）
        if last_ax_text_count >= min_elements:
            log(f"❌ {max_attempts} 次导航尝试都失败，但窗口渲染正常（{last_ax_text_count} 个元素 ≥ {min_elements}）"
                f"——restart 无效，跳过（疑似 KB 名错或 IMA UI 改版）")
        elif _NAV_RESTARTS_THIS_RUN >= MAX_NAV_RESTARTS_PER_RUN:
            # 预算耗尽的未渲染失败单独明示（10/2 前此态静默跳库，运维难辨根因）
            log(f"❌ {max_attempts} 次导航尝试都失败且窗口未渲染（{last_ax_text_count} 个元素），"
                f"但本 run restart 预算已耗尽（{MAX_NAV_RESTARTS_PER_RUN} 次），跳过该库留待下轮")

    return False


def ensure_ima_ready(kb_name: str, timeout: int = 60) -> bool:
    """
    确保 IMA 已就绪并位于目标知识库

    完全自动化：先检查，再尝试自动导航，失败则跳过

    返回: True 表示就绪，False 表示失败
    """
    log(f"确保 IMA 位于 {kb_name} 知识库...")

    # 先检查是否已经在目标知识库的【列表页】（is_on_kb_list 避免"AI"等短名假阳性）
    if is_on_kb_list(kb_name):
        log(f"✅ 已在 {kb_name} 知识库列表页")
        return True

    # 尝试自动导航
    activate_ima()
    time.sleep(2)  # 增加等待时间，确保窗口完全激活

    if navigate_to_kb(kb_name):
        return True

    # 自动导航失败，直接跳过（不等待手动操作）
    log(f"⚠️  自动导航失败，跳过 {kb_name} 知识库")
    return False


# ==================== Obsidian 保存器 ====================

def is_obsidian_running() -> bool:
    """检查 Obsidian 是否正在运行"""
    try:
        result = subprocess.run(
            ["pgrep", "-x", "Obsidian"],
            capture_output=True, text=True, timeout=5
        )
        return result.returncode == 0
    except Exception:
        return False


def launch_obsidian(timeout: int = 30) -> bool:
    """
    启动 Obsidian 并等待 Vault 加载（与 launch_ima 同构）

    Obsidian 未运行时 Web Clipper 扩展无法连接 Vault，所有文章保存必然失败。
    启动后额外等待 5 秒，给 Vault 自动加载留时间，Web Clipper 才能连上。

    返回: True 表示就绪，False 表示启动超时
    """
    log("启动 Obsidian 应用...")
    ensure_appnap_disabled(quiet_restart_hint=True)  # 写入 defaults，紧接着 open 的新进程自动带标志
    subprocess.run(
        ["open", "-a", "Obsidian"],
        capture_output=True, timeout=10
    )
    for _ in range(timeout):
        time.sleep(1)
        if is_obsidian_running():
            log("✅ Obsidian 已启动，等待 Vault 加载...")
            time.sleep(5)  # 让 Vault 完成加载，Web Clipper 才能连上
            return True
    log("⚠️  Obsidian 启动超时")
    return False


def ensure_obsidian_ready() -> bool:
    """确保 Obsidian 已运行（未运行则自动启动），供保存器前置检查使用"""
    if is_obsidian_running():
        # review v4 #2：Obsidian 已运行也要确保 AppNap 禁用（否则首次部署
        # Obsidian 已在跑时 ensure 永不调用，8/2 故障复现）。
        # review PR#11 #2：日志由 ensure_appnap_disabled 内部处理（quiet_restart_hint 默认 False → 打印提示）
        ensure_appnap_disabled()
        return True
    return launch_obsidian()


def save_to_obsidian(
    kb_name: str = None,
    dry_run: bool = False,
    run_reclaim: bool = True,
    save_budget: int = None,

    human_in_loop: bool = False,) -> dict:
    """
    调用 Obsidian 保存器（行级实时透传 saver 输出，避免长时间无输出被误判"卡死"）

    save_budget：本轮剩余保存预算（跨知识库递减的页数上限），None 用历史行为
    （不传 --limit 上限，由 saver 自身 MAX_SAVE_PER_RUN 硬顶）；0 由调用方直接
    跳过、不会走到这里。

    返回统计信息: {saved, failed, deleted, started}
    """
    log(f"\n{'─'*40}")
    log(f"保存到 Obsidian...")

    # 保存前确保 Obsidian 已运行（没开则自动启动，与 IMA 同构），
    # 否则 Web Clipper 连不上 Vault，全部文章必然失败白跑
    if not dry_run:
        if not ensure_obsidian_ready():
            log("❌ Obsidian 无法启动，跳过本次保存")
            return {"saved": 0, "failed": 1, "deleted": 0, "started": False}

    cmd = [
        "python3",
        "-u",  # 禁用输出缓冲，配合下面的行级透传实时显示保存进度
        Path(__file__).parent / "ima_obsidian_saver.py",
        # 保存预算：跨库共享的每轮页数上限（--limit 传剩余预算；saver 侧另有
        # MAX_SAVE_PER_RUN 硬顶，--limit 只能收窄）。原 1000 上限等于无限制，
        # 9/27 积压日一口气连开 ~29 页触发微信滑块风控墙
        "--limit", str(save_budget if save_budget is not None else 1000),
        # 人在回路：滑块墙出现时等真人拖动（每篇 90s 窗口）；无人在场勿用
        *(["--human-in-loop"] if human_in_loop else []),
        # quick 模式的 ⌥⇧O 会被中文输入法(SCIM)拦截，⌥组合键永远到不了扩展；
        # clipper 模式(⌘⇧O+回车)不受输入法影响，2026-08-27 实测验证可落盘
        "--mode", "clipper",
    ]

    # 指定知识库：只保存该 KB 的文章，并存入对应文件夹（避免不同 KB 混入同一文件夹）
    if kb_name:
        cmd.extend(["--kb", kb_name, "--des", kb_name])

    if dry_run:
        cmd.append("--dry-run")
    if not run_reclaim:
        cmd.append("--skip-reclaim")

    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,  # 隔离父进程 tty，让 saver 判定非交互自动开始，否则卡在 input() 等 Enter
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=Path(__file__).parent,
        )
    except Exception as e:
        log(f"❌ 启动 Obsidian 保存器失败: {e}")
        return {"saved": 0, "failed": 1, "deleted": 0, "started": False}

    # 行级实时透传 saver stdout → 日志：替代 capture_output=True 的全量缓冲，
    # 让每篇文章的提取日期/触发 clipper/落盘轮询进度立即可见，
    # 避免 13 篇 × 30-40s 期间无输出被误判"卡死"
    captured_lines = []
    stderr_lines = []

    def _stream(stream, sink, log_too: bool):
        try:
            for line in iter(stream.readline, ""):
                if not line:
                    break
                line = line.rstrip("\n")
                sink.append(line)
                if log_too and line.strip():
                    log(f"  {line}", print_too=True)  # 实时显示 saver 进度到终端（launchd 下 isatty=False 自动只写日志，不会重复）
        finally:
            stream.close()

    stdout_t = threading.Thread(target=_stream, args=(proc.stdout, captured_lines, True), daemon=True)
    stderr_t = threading.Thread(target=_stream, args=(proc.stderr, stderr_lines, False), daemon=True)
    stdout_t.start()
    stderr_t.start()

    try:
        proc.wait(timeout=1800)  # 30 分钟超时（12-18 实测 ≥8 篇运行篇均中位 15.4s、最慢 22.4s/篇，36 篇外推 ~9-13 分钟余量充足；原 7200s 过长）
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        stdout_t.join(timeout=3)
        stderr_t.join(timeout=3)
        log(f"❌ Obsidian 保存超时（1800s），已终止 saver")
        return {"saved": 0, "failed": 1, "deleted": 0, "started": True}

    stdout_t.join(timeout=5)
    stderr_t.join(timeout=5)
    returncode = proc.returncode

    # 解析统计（saver 现按统计退出：全失败 exit1、部分失败 exit2，stdout 始终含统计行）
    def _parse_count(marker: str) -> int:
        for line in captured_lines:
            if marker in line:
                try:
                    return int(line.split(":")[-1].strip().split()[0])
                except (ValueError, IndexError):
                    return 0
        return 0

    saved_count = _parse_count("本次成功")
    failed_count = _parse_count("本次失败")
    deleted_count = _parse_count("本次已删除")  # 不与「累计已删除」行冲突（marker 含「本次」）

    if returncode != 0:
        log(f"❌ Obsidian 保存失败（退出码 {returncode}：成功 {saved_count}，失败 {failed_count}）")
        if stderr_lines:
            log(f"错误: {chr(10).join(stderr_lines)}")
    else:
        log(f"✅ 保存完成: {saved_count} 篇")
    return {"saved": saved_count, "failed": failed_count,
            "deleted": deleted_count, "started": True}


def count_unsaved_articles(kb_name: str = None):
    """统计未保存到 Obsidian 的微信文章数（含历史漏存，用于决定是否触发保存重试）

    kb_name=None 时不限知识库（17:10 兜底槽前置判断用全库口径）。
    与 saver 的 get_unsaved_articles 同口径排除终态文章（连续 empty_clip 失败
    达 SAVE_FAILURE_TERMINAL_AFTER 次已移出队列）——否则 17:10 门控会被它们
    永久判「有残留」→ 每个兜底槽都重跑、调度器永久非零退出（12-09 评审 I-3）。
    DB 读异常返回 None（区别于「确实为 0」）：前置判断的 skip 必须建立在
    确定的事实上，读不出来时按 fail-open 照跑；调用方不 skip 的可自行归零。
    """
    import sqlite3
    from contextlib import closing
    try:
        from ima_common import (DB_FILE, SAVE_FAILURE_TERMINAL_AFTER,
                                ensure_saver_failures_table)
        # closing 保证异常路径也关闭连接，避免 launchd 长跑累积 fd 泄漏
        with closing(sqlite3.connect(DB_FILE)) as conn:
            ensure_saver_failures_table(conn)
            c = conn.cursor()
            if kb_name:
                where_kb = "knowledge_base = ?"
                params = [kb_name]
            else:
                where_kb = "1=1"
                params = []
            c.execute(f"""
                SELECT COUNT(*) FROM articles
                WHERE {where_kb}
                  AND status = 'success'
                  AND url LIKE '%mp.weixin.qq.com%'
                  AND (obsidian_saved = 0 OR obsidian_saved IS NULL)
                  AND id NOT IN (SELECT article_id FROM saver_failures
                                 WHERE consecutive >= ?)
            """, params + [SAVE_FAILURE_TERMINAL_AFTER])
            return c.fetchone()[0]
    except Exception:
        return None


# ==================== 17:10 兜底槽前置判断 ====================
# 第二时槽的目的是兜 16:10 的失败（息屏卡死 / 保存失败 / AX 闪断）。16:10 全成功时
# 再空跑一轮无害但白占约 10 分钟无人值守机时——前置判断「有没有必要真跑」：
# 有待保存残留、今天还没真实跑过、或今天最近一次真实运行有知识库失败，才真跑；
# 否则跳过（退出 0）。拿不准一律照跑，最坏等于现状的一次幂等空跑。

def write_run_state(total_kb_failed: int, total_failed: int, full: bool) -> None:
    """真实运行结束时落盘结果，供下一次 --scheduled 触发的前置判断读取。

    full=本次是否为全库扫描（args.kb is None）：手动 --kb 限定的运行只扫了
    部分知识库，其「全成功」不构成跳过 17:10 的依据（2026-09-01 评审 Important #2）。
    dry-run 不写（预览不代表真实扫描结果，见调用处）。
    """
    try:
        now = datetime.now()
        RUN_STATE_FILE.write_text(json.dumps({
            "date": now.strftime("%Y-%m-%d"),
            "kb_failed": total_kb_failed,
            "save_failed": total_failed,
            "full": bool(full),
            "ts": now.isoformat(timespec="seconds"),
        }, ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        log(f"⚠️  运行状态文件写入失败（不影响本次运行）: {e}")


def read_last_run_state():
    try:
        return json.loads(RUN_STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def scheduled_gate_applies(now=None) -> bool:
    """前置判断只挂在 17 点后的 scheduled 触发上；16:10 主槽永远全量跑。

    兼容 launchd 错过日历点后补跑的场景：16:10 的火延迟到 17 点后触发时，
    「今天还没有真实运行」分支会让它照常全量跑。
    """
    now = now or datetime.now()
    return now.hour >= 17


def scheduled_gate_decision(now=None):
    """返回 (should_skip, reason)。"""
    now = now or datetime.now()
    residual = count_unsaved_articles()
    if residual is None:
        return False, "残留计数读取失败（DB 异常），保守照跑"
    if residual > 0:
        return False, "库内有 {} 篇待保存残留，需要重试保存".format(residual)
    state = read_last_run_state()
    if not state:
        return False, "无运行状态文件（首次部署或被清理），保守照跑"
    if state.get("date") != now.strftime("%Y-%m-%d"):
        return False, "今天还没有真实运行（最近一次是 {}），保守照跑".format(state.get("date"))
    if state.get("full") is not True:
        return False, "今天最近一次运行不是全库扫描（--kb 限定），保守照跑"
    kb_failed = state.get("kb_failed")
    if isinstance(kb_failed, bool) or not isinstance(kb_failed, int) or kb_failed < 0:
        return False, "状态文件字段异常，保守照跑"
    if kb_failed > 0:
        return False, "今天最近一次运行有 {} 个知识库失败，触发重扫".format(kb_failed)
    return True, "今天最近一次真实运行全成功且无待保存残留"


# ==================== 增量更新逻辑 ====================

def _parse_extractor_stats(stdout):
    """从提取器 stdout 解析「本次新增/跳过/失败」计数（同标签多次出现时取最后一次）。

    「本次失败」必须参与解析：逐篇 URL/点击失败不入库（残留计数看不见它），
    提取器退出码又是 0——漏掉它，前置判断会把「部分失败」误判成「全成功」
    而跳过 17:10 补扫（2026-09-01 评审 Important #1）。

    「中止本库提取」标记同理（10/2 评审 Important #1）：AX 脱落自愈预算耗尽
    时提取器优雅 break、exit 0，若本次失败恰为 0（截断点前的卡全部入库），
    该库会被计成功、17:10 门控不补扫——截断点以下的新文要等列表翻页才可见。
    故见标记即把 failed 抬到 ≥1，武装门控（与结构化路径共用 _arm_abort_marker）。

    「滚动能力缺失」锚（AX 滚动熔断的中止日志）透出为 abort_reason="scroll_capability"：
    结构化路径靠结果行的同名字段触发 run 级「其余库跳过 AX」，兜底路径不能缺位。
    """
    new_count = 0
    skipped_count = 0
    extract_failed = 0

    for line in stdout.split("\n"):
        if "本次新增" in line:
            try:
                new_count = int(line.split(":")[-1].strip().split()[0])
            except (ValueError, IndexError):
                pass
        elif "本次跳过" in line:
            try:
                skipped_count = int(line.split(":")[-1].strip().split()[0])
            except (ValueError, IndexError):
                pass
        elif "本次失败" in line:
            try:
                extract_failed = int(line.split(":")[-1].strip().split()[0])
            except (ValueError, IndexError):
                pass

    stats = {"new": new_count, "skipped": skipped_count,
             "failed": _arm_abort_marker(extract_failed, "中止本库提取" in stdout)}
    # 锚字面须与 ima_ax_extractor 熔断中止日志一致（test_ax_wedge_guard 以真实输出钉死）
    if "滚动能力缺失" in stdout:
        stats["abort_reason"] = "scroll_capability"
    return stats


def _arm_abort_marker(extract_failed: int, aborted: bool) -> int:
    """wedge 优雅中止（exit 0）时把 failed 抬到 ≥1；已计失败则不重复抬（见上）。"""
    if aborted and extract_failed == 0:
        return 1
    return extract_failed


def _parse_result_line(stdout) -> Optional[dict]:
    """取 stdout 中**最后一个**以 RESULT_PREFIX 开头的行的 JSON（结构化结果契约）。

    返回 dict；没有结果行 / JSON 损坏 / 不是对象 → None，调用方回落
    _parse_extractor_stats 正则兜底。不要求是物理最后一行：stderr 合并进流，
    告警或 traceback 可能排在结果行之后。最后一个结果行损坏时同样返回 None
    （不拿更早的结果冒充最终态）。
    """
    result = None
    for raw in stdout.split("\n"):
        line = raw.strip()
        if not line.startswith(RESULT_PREFIX):
            continue
        try:
            payload = json.loads(line[len(RESULT_PREFIX):])
        except ValueError:
            result = None
            continue
        result = payload if isinstance(payload, dict) else None
    return result


def _stats_from_result(payload) -> Optional[dict]:
    """结构化结果 → {new, skipped, failed}（与 _parse_extractor_stats 同口径）。

    字段缺失或非整数 → None（调用方回落正则）：契约变了就别硬解析。
    aborted=True 是提取器自身的中止标志（与「中止本库提取」日志锚点由同一处写入）。
    """
    try:
        counts = [payload[k] for k in ("new", "skipped", "failed")]
    except (KeyError, TypeError):
        return None
    if any(isinstance(v, bool) or not isinstance(v, int) for v in counts):
        return None
    new, skipped, failed = counts
    stats = {"new": new, "skipped": skipped,
             "failed": _arm_abort_marker(failed, payload.get("aborted") is True)}
    if payload.get("abort_reason"):
        stats["abort_reason"] = payload["abort_reason"]
    return stats


def _utc_timestamp() -> str:
    """与 SQLite CURRENT_TIMESTAMP 同格式的 UTC 时间戳（'YYYY-MM-DD HH:MM:SS'）。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _run_idb(kb_name: str, dry_run: bool, fresh_since: Optional[float],
             wait_seconds: float):
    """进程内跑 IDB 快速提取，捕获其 stdout 供调用方逐行转进日志。

    返回 (ExtractResult 或 None, 输出行)。任何异常（含模块导入失败）都吞掉并
    返回 (None, 行)——快速路径绝不能拖垮既有的 AX 路径；None 即「回落 AX」。
    惰性导入 ima_idb_extractor 同理：新模块的导入期问题不影响本脚本其余流程。
    """
    buf = io.StringIO()
    result = None
    try:
        import ima_idb_extractor
        with contextlib.redirect_stdout(buf):
            result = ima_idb_extractor.run(
                kb_name, dry_run=dry_run, fresh_since=fresh_since,
                wait_seconds=wait_seconds)
    except Exception:
        log("❌ IDB 提取异常，回落 AX 提取器：\n" + traceback.format_exc())
    lines = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
    return result, lines


def _idb_with_refresh(kb_name: str):
    """实跑的 IDB 提取：缓存未刷新时主动再导航一次触发 IMA 重拉，然后重读。

    ensure_ima_ready 在 IMA 本就停在目标库页面时不导航，缓存不会重写。此时直接
    回落 AX 的代价极高（2026-12-04 实跑：误判一份 1 分钟旧的缓存 → AX 立刻撞
    wedge、连重启 5 次；同轮走 IDB 的库 0.08s 完成），而再点一次侧边栏实测会触发
    重拉并重写 blob——先救一把。再导航失败则不再白等一轮刷新预算。

    每次读盘的输出随即转进日志（决策行必须排在其依据之后）。返回 ExtractResult
    或 None；source=="ax"/None 表示须回落 AX。
    """
    idb, lines = _run_idb(kb_name, False, RUN_STARTED_AT, IDB_SETTLE_SECONDS)
    _log_idb_lines(lines)
    if idb is None or idb.source == "idb":
        return idb
    log("⚠️  IDB 缓存在本次运行期间未刷新（IMA 可能本就停在该库页面，未发生导航）")
    log("↻  重新点击侧边栏导航，触发 IMA 重拉列表…")
    if not navigate_to_kb(kb_name, allow_restart=False):
        log("⚠️  重新导航失败，缓存未刷新")
        return idb
    idb, lines = _run_idb(kb_name, False, RUN_STARTED_AT, IDB_REFRESH_TIMEOUT)
    _log_idb_lines(lines)
    if idb is not None and idb.source == "idb":
        log("✅ 重新导航后缓存已刷新，采用 IDB 快速路径")
        return idb
    log("⚠️  IDB 缓存仍未刷新，可能缺少最新条目，不采用")
    return idb                # 重读异常时为 None，调用方同样回落 AX


def _run_ax_extractor(kb_name: str, extra_args=()) -> Optional[dict]:
    """AX 提取器子进程（回落 / 补扫路径）。返回统计；窗口丢失、启动失败、预算
    超杀、非零退出等失败返回 None（原因已记日志），由调用方计知识库失败。
    """
    # 获取 IMA 窗口
    window = get_ima_main_window()
    if not window:
        log("❌ 未找到 IMA 窗口")
        return None

    # 调用提取器前再次激活 IMA，确保窗口在前台
    log("激活 IMA 窗口...")
    activate_ima()
    time.sleep(2)  # 等待窗口完全激活

    # 调用提取器脚本
    cmd = [
        "python3",
        "-u",  # 禁用输出缓冲，实时查看提取进度
        Path(__file__).parent / "ima_ax_extractor.py",
        "--src", kb_name,
        *extra_args,
    ]

    log(f"执行提取器...")
    # 流式回灌：提取器每张卡 ~40s，旧 capture_output 会把全部输出憋到进程结束才
    # 回灌，终端整轮空白，用户无从分辨「慢」与「卡死」（2026-09-17 三次误判的
    # 体验根源）。TTY 下逐行实时打印；日志文件始终逐行落盘供事后排查。
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,  # 合并 stderr：traceback 也进流，避免双管道读死锁
            text=True,
            errors="replace",
            cwd=Path(__file__).parent,
        )
    except Exception as e:
        log(f"❌ 提取器启动失败: {e}")
        return None

    stdout_lines = []
    tty = sys.stdout.isatty()

    def _kill_on_budget():
        # 提取器内部调用均有界，但病态场景整轮仍可能拖长——保留原 3600s 总预算：
        # 到点强杀，读循环随 EOF 结束（returncode=-9 → 超时分支）
        if proc.poll() is None:
            proc.kill()

    budget = threading.Timer(EXTRACTOR_BUDGET_SECONDS, _kill_on_budget)
    budget.start()
    try:
        for raw in proc.stdout:
            line = raw.rstrip()
            if not line.strip():
                continue
            stdout_lines.append(line)
            if tty:
                print(f"  {line}", flush=True)
            log(f"  {line}", print_too=False)
        proc.wait(timeout=60)
    finally:
        budget.cancel()

    if proc.returncode == -9:
        log(f"❌ {kb_name} 提取超时（{EXTRACTOR_BUDGET_SECONDS}s 预算，已强制终止）")
        return None
    if proc.returncode != 0:
        log(f"❌ 提取器执行失败 (exit {proc.returncode})")
        return None

    # 解析统计信息：优先结构化结果行；缺失/损坏再回落日志正则（双保险）。
    # 「本次失败」必须参与解析（逐篇提取失败不入库，残留计数看不见它）。
    stdout_text = "\n".join(stdout_lines)
    stats = _stats_from_result(_parse_result_line(stdout_text))
    if stats is None:
        stats = _parse_extractor_stats(stdout_text)
    return stats


def _log_idb_lines(lines) -> None:
    """IDB 进程内输出与 AX 子进程输出同等待遇：逐行落日志，TTY 下回显。"""
    tty = sys.stdout.isatty()
    for line in lines:
        log(f"  {line}", print_too=False)
        if tty:
            print(f"  {line}", flush=True)


def update_knowledge_base(kb_name: str, dry_run: bool = False) -> dict:
    """
    更新单个知识库：IndexedDB 快速提取优先，必要时回落 AX 提取器。

    - IDB 命中（缓存可用且本进程启动以来刷新过）：读盘入库即完成，不启 AX 子进程；
    - 缓存不可用 / 未刷新 / IDB 异常：回落 AX 完整模式（行为不劣于改造前）；
    - 缓存最新条目全为新文且列表未取完：IDB 已落库的保留，再回落 AX 补扫更早
      条目（--stop-on-known + --known-before，见 ima_ax_extractor.extract_articles）。

    返回统计信息: {new, skipped, failed}
    """
    log(f"\n{'='*50}")
    log(f"开始更新知识库: {kb_name}")
    log(f"{'='*50}")

    # 激活 IMA 并确保就绪
    activate_ima()

    if not dry_run:
        # 导航到目标库本身即触发 IMA 重拉列表并重写 IndexedDB 缓存（快速路径的数据源）
        if not ensure_ima_ready(kb_name, timeout=60):
            log(f"⚠️  无法确认在 {kb_name} 知识库，跳过")
            return {"new": 0, "skipped": 0, "failed": 1}
        log(f"✅ 确认在 {kb_name} 知识库")

    # ① IDB 快速路径（进程内读盘，零 UI 交互、零子进程）
    #    known_before 取在 IDB 入库**之前**：补扫的停止判定只认此刻之前已入库的标题，
    #    否则 IDB 刚写入的行会让补扫在第 1 页就「遇到已入库」而截停。
    #    干跑不导航：没有「应已刷新」的前提，只读盘报告（缓存新旧见日志的更新时间）。
    known_before = _utc_timestamp()
    if dry_run:
        idb, idb_lines = _run_idb(kb_name, True, None, 0.0)
        _log_idb_lines(idb_lines)
    else:
        idb = _idb_with_refresh(kb_name)

    if dry_run:
        if idb is None or idb.source == "ax":
            log("[DRY RUN] IDB 缓存不可用，实跑将回落 AX 提取器")
            return {"new": 0, "skipped": 0, "failed": 0}
        log(f"[DRY RUN] IDB 缓存命中，将新增 {idb.new} 篇（未写库）")
        return {"new": idb.new, "skipped": idb.skipped, "failed": 0}

    if idb is not None and idb.source == "idb":
        log(f"  本次新增: {idb.new} 篇")
        log(f"  本次跳过: {idb.skipped} 篇")
        log(f"  本次失败: {idb.failed} 篇")
        if not idb.fallback_needed:
            log(f"✅ {kb_name} 更新完成: 新增 {idb.new}, 跳过 {idb.skipped}")
            if idb.failed:
                log(f"⚠️  {kb_name} 有 {idb.failed} 篇提取失败（未入库），"
                    f"计入知识库处理失败以触发 17:10 补扫")
            return {"new": idb.new, "skipped": idb.skipped, "failed": idb.failed}
        log(f"↩️  缓存最新条目全为新文且列表未取完（单次积压超过缓存窗口）："
            f"已落库 {idb.new} 篇，回落 AX 提取器补扫更早条目")
        extra_args = ["--stop-on-known", "--known-before", known_before]
    else:
        log("↩️  回落 AX 提取器（完整模式）")
        extra_args = []

    # ② AX 提取器（回落 / 补扫）；本轮已判定滚动能力缺失时直接跳过——
    # 授权/驱动级缺失对所有库同等成立，逐库重试只是重复自愈风暴
    global _AX_SCROLL_CAPABILITY_DEAD
    idb_hit = idb is not None and idb.source == "idb"
    if _AX_SCROLL_CAPABILITY_DEAD:
        log(f"⏭️  本轮 AX 滚动能力已判缺失，{kb_name} 跳过 AX 提取器"
            "（17:10 门控与下轮照常重试）")
        return {"new": idb.new if idb_hit else 0,
                "skipped": idb.skipped if idb_hit else 0, "failed": 1}
    stats = _run_ax_extractor(kb_name, extra_args)
    if stats and stats.get("abort_reason") == "scroll_capability":
        _AX_SCROLL_CAPABILITY_DEAD = True
        log("🛑 AX 滚动能力缺失（screenshot_context_missing 连败且自愈无效），"
            "本轮其余知识库不再尝试 AX 提取器")
    # IDB 已落库的条目是真的，照常计入；AX 失败则计知识库失败（触发 17:10 补扫）
    base_new = idb.new if idb_hit else 0
    base_skipped = idb.skipped if idb_hit else 0
    if stats is None:
        return {"new": base_new, "skipped": base_skipped, "failed": 1}

    new_count = base_new + stats["new"]
    skipped_count = base_skipped + stats["skipped"]
    # IDB 逐篇入库失败同样并入：补扫成功时不能把该库报成 0 失败而绕过 17:10 补扫
    extract_failed = stats["failed"] + (idb.failed if idb_hit else 0)

    log(f"✅ {kb_name} 更新完成: 新增 {new_count}, 跳过 {skipped_count}")
    if extract_failed:
        log(f"⚠️  {kb_name} 有 {extract_failed} 篇提取失败（未入库），"
            f"计入知识库处理失败以触发 17:10 补扫")
    return {"new": new_count, "skipped": skipped_count, "failed": extract_failed}


# ==================== 运行收尾 ====================

# 自动化会拉起/使用的 GUI 应用，任务结束后退出（2026-09-14 用户要求收尾）。
# 注意：应用若在任务前已被用户自己打开，也会一并退出（Chrome 重开时恢复标签页）
# ——这是显式接受的权衡：launchd 无人值守槽收尾无条件执行；交互式（TTY）手动
# 运行跳过收尾，避免强退正在使用的应用。浏览器写死 Chrome：saver 默认即 Chrome
# （--browser safari/edge 未使用），换浏览器时再与 browser_config 耦合。
GUI_APPS_TO_QUIT = ("ima.copilot", "Obsidian", "Google Chrome")

# quit 后等待进程退出再做存活复查的间隔（秒）
CLEANUP_RECHECK_DELAY = 2.0


def _shutdown_daemon():
    """退出 cua-driver serve 守护进程（2026-09-14 用户确认：本机仅本项目使用，
    需要时 ensure_daemon 会自动重新拉起）。正则锚定进程名开头，避免误匹配
    无关命令行（2026-09-14 复审 Minor）；单源 ima_common.DAEMON_PROC_PATTERN，
    与探活 is_daemon_running 同款。"""
    try:
        probe = subprocess.run(["pgrep", "-f", DAEMON_PROC_PATTERN], capture_output=True)
        if probe.returncode != 0:
            log("🧹 收尾：cua-driver 守护进程未在运行，跳过")
            return
        result = subprocess.run(["pkill", "-f", DAEMON_PROC_PATTERN], capture_output=True)
        if result.returncode != 0:
            stderr = (result.stderr or b"").decode(errors="replace").strip()
            log(f"⚠️  收尾：退出 cua-driver 失败 rc={result.returncode} {stderr[:200]}")
        else:
            log("🧹 收尾：已退出 cua-driver 守护进程")
    except (subprocess.TimeoutExpired, OSError) as e:
        log(f"⚠️  收尾：退出 cua-driver 失败（不影响运行结果）: {e}")


def cleanup_gui_apps(interactive: bool = False):
    """运行收尾：逐个退出 GUI 应用。

    - interactive=True（TTY 手动运行）跳过 GUI 应用，不强退用户正在用的
      应用；但本轮亲手拉起的 cua-driver daemon 仍会收掉（不常驻原则，
      2026-12-26）——复用的（运行前就在的）daemon 不动；
    - 退出前先 pgrep 探活：对未运行的应用发 `tell ... to quit` 会把它启动
      （AppleScript 经典坑，2026-09-14 评审 Important）；
    - 检查 osascript 返回码/stderr（TCC 自动化权限被拒时不能无感）；
    - best-effort：单个失败不阻塞其余、不影响退出码。
    """
    if interactive:
        log("🧹 收尾：交互模式跳过 GUI 应用（避免强退正在使用的应用；无人值守运行不受影响）")
        if _DAEMON_OWNED_BY_THIS_RUN:
            log("🧹 收尾：交互模式——本轮亲手拉起的 cua-driver daemon 仍会收掉（不常驻）")
            _shutdown_daemon()
        else:
            log("🧹 收尾：cua-driver daemon 非本轮拉起，保留")
        return
    for app in GUI_APPS_TO_QUIT:
        try:
            probe = subprocess.run(["pgrep", "-x", app], capture_output=True)
            if probe.returncode != 0:
                log(f"🧹 收尾：{app} 未在运行，跳过")
                continue
            result = subprocess.run(
                ["osascript", "-e", f'tell application "{app}" to quit'],
                capture_output=True, timeout=15,
            )
            if result.returncode != 0:
                stderr = (result.stderr or b"").decode(errors="replace").strip()
                log(f"⚠️  收尾：退出 {app} 失败 rc={result.returncode} {stderr[:200]}")
                continue
            log(f"🧹 收尾：已请求退出 {app}")
            # 存活复查：多标签确认框等可能阻塞 quit（2026-09-14 评审 Minor）。
            # 只警告不强杀——强杀会丢用户未保存状态。
            time.sleep(CLEANUP_RECHECK_DELAY)
            still = subprocess.run(["pgrep", "-x", app], capture_output=True)
            if still.returncode == 0:
                log(f"⚠️  收尾：{app} 退出后仍在运行（可能有未保存/确认对话框阻塞），需手动处理")
        except (subprocess.TimeoutExpired, OSError) as e:
            log(f"⚠️  收尾：退出 {app} 失败（不影响运行结果）: {e}")
    # cua-driver serve 守护进程也一并收尾：无人值守运行一律清掉
    _shutdown_daemon()


# ==================== 主函数 ====================

def main():
    # reset 单次 run 内 nav restart 预算计数，保证每次 main 运行独立（原 code review #3）
    global _NAV_RESTARTS_THIS_RUN, _DAEMON_OWNED_BY_THIS_RUN
    _NAV_RESTARTS_THIS_RUN = 0
    _DAEMON_OWNED_BY_THIS_RUN = False

    # 文件锁防止并发执行
    lock_fd = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("⚠️  另一个增量更新实例正在运行，退出")
        sys.exit(0)

    # 日志轮转
    rotate_log_if_needed()

    parser = argparse.ArgumentParser(
        description="IMA 增量更新脚本 — 每日自动提取新增文章并保存到 Obsidian"
    )
    parser.add_argument(
        "--kb",
        nargs="+",
        help="指定要更新的知识库（默认: 所有配置的知识库）"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="预览模式：不导航、不写库（仍会激活/拉起 IMA）"
    )
    parser.add_argument(
        "--no-save",
        action="store_true",
        help="只提取，不保存到 Obsidian"
    )
    parser.add_argument(
        "--scheduled",
        action="store_true",
        help="launchd 定时入口：17 点后的触发先做前置判断，"
             "有待保存残留、今天还没真实跑过、或最近一次运行有知识库失败才真跑，否则跳过"
    )
    parser.add_argument(
        "--no-cleanup",
        action="store_true",
        help="跳过运行收尾（不退出 IMA/Obsidian/Chrome，也不杀 cua-driver 守护进程）"
    )
    parser.add_argument(
        "--human-in-loop", action="store_true",
        help="人在回路：保存阶段撞到微信滑块墙时等真人拖动"
             "（透传 saver --human-in-loop，并旁路风控冷却）",
    )
    args = parser.parse_args()

    # 确定要处理的知识库
    if args.kb:
        kbs = args.kb
    else:
        kbs = KNOWLEDGE_BASES

    if not kbs:
        log("❌ 没有配置知识库，请使用 --kb 指定或在脚本中添加 KNOWLEDGE_BASES")
        sys.exit(1)

    # 17:10 兜底槽前置判断：放在 banner 与一切预检之前，跳过时直接退出
    # （非严格零副作用：此前已开锁文件、跑过日志轮转）。
    # 16 点前的触发（含 16:10 主槽、手动运行）不受影响，永远全量跑。
    if args.scheduled and scheduled_gate_applies():
        should_skip, reason = scheduled_gate_decision()
        log(f"[scheduled] 前置判断: {reason}")
        if should_skip:
            log("[scheduled] ⏭️  无需重跑，本次跳过（退出 0）")
            return

    log(f"\n{'='*60}")
    log(f"IMA 增量更新开始")
    log(f"{'='*60}")
    log(f"知识库: {', '.join(kbs)}")
    log(f"模式: {'预览' if args.dry_run else '正式'}")
    log(f"保存到 Obsidian: {'否' if args.no_save else '是'}")

    # 锁屏预检（2026-12-06 实战：锁屏时 saver 连续 popup_missing 熔断 0 落盘，
    # IMA 也无法真正前台渲染）。先 caffeinate -u 点亮（熄屏未锁场景唤醒后可
    # 继续），再读会话锁屏标志（Quartz CGSSessionScreenIsLocked；不可用时回落
    # lsappinfo——锁屏时前台是 loginwindow）：已锁则本轮立即中止——此时
    # 连 cua-driver/IMA 都不该拉起（无头拉起的应用要么不渲染、要么把后续轮次
    # 的环境搞脏）。dry-run 会激活/拉起 IMA，同样受闸。中止不写运行状态文件
    # （write_run_state 只归真实跑完的轮次）：周二/周四 16:10 锁屏中止后，17:10
    # 兜底槽按「今天还没真实运行」自然接上；周日 18:10 是当天唯一的槽，锁屏
    # 中止即丢掉本周该槽，下一次机会是周二 16:10（要补只能手动重跑）。
    # 两路信号都不可用时（Quartz 缺失且 lsappinfo 非零退出/超时/缺失）走
    # fail-open 照跑，但必须单独留痕：「✅ 通过」只留给真检测过的轮次。
    locked, verified, lock_detail = screen_lock_status()
    if locked:
        log(f"🚫 疑似锁屏（{lock_detail}）——UI 自动化前提失效，本轮中止；"
            "解锁后可手动重跑，或等待下一时槽")
        return
    if verified:
        log(f"✅ 锁屏预检通过（{lock_detail}）")
    else:
        log(f"⚠️ 锁屏预检通道异常，保守放行（{lock_detail}）")

    # 确保 cua-driver daemon 运行。dry-run 只读盘、不导航，不需要 daemon，也不
    # 拉起（拉起了收尾也会跳过，留成孤儿）——日志须如实区分，不能无条件打
    # 「运行中」（2026-12-26 评审 Minor：dry-run 槽也打这行，149 次里约 2 次是假的）
    if not args.dry_run:
        if not ensure_daemon():
            log("❌ 无法启动 cua-driver daemon")
            sys.exit(1)
        log("✅ cua-driver daemon 运行中"
            + ("（本轮拉起，收尾时退出）" if _DAEMON_OWNED_BY_THIS_RUN else "（复用已在运行的）"))
    else:
        log("ℹ️  预览模式不拉起 cua-driver daemon（只读盘、不导航）")

    # URL 规范化入口自检：避免 normalize_url 改格式后旧 DB 未迁移导致重复入库。
    # 必须先 init_database 自建 schema（fresh DB / 首次安装 / DB 被删场景），
    # 否则 verify_urls_canonical 在空 DB 上抛 'no such table: articles'。
    # 此处守卫是唯一的"未规范 DB 短路"机制——update_knowledge_base 内不再做
    # 基于 stdout 子串的判定（守卫-通过行 '✅ URL 规范化自检通过' 含相同子串，
    # 会让 extractor 后续任何 exit 1（daemon/窗口/AX 失败）被误判为守卫触发，
    # 静默跳过剩余 KB）。
    if not args.dry_run:
        from ima_common import init_database, verify_urls_canonical
        init_database()
        non_canonical = verify_urls_canonical()
        if non_canonical:
            log(f"❌ 检测到 {len(non_canonical)} 行 URL 未规范（normalize_url 口径变更后需迁移）")
            log(f"   示例 id={non_canonical[0][0]}:")
            log(f"     当前: {non_canonical[0][1][:80]}")
            log(f"     规范: {non_canonical[0][2][:80]}")
            log(f"   请先运行: python3 migrate_normalize_urls.py")
            sys.exit(1)
        log("✅ URL 规范化自检通过")

    # 环境漂移快照：Profile/扩展/输入法任一变化都意味着自动化前提可能失效。
    # 背景：2026-08-12 换 Chrome 账号（扩展不在新 Profile）静默失败 15 天才被发现；
    # 有快照后当天即会在日志中告警。首次运行只落盘基线，无漂移。
    if not args.dry_run:
        drifts, snap = save_snapshot_and_report_drift()
        if drifts:
            log("⚠️  环境漂移（自动化前提可能失效，今日保存异常请优先排查此项）:")
            for d in drifts:
                log(f"     {d}")
        else:
            log(f"✅ 环境快照无漂移: Profile='{snap.get('chrome_profile_name')}' "
                f"扩展=v{snap.get('clipper_version')} 输入法={snap.get('ime_source')}")

    # caffeinate 保活：防止屏幕休眠致 AX 0 元素（8/5 故障根因——屏幕在启动后 6s 熄灭，
    # 全部 KB 导航和 URL 提取均因窗口未渲染失败）。-d 阻止 display sleep assertion，
    # 进程退出时自动释放。dry-run 不需要保活。
    caffeinate_proc = None
    if not args.dry_run:
        caffeinate_proc = subprocess.Popen(
            ["caffeinate", "-d"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )

    try:
        # 总计统计
        total_new = 0
        total_skipped = 0
        total_saved = 0
        total_failed = 0       # 保存失败（saver）
        total_kb_failed = 0    # 知识库处理失败（导航/窗口/提取）
        save_cooldown_skips = 0  # 风控冷却跳过保存的库数（不计失败：熔断轮已告警）
        save_budget_skips = 0    # 保存预算用尽跳过保存的库数（节流设计内行为）
        save_budget = SAVE_BUDGET_PER_UPDATE  # 跨库共享的每轮开页预算
        reclaim_done = False   # 同一轮增量更新只执行一次全量 reclaim

        # 逐个处理知识库
        for i, kb_name in enumerate(kbs, 1):
            log(f"\n[{i}/{len(kbs)}] 处理知识库: {kb_name}")

            # 提取文章
            stats = update_knowledge_base(kb_name, args.dry_run)
            total_new += stats["new"]
            total_skipped += stats["skipped"]
            total_kb_failed += stats["failed"]

            # 触发保存：有新文章，或该 KB 有历史漏存（之前保存失败/超时未保存）。
            # 后者让失败文章能在后续运行中自动重试，避免 new=0 时永久漏存。
            unsaved = count_unsaved_articles(kb_name) if (not args.no_save and not args.dry_run) else 0
            if unsaved is None:
                # DB 读异常按 0 处理（原行为，只影响是否多触发一次保存重试）；
                # 前置判断侧对 None 是 fail-open，与此处口径不同是刻意的
                unsaved = 0
            if (stats["new"] > 0 or unsaved > 0) and not args.no_save and not args.dry_run:
                if stats["new"] == 0 and unsaved > 0:
                    log(f"检测到 {kb_name} 有 {unsaved} 篇历史漏存未保存，触发保存重试")
                # 风控墙冷却（saver 熔断时写 DB）：冷却内跳过所有库的保存阶段——
                # 墙按账号计，换库开页一样喂风控。提取不受影响，积压由冷却后的
                # 时槽继续消化；跳过不算 KB 失败（熔断当轮已非零退出告警过）
                cooldown = get_save_wall_cooldown_remaining()
                if cooldown > 0 and not args.human_in_loop:
                    log(f"⛔ 微信风控冷却中（剩 {cooldown // 60} 分钟），"
                        f"跳过 {kb_name} 保存阶段（提取不受影响），留待冷却后重试")
                    save_cooldown_skips += 1
                elif save_budget <= 0:
                    log(f"ℹ️  本轮保存预算已用尽（{SAVE_BUDGET_PER_UPDATE} 页），"
                        f"跳过 {kb_name} 保存阶段，剩余留待下一时槽")
                    save_budget_skips += 1
                else:
                    save_stats = save_to_obsidian(
                        kb_name, run_reclaim=not reclaim_done,
                        save_budget=save_budget,
                    
                    human_in_loop=args.human_in_loop,)
                    if save_stats.get("started", False):
                        reclaim_done = True
                    total_saved += save_stats["saved"]
                    total_failed += save_stats["failed"]
                    # 按实际开页数（成功+失败+删除）扣减预算——删除页的判定在
                    # open_url 开页之后，风控暴露与成败页相同，一并计入
                    save_budget -= (save_stats["saved"] + save_stats["failed"]
                                    + save_stats.get("deleted", 0))

            # 知识库之间等待
            if i < len(kbs):
                log(f"等待 {WAIT_BETWEEN_KB} 秒后处理下一个知识库...")
                if not args.dry_run:
                    time.sleep(WAIT_BETWEEN_KB)

        # 总结
        log(f"\n{'='*60}")
        log(f"增量更新完成")
        log(f"{'='*60}")
        # 干跑的数字是「按当前 IDB 缓存将会新增」的预测（未写库），措辞上说清楚
        log(f"总计{'将' if args.dry_run else ''}新增: {total_new} 篇")
        log(f"总计{'将' if args.dry_run else ''}跳过: {total_skipped} 篇")
        log(f"保存到 Obsidian: {total_saved} 篇")
        log(f"保存失败: {total_failed} 篇")
        if save_cooldown_skips:
            log(f"风控冷却跳过保存: {save_cooldown_skips} 个库（冷却结束后自动恢复）")
        if save_budget_skips:
            log(f"保存预算用尽跳过: {save_budget_skips} 个库（下一时槽继续消化）")
        log(f"知识库处理失败: {total_kb_failed} 个")

        # 落盘运行结果供 17:10 兜底槽前置判断读取；dry-run 不代表真实扫描，不写
        if not args.dry_run:
            write_run_state(total_kb_failed, total_failed, full=(args.kb is None))

        # 退出码：保存失败或 KB 处理失败（如夜间锁屏致导航全跪）时非零退出，让 launchd 暴露静默失败（dry-run 不告警）
        if (total_failed > 0 or total_kb_failed > 0) and not args.dry_run:
            log(f"⚠️  存在失败（保存 {total_failed} 篇，KB 处理失败 {total_kb_failed} 个），非零退出以触发告警")
            sys.exit(1)
    finally:
        if caffeinate_proc:
            caffeinate_proc.terminate()
        # 运行收尾：退出自动化涉及的 GUI 应用（dry-run 没动它们，不收尾；
        # gate 跳过路径在本 try 之前 return，不会到这里）。放在 finally：
        # 失败退出（sys.exit(1)）/中断时也照常收尾。
        # TTY 交互运行跳过收尾——手动跑时用户可能正在用这些应用
        # （launchd/后台运行 isatty()=False，照常收尾）。
        if not args.dry_run and not args.no_cleanup:
            cleanup_gui_apps(interactive=sys.stdout.isatty())


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("\n⚠️  用户中断")
        sys.exit(1)
    except Exception as e:
        log(f"\n❌ 错误: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
