#!/usr/bin/env python3
"""
IMA 公共模块 — 共享函数和工具

包含在多个脚本中重复使用的函数，避免代码重复。
"""

import json
import os
import re
import shutil
import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Tuple
from urllib.parse import urlparse

# ==================== 配置 ====================

CUA_DRIVER = "/Users/berton/.local/bin/cua-driver"
# cua-driver serve 守护进程的匹配正则：-f 匹配整个命令行，必须锚定进程名开头——
# 2026-12-26 launchd 探针实证：未锚定的 "cua-driver serve" 会被任何命令行含该
# 字样的并发进程（如外层 shell 命令行）假命中，让 ensure_daemon 假通过、根本
# 没拉起。探活（is_daemon_running）与收尾（pkill）共用此单源。
DAEMON_PROC_PATTERN = r"^(.*/)?cua-driver serve"
IMA_APP_NAME = "ima.copilot"
# list_windows 的 app_name 是进程本地化名（kCGWindowOwnerName）：新版 ima
# （150.0.7871.5321 起）在 zh_CN/zh-Hans 的 InfoPlist.strings 里把
# CFBundleName/DisplayName 覆盖为 "ima"，中文系统上即由此得名；英文 locale
# 仍是 "ima.copilot"。用精确集合匹配两个名字，避免宽松子串误伤
# Image Capture 这类英文 app 名。全项目 ima 窗口判定统一走 is_ima_app_name。
IMA_APP_NAMES = frozenset({IMA_APP_NAME.lower(), "ima"})


def is_ima_app_name(app_name: str) -> bool:
    """判断 list_windows 的 app_name 是否为 ima 主进程（本地化名两种形态之一）。"""
    return (app_name or "").lower() in IMA_APP_NAMES


DB_FILE = Path(__file__).parent / "ima_articles.db"

# 提取器（AX / IndexedDB）stdout 末行机器可读结果的前缀：调度侧取最后一个带此前缀
# 的行解析 JSON，取代/兜底 stdout 日志正则（措辞一改就漏计，已两次漏补扫）。
# AX / IDB 提取器与 ima_incremental_update 共用此单源常量，不得各写各的字面量。
RESULT_PREFIX = "@@RESULT@@ "

# 同一文章连续 empty_clip（落盘无正文）失败达此次数 → 移出待保存队列（终态）。
# 阈值依据：确定性失败（渲染失败/持续空壳）换轮重试大概率复现，无限重试只会
# 每轮烧 2 次剪藏 + ~60s 轮询预算、触发熔断与 17:10 兜底槽重跑、调度器永久
# exit 1——3 次（约一天半的双槽）足以排除偶发，之后该人工介入就人工介入。
# 只计 empty_clip：popup_missing/file_not_found 是环境问题（锁屏/未落盘），
# 换轮自愈，不该终态。恢复：DELETE FROM saver_failures WHERE article_id=<id>;
SAVE_FAILURE_TERMINAL_AFTER = 3

# saver 每篇文章的连续保存失败计数表（终态机制的存储；saver 侧 record/clear，
# saver 与 update 侧的待保存查询同口径排除）。独立的表而非 saver_state 键值对：
# 队列排除要用 SQL 子查询按 article_id 关联，键值对得拆字符串键，可读性差。
SAVER_FAILURES_DDL = """CREATE TABLE IF NOT EXISTS saver_failures (
    article_id INTEGER PRIMARY KEY,
    consecutive INTEGER NOT NULL DEFAULT 0,
    last_signature TEXT,
    last_failed_at TEXT
)"""


def ensure_saver_failures_table(conn):
    """saver_failures 幂等建表。老库没有这张表时自愈——saver/调度侧所有触及该表
    的函数都先调它，不依赖 init_database 的调用顺序（saver 子进程可能独立跑在
    任何旧库上）。"""
    conn.execute(SAVER_FAILURES_DDL)


def find_cliclick():
    """定位可执行的 cliclick，兼容 launchd 缺少 Homebrew PATH 的环境。

    找到路径只解决进程无法通过 PATH 启动的问题；cliclick 通过
    CoreGraphics 发送按键，仍须在 macOS「系统设置 → 隐私与安全性 →
    辅助功能」中单独授权实际返回的 cliclick 路径。尤其是 launchd 启动时，
    cliclick 不会继承交互式终端或 Python 的辅助功能授权。
    """
    candidates = [
        "/opt/homebrew/bin/cliclick",   # Apple Silicon Homebrew
        "/usr/local/bin/cliclick",      # Intel Homebrew
        "/usr/bin/cliclick",             # 系统级（罕见）
    ]
    for path in candidates:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return shutil.which("cliclick")


def now_saved_at() -> str:
    """
    返回 obsidian_saved_at 列的统一时间戳格式：ISO 8601，秒精度，T 分隔符。

    所有写入 obsidian_saved_at 的代码（saver.mark_saved、reclaim_clippings）
    都应使用本函数，保证：
      - 跨写者格式一致（无 T 与 空格 混存）
      - 可被 datetime.fromisoformat() 在所有 Python 3.7+ 解析
      - 字典序与时间序一致（便于 ORDER BY 字符串列）
    """
    return datetime.now().isoformat(timespec="seconds")


# ==================== cua-driver ====================

def run_cua(args, timeout: int = 30) -> str:
    """运行 cua-driver 命令"""
    cmd = [CUA_DRIVER] + args
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0:
        err = RuntimeError(f"cua-driver failed: {result.stderr.strip() or f'exit {result.returncode}'}")
        err.stdout = result.stdout  # 供上层区分 partial/真失败（bring_to_front 等）
        raise err
    return result.stdout


# cua-driver 0.31+（#3873）起元素动作只认 element_token，且单次 call 不带
# session 标签时返回即退役快照——token 跨调用存活的唯一条件是读写共用
# 同一标签。按进程生成标签，全部 call 统一经 cua_call 注入；0.8 旧驱动
# 不校验未知参数，注入无害（回滚驱动可不动代码的根据）。
CUA_SESSION = f"ima-{os.getpid()}"

# (pid, window_id) -> {element_index: element_token}——该窗口最近一次
# get_window_state 快照的映射。新快照取代旧快照时旧 token 全部失效，
# 所以每次读窗后必须调 remember_window_elements 刷新（0.8 的 state 无
# token 字段，映射为空，动作自动走 index 回退）。
_ELEMENT_TOKENS: dict = {}


def cua_call(tool, params, timeout: int = 30) -> str:
    """cua-driver call 子命令的统一入口：注入会话标签后执行。

    所有 call 都应经此走（而不是直接 run_cua(["call", ...])），否则该次
    调用游离在会话之外：读窗建不了可复用快照、拿到的 token 下次调用必
    stale。显式传入的 session 不覆盖（调用方自管时让路）。

    session 被驱动端空闲回收时自动复活（10/6 两轮 launchd 崩于此：提取/
    保存都是子进程各带标签，主进程空闲 ~5-8 分钟后 session has ended，切
    下一库时全部调用被拒）。复活 = 同标签 start_session（官方钦定的复活
    路径，普通动作不复活已结束的会话）+ 清空 token 注册表（旧 session 的
    快照/token 已全废，防拿 stale token 空转）+ 原调用重试一次；复活或
    重试再失败照常上抛，绝不循环。
    """
    merged = dict(params or {})
    merged.setdefault("session", CUA_SESSION)
    try:
        return run_cua(["call", tool, json.dumps(merged)], timeout=timeout)
    except RuntimeError as e:
        # 子串匹配是刻意取舍：session-ended 文案可能落在 str(e)（生产 10/6 形态）
        # 或 e.stdout（错误 JSON 的另一半形状）——误匹配面（树文本恰好含该子串）
        # 触发的复活+注册表清空有界且自愈（注册表是缓存，消费者重读即重建）
        if "session has ended" not in (
                str(e) + str(getattr(e, "stdout", None) or "")):
            raise
        # 用 merged 的标签复活（而非恒 CUA_SESSION）：显式自管 session 的调用方
        # 被回收时复活错标签会平添空 session + 重试必再败
        label = merged["session"]
        run_cua(["call", "start_session",
                 json.dumps({"session": label})], timeout=timeout)
        _ELEMENT_TOKENS.clear()
        print(f"  🩹 cua session '{label}' 空闲被驱动端回收，已同标签复活"
              f"并清空 token 注册表（原调用重试一次）", flush=True)
        return run_cua(["call", tool, json.dumps(merged)], timeout=timeout)


def rotate_cua_session(new_label: str) -> None:
    """主动轮换 cua session 标签并清元素缓存（wedge 轻量复活 R0 用）。

    与 cua_call 的被动复活（同标签）不同：这里是主动换标签——驱动端按
    session 缓存窗口/元素快照（fab34eb 语义），换标签强制下一读全量重建。
    旧标签由驱动端空闲回收自然消亡。缓存必须清：旧 session 的 token 已全废。
    """
    global CUA_SESSION
    run_cua(["call", "start_session", json.dumps({"session": new_label})])
    CUA_SESSION = new_label
    _ELEMENT_TOKENS.clear()


def remember_window_elements(pid, window_id, state):
    """登记该窗口最近一次快照的 element_index → element_token 映射。

    在每次解析 get_window_state 返回后调用；元素动作（click/scroll）经
    element_token_for 取 token，与解析所用快照天然一致。
    """
    tokens = {}
    for el in (state or {}).get("elements") or []:
        idx = el.get("element_index")
        tok = el.get("element_token")
        if idx is not None and tok:
            tokens[idx] = tok
    _ELEMENT_TOKENS[(pid, window_id)] = tokens


def element_token_for(pid, window_id, element_index):
    """取该窗口当前快照中某 index 的 token；无（0.8 / 未读过 / 无该元素）返 None。"""
    return _ELEMENT_TOKENS.get((pid, window_id), {}).get(element_index)


def driver_error_code(e) -> str:
    """从 run_cua 的 RuntimeError 提取驱动错误码（无则空串）。

    0.31 实测（2026-10-01）两种形状并存：动作拒绝（invalid_arguments /
    stale_element_token 等）嵌在 stdout JSON 的 refusal.code；bring_to_front
    的 partial/refused 结果码在顶层 code。stderr 恒空，stdout 是唯一诊断
    载体——解析不到码时调用方应回退打印原文。
    """
    try:
        payload = json.loads(getattr(e, "stdout", None) or "")
    except (TypeError, ValueError):
        return ""
    if not isinstance(payload, dict):
        return ""
    for node in (payload, payload.get("refusal"), payload.get("error")):
        if isinstance(node, dict) and node.get("code"):
            return str(node["code"])
    return ""


def cua_element_action(tool, pid, window_id, element_index=None,
                       element_token=None, extra=None, timeout: int = 30) -> str:
    """元素动作（click/scroll 等）的双模入口：token 优先（0.31+），index 回退（≤0.8）。

    token 路径只发 pid + element_token（0.31 语义：token 自带窗口定位，
    schema 建议此时省略 window_id）；失败（旧驱动不识 token / token 偶发
    stale）且备有 index 时回退旧参数形状。两条路都失败才向上抛——调用方
    的重试循环（重读 state）拿到新快照后自然恢复。

    回退前必须打出 token 路径的错误码：0.31 上 stale token 回退 index 会被
    硬拒，调用方只看得到第二个错——不打印第一个就会把根因（该重读了）
    掩成「unknown argument element_index」的谜语（max 评审 #1）。
    0.8 回滚态下每次点击都会打这条（token 路径必败）——降噪应通过拆掉
    token 注入实现，而不是静默。
    """
    if element_token:
        params = dict(extra or {})
        params["pid"] = pid
        params["element_token"] = element_token
        try:
            return cua_call(tool, params, timeout=timeout)
        except RuntimeError as e:
            if element_index is None:
                raise
            code = driver_error_code(e)
            print(f"  ⚠️  cua-driver {tool} token 路径失败"
                  f"{f' [{code}]' if code else ''}，回退 element_index")
    if element_index is None:
        raise RuntimeError(f"cua-driver {tool}: 无 element_token 且无 element_index 可定位元素")
    params = dict(extra or {})
    params["pid"] = pid
    params["window_id"] = window_id
    params["element_index"] = element_index
    return cua_call(tool, params, timeout=timeout)


def cua_click(pid, window_id, element_index, timeout: int = 15) -> str:
    """按元素 index 点击：自动带上该窗口当前快照的 token（有则走 0.31 路径）。"""
    return cua_element_action(
        "click", pid, window_id,
        element_index=element_index,
        element_token=element_token_for(pid, window_id, element_index),
        timeout=timeout,
    )


def cua_bring_to_front(pid, window_id, timeout: int = 15) -> bool:
    """前台化窗口所在 App，返回是否成功。

    0.31 语义变化：pid-only 在多窗口进程上直接拒绝（ambiguous_window_target，
    ima 主窗+文章标签页常态命中），必须带 window_id；带了以后又要求「精确
    窗口验证」（该窗是其进程焦点窗+所在屏最前）——验证未达按 partial exit 1，
    但此时 process_activated 已为真，而前台化 App 正是本项目全部调用点的
    用途（0.8 的行为）。故 partial 放行成功；真失败（拒绝/异常）返回 False。
    """
    try:
        cua_call("bring_to_front", {"pid": pid, "window_id": window_id},
                 timeout=timeout)
        return True
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        # TimeoutExpired 也须吞：守护进程卡死时 15s 超时以 TimeoutExpired 而非
        # RuntimeError 抛出，漏捕会击穿全部 4 个调用点的降级语义（评审 #4）
        try:
            payload = json.loads(getattr(e, "stdout", None) or "")
        except (TypeError, ValueError):
            payload = {}
        if isinstance(payload, dict) and payload.get("process_activated") is True:
            # partial（进程已前台化、精确窗口验证未达）对本项目即成功，
            # 留一行日志与完整成功区分，供 Space 拉回排障
            print(f"  ℹ️  bring_to_front partial（进程已前台化，窗口验证未达）")
            return True
        # 无人值守失败时留下驱动侧原因（stale/ambiguous/超时），方便次晨看日志定位
        reason = str(getattr(e, "stdout", None) or e)[:200]
        print(f"  ⚠️ bring_to_front 失败: {reason}")
        return False


IMA_BUNDLE_ID = "com.tencent.imamac"  # osascript -e 'id of application "ima.copilot"'


def ima_is_frontmost() -> bool:
    """ima.copilot 是否系统前台应用（launchd 安全通道）。

    cliclick 全局键（Cmd+W）只有 IMA 真前台才安全，而 activate 是
    fire-and-forget，IMA 重启/退出窗口期焦点回落访达时 activate 常不生效
    （2026-10-18 定时运行实证：12 次 Esc+Cmd+W 打进访达）。osascript
    System Events 查 frontmost 在 launchd 下被 TCC 拦（-25211，与读
    AXDocument 同理），故走两条免授权通道：lsappinfo（LaunchServices）
    优先，cua-driver list_apps 的 active 标志兜底。两条都失败按 False
    ——调用方验证不过即不发全局键，宁可少关一个标签也不打错 app。
    """
    # 通道1：lsappinfo —— 免辅助功能授权、不依赖 cua-driver 守护进程
    try:
        asn = subprocess.run(["lsappinfo", "front"], capture_output=True,
                             text=True, timeout=5).stdout.strip()
        if asn:
            info = subprocess.run(
                ["lsappinfo", "info", "-only", "bundleID", asn],
                capture_output=True, text=True, timeout=5,
            ).stdout
            m = re.search(r'bundleID="([^"]+)"', info)
            if m:
                return m.group(1) == IMA_BUNDLE_ID
    except (OSError, subprocess.SubprocessError):
        pass
    # 通道2：cua-driver list_apps 的 active 标志（守护进程在提取流程常驻）。
    # 超时收 5s（评审 M2）：本查询是全局发键的前置闸，脱落/重启窗口期守护
    # 进程最忙，默认 30s 会把关闭循环拖死——与 lsappinfo 通道同宽即可
    try:
        apps = json.loads(cua_call("list_apps", {}, timeout=5)).get("apps", [])
        return any(a.get("active") for a in apps
                   if a.get("bundle_id") == IMA_BUNDLE_ID)
    except Exception:
        return False


def wake_display(seconds: int = 5) -> bool:
    """点亮显示器（caffeinate -u 用户活动断言；已亮时无副作用）。

    熄屏（未锁）场景点亮后 GUI 会话即可用；锁屏场景点亮只为让锁屏
    预检的检测环境确定（断言顺带覆盖到调度侧 caffeinate -d 接管前的空窗）。
    caffeinate 会一直阻塞到 -t 到点才退出，所以本函数耗时约 seconds 秒。
    失败不致命——返回 False，调用方继续走检测并把它记进取证信息
    （检测自身有 fail-open）。非零退出同样算失败。

    与 ima_incremental_update.wake_screen 职责相近，但不要合并：那边的
    caffeinate 超时与 -t 同为 5 秒，第一段实际总是 TimeoutExpired 被吞、
    其后的发键从未执行；换成本函数（超时 +5 秒、正常返回）会让休眠的发键
    复活。except 收窄为 (OSError, subprocess.SubprocessError)：只吞二进制
    缺失、超时这类环境异常——try 块里只有一条 subprocess 调用，没有别的
    逻辑需要替测试兜底。
    """
    try:
        proc = subprocess.run(["caffeinate", "-u", "-t", str(seconds)],
                              capture_output=True, timeout=seconds + 5)
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _run_probe(args, timeout: int = 5):
    """跑一条外部查询命令，返回 (stdout, 失败原因)，二者必有一个为 None。

    失败原因覆盖非零退出（带退出码与 stderr 摘要）和环境异常（二进制缺失、
    超时），调用方据此 fail-open；检测逻辑自身的编程错误不在此吞。
    stdout 一律按文本解码，非法字节替换而非抛错。
    """
    label = " ".join(args[:2])
    try:
        proc = subprocess.run(args, capture_output=True, text=True,
                              errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"{label} 异常: {type(e).__name__}: {e}"
    if proc.returncode != 0:
        return None, (f"{label} 退出码 {proc.returncode}: "
                      f"{' '.join(proc.stderr.split())[:200] or '（无 stderr）'}")
    return proc.stdout, None


# 锁屏界面由 loginwindow 托管：锁屏时 lsappinfo front 给出的就是它（2026-12-07
# 真机锁屏采样）。最初的事故记录写的是「bundleID 为 NULL」，实测是错的——
# -only 输出里的 [ NULL ] 应用名 / bundle path 只是占位符，bundleID 那行有值。
LOCK_SCREEN_BUNDLE_ID = "com.apple.loginwindow"
# CoreGraphics 会话字典里的锁屏标志（未锁屏时这个键整个不存在）
SESSION_LOCKED_KEY = "CGSSessionScreenIsLocked"


def _quartz_screen_is_locked() -> Tuple[Optional[bool], str]:
    """CoreGraphics 会话字典里的锁屏标志。返回 (是否锁屏 或 None, 失败原因)。

    launchd 用的系统 /usr/bin/python3 自带 pyobjc 的 Quartz，Homebrew 的
    python3 没有——不可用时返回 None，由调用方回落 lsappinfo。
    try 块里只有 import 和一次调用，pyobjc 的异常类型又不在标准异常体系内，
    所以宽捕；失败原因会进取证信息，不会静默。
    """
    try:
        import Quartz
        session = Quartz.CGSessionCopyCurrentDictionary() or {}
        return bool(session.get(SESSION_LOCKED_KEY)), ""
    except Exception as e:
        return None, f"Quartz 不可用（{type(e).__name__}: {e}）"


def _front_app() -> Tuple[str, Optional[str], str]:
    """前台应用的 bundleID。返回 (kind, bundle_id, 取证信息)。

    kind="app"：前台是带 bundleID 的应用，bundle_id 即其值（锁屏时是
    loginwindow）；kind="null"：有前台 ASN 但 bundleID 为 NULL 或查询空输出；
    kind="error"：检测通道异常（非零退出/缺失/超时），取证信息是原因。
    """
    out, err = _run_probe(["lsappinfo", "front"])
    if out is None:
        return "error", None, err
    asn = out.strip()
    if not asn:
        return "null", None, "lsappinfo front 无输出（rc=0）"
    out, err = _run_probe(["lsappinfo", "info", "-only", "bundleID", asn])
    if out is None:
        return "error", None, err
    m = re.search(r'bundleID="([^"]+)"', out)
    if m:
        return "app", m.group(1), f"前台 ASN {asn} bundleID={m.group(1)}"
    return "null", None, (f"前台 ASN {asn} 无 bundleID: "
                          f"{' '.join(out.split())[:400] or '（空输出）'}")


def screen_lock_status() -> Tuple[bool, bool, str]:
    """锁屏/熄屏导致 GUI 自动化不可用的检测（调度侧前置闸）。

    返回 (locked, verified, detail)，调度侧据此分三态打日志：
    - locked=True：已锁屏，本轮该中止；
    - locked=False, verified=True：确认未锁屏；
    - locked=False, verified=False：检测通道异常，fail-open 保守照跑。
    verified 单独给出，是因为「没检测成」不能冒充「检测通过」——通道坏了
    还打通过，下次真出锁屏事故时日志会把排查引向歧义。
    detail 是取证信息（两路信号的原始结果，或失败原因）。

    判定信号（2026-12-07 凌晨真机锁屏态采样，Quartz 报已锁时逐字抄的）：
    - 首选 CoreGraphics 会话字典的 CGSSessionScreenIsLocked：直接读会话的
      锁屏标志，不依赖前台是谁；
    - Quartz 不可用（Homebrew python3、调用失败）时回落 lsappinfo：锁屏时
      前台是 loginwindow（bundleID=com.apple.loginwindow）。bundleID 为 NULL
      同判锁屏——保守，这个形态没在真机的前台出现过。
    两路都采集并写进取证信息；结论不一致时以 Quartz 为准并注明。

    2026-12-06 实战：锁屏后被拉起的 Chrome 是无头实例（进程存活、AppleScript
    逻辑窗口可读，但真实窗口 0、无 CGS 连接、永远无法成为前台），saver 连续
    popup_missing 熔断 0 落盘。当晚最初认定的签名是「前台 ASN 的 bundleID
    为 NULL」，实测是错的：-only 输出里的 [ NULL ] 应用名和 bundle path 只是
    占位符，健康应用上同样出现，而 bundleID 那一行在锁屏时有值（loginwindow）。
    按原签名，真锁屏时这里会判「未锁屏」放行。

    语义取舍：
    - 回落路径里「前台 ASN 为空（rc=0）」也判锁屏：窗口服务器给不出真实
      前台，GUI 自动化不可用，宁可中止也不要一轮全熔断的空跑。这个前提
      没有实测支撑，detail 因此带上原始输出，判错时日志里看得见；
    - 检测通道任何异常 → False（fail-open 保守照跑）。误拦的代价（丢整个
      时槽）大于误放的代价（重演一轮锁屏熔断，熔断器本身会止损）。
      「异常」包括 lsappinfo 非零退出：它不抛异常、stdout 为空，不查退出码
      就会落进「空 ASN」分支被当成锁屏——通道系统性退化时每个时槽都会
      静默中止。Quartz 可用时 lsappinfo 的异常只留痕、不改变结论。
    环境再差本函数也不抛出；但只吞环境异常，检测逻辑自身的编程错误照常
    暴露，不做静默 no-op。
    """
    wake_note = "" if wake_display() else "；wake_display 失败"
    quartz_locked, quartz_err = _quartz_screen_is_locked()
    kind, bundle_id, evidence = _front_app()
    if kind == "error":
        if quartz_locked is None:
            return False, False, f"{evidence}；{quartz_err}" + wake_note
        return (quartz_locked, True,
                f"Quartz {SESSION_LOCKED_KEY}={quartz_locked}；"
                f"lsappinfo 通道异常（{evidence}）" + wake_note)
    ls_locked = kind == "null" or bundle_id == LOCK_SCREEN_BUNDLE_ID
    if quartz_locked is None:
        return ls_locked, True, f"{evidence}；{quartz_err}" + wake_note
    detail = f"Quartz {SESSION_LOCKED_KEY}={quartz_locked}；{evidence}"
    if ls_locked != quartz_locked:
        detail += "（Quartz 与 lsappinfo 结论不一致，以 Quartz 为准）"
    return quartz_locked, True, detail + wake_note


def is_daemon_running() -> bool:
    """检查 cua-driver daemon 是否在运行（锚定正则，见 DAEMON_PROC_PATTERN）"""
    try:
        result = subprocess.run(
            ["pgrep", "-f", DAEMON_PROC_PATTERN],
            capture_output=True, text=True, timeout=5
        )
        return result.returncode == 0
    except Exception:
        return False


def init_database():
    """初始化数据库：建表、索引，并对旧库补齐缺失列（向后兼容）

    closing 保证 ALTER 抛 OperationalError（如 'database is locked'，见 F8）
    时连接仍被关闭——避免 raise 跳过 close 造成 fd 泄漏。
    """
    with closing(sqlite3.connect(DB_FILE)) as conn:
        c = conn.cursor()
        c.execute("""
            CREATE TABLE IF NOT EXISTS articles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT UNIQUE NOT NULL,
                title TEXT,
                knowledge_base TEXT,
                extracted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                y_position INTEGER,
                status TEXT DEFAULT 'success',
                obsidian_saved INTEGER DEFAULT 0,
                obsidian_saved_at TEXT,
                published_date TEXT
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_url ON articles(url)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_kb ON articles(knowledge_base)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_obsidian_saved ON articles(obsidian_saved)")
        # 永久不可恢复页（微信拦截页）的标题黑名单：launchd 下拦截页 URL 读不到，
        # 以归一化标题为键（extractor 标记、预检排除；与 articles.status='deleted'
        # 的 URL 键机制互补——saver 侧有 URL 时仍走 mark_deleted）
        c.execute("""
            CREATE TABLE IF NOT EXISTS dead_articles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title_norm TEXT UNIQUE NOT NULL,
                title TEXT,
                reason TEXT,
                url TEXT,
                marked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # saver 跨进程/跨知识库的节流状态（当前仅存风控冷却截止时刻）：
        # 增量更新一轮内逐库调 saver 子进程，验证墙熔断须让后续库立即停开页，
        # 且冷却期要跨 update 运行持续（16:10 撞墙后 17:10 探测、手动补跑也感知）
        c.execute("""
            CREATE TABLE IF NOT EXISTS saver_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        # 连续保存失败计数（终态机制）——见上方 SAVER_FAILURES_DDL 注释
        c.execute(SAVER_FAILURES_DDL)
        # 向后兼容：对已有数据库添加缺失的列
        for col, type_def in [
            ("obsidian_saved", "INTEGER DEFAULT 0"),
            ("obsidian_saved_at", "TEXT"),
            ("published_date", "TEXT"),
        ]:
            try:
                c.execute(f"ALTER TABLE articles ADD COLUMN {col} {type_def}")
            except sqlite3.OperationalError as e:
                # 仅吞 "duplicate column name"（列已存在的预期兼容场景）；
                # 其他 OperationalError（database is locked / disk I/O error / no such table）
                # 必须传播，否则下游 INSERT/SELECT 会在缺列时报 "no such column"，
                # 根因被静默掩盖，难以排查。
                if "duplicate column" in str(e).lower():
                    continue
                raise
        conn.commit()


# ==================== 永久不可恢复页（微信拦截页）共享判定 ====================

# 四类永久不可恢复页（发布者删除 / 平台下架违规内容 / 账号被平台屏蔽 / 作者隐私设置）的拦截文案，
# 单源供保存器（Chrome DOM body）与提取器（ima AX tree 静态文本）共用；行为一致：
# 命中即永久跳过、不计 failed。顺序敏感：首条命中决定 reason（近义文案放一起）。
# 匹配语义：全部子串匹配（k in text，非正则）。
# 修改本表须同步审视调用方：saver._deleted_reason、saver.is_verify_page、
# extractor 幽影失败路径的探测标记。
DELETED_REASON_MAP = (
    # 前 3 条 sentence（整句本身就是强信号，极不可能出现在合法短文本）
    ("该内容已被发布者删除",   "发布者删除"),
    ("此内容因违规已删除",     "违规不可查看"),      # 旧文案
    ("此内容因违规无法查看",   "违规不可查看"),      # 新文案
    # 第 4 条 prefix（「内容无法查看」是通用后缀，前缀对文案微调鲁棒）
    ("此账号已被屏蔽",         "账号被屏蔽"),
    # 第 5 条 prefix（作者把文章设为隐私后非作者读者只见到声明页；实测 body 86 字 <
    # 阈值，2026-12-31 id=4350 取证；前缀对文案微调鲁棒）
    ("根据作者隐私设置",       "作者隐私设置"),
)

# 判定阈值：拦截页正文实测最大 86 字（2026-12-31 id=4350，作者隐私设置页），100 留 +14 余量；
# 实测合法文章最小 496 字，留 ~5 倍边际。阈值是防误杀关键——不得简化成纯
# 关键词匹配（丢阈值 = 误杀合法文章且不可回滚；saver PR#6 review #3 决策 C）。
DELETED_REASON_LEN_THRESHOLD = 100


def detect_deleted_reason(text: str):
    """永久不可恢复页判定：文本短于阈值且含拦截文案 → reason 字符串；否则 None。

    保存器传 Chrome DOM body 文本；提取器传 ima 文章窗口 AX tree 的
    AXStaticText 聚合文本（拦截页 AXDocument 读不到 URL，靠正文形态识别）。
    """
    if not text or len(text) >= DELETED_REASON_LEN_THRESHOLD:
        return None
    for keyword, reason in DELETED_REASON_MAP:    # 顺序敏感：首条命中决定 reason
        if keyword in text:                        # 子串匹配（非正则）
            return reason
    return None


def mark_dead_title(title_norm: str, title: str, reason: str, url: str = "") -> bool:
    """把列表标题记入 dead_articles（提取侧永久跳过，幂等：重复标记保留首次）。

    title_norm 由调用方归一化（normalize_title_for_compare 在提取器，common 不反向
    依赖）。launchd 下拦截页 URL 读不到，故以归一化标题为键、url 尽力而为。
    """
    try:
        with closing(sqlite3.connect(DB_FILE)) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO dead_articles (title_norm, title, reason, url) "
                "VALUES (?, ?, ?, ?)",
                (title_norm, title, reason, url),
            )
            conn.commit()
        return True
    except sqlite3.Error as e:
        print(f"  ⚠️  dead_articles 写入失败: {e}")
        return False


def load_dead_titles():
    """全部已标记永久不可恢复的归一化标题集合（extractor 页级预检/逐卡跳过用）。"""
    try:
        with closing(sqlite3.connect(DB_FILE)) as conn:
            return {r for (r,) in conn.execute("SELECT title_norm FROM dead_articles")}
    except sqlite3.Error:
        return set()


# ==================== saver 风控冷却（验证墙熔断后的跨运行节流）====================

SAVE_WALL_COOLDOWN_KEY = "save_wall_cooldown_until"
# 冷却时长：45 分钟让 16:10 撞墙熔断后，17:10 兜底槽（约 55 分钟后）仍能探测一次；
# 探测再撞墙会再次熔断并重置冷却（每天 ≤2 次探测，每次代价 ~2 篇尝试即止损）。
# 9/27 实测墙持续数小时，探测失败是常态但有界——宁探测勿长封，避免冷却过长拖慢积压消化。
SAVE_WALL_COOLDOWN_MINUTES = 45


def set_save_wall_cooldown(minutes: int = SAVE_WALL_COOLDOWN_MINUTES,
                           now: datetime = None) -> bool:
    """把风控冷却截止时刻写入 saver_state（验证墙熔断时调用）。

    now 可注入供测试。写失败返回 False（冷却写不进去时调用方仍会本轮熔断，
    只是下一轮失去跨运行记忆——降级不失效，与 mark_dead_title 同口径）。
    """
    expiry = (now or datetime.now()) + timedelta(minutes=minutes)
    try:
        with closing(sqlite3.connect(DB_FILE)) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO saver_state (key, value) VALUES (?, ?)",
                (SAVE_WALL_COOLDOWN_KEY, expiry.strftime("%Y-%m-%dT%H:%M:%S")),
            )
            conn.commit()
        return True
    except sqlite3.Error as e:
        print(f"  ⚠️  saver_state 冷却写入失败: {e}")
        return False


def get_save_wall_cooldown_remaining(now: datetime = None) -> int:
    """风控冷却剩余秒数（0 = 无冷却/已过期/状态不可读）。

    值损坏按无冷却处理（fail-open）：冷却只是节流优化，读不出来不该阻断保存。
    """
    try:
        with closing(sqlite3.connect(DB_FILE)) as conn:
            row = conn.execute(
                "SELECT value FROM saver_state WHERE key = ?",
                (SAVE_WALL_COOLDOWN_KEY,),
            ).fetchone()
    except sqlite3.Error:
        return 0
    if not row:
        return 0
    try:
        expiry = datetime.strptime(row[0], "%Y-%m-%dT%H:%M:%S")
    except (TypeError, ValueError):
        return 0
    remaining = (expiry - (now or datetime.now())).total_seconds()
    return max(0, int(remaining))


# ==================== URL 规范化 ====================

def normalize_url(url: str) -> str:
    """
    规范化 URL，去除不影响文章内容的动态参数。

    保证以下性质：
      - 幂等：反复应用得到相同结果
      - 顺序无关：长格式核心参数 (__biz/mid/idx/sn) 任意顺序都规范化到同一结果
      - 无碰撞：不把两条不同 URL 折叠到同一规范形式

    主要处理平台：
      - 微信短格式 (/s/ARTICLE_ID)：去除全部 ? 参数和 # 锚点
      - 微信长格式 (/s?__biz=...&mid=...&idx=...&sn=...)：仅保留四个核心参数并排序
      - 知乎：去除全部动态参数
      - 通用：去除追踪参数（utm_*, ref, source, from, scene, _t, ...），保留其余并排序

    已知限制（不在本层修复）：
      微信短格式 /s/ID 与长格式 /s?__biz=..&mid=.. 指向同一篇文章时，
      在不发起网络请求的前提下无法判定等价。跨形式去重需要在 saver/extractor
      层通过 URL 解析回调或额外索引列处理。

    Args:
        url: 原始 URL

    Returns:
        规范化后的 URL；空输入原样返回
    """
    if not url:
        return url

    # 先去除 #fragment（如微信 #rd），保证所有后续分支不必重复处理
    url = url.split('#', 1)[0]

    # hostname 精确匹配（与 save_article 白名单一致，review PR#12 #2：
    # 子串匹配会让含 mp.weixin.qq.com 的非微信 URL 误入微信规范化分支）
    if urlparse(url).hostname == 'mp.weixin.qq.com':
        # 短格式: /s/ARTICLE_ID — 去除所有查询参数
        if '/s/' in url:
            return url.split('?', 1)[0]

        # 长格式: /s?__biz=...&mid=...&idx=...&sn=...（核心参数按固定顺序规范）
        if '?' in url:
            base, params = url.split('?', 1)
            param_list = params.split('&')
            # 按 (__biz, mid, idx, sn) 固定顺序排列核心参数；
            # 任意输入顺序都映射到同一规范形式（顺序无关性）
            core_order = ('__biz', 'mid', 'idx', 'sn')
            core_params = []
            for key in core_order:
                for p in param_list:
                    if p.split('=', 1)[0] == key:
                        core_params.append(p)
                        break
            if core_params:
                return f"{base}?{'&'.join(core_params)}"
            # 无核心参数：fall through 到通用处理，避免不同 URL 折叠到 bare base
            # （例如 /s?scene=1 与 /s?scene=2 不应都折叠成 /s）

    # 知乎：去除所有动态参数
    if 'zhihu.com' in url:
        return url.split('?', 1)[0]

    # 通用（含上面 fall-through 的微信长格式无核心参数情形）：
    # 去除追踪参数，保留内容参数。两类匹配：
    #   (1) 前缀匹配：仅 'utm_'（行业标准追踪前缀，无歧义）
    #   (2) 精确匹配：'ref'/'source' 等单字追踪参数必须精确匹配，
    #       不能 startswith——否则会误剥 'ref_id'/'source_id' 等内容参数，
    #       导致不同内容的 URL 折叠到同一规范形式 → UNIQUE 约束触发误判重复 → 漏存。
    if '?' in url:
        base, params = url.split('?', 1)
        param_list = params.split('&')
        # 仅 'utm_' 用前缀匹配（无歧义）；其余单字追踪参数用精确匹配
        TRACKING_EXACT = {
            'ref', 'ref_src', 'ref_url',  # 不剥 'ref_id'（内容参数）
            'source', 'from', 'scene', 'sessionid',
            'share', 'clicktime', '_t', 'timestamp',
        }
        kept = []
        for param in param_list:
            key = param.split('=', 1)[0]
            if key.startswith('utm_'):
                continue
            if key in TRACKING_EXACT:
                continue
            kept.append(param)
        kept.sort()
        return f"{base}?{'&'.join(kept)}" if kept else base

    return url


def verify_urls_canonical(db_file=None):
    """
    自检 articles 表所有 URL 是否已规范化。

    用途：normalize_url 改格式后，旧 DB 里的 URL 在新口径下"未规范"，
    下次提取会因 url_exists 匹配不到（旧 URL 与新规范 URL 不同）而
    重复入库。本函数在提取前自检，返回未规范行列表。

    Returns:
      List[Tuple[int, str, str]] — (id, current_url, canonical_url)
      空列表表示所有 URL 已规范。
    """
    db_path = db_file or DB_FILE
    non_canonical = []
    with closing(sqlite3.connect(db_path)) as conn:
        c = conn.cursor()
        c.execute("SELECT id, url FROM articles")
        for aid, url in c.fetchall():
            if not url:
                continue
            canonical = normalize_url(url)
            if canonical != url:
                non_canonical.append((aid, url, canonical))
    return non_canonical


def get_ima_main_window():
    """
    获取 IMA 主窗口（KB 列表窗口），排除文章标签页独立窗口。

    IMA 改版后文章在独立标签页窗口打开（含浏览器地址栏"地址和搜索栏"），与 KB 列表
    主窗口面积相近甚至更大。旧逻辑只按面积 max 会误选面积更大的文章窗口，导致
    navigate_to_kb 在文章窗口里找不到知识库元素 → 0 产出。故需逐一 get_window_state
    排除含地址栏者，再按面积选最大。get_window_state 失败则保留该候选（宁可不排除
    也不误删主窗口）；若全部被排除（异常）则回退到原始候选，避免返回 None 卡死。

    返回: 窗口信息字典 {pid, window_id, bounds, ...} 或 None
    """
    try:
        output = run_cua(["list_windows"])
        data = json.loads(output)
    except Exception as e:
        print(f"  ❌ list_windows 失败: {e}")
        return None

    windows = data.get("windows", [])
    ima_windows = [
        w for w in windows
        if is_ima_app_name(w.get("app_name", ""))
        and w.get("bounds", {}).get("height", 0) > 400
    ]

    if not ima_windows:
        return None

    # 排除文章标签页独立窗口（含浏览器地址栏）；state 读失败则保留候选
    candidates = [w for w in ima_windows if not _is_article_tab_window(w)]
    if not candidates:
        candidates = ima_windows  # 全被识别为文章窗口（异常），回退避免返回 None

    # 选面积最大的窗口（主窗口）
    return max(candidates, key=lambda w: w["bounds"].get("width", 0) * w["bounds"].get("height", 0))


def _is_article_tab_window(window: dict) -> bool:
    """判断是否为文章标签页独立窗口（AX 树含浏览器地址栏"地址和搜索栏"）。

    get_window_state 失败返回 False（不排除：宁保留主窗口候选也不误删）。
    """
    try:
        st = json.loads(cua_call(
            "get_window_state",
            # 纯树模式：本项目不消费截图，且 0.31 起截图需屏幕录制 TCC
            {"pid": window["pid"], "window_id": window["window_id"],
             "include_screenshot": False},
        ))
        # 读即注册：维持全项目「每次读窗后 token 映射换代」不变量（评审 #4）
        remember_window_elements(window["pid"], window["window_id"], st)
        return "地址和搜索栏" in st.get("tree_markdown", "")
    except Exception:
        return False


# ==================== Chrome 环境快照（预检 + 漂移预警） ====================
#
# 背景：2026-08-12 用户切换 Chrome 登录账号后，自动化标签页落到新 Profile，
# 该 Profile 没装 Web Clipper，保存器连续 15 个运行日 0 落盘才被发现。
# 本节提供"环境前提"的可读化：当前 Profile、扩展安装/启用/快捷键注册、输入法。

CHROME_USER_DIR = Path.home() / "Library" / "Application Support" / "Google" / "Chrome"
WEB_CLIPPER_EXT_ID = "cnjifjpddelmedmihgijeibhnjfabmlf"
SNAPSHOT_FILE = Path(__file__).parent / "environment_snapshot.json"

# 会拦截 ⌥(option)+字母 组合的输入法关键字（命中即合成键盘事件到不了 Chrome 扩展层）。
# macOS 内置中文输入法的 layout/bundle 均含这些关键字；ABC/英文不含。
_IME_OPTION_BLOCKING_KEYWORDS = (
    "pinyin", "scim", "tcim",          # 拼音（简/繁）
    "cangjie", "wubi", "sucheng",      # 仓颉/五笔/速成
    "jianyi", "zhuyin", "bopomofo",    # 简易/注音
)


def get_ime_source():
    """当前键盘输入源（如 com.apple.keylayout.PinyinKeyboard），读不到返回 None。"""
    try:
        r = subprocess.run(
            ["defaults", "read", "com.apple.HIToolbox",
             "AppleCurrentKeyboardLayoutInputSourceID"],
            capture_output=True, text=True, timeout=5,
        )
        return r.stdout.strip() if r.returncode == 0 else None
    except Exception:
        return None


def ime_blocks_option_shortcuts(ime_source):
    """中文等 CJK 输入法激活时，⌥+字母 组合在输入法层被消费，合成键盘事件
    （cliclick / CGEventPost）永远到不了应用，⌘⇧ 组合不受影响。
    2026-08-27 实测：SCIM 拼音下 ⇧⌘O 可打开剪藏器、⌥⇧O 无任何响应。"""
    if not ime_source:
        return False
    src = ime_source.lower()
    return any(k in src for k in _IME_OPTION_BLOCKING_KEYWORDS)


def read_chrome_profile_info(chrome_dir=None):
    """读 Local State 返回当前激活 Profile：{dir, name, user}。

    Chrome 的扩展/快捷键按 Profile 隔离，自动化标签页落在激活 Profile 上
    （AppleScript open/make tab 都作用于当前 Profile 的窗口），预检必须
    读激活 Profile 而非 Default。读不到返回 {}（调用方降级处理）。
    """
    base = Path(chrome_dir) if chrome_dir else CHROME_USER_DIR
    try:
        data = json.loads((base / "Local State").read_text())
    except Exception:
        return {}
    profiles = data.get("profile", {})
    last_used = profiles.get("last_used") or "Default"
    info = profiles.get("info_cache", {}).get(last_used, {})
    return {
        "dir": last_used,
        "name": info.get("name", ""),
        "user": info.get("user_name", ""),
    }


def read_web_clipper_status(profile_dir, chrome_dir=None):
    """读指定 Profile 的 Secure Preferences，返回 Web Clipper 状态：
    {installed, enabled, version, commands: {命令名: 快捷键}}。

    enabled 判定：state 缺省视为启用（Chrome 只在禁用时写 state=0），
    且 disable_reasons 为空。文件不可读/无记录 → installed=False。
    """
    empty = {"installed": False, "enabled": False, "version": None, "commands": {}}
    base = Path(chrome_dir) if chrome_dir else CHROME_USER_DIR
    try:
        data = json.loads((base / str(profile_dir) / "Secure Preferences").read_text())
    except Exception:
        return dict(empty)
    ext = data.get("extensions", {}).get("settings", {}).get(WEB_CLIPPER_EXT_ID)
    if not isinstance(ext, dict):
        return dict(empty)
    commands = {}
    for name, cmd in (ext.get("commands") or {}).items():
        key = cmd.get("suggested_key")
        if isinstance(key, dict):
            # manifest 建议键形式 {"default": ..., "mac": ...}
            commands[name] = key.get("mac") or key.get("default") or ""
        else:
            # 字符串形式：用户在 chrome://extensions/shortcuts 自定义绑定后
            # Chrome 会把实际绑定直接写成字符串（真实 Profile 实测）
            commands[name] = key or ""
    enabled = ext.get("state") in (None, 1) and not ext.get("disable_reasons")
    return {
        "installed": True,
        "enabled": enabled,
        "version": (ext.get("manifest") or {}).get("version"),
        "commands": commands,
    }


# 参与漂移对比的键（time 刻意排除——每次运行必然变化，无信号）
_SNAPSHOT_DIFF_KEYS = (
    "chrome_profile_dir", "chrome_profile_name", "chrome_profile_user",
    "clipper_installed", "clipper_enabled", "clipper_version",
    "ime_source",
)


def environment_snapshot(chrome_dir=None):
    """采集一次环境快照（各子项失败不抛异常，值为 None）。"""
    prof = read_chrome_profile_info(chrome_dir)
    snap = {
        "time": datetime.now().isoformat(timespec="seconds"),
        "ime_source": get_ime_source(),
        "chrome_profile_dir": prof.get("dir"),
        "chrome_profile_name": prof.get("name"),
        "chrome_profile_user": prof.get("user"),
    }
    if prof:
        clip = read_web_clipper_status(prof["dir"], chrome_dir)
        snap.update({
            "clipper_installed": clip["installed"],
            "clipper_enabled": clip["enabled"],
            "clipper_version": clip["version"],
        })
    else:
        snap.update({"clipper_installed": None, "clipper_enabled": None,
                     "clipper_version": None})
    return snap


def diff_snapshots(old, new):
    """对比两次快照，返回人读的漂移描述列表（旧快照为空 → 无漂移）。"""
    if not old:
        return []
    return [
        f"{k}: {old.get(k)!r} → {new.get(k)!r}"
        for k in _SNAPSHOT_DIFF_KEYS
        if old.get(k) != new.get(k)
    ]


def save_snapshot_and_report_drift(snapshot_path=None, chrome_dir=None):
    """落盘新快照并与上一份对比。返回 (drifts, snapshot)。

    快照写失败不影响主流程（best effort）；首次运行（无旧快照）drifts 为空。
    """
    path = Path(snapshot_path) if snapshot_path else SNAPSHOT_FILE
    old = {}
    try:
        old = json.loads(path.read_text())
    except Exception:
        pass
    new = environment_snapshot(chrome_dir)
    try:
        # 原子写：先写 tmp 再 os.replace。直接 write_text 若被中断（崩溃/掉电），
        # 会留下空/半截文件，下次运行读到坏 JSON → 当作"首次"→ 漂移基线静默重置。
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(new, ensure_ascii=False, indent=1))
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
    return diff_snapshots(old, new), new


def _ensure_appnap_disabled_for(domain: str, app_label: str, quiet_restart_hint: bool = False) -> bool:
    """确保指定 app 的 AppNap 已禁用（NSAppSleepDisabled=1）。

    实测（2026-08-03 Obsidian）：设置后后台 5 分钟 + 最小化，quick_clip 触发后
    2s 落盘（对比 8/2 未设置时 17 分钟延迟）。2026-09-17 起也用于 ima——新版 ima
    的 web AX 会被系统回收成「仅菜单栏」（App Nap 类挂起），提取/导航在此态下
    每卡可磨 8-10 分钟（见 ima_ax_extractor.ax_tree_menu_bar_only）。

    幂等：已设置时 no-op 返回 True；未设置时 defaults write 返回 False。

    日志统一在函数内部处理：已设置=无日志；刚写入=提示重启（quiet_restart_hint
    可抑制，launch 场景紧接着 open 新进程自动生效）；失败=错误；超时=警告。

    Returns:
      True = defaults 已是 1
      False = 本次刚写入 / 写入失败 / 超时
    """
    try:
        result = subprocess.run(
            ["defaults", "read", domain, "NSAppSleepDisabled"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0 and result.stdout.strip() == "1":
            return True  # 已设置
        # 未设置：写入（review v4 #3：检查 returncode）
        write_result = subprocess.run(
            ["defaults", "write", domain, "NSAppSleepDisabled", "-bool", "YES"],
            capture_output=True, text=True, timeout=5,
        )
        if write_result.returncode != 0:
            err = write_result.stderr.strip() or "exit {}".format(write_result.returncode)
            print("❌ defaults write NSAppSleepDisabled({}) 失败: {}".format(app_label, err), flush=True)
            return False
        # review PR#11 #2：日志全函数内部，按 quiet_restart_hint 控制是否打印"建议重启"
        if not quiet_restart_hint:
            print("⚠️ NSAppSleepDisabled 本次刚写入，当前 {} 进程未带标志。".format(app_label), flush=True)
            print("   建议重启该应用（quit + open）让设置生效。", flush=True)
        return False
    except (subprocess.TimeoutExpired, OSError) as e:
        print("⚠️ defaults read/write 失败（{}）".format(e), flush=True)
        return False


def ensure_appnap_disabled(quiet_restart_hint: bool = False) -> bool:
    """确保 Obsidian 的 AppNap 已禁用（NSAppSleepDisabled=1）。详见 _ensure_appnap_disabled_for。"""
    return _ensure_appnap_disabled_for("md.obsidian", "Obsidian", quiet_restart_hint)


def ensure_ima_appnap_disabled(quiet_restart_hint: bool = False) -> bool:
    """确保 ima 的 AppNap 已禁用（com.tencent.imamac）。

    背景（2026-09-17）：新版 ima web AX 被系统回收成仅菜单栏后，提取器对脱落窗口
    的每次 AX 走查耗满 run_cua 30s 超时，表现为整轮「卡死」（实测一张卡 10 分钟
    无进展）。App Nap 挂起是头号嫌疑，对齐 Obsidian 的成熟方案。"""
    return _ensure_appnap_disabled_for("com.tencent.imamac", "ima", quiet_restart_hint)
