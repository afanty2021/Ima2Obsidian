#!/usr/bin/env python3
"""
IMA AI 知识库文章 URL 提取器 — AX Tree 版本

基于 cua-driver daemon + get_window_state + element_token 的精确提取方案。
利用 AX 树中文章卡片的固定结构（标题 + "公众号" + 作者名）精确识别文章，
通过 element_token（0.31+，index 回退 ≤0.8）+ AXPress 点击打开文章，AXDocument 提取 URL。

依赖:
  - cua-driver daemon 运行中 (cua-driver serve)
  - IMA (ima.copilot) 已打开并位于 AI 知识库列表页
  - 辅助功能权限已授权
"""

import argparse
import asyncio
import json
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime
import subprocess
import sys
import time
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

# 导入公共模块
import ima_common
from ima_common import (
    DB_FILE, CUA_DRIVER, IMA_APP_NAME, is_daemon_running, init_database,
    get_ima_main_window, find_cliclick, is_ima_app_name,
    detect_deleted_reason, mark_dead_title, load_dead_titles,
    cua_call, cua_click, cua_element_action, cua_bring_to_front,
    ima_is_frontmost,
    remember_window_elements, element_token_for, driver_error_code,
    rotate_cua_session,
    normalize_url, RESULT_PREFIX,
)

# ==================== 配置 ====================

WAIT_CLICK_LOAD = 3.0
WAIT_AFTER_CLOSE = 1.5
WAIT_SCROLL = 2.0
WAIT_ACTIVATE = 0.5

MAX_PAGES = 65
# 连续已存在早停阈值。语义（2026-09-17 起）：每页先做标题预检，全部命中直接停；
# 有未知候选的页整页走完，本阈值放宽为「候选数 + MAX_CONSECUTIVE_SEEN」，
# 仅作候选全为误报（标题匹配系统性失准）时的保险丝
MAX_CONSECUTIVE_SEEN = 2
# 连续「有候选但零新增」走查页数上限：标题预检与 DB 标题系统性失配时的止损线
MAX_ZERO_NEW_WALK_PAGES = 3
# 补扫模式（--stop-on-known）的降级告警：走查在「疑似未知候选点开后零新增」处
# 早停（连续已存在早停 / 零新增熔断），没走到「整页此前已入库」的正常停止点。
# 两处早停在补扫模式下都打印——标题系统性失配时补扫会停在缓存窗口内，窗口外
# 的更早条目本轮未覆盖且不计失败，没有这行日志就无从发现
_RESCAN_EARLY_STOP_WARNING = (
    "  ⚠️  补扫提前停止：疑似未知候选逐一点开后零新增，未走到「整页此前已入库」的"
    "正常停止点。若为 AX 卡片标题与库内标题系统性失配，缓存窗口外的更早条目本轮"
    "未被覆盖（不计失败、不触发 17:10 补扫）")
# 单库提取中 AX 脱落自愈（重启 ima + 重新导航）的次数上限，耗尽才中止本库
MAX_WEDGE_RESTARTS_PER_KB = 5
# 单库轻量复活（换 session / hide+show / 最小化往返，秒级、原位续走）次数上限；
# 与上面的重启自愈双轨记账——轻量便宜可宽，重启昂贵保持收紧
MAX_LIGHT_REVIVES_PER_KB = 20
# 单轮运行内同一标题允许的 URL 提取失败次数上限：分页重叠会让同一张失败卡在
# 每个页迭代都被重试（2026-09-21 实证单篇违规文磨 17 次 × ~1.5 分钟）。cap=2
# 仍给 AX 瞬时故障一次跨页翻案机会；永久性失败（微信拦截页）另走 dead 标记。
MAX_CARD_ATTEMPTS_PER_RUN = 2
# 点击后校验"打开的是本篇"的最大尝试次数（含首次点击；失败即重试点击）
CLICK_VERIFY_ATTEMPTS = 3


_CLICLICK_PATH = find_cliclick()


# ==================== 幻影跳过防护 ====================
#
# 2026-09-17 实证（英语教与学 首屏第 2 篇不在库却报"已存在"）：点击未生效/未切换时，
# extract_url_ax 读到旧文章标签页的 URL，url_exists 误判"已存在"计入连续命中，
# 两连即触发 MAX_CONSECUTIVE_SEEN 早停——列表顶部真新文章被静默跳过。
# 因此点击后必须先确认打开的是本篇，幻影 URL 绝不进入 url_exists。

# 列表标题 vs 文章页标题常有空白/标点/前后缀微差，比较前统一剥离
_TITLE_COMPARE_NOISE = re.compile(
    r"[\s「」『』“”‘’\"'《》【】()\[\]（）·：:，,。．、！!？?\-—–~～*…]+"
)


def normalize_title_for_compare(title: Optional[str]) -> str:
    """剥离空白与中英文标点后转小写，供标题容错比较。"""
    return _TITLE_COMPARE_NOISE.sub("", title or "").lower()


def is_same_article_page(
    list_title: Optional[str],
    page_title: Optional[str],
    url: Optional[str],
    prev_url: Optional[str],
) -> bool:
    """判断点击后打开的文章页是否就是列表里点的那篇。

    - page_title 非空：归一化后相等，或短方(≥6字)为长方子串（容忍截断/前后缀差异）。
    - page_title 为空（AXDocument 未就绪；launchd 下 osascript 读 AX 被 TCC 拦截，
      extract_title_ax 恒 None）：退化为 URL 基线——与上一篇已验证 URL 相同即判幻影，
      不同则放行。首篇无基线可被会话残留标签页漏过，但该卡失败路径的
      cmd_w_close(None) 会关闭任意残留标签页，且单发幻影不足以触发早停。
    """
    norm_page = normalize_title_for_compare(page_title)
    if not norm_page:
        return bool(url) and url != prev_url
    norm_list = normalize_title_for_compare(list_title)
    if norm_page == norm_list:
        return True
    short, long_ = sorted((norm_page, norm_list), key=len)
    return len(short) >= 6 and short in long_


def ax_tree_menu_bar_only(md: str) -> bool:
    """AX 树是否已脱落成「仅菜单栏」形态（有 AXMenuBar 而 AXStaticText 为 0）。

    2026-09-17 实证：新版 ima 的 web AX 会被 macOS 回收（App Nap 类机制）成
    仅菜单栏，element_count 仍 >100（菜单 265 项），数量阈值区分不了；此态下
    点击按在死元素上、状态读取耗满 run_cua 30s 超时，每张卡可磨 8-10 分钟。
    空 md 视为未知，不算脱落（不误触发中止）。"""
    return bool(md) and "AXMenuBar" in md and "AXStaticText" not in md


def _read_main_window_md() -> str:
    """读主窗口 AX markdown（脱落探测用）；失败返回空串（视为未知）。

    注意非真正廉价：脱落态下 get_window_state 可耗满 30s 超时，探测成本
    与一次真实读取同量级——探测价值在于省掉「点击+等载+读 URL」整链。"""
    try:
        w = get_ima_main_window()
        if not w:
            return ""
        st = get_window_state(w["pid"], w["window_id"])
        return (st or {}).get("tree_markdown", "")
    except Exception:
        return ""


# ==================== wedge 轻量复活梯级（Phase 2）====================
#
# 梯级组成刻意阻塞于 Phase 1 实验（wedge_lab.py，计划 Task 1 Step 6）：
# 初值只含 R0；R1（hide+show）/R2（最小化往返）待实验结论定稿，生产通道
# 须走 cliclick 键（Cmd+H/Cmd+M，与生产 cmd-W 同通道）或经 launchd 验证的
# osascript（计划 Task 1 Step 6 门槛，评审 I1——交互式实验通过 ≠ launchd
# 通过）。实验后仅改 _LIGHT_REVIVE_RUNGS 列表即可插入/排序 rung，不改
# _light_revive 本体。
#
# rung 契约：(pid, window_id, kb_name) -> Optional[(pid, window_id)]——
# 执行一类复活动作并返回复活后主窗句柄（动作失败/定位不到窗口返回 None）；
# 函数可带 rung_label 属性作日志标识（缺省用 __name__）。健康校验
# （state 健康 + KB 漂移守卫 + parse 非空）统一由 extract_articles 内的
# _light_revive 完成，rung 不自带校验。

# R0 session 标签递增序号：防轮换回旧标签（旧标签的驱动端缓存可能仍活着）
_SESSION_ROTATE_SEQ = 0


def _light_rung_r0(pid, window_id, kb_name):
    """R0：主动轮换 cua session 标签（秒级、不动 app 进程、不换窗口身份）。

    驱动端按 session 缓存窗口/元素快照（fab34eb 语义），换标签强制下一读
    全量重建——直接检验「wedge 载体在 driver 侧缓存」假说。R0 的动作只
    作用于 driver 侧、窗口身份不变：直接返回传入句柄，刻意不做机身内重
    枚举——get_ima_main_window 对每个候选窗做默认 30s 超时的 state 读
    （_is_article_tab_window），脱落态单次可挂满 30s，恰在 R0 失败形态
    （系统级死亡）下最需要界（终审 I-1：最坏单次失败 R0 ≈ 10+30×候选+10，
    与要消除的重启成本同量级）。成功后的统一刷新由调用点的
    _heal_and_refresh 负责（复活成功即树健康，枚举读快）；句柄意外 stale
    时 10s 有界校验读返 None → 回落重启＝现状。若 wedge_lab 实验显示新
    session 下窗口身份会变（identity_changed），rung 定稿时须补轻量重
    枚举（list_windows + 面积，不带逐窗 state 读）。
    """
    global _SESSION_ROTATE_SEQ
    _SESSION_ROTATE_SEQ += 1
    rotate_cua_session(f"ima-{os.getpid()}-{_SESSION_ROTATE_SEQ}")
    return pid, window_id


_light_rung_r0.rung_label = "R0"

# 复活梯级（有序：先试胜出概率高/成本低的 rung）。R1/R2 插槽见上方注释。
_LIGHT_REVIVE_RUNGS = [_light_rung_r0]


# ==================== URL 规范化 ====================

# ==================== 数据库 ====================

def _is_wechat_url(url: str) -> bool:
    """判断 URL 是否为允许写入/参与去重的微信公众号文章地址。"""
    return urlparse(url).hostname == "mp.weixin.qq.com"

def url_exists(url: str) -> bool:
    if not _is_wechat_url(url):
        return False
    # 使用规范化后的 URL 进行去重检查
    normalized_url = normalize_url(url)
    with closing(sqlite3.connect(DB_FILE)) as conn:
        c = conn.cursor()
        c.execute("SELECT 1 FROM articles WHERE url = ? LIMIT 1", (normalized_url,))
        return c.fetchone() is not None


def save_article(url: str, title: str, kb: str,
                 published_date: Optional[str] = None) -> bool:
    # 白名单：只接受微信公众号文章（hostname 精确匹配 mp.weixin.qq.com）。
    # 排除 IMA 界面公告等非文章卡片被误识别（如"copilot 功能上线"→ github.com）。
    # 用 hostname 精确匹配而非子串（review PR#12 #5：子串可被
    # /path?redirect=mp.weixin.qq.com 绕过）。若未来知识库含其他平台文章，扩展此检查。
    if not _is_wechat_url(url):
        print("  ⚠️  跳过非微信 URL（疑似非文章卡片）：{}".format(url[:60]))
        return False
    try:
        # 使用规范化后的 URL 进行保存
        normalized_url = normalize_url(url)
        # closing 保证异常路径也关闭连接（避免长提取任务里 fd 泄漏）
        with closing(sqlite3.connect(DB_FILE)) as conn:
            c = conn.cursor()
            # published_date（YYMMDD）：AX 路径读不到发布时间，恒为 None；IDB 快速
            # 提取器（ima_idb_extractor）同口径入库时可带值。已存在的行不被覆盖
            c.execute("""
                INSERT OR IGNORE INTO articles
                    (url, title, knowledge_base, status, published_date)
                VALUES (?, ?, ?, 'success', ?)
            """, (normalized_url, title, kb, published_date))
            conn.commit()
        return True
    except Exception as e:
        print(f"  ⚠️  保存失败: {e}")
        return False


def get_stats() -> Dict:
    with closing(sqlite3.connect(DB_FILE)) as conn:
        c = conn.cursor()
        c.execute("SELECT COUNT(*) FROM articles")
        total = c.fetchone()[0]
        c.execute("SELECT COUNT(DISTINCT knowledge_base) FROM articles")
        kb_count = c.fetchone()[0]
    return {"total": total, "kb_count": kb_count}


# ==================== cua-driver ====================

def run_cua_call(tool: str, params: Dict, timeout: int = 30) -> Optional[Dict]:
    """
    调用 cua-driver tool，统一处理三种成功响应与失败：

      - JSON 输出 → 解析为 dict
      - 非 JSON 文本（如 click 的纯文本回复）→ 包装为 {"raw": ...}
      - 空/仅空白输出（click/scroll 成功时常如此）→ 返回 {}（视为成功，无 payload）
      - cua_call 抛 RuntimeError（非零退出码）→ 返回 None（调用方据此判失败）
      - cua_call 抛 subprocess.TimeoutExpired（cua-driver 超时）→ 返回 None
        历史问题：旧实现只捕 RuntimeError，TimeoutExpired 穿透到 extractor main
        把整个提取流程崩掉（cua-driver 卡死场景）。

    历史问题：旧实现把空输出当作"无返回"返回 None，导致 click_element 在
    cua-driver 静默成功时误判失败，触发不必要的 AX Tree re-fetch。
    """
    global _LAST_DRIVER_ERROR_CODE
    _LAST_DRIVER_ERROR_CODE = None
    try:
        output = cua_call(tool, params, timeout=timeout)
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        # 带上驱动侧结构化错误码（stdout 里）：裸 "exit 1" 曾把
        # screenshot_context_missing 藏了一整轮（2026-10-01）。错误码两种
        # 形状并存（顶层 code / refusal.code），统一走 ima_common 解析；
        # 解析不到码时打印原文截断——stdout 是唯一诊断载体（max 评审 #2）
        code = driver_error_code(e)
        # 码另存模块级：run_cua_call 内部吞异常返回 None，x/y 兜底滚动等
        # 调用方拿不到 e——滚动能力熔断（见 _SCROLL_CAP_STREAK）凭它判签名
        _LAST_DRIVER_ERROR_CODE = code or None
        raw = (getattr(e, "stdout", None) or "").strip()
        suffix = f" [{code}]" if code else (f" [raw: {raw[:120]}]" if raw else "")
        print(f"  ⚠️  cua-driver call {tool} 失败{suffix}: {e}")
        return None

    stripped = output.strip()
    if not stripped:
        # 空 stdout + exit 0：cua-driver 已成功执行，仅无 stdout 输出（click/scroll 常见）
        return {}
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        # 非 JSON 文本（如 click 返回的 "clicked"），视为成功并包装
        return {"raw": stripped}


def get_window_state(pid: int, window_id: int) -> Optional[Dict]:
    # include_screenshot=False：提取只解析树，截图从未被用过；纯树模式还把
    # TCC 依赖收窄到辅助功能一项（0.31 起截图走屏幕录制授权，换 App 身份
    # 会失效——2026-10-01 迁移实测）
    state = run_cua_call("get_window_state", {
        "pid": pid, "window_id": window_id, "include_screenshot": False,
    })
    if state is not None:
        # 新快照取代旧快照：立刻刷新该窗口的 index→token 映射，后续
        # click_element 凭此换 token（0.31+），0.8 无 token 走 index 回退
        remember_window_elements(pid, window_id, state)
    return state


def click_element(pid: int, window_id: int, element_index: int) -> bool:
    try:
        cua_click(pid, window_id, element_index)
        return True
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        print(f"  ⚠️  cua-driver click 失败: {e}")
        return False


# 定向滚轮的窗口局部坐标缓存（单窗口尺寸整个会话恒定，算一次即可）；
# 按 window_id 键控——同会话换窗口/重开窗口时不得复用旧尺寸
_SCROLL_LOCAL_COORDS: dict = {}
# (pid, window_id) -> (element_index, element_token)：列表滚动区的 AXScrollArea
# 缓存。token 与注册表比对——读窗换代后不匹配即作废重找（index 会随快照漂移，
# 不得单凭 index 复用）
_SCROLL_AREA: dict = {}

# 滚动能力缺失签名与快速熔断（2026-12-04）：0.31 纯树模式（include_screenshot:
# False 去屏幕录制依赖）下，x/y 坐标兜底滚动永远建不了 screenshot context，
# 连败恒为 screenshot_context_missing。这是授权/驱动级缺失，重启自愈治不了
# （本机实测 10-22 起 scroll 全灭，12-04 一轮 5 连重启 8 分钟仅得缓存窗口内
# 6 篇——那些条目 IDB 本可覆盖）。同签名连败跨自愈仍在 → 快速优雅中止，
# 不再烧重启风暴。熔断条件刻意保守（见页循环）：阈值 ≈ 两轮完整 burst，
# 且至少已自愈重启 1 次（证明重启无效），其余情形维持既有 wedge 路径。
SCROLL_CAPABILITY_LOSS_CODE = "screenshot_context_missing"
_SCROLL_CAP_ABORT_STREAK = 20
_SCROLL_CAP_STREAK = 0    # 连续同签名滚动失败计数（滚动成功或换签名即清零）
# run_cua_call 最近一次失败的结构化错误码（其内部吞异常，码须另存供回读）
_LAST_DRIVER_ERROR_CODE: Optional[str] = None


def _note_scroll_fail(driver_code: Optional[str]) -> None:
    """记录一次滚动失败：能力签名连败 +1，其余失败（或换签名）清零。"""
    global _SCROLL_CAP_STREAK
    _SCROLL_CAP_STREAK = (_SCROLL_CAP_STREAK + 1
                          if driver_code == SCROLL_CAPABILITY_LOSS_CODE else 0)


def _note_scroll_ok() -> None:
    global _SCROLL_CAP_STREAK
    _SCROLL_CAP_STREAK = 0


def _scroll_local_coords(window_id: int) -> dict:
    """取定向滚轮的窗口局部坐标：宽度中点、y≈45%（列表区，避开左侧 KB 侧边栏）。"""
    cached = _SCROLL_LOCAL_COORDS.get(window_id)
    if cached:
        return cached
    width, height = 1400, 900  # 兜底（自动化窗口长期为 1512x949）
    try:
        wins = json.loads(ima_common.run_cua(["list_windows"]))["windows"]
        for w in wins:
            if w.get("window_id") == window_id:
                b = w.get("bounds", {})
                width, height = b.get("width", width), b.get("height", height)
                break
    except Exception:
        pass
    _SCROLL_LOCAL_COORDS[window_id] = {"x": int(width * 0.5), "y": int(height * 0.45)}
    return _SCROLL_LOCAL_COORDS[window_id]


def scroll_down(pid: int, window_id: int, amount: int = 3):
    """向下滚一档列表区。0.31 双路径，token 优先（纯树正路）：

    - element_token 定向滚轮（首选）：0.31 的窗口坐标 x/y 路径锚定截图坐标系，
      纯树模式（include_screenshot:false 去屏幕录制依赖）永远建不了 screenshot
      context（2026-10-01 实测 screenshot_context_missing 连败）；定向滚轮同样
      接受 element_token，对准 AXScrollArea 即可。token 取自注册表当前快照
      （页解析读窗时登记），突发连滚（调用方 10 连发）零额外读窗；快照换代
      （token 不再匹配缓存）才重读重找。0.8 回滚态注册表无 token，自动走
      element_index 路径（0.8 原生）。
    - x/y 坐标滚轮（兜底）：树里找不到 AXScrollArea 时保留 0.8 时代形状；
      0.31 上会 screenshot_context_missing 失败，但仅打印不致命。
    """
    cached = _SCROLL_AREA.get((pid, window_id))
    if cached is not None:
        idx, tok = cached
        # token 仍是当前快照的（无读窗换代）→ 直接滚，不重读
        if element_token_for(pid, window_id, idx) == tok:
            try:
                cua_element_action(
                    "scroll", pid, window_id,
                    element_index=idx, element_token=tok,
                    extra={"direction": "down", "amount": amount},
                )
                _note_scroll_ok()
                return True
            except (RuntimeError, subprocess.TimeoutExpired) as e:
                print(f"  ⚠️  cua-driver token scroll 失败: {e}")
                # 缓存必须作废：守护进程重启（session/快照全亡）后注册表
                # 不自清，缓存比对恒通过 → 本页 10 连发全败且零重读，
                # 静默卡到下一页顶（max 评审 #3）。pop 后下轮重读自愈
                _SCROLL_AREA.pop((pid, window_id), None)
                _note_scroll_fail(driver_error_code(e) or None)
                return False

    state = get_window_state(pid, window_id)  # 读即注册，token 与快照同步
    el = None
    for wanted in ("ScrollArea", "WebArea"):
        # ScrollArea 优先；ima 实测（10/1）列表页树里没有 AXScrollArea——嵌套
        # overflow 滚动区在 AX 里是 AXWebArea 根（带 scrolltovisible 动作），
        # 定向滚轮落元素屏幕点位，实机验证内容区可滚
        for cand in (state or {}).get("elements") or []:
            if wanted in str(cand.get("role", "")):
                el = cand
                break
        if el is not None:
            break
    if el is not None:
        _SCROLL_AREA[(pid, window_id)] = (el["element_index"],
                                          el.get("element_token"))
        try:
            cua_element_action(
                "scroll", pid, window_id,
                element_index=el["element_index"],
                element_token=el.get("element_token"),
                extra={"direction": "down", "amount": amount},
            )
            _note_scroll_ok()
            return True
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            print(f"  ⚠️  cua-driver token scroll 失败: {e}")
            _SCROLL_AREA.pop((pid, window_id), None)  # 同上：失败不作废会卡死本页
            _note_scroll_fail(driver_error_code(e) or None)
            return False

    # 兜底：0.8 时代的窗口坐标路径（0.31 纯树模式下会失败，仅打印）
    coords = _scroll_local_coords(window_id)
    result = run_cua_call("scroll", {
        "pid": pid,
        "window_id": window_id,
        "direction": "down",
        "amount": amount,
        **coords,
    })
    if result is None:
        # 签名取 run_cua_call 另存的错误码（其内部吞异常，e 拿不到）
        _note_scroll_fail(_LAST_DRIVER_ERROR_CODE)
        return False
    _note_scroll_ok()
    return True


# ==================== AppleScript ====================

def activate_ima():
    # 5s 超时必须吞：IMA 忙时 activate 挂满预算，TimeoutExpired 穿透会炸整轮
    # 提取（2026-09-16 error log 同款死法）；激活失败由调用方 AX 探测兜底
    try:
        subprocess.run(
            ["osascript", "-e", 'tell application "ima.copilot" to activate'],
            capture_output=True, timeout=5
        )
    except subprocess.TimeoutExpired:
        print("  ⚠️  osascript activate 超时（降级继续）")
    time.sleep(WAIT_ACTIVATE)


def extract_url_ax(pid: int = 0, window_id: int = 0) -> Optional[str]:
    """用 cua-driver 读标签页窗口地址栏 AXTextField 的文章 URL。

    launchd 后台 osascript（System Events 读 AXDocument）无 Accessibility 权限（-25211），
    故改用 cua-driver（com.trycua.driver，已授权 Accessibility）。
    新版 IMA：文章在独立标签页窗口打开，地址栏 AXTextField 含完整 URL。
    流程：bring_to_front 前台化 → 遍历 IMA 大窗口 get_window_state → 找含 http 的 AXTextField。
    pid/window_id 保留兼容调用点。失败返回 None，不 fallback 到正文链接（避免错误数据）。
    """
    import re
    # 前台化 IMA（标签页窗口需前台，cua-driver 才能读到地址栏 AX）
    mw = get_ima_main_window()
    if mw and mw.get("pid") and not cua_bring_to_front(mw["pid"], mw["window_id"]):
        print("  ⚠️  extract_url_ax bring_to_front 失败（AX 读窗降级继续）")
    time.sleep(1.0)
    # 地址栏 AXTextField 失焦只显示域名，聚焦(click)后才显示完整 URL。
    # 遍历找标签页窗口(含"地址和搜索栏") → click 地址栏聚焦 → 重读完整 URL。
    for attempt in range(3):
        try:
            wins = json.loads(ima_common.run_cua(["list_windows"]))["windows"]
        except Exception as e:
            print(f"  ⚠️  extract_url_ax list_windows 失败: {e}")
            return None
        for w in wins:
            if not is_ima_app_name(w.get("app_name", "")):
                continue
            if w.get("bounds", {}).get("height", 0) <= 200:
                continue
            st = get_window_state(w["pid"], w["window_id"])
            if st is None:
                continue
            md = st.get("tree_markdown", "")
            if "地址和搜索栏" not in md:
                continue  # 非标签页窗口（如 KB 列表主窗口）
            m_addr = re.search(r'\[(\d+)\] AXTextField.*地址和搜索栏', md)
            if not m_addr:
                continue
            # click 地址栏聚焦
            if not click_element(w["pid"], w["window_id"], int(m_addr.group(1))):
                continue
            time.sleep(1.0)
            # 重读：聚焦后 AXTextField = 完整 URL
            st2 = get_window_state(w["pid"], w["window_id"])
            if st2 is None:
                continue
            for line in st2.get("tree_markdown", "").split("\n"):
                if "AXTextField" in line:
                    m_url = re.search(r'AXTextField\s*=\s*"(https?://[^"]+)"', line)
                    if m_url and "chrome://" not in m_url.group(1):
                        return m_url.group(1)
        time.sleep(1.5)
    return None


def close_all_article_tabs(max_tabs: int = 5) -> int:
    """关闭所有文章标签页，返回关闭数（探测不到标签页立即返回 0）。

    中断/幻影重试会留下残留标签页，而 extract_url_ax 按 list_windows 顺序读
    第一个含地址栏的窗口——残留标签页排在前面时，校验循环每次都读到旧 URL、
    每次都判幻影，表现为「永远卡在同一篇文章」（2026-09-17 学困生 实证：
    上一轮 Ctrl+C 残留的标签页让下一轮所有卡片幻影化）。
    幻影重试前与走库开始时调用本函数，保证「点击后唯一打开的标签页」无歧义。
    """
    closed = 0
    consecutive_declines = 0
    for _ in range(max_tabs):
        if extract_url_ax() is None:
            break
        # cmd_w_close 返回 False = frontmost 闸拒绝发键（标签未关），不得计入
        # 关闭数；单次焦点抖动给一次重探测机会，连续 2 次闸拒说明 IMA 已失焦
        # 无法抢回（如退出窗口期），提前退出避免 5 轮 ~3 分钟有界空转（评审 M3）
        if cmd_w_close():
            closed += 1
            consecutive_declines = 0
        else:
            consecutive_declines += 1
            if consecutive_declines >= 2:
                break
    return closed


def extract_title_ax() -> Optional[str]:
    """从文章窗口标题提取标题（仅对含 http AXDocument 的窗口，避免误取列表窗口标题）"""
    script = '''
tell application "System Events"
    tell process "ima.copilot"
        set wCount to count of windows
        repeat with i from 1 to wCount
            try
                set docUrl to value of attribute "AXDocument" of window i
                if docUrl is not missing value and docUrl starts with "http" then
                    set wTitle to title of window i
                    if wTitle is not "" then
                        return wTitle
                    end if
                end if
            end try
        end repeat
    end tell
end tell
return ""
'''
    try:
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, text=True, timeout=5
        )
        title = result.stdout.strip()
        # Electron 恒给窗口标题追加 " - ima.copilot" 后缀，剥离得到干净文章标题
        # （http AXDocument 门控已确保只取文章窗口，无需再按 app 名过滤）
        suffix = " - ima.copilot"
        if title.endswith(suffix):
            title = title[: -len(suffix)].strip()
        return title if title else None
    except Exception:
        return None


def _probe_article_window_md() -> str:
    """只读聚合 ima 标签页窗口（含「地址和搜索栏」）的 AX 静态文本——
    幽影失败后的微信拦截页（违规/发布者删除/账号屏蔽）探测用。

    与 extract_url_ax 同一窗口选择口径，但不点击、不聚焦（拦截页无需聚焦地址栏）。
    launchd 下后台 AX 可能被回收成仅菜单栏（读不到正文）→ 返回空文本 → 不标记，
    退回普通失败路径（fail-safe：宁可漏标记每天重试，不可误标正常文章）。"""
    try:
        activate_ima()
        time.sleep(WAIT_ACTIVATE)
        wins = json.loads(ima_common.run_cua(["list_windows"]))["windows"]
    except Exception:
        return ""
    parts = []
    for w in wins:
        if not is_ima_app_name(w.get("app_name", "")):
            continue
        if w.get("bounds", {}).get("height", 0) <= 200:
            continue
        try:
            # include_screenshot=False + 读后注册：与其余读窗点同一纪律——纯树
            # 模式不依赖屏幕录制授权（评审 Important #2），注册保证「最后一次
            # 读窗」始终是注册表内容，后续任何对该窗的元素动作不会拿 stale token
            st = json.loads(cua_call("get_window_state",
                                     {"pid": w["pid"], "window_id": w["window_id"],
                                      "include_screenshot": False}))
            remember_window_elements(w["pid"], w["window_id"], st)
        except Exception:
            continue
        md = st.get("tree_markdown", "")
        if "地址和搜索栏" in md:
            parts.append(md)
    return "\n".join(parts)


def _detect_dead_page_reason() -> Optional[str]:
    """对当前打开的文章页做永久不可恢复判定：AXStaticText 聚合后过共享词表。

    阈值与词表与保存器 _deleted_reason 同源（ima_common），防误杀语义一致。"""
    md = _probe_article_window_md()
    if not md:
        return None
    texts = re.findall(r'AXStaticText\s*=\s*"([^"]*)"', md)
    return detect_deleted_reason("".join(texts))



def cmd_w_close(article_url: Optional[str] = None, max_retries: int = 2) -> bool:
    """Cmd+W 关闭当前文章标签页，校验+重试，返回是否确认关闭。

    keystroke 依赖 ima.copilot 在前台焦点；提取流程多为 cua-driver 后台点击打开
    文章（不激活 IMA），Cmd+W 常因焦点不在 IMA 而失效，导致标签页堆积。故先尝试
    后台 keystroke，校验失败再激活 IMA 重试。

    发键前置闸（2026-10-18 修复）：cliclick 是会话级全局键，activate 是
    fire-and-forget——IMA 重启/退出窗口期焦点在访达时盲发会把 Esc+Cmd+W
    打进访达（当日实证 12 次）。故每次发键前用 ima_is_frontmost() 验证，
    不过则再激活复查一次，仍不过跳过发键（残留标签由 close_all_article_tabs
    / 下轮运行兜底清理）。

    校验判据：传入 article_url 时，关闭后 extract_url_ax() 不再返回该 URL 即视为
    已关闭（实测 IMA 关闭文章标签后 AXDocument 立即变 None）。未传时用"仍有任意
    文章标签"判据（extract_url_ax() 非 None），保证 URL 提取失败时也校验+激活
    重试，避免标签堆积。
    """
    def send_cmd_w():
        # extract_url_ax 点击地址栏读取完整 URL 后，地址栏（AXTextField）保留键盘焦点。
        # 先发 Escape 让地址栏失焦（焦点回到网页内容区），再发 Cmd+W。
        # 用 cliclick（CGEventPost）替代 osascript keystroke——osascript 在 launchd
        # 后台被 TCC 拦截（与 saver close_tab 同理），cliclick 有 Accessibility 授权。
        if _CLICLICK_PATH:
            subprocess.run(
                [_CLICLICK_PATH, "kp:esc"],
                capture_output=True, timeout=5
            )
            subprocess.run(
                [_CLICLICK_PATH, "kd:cmd", "t:w", "ku:cmd"],
                capture_output=True, timeout=5
            )
        else:
            # 降级：osascript keystroke（仅交互式终端可用，launchd 下 TCC 拦截）
            subprocess.run(
                ["osascript", "-e",
                 'tell application "System Events" to tell process "ima.copilot" '
                 'to keystroke escape'],
                capture_output=True, timeout=5
            )
            subprocess.run(
                ["osascript", "-e",
                 'tell application "System Events" to tell process "ima.copilot" '
                 'to keystroke "w" using command down'],
                capture_output=True, timeout=5
            )

    def still_open() -> bool:
        time.sleep(WAIT_AFTER_CLOSE)
        if article_url:
            return extract_url_ax() == article_url   # 已知 URL：精确比对
        return extract_url_ax() is not None           # 未知 URL：仍有任意文章标签 → 未关

    def guarded_send_cmd_w() -> bool:
        """激活 + 验证 IMA 前台后才发全局键；验证不过跳过发键，返回是否已发。"""
        activate_ima()
        if not ima_is_frontmost():
            activate_ima()
            if not ima_is_frontmost():
                print("    ⚠️  IMA 未获前台焦点，跳过 Cmd+W（标签留给兜底清理）")
                return False
        send_cmd_w()
        return True

    # 第 1 次：激活 IMA + 验证前台 + cliclick（cliclick 是全局按键，须 IMA 在前台）
    if not guarded_send_cmd_w():
        return False
    if not still_open():
        return True

    # 重试：激活 IMA 确保焦点落在 IMA，再发 Cmd+W
    for attempt in range(1, max_retries + 1):
        print(f"    ⚠️  标签页未关闭，激活 IMA 重试 ({attempt}/{max_retries})...")
        if not guarded_send_cmd_w():
            return False
        if not still_open():
            print(f"    ✓ 标签页已关闭（重试 {attempt}）")
            return True

    print(f"    ❌ 标签页关闭失败，请手动检查 IMA")
    return False


# ==================== 文章识别 ====================

def parse_articles_from_tree(state: Dict, kb_name: str = "") -> List[Dict]:
    """
    从 tree_markdown 解析文章列表。

    支持两种知识库类型：
    1. AI 知识库（共享）：indent=44
    2. 个人知识库：indent=40

    文章卡片结构特征：
      AXImage (缩略图)
      AXGroup > AXGroup > AXStaticText = "文章标题"
      AXGroup > AXImage (公众号图标)
      AXStaticText = "公众号"
      AXGroup > AXStaticText (作者名)

    通过检测 "公众号" 标记来精确识别文章卡片。
    """
    markdown = state.get("tree_markdown", "")
    if not markdown:
        return []

    lines = markdown.split("\n")
    articles = []

    # 找所有 AXStaticText 及其索引和文本
    static_texts = []  # (line_idx, element_index, text, indent)
    for i, line in enumerate(lines):
        m = re.search(r'\[(\d+)\] AXStaticText = "(.+)"', line)
        if m:
            elem_idx = int(m.group(1))
            text = m.group(2)
            indent = len(line) - len(line.lstrip())
            static_texts.append((i, elem_idx, text, indent))

    # 检测知识库类型：查找 "公众号" 标记的 indent
    # 容错：收集所有 "公众号" 的缩进，选择最常见的
    indent_counts = {}
    for _, elem_idx, text, indent in static_texts:
        if text == "公众号":
            indent_counts[indent] = indent_counts.get(indent, 0) + 1

    if not indent_counts:
        # 未找到 "公众号" 标记，返回空
        return []

    # 选择最常见的缩进层级
    target_indent = max(indent_counts.items(), key=lambda x: x[1])[0]

    # 遍历查找 "公众号" 标记，回溯找标题
    for j, (line_idx, elem_idx, text, indent) in enumerate(static_texts):
        if text != "公众号":
            continue

        # 容错：允许缩进有少量差异（±2 空格）
        if abs(indent - target_indent) > 2:
            continue

        # 回溯找最近的 indent=target_indent 的 AXStaticText（文章标题）
        title_elem = None
        for k in range(j - 1, max(-1, j - 6), -1):
            _, e_idx, t, ind = static_texts[k]
            if abs(ind - target_indent) <= 2 and t != "公众号" and len(t) > 10:
                # 排除已知的非标题文本
                exclude_titles = {"皮皮鲁", kb_name} if kb_name else {"皮皮鲁"}
                if t not in exclude_titles and not re.match(r'^\d{4}年', t):
                    title_elem = (e_idx, t)
                    break

        if title_elem:
            e_idx, t = title_elem
            # 去重：相同 element_index 不重复添加
            if not any(a["element_index"] == e_idx for a in articles):
                articles.append({
                    "element_index": e_idx,
                    "title": t
                })

    return articles


# ==================== 核心提取逻辑 ====================

def _kb_visible_in_any_window(kb_name: str) -> Optional[bool]:
    """CG 标题层面判断目标 KB 是否仍显示在任一 ima 大窗口（走库漂移守卫用）。

    用 list_windows 的 CG 标题（launchd 下可读），不依赖 System Events。
    返回 True/False；无法判定（标题全空/读取失败，如 Electron 冷启动）返回
    None——调用方对 None 放行，仅对明确的 False 中止，避免误中止。"""
    try:
        wins = json.loads(ima_common.run_cua(["list_windows"]))["windows"]
        titles = [
            w.get("title", "") for w in wins
            if is_ima_app_name(w.get("app_name", ""))
            and w.get("bounds", {}).get("height", 0) > 200
        ]
        if not any(titles):
            return None
        return any(kb_name in t for t in titles if t)
    except Exception:
        return None


def _verify_kb_or_exit(kb_name: str) -> None:
    """运行前 KB 预检：与走库漂移守卫同数据源（list_windows CG 标题，launchd 可读），
    两层防线真正叠加，而不是 System Events 标题的平行实现。

    True=在目标库；False=窗口标题可读但均不含目标库（停在别的知识库），立即中止——
    绝不能继续：整轮提取会把别的库的文章张冠李戴入库
    （2026-09-17 实证：15 篇皮皮鲁文章被挂到英语教与学名下）；
    None=标题全空/读取失败（Electron 冷启动），放行但显式声明，走库守卫兜底。"""
    check = _kb_visible_in_any_window(kb_name)
    if check is True:
        print(f"✅ 确认在 {kb_name} 知识库列表页")
        return
    if check is False:
        print(f"❌ IMA 窗口标题均不含目标知识库 '{kb_name}'，中止（防跨库污染）")
        print(f"   请先在 IMA 中打开 {kb_name} 知识库列表页再运行")
        sys.exit(2)
    print(f"⚠️  无法从窗口标题确认在 '{kb_name}' 知识库，继续尝试提取...")


def _validate_known_before(value: Optional[str]) -> Optional[str]:
    """校验 --known-before：UTC 'YYYY-MM-DD HH:MM:SS'，须与 SQLite CURRENT_TIMESTAMP
    逐字符同格式（停止判定靠字符串比较，'2026-12-4 9:00:00' 这类能被 strptime 接受
    但比较会出错的形式一律拒绝）。None 原样返回；非法格式抛 ValueError。"""
    if value is None:
        return None
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        raise ValueError(value) from None
    if parsed.strftime("%Y-%m-%d %H:%M:%S") != value:
        raise ValueError(value)
    return value


def _load_db_titles_norm(before: Optional[str] = None) -> set:
    """全部文章标题的归一化集合（页级标题预检用）。

    跨库包含：URL 唯一约束下，任一库已提取即视为已知（跨库重复是独立已知限制）。

    before：只取 extracted_at 早于该时刻的行（UTC 'YYYY-MM-DD HH:MM:SS'，与 SQLite
    CURRENT_TIMESTAMP 同格式，直接字符串比较）——补扫停止判定用它把「已入库」收窄为
    「此前已入库」，排除本轮 IDB 刚写入的条目。extracted_at 为 NULL 的历史行按
    「此前已入库」计。
    """
    with closing(sqlite3.connect(DB_FILE)) as conn:
        if before is None:
            rows = conn.execute("SELECT title FROM articles WHERE title IS NOT NULL")
        else:
            rows = conn.execute(
                "SELECT title FROM articles WHERE title IS NOT NULL"
                " AND COALESCE(extracted_at, '') < ?", (before,))
        return {normalize_title_for_compare(t) for (t,) in rows}


async def extract_articles(pid: int, window_id: int, kb_name: str = "AI",
                           stop_on_known: bool = False,
                           known_before: Optional[str] = None) -> Dict:
    """走库提取，返回统计 dict（new/skipped/failed/deleted/aborted/scroll_failures）。

    stop_on_known：IDB 回落补扫专用——往下扫到「本页标题全在库」即停（不等默认的
    「连续两页全已知」确认）。自愈宽限期内不触发（否则重启后重走已处理页会立刻
    截停续走）。默认 False，行为不变。

    known_before：补扫时 IDB 已把缓存 50 条落库，那几页此刻都是「已入库」——按标题
    全在库就停会在第 1 页截停、补扫空转。给定该时刻（IDB 入库前的 UTC
    'YYYY-MM-DD HH:MM:SS'）后，停止判定只认 **此前**已入库的标题：整页都是本轮
    刚写入的条目 → 只滚动不点击继续向下；整页均为此前已入库（或已标记拦截页）→ 停。

    补扫若在两处「候选点开后零新增」早停（连续已存在 / 零新增熔断）收尾——即没
    走到上述正常停止点——额外打印 _RESCAN_EARLY_STOP_WARNING：标题系统性失配时
    补扫会停在缓存窗口内，这行日志是该降级唯一的可见信号。
    """
    print("\n" + "=" * 60)
    print(f"开始批量提取（{kb_name} 知识库）")
    print("=" * 60)

    total_new = 0
    total_skipped = 0
    total_failed = 0
    # 「中止本库提取」标志：与同名日志锚点由 _abort() 一处写入，保证二者恒同步
    # （增量更新侧据锚点抬 failed 以武装 17:10 补扫，结构化结果用本标志）
    aborted = False
    # 中止根因（可选）：调度侧据「scroll_capability」做本轮 run 级熔断
    # （其余库跳过 AX 子进程）；常规脱落中止不带 reason
    abort_reason: Optional[str] = None

    def _abort(message: str, reason: Optional[str] = None) -> None:
        nonlocal aborted, abort_reason
        aborted = True
        if reason:
            abort_reason = reason
        print(message)

    consecutive_seen = 0
    # 上一篇通过幻影校验的文章 URL：launchd 下标题校验不可用时的幻影判定基线
    prev_verified_url: Optional[str] = None
    processed_titles: Set[str] = set()

    # 走库前清掉残留文章标签页（上一轮中断/失败的遗留会让首卡读到旧 URL）
    leftover = close_all_article_tabs()
    if leftover:
        print(f"  ⚠️  已关闭 {leftover} 个残留文章标签页")

    db_titles = _load_db_titles_norm()
    # 补扫停止判定的「此前已入库」标题集（见 extract_articles docstring 的 known_before）
    pre_existing_titles = (_load_db_titles_norm(before=known_before)
                           if (stop_on_known and known_before) else db_titles)
    # 连续「整页标题均在库」的页数：达到 2 判定列表走完（见页级标题预检注释）
    confirmed_known_pages = 0
    # 连续「有候选但零新增」的走查页数：达到 MAX_ZERO_NEW_WALK_PAGES 判定标题
    # 预检与库系统性失配，停止翻页（防失配时走满 MAX_PAGES）
    zero_new_walk_pages = 0
    # 单轮失败记忆：幻影重试耗尽的标题在后续页迭代不再重试（见 MAX_CARD_ATTEMPTS_PER_RUN）
    failed_attempt_counts: Dict[str, int] = {}
    # 永久不可恢复页（微信拦截页）的归一化标题：库内历史 + 本轮新标记均跳过
    dead_titles = load_dead_titles()
    total_deleted = 0
    total_scroll_failures = 0  # 滚动失败次数（翻页能力受损的可见信号）
    global _SCROLL_CAP_STREAK
    _SCROLL_CAP_STREAK = 0     # 连败计数本轮从零起（模块级，跨轮残留会误熔断）

    # AX 脱落自愈：重启 ima + 重新导航到目标库（navigate_to_kb 在增量更新模块，
    # 惰性导入保持提取器可独立 CLI 运行、不背增量更新的模块级依赖）。
    # 返回是否恢复健康。
    wedge_restarts = 0
    # 轻量复活（换 session 等，秒级、原位续走）单库预算：与上面的重启预算
    # 双轨独立记账——梯级全败的同一 wedge 事件计 1 次轻量 + 落到重启路径
    # 再计 1 次重启（评审 I3）；轻量便宜可宽（20），重启昂贵保持收紧（5）
    light_revives = 0
    # 自愈续走宽限（页）：重启导航后列表回到顶部，重走「本轮已处理」页时三计数
    # 全零会触发「本页无进展」停止，重走「DB 已知」页会推进两连全已知停止与
    # 零新增保险丝——任一生效都会在弃卡补试到达前截停续走。宽限期内抑制这三
    # 个停止条件，直到走回新增内容（首个 page_new>0 页立即解除）；页数取脱落时
    # 已走页数+1（够下降回弃卡位置），滚动真卡死时的空转也有界。
    heal_resume_grace = 0

    def _light_revive(pid: int, window_id: int) -> Optional[dict]:
        """轻量复活梯级：按 _LIGHT_REVIVE_RUNGS 顺序尝试 rung，任一通过健康
        校验即返回 {"pid","window_id","rung","elapsed"}（elapsed 为该次复活
        耗时秒数，日志与验收观测都消费它，评审 I2）；全败返回 None。

        前置复核：先用有界直读复核当前句柄确为已知脱落形态（空树/仅菜单栏）
        ——R0 类 rung 的机理是驱动端缓存重建，只对「读得到但内容死」的形态
        有意义。读不到（更深死亡/句柄已换/驱动超时）时轻量无从发力，直接
        返回 None 回落重启；树已瞬时自愈时按 rung 成功判据同构校验（KB
        守卫 + 解析非空），通过即原位续走、免一次白重启（评审 M1），不过
        仍回落重启。复核与下方校验同走有界直读（timeout 透传，wedge_lab
        _state 同款纪律），也让「死→活」对照落在同一读法上。

        每 rung 的成功校验（缺一不可）：新读 state 健康（element_count>100
        且非仅菜单栏）+ KB 漂移守卫（_kb_visible_in_any_window，防复活到
        别的窗口/库）+ parse_articles_from_tree 非空。脱落态单次读挂满
        默认 30s 是常态，梯级的「秒级」承诺必须含校验成本，失败/超时均视为
        该 rung 无效。rung 动作异常（如 0.8 旧驱动回滚态 start_session 失败）
        捕获后跳过该 rung——兜底仍是 _heal_wedge 的重启路径，回滚安全性
        不劣于现状（Task 2 Step 6）。

        可观测（评审 I1，2026-10-21）：前置复核 bail 的两种形态（读不到 /
        树非脱落）与各 rung 失败在哪道校验均落日志，全败打分 rung 明细 +
        总耗时——rung 定稿实验（wedge_lab）与生产日志判读的数据基础：
        10/18 的 10 次全败均与探测行同秒完成，无此日志无法区分「R0 真试过
        但复活后仍死」与「前置复核就 bail、R0 一次都没跑」。
        """
        t_total = time.monotonic()
        pre = run_cua_call("get_window_state", {
            "pid": pid, "window_id": window_id, "include_screenshot": False,
        }, timeout=10)
        if pre is not None:
            # 读即注册：与 get_window_state 同纪律，维持「最后一次读窗」不变量
            remember_window_elements(pid, window_id, pre)
        if pre is None:
            print("  ℹ️  轻量复活前置复核读不到窗口（句柄已换/驱动超时），"
                  "梯级未跑，回落重启")
            return None
        if not (pre.get("element_count", 0) == 0
                or ax_tree_menu_bar_only(pre.get("tree_markdown", ""))):
            # 评审 M1（2026-10-21）+ I-1：树非脱落形态 = 探测后瞬时自愈——按 rung
            # 成功判据完全同构校验（含 element_count > 100 阈值 + KB 守卫 +
            # parse 非空），通过即原位续走、不再白付一次重启；1..99 半死树等
            # 校验未过场景仍回落重启，避免续走后落入无「中止本库提取」锚点的
            # 低元素静默 break
            t0 = time.monotonic()
            if (pre.get("element_count", 0) <= 100
                    or _kb_visible_in_any_window(kb_name) is False
                    or not parse_articles_from_tree(pre, kb_name)):
                print(f"  ℹ️  轻量复活前置复核树非脱落形态"
                      f"（element_count={pre.get('element_count', 0)}）"
                      f"但校验未过，梯级未跑，回落重启")
                return None
            print(f"  ℹ️  轻量复活前置复核树已瞬时自愈"
                  f"（element_count={pre.get('element_count', 0)}），原位续走")
            return {"pid": pid, "window_id": window_id,
                    "rung": "precheck", "elapsed": time.monotonic() - t0}
        rung_outcomes = []   # (label, 失败阶段, 该 rung 耗时)——全败汇总用
        for rung in _LIGHT_REVIVE_RUNGS:
            label = getattr(rung, "rung_label", None) or rung.__name__
            t0 = time.monotonic()
            try:
                new_handles = rung(pid, window_id, kb_name)
                if not new_handles:
                    rung_outcomes.append((label, "无新句柄",
                                          time.monotonic() - t0))
                    continue
                new_pid, new_window_id = new_handles
                st = run_cua_call("get_window_state", {
                    "pid": new_pid, "window_id": new_window_id,
                    "include_screenshot": False,
                }, timeout=10)
                if st is not None:
                    # 读即注册：与 get_window_state 同纪律，校验快照即注册表
                    # 内容（后续页首读会再次换代，此处维持不变量）
                    remember_window_elements(new_pid, new_window_id, st)
                if (st is None
                        or st.get("element_count", 0) <= 100
                        or ax_tree_menu_bar_only(st.get("tree_markdown", ""))):
                    count = "读不到" if st is None else st.get("element_count", 0)
                    rung_outcomes.append(
                        (label, f"复活后树仍不健康(count={count})",
                         time.monotonic() - t0))
                    continue
                if _kb_visible_in_any_window(kb_name) is False:
                    print(f"  ⚠️  轻量复活 [{label}] 后窗口不在 '{kb_name}'，判失败")
                    rung_outcomes.append((label, "KB 漂移",
                                          time.monotonic() - t0))
                    continue
                if not parse_articles_from_tree(st, kb_name):
                    rung_outcomes.append((label, "复活后解析为空",
                                          time.monotonic() - t0))
                    continue
            except Exception as e:
                print(f"  ⚠️  轻量复活 [{label}] 异常，跳过该 rung: {e}")
                rung_outcomes.append((label, f"异常:{e}",
                                      time.monotonic() - t0))
                continue
            return {"pid": new_pid, "window_id": new_window_id,
                    "rung": label, "elapsed": time.monotonic() - t0}
        detail = "；".join(
            f"[{l}]{why} {t:.1f}s" for l, why, t in rung_outcomes)
        print(f"  ⚠️  轻量复活梯级全败（总耗时 {time.monotonic() - t_total:.1f}s）："
              f"{detail or '无 rung 配置'}")
        return None

    def _heal_wedge() -> bool:
        nonlocal wedge_restarts, light_revives, heal_resume_grace, pid, window_id
        # ① 轻量梯级：原位复活，保留滚动位置，不动 app 进程
        if light_revives < MAX_LIGHT_REVIVES_PER_KB:
            light_revives += 1
            revived = _light_revive(pid, window_id)   # 内部按实验胜出顺序跑 rung
            if revived:
                pid, window_id = revived["pid"], revived["window_id"]
                print(f"  🩹 轻量复活 [{revived['rung']}] {revived['elapsed']:.1f}s"
                      f"（{light_revives}/{MAX_LIGHT_REVIVES_PER_KB}，原位续走）")
                # 同设窄宽限（与下方重启路径同款 page+1 语义）：重解析页的卡
                # 多为本轮已处理——processed_titles 静默跳过、db_titles 是走库
                # 前快照，grace==0 时零页计数触发「本页无进展」假停，且假停
                # 不抬 kb_failed、静默绕过 17:10 补扫（评审 C1）；成本仅几页
                # 推迟停止，走回新增立即解除
                heal_resume_grace = page + 1
                return True
            print("  ⚠️  轻量复活梯级全部无效，回落重启自愈")
        # ② 原有重启路径（原样保留，含 grace 设定）
        if wedge_restarts >= MAX_WEDGE_RESTARTS_PER_KB:
            return False
        wedge_restarts += 1
        print(f"  🩹 AX 脱落自愈 {wedge_restarts}/{MAX_WEDGE_RESTARTS_PER_KB}："
              f"重启 IMA 并重新导航到 {kb_name}...")
        try:
            from ima_incremental_update import restart_ima, navigate_to_kb
            if not restart_ima():
                print("  ⚠️  自愈：IMA 重启失败")
                return False
            if not navigate_to_kb(kb_name, allow_restart=False):
                print("  ⚠️  自愈：重新导航失败")
                return False
            # 重建走库前不变量：新进程若恢复会话标签页，launchd 基线模式下
            # 首卡校验可能读到恢复页旧 URL 而误配对入库
            leftover = close_all_article_tabs()
            if leftover:
                print(f"  🩹 自愈：已清理 {leftover} 个重启后残留标签页")
            # 续走宽限从本页起算：足够穿过已处理区下降回弃卡位置
            heal_resume_grace = page + 1
            return True
        except Exception as e:
            print(f"  ⚠️  自愈异常: {e}")
            return False

    def _heal_and_refresh() -> bool:
        """自愈/轻量复活成功后的统一续走前置：刷新窗口句柄供重解析当前页。

        轻量复活 pid/window_id 可能变也可能不变、重启必变——get_ima_main_window
        刷新逻辑对两者通用（Task 2 Step 4）。返回 True=句柄已刷新，调用方
        continue 重解析当前页；False=找不到 IMA 窗口，调用方应中止本库。
        """
        nonlocal pid, window_id
        nw = get_ima_main_window()
        if not nw:
            _abort("  ❌ 自愈后未找到 IMA 窗口，中止本库提取")
            return False
        pid, window_id = nw["pid"], nw["window_id"]
        return True

    for page in range(1, MAX_PAGES + 1):
        print(f"\n{'─' * 50}")
        print(f"第 {page} 页")
        print(f"{'─' * 50}")

        # 获取窗口状态（先尝试不激活，减少干扰）
        state = get_window_state(pid, window_id)
        if not state or state.get("element_count", 0) < 100:
            # 失败或元素过少，可能是窗口在其他 Space，激活后重试
            activate_ima()
            state = get_window_state(pid, window_id)
            if not state:
                print("  ❌ 无法获取窗口状态")
                break

        elem_count = state.get("element_count", 0)
        if elem_count == 0:
            # 空树形态脱落（2026-10-02 实证）：主窗原位 AX 持续死亡——CGWindow 层
            # bounds/标题正常、AX 树 0 元素、30+ 分钟不自愈（非 9/23 的 ~4 分钟
            # 瞬时形态、非仅菜单栏形态——后者 element_count 仍 >100 由下方分支管）。
            # 旧版此处静默 break 截断走库并误报「不在当前 Space」。激活重读（上方）
            # 仍 0 即走 _heal_wedge，与菜单栏形态共用单库预算。
            if _heal_wedge():
                # 自愈后 pid/window_id 可能全变（重启必变、轻量或变），刷新句柄
                # 并重解析当前页
                if not _heal_and_refresh():
                    break
                continue
            _abort("  ❌ IMA AX 树为空（0 元素，原位脱落）且自愈无效，中止本库提取"
                   "（已提取文章照常进入保存阶段）")
            break
        if elem_count < 100:
            print(f"  ⚠️  元素数过少 ({elem_count})，可能窗口不在当前 Space")
            break

        # AX 脱落检测：仅菜单栏形态下继续走库只会死点击 + 30s/次读取超时
        if ax_tree_menu_bar_only(state.get("tree_markdown", "")):
            print("  ⚠️  AX 树呈仅菜单栏形态（AX 已脱落），激活 IMA 后重读...")
            activate_ima()
            state = get_window_state(pid, window_id)
            if not state or ax_tree_menu_bar_only(state.get("tree_markdown", "")):
                if _heal_wedge():
                    # 自愈后 pid/window_id 可能全变（重启必变、轻量或变），刷新
                    # 句柄并重解析当前页
                    if not _heal_and_refresh():
                        break
                    continue
                _abort("  ❌ IMA AX 树已脱落且自愈无效，中止本库提取"
                       "（已提取文章照常进入保存阶段；根治见 ima NSAppSleepDisabled）")
                break

        # 解析文章列表
        articles = parse_articles_from_tree(state, kb_name)
        print(f"  识别到 {len(articles)} 篇文章")

        if not articles:
            print("  ⚠️  未找到文章，可能已到列表底部")
            break

        # KB 漂移守卫：窗口已离开目标知识库（如误点侧边栏/重启后停在别的库）
        # 时立即中止——防止把别的库的文章张冠李戴入库（2026-09-17 实证 15 篇）
        if _kb_visible_in_any_window(kb_name) is False:
            _abort(f"  ❌ IMA 窗口已离开 '{kb_name}' 知识库，中止本库提取（防跨库污染）")
            break

        # 页级标题预检：本页标题与 DB 比对，全部命中则不点击任何卡片。
        # 背景（2026-09-17 英语教与学 实证）：列表顶部可能是 2 篇已知文章、其下才是
        # 7+ 篇从未提取的——「连续 2 篇已存在即停」的旧启发式会把它们全部漏掉。
        # 标题匹配只用于"是否存在未知候选"的页级决策，skip/新增仍以 URL 为准。
        # 注意：预检只能看到可视区卡片——全已知页不立即停止，而是滚动一页确认
        # 折叠线以下；连续两页全已知才判定列表走完（scroll 需真实推进）。
        page_norm = [normalize_title_for_compare(a["title"]) for a in articles]
        unknown_titles = [
            a["title"] for a, t in zip(articles, page_norm)
            if t not in db_titles and t not in dead_titles
        ]
        if not unknown_titles:
            if heal_resume_grace > 0:
                # 自愈宽限：重走 DB 已知页不算「列表走完」，穿过已处理区再恢复计数
                confirmed_known_pages = 0
            elif stop_on_known and all(t in pre_existing_titles or t in dead_titles
                                       for t in page_norm):
                # 补扫模式（IDB 回落专用）：整页标题均**此前**已入库——已越过「上次
                # 提取位置」，无需再滚动确认第二页
                print("  补扫模式：本页所有标题均已在库，停止补扫")
                break
            elif stop_on_known:
                # 整页在库但含本轮 IDB 刚写入的条目：尚未走到上次提取位置，不点击、
                # 只滚动继续向下（下方走滚动路径）
                print("  补扫模式：本页均已入库（含本轮 IDB 刚写入的条目），继续向下补扫…")
            else:
                confirmed_known_pages += 1
                if confirmed_known_pages >= 2:
                    print("  连续两页所有标题均已在库，判定列表已走完，停止翻页")
                    break
                print("  本页所有标题均已在库，滚动一页确认折叠线以下……")
        else:
            confirmed_known_pages = 0
        # 连续早停阈值放宽：候选未消化完之前不轻易停（详见 MAX_CONSECUTIVE_SEEN 注释）
        consecutive_stop_at = len(unknown_titles) + MAX_CONSECUTIVE_SEEN

        page_new = 0
        page_skipped = 0
        page_failed = 0
        page_deleted = 0

        should_stop = False

        # 全已知页不点击（无候选可提取），但仍要走滚动路径确认折叠线以下
        walk_target = articles if unknown_titles else []
        abandon_page = False       # 重试点击失败 → 弃本页重新解析
        healed_mid_page = False    # 卡间自愈 → 弃本页重新解析（不滚动）
        wedge_unhealed = False     # 卡间自愈被拒（预算耗尽/重启失败）→ 中止本库

        for i, article in enumerate(walk_target, 1):
            elem_idx = article["element_index"]
            title = article["title"]

            # 去重：本次运行内已处理过的标题直接跳过。
            # 标题重复只代表列表分页重叠，不参与数据库命中计数。
            # 注意：仅在 URL 成功提取后才标记已处理（见下方 add），
            # 点击/URL 失败的标题允许在后续页面重试。
            if title in processed_titles:
                continue

            # 永久不可恢复页（微信拦截页）：标记过即不再点击——拦截页永不自愈，
            # 点击只会再次打开提示页（2026-09-21 单篇违规文每页迭代被磨 17 次）
            if normalize_title_for_compare(title) in dead_titles:
                print(f"    ⏭️  永久不可恢复（微信拦截页），跳过: {title[:50]}...")
                continue

            # 单轮失败记忆：达到次数上限的标题本轮不再重试，等下轮（AX 瞬时故障
            # 跨页翻案一次；持续失败者下轮走拦截页探测/恢复流程再判）
            attempts = failed_attempt_counts.get(title, 0)
            if attempts >= MAX_CARD_ATTEMPTS_PER_RUN:
                print(f"    ⏭️  本轮已失败 {attempts} 次，跳过等下轮: {title[:50]}...")
                continue

            print(f"\n  [{i}] {title[:60]}... (element {elem_idx})")

            # 不要在此调用 get_window_state！
            # element_index 缓存会在下次 get_window_state 时被替换，
            # 必须用本次页面解析时的缓存来点击。
            # 前台点击：launchd 后台 cua-driver AXPress 点击文章常不生效（IMA 非前台时不打开），
            # 致 extract_url_ax 读不到 AXDocument。激活 IMA 到前台再点击（定时任务无人值守，可接受干扰）。
            activate_ima()

            # 点击文章（使用当前缓存中的 element_index）
            print(f"    点击文章 (element {elem_idx})...")
            if not click_element(pid, window_id, elem_idx):
                print("    ❌ 点击失败，刷新状态重试...")
                page_failed += 1
                # 点击失败时才重新获取状态并重新解析
                state = get_window_state(pid, window_id)
                if state and state.get("element_count", 0) > 100:
                    # 缓存已刷新，无法继续用旧索引，跳出本页
                    print("    ⚠️  索引已失效，跳到下一页")
                break

            # 等待加载
            await asyncio.sleep(WAIT_CLICK_LOAD)

            article_url: Optional[str] = None
            try:
                # 幻影防护：确认打开的是本篇才信任 URL（is_same_article_page docstring）。
                # 幻影/未读到 URL 都重试点击；幻影 URL 绝不进入 url_exists。
                url = None
                verified_page_title: Optional[str] = None
                for verify_attempt in range(1, CLICK_VERIFY_ATTEMPTS + 1):
                    if verify_attempt > 1:
                        # 脱落态下点击必落空、状态读取必耗满超时——先廉价探测，脱落则自愈。
                        # 注意此中卡探测只认菜单栏形态：空树形态（10/2 实证在卡开合
                        # ~2s 内触发）此处探测不到，其恢复路径=本卡失败+页突发滚动
                        # 失败+下页页首 elem_count==0 分支接自愈（有界，可接受）；
                        # _read_main_window_md 读失败与 0 元素同返 ""，如要扩展须改
                        # 其返回契约带 element_count
                        if ax_tree_menu_bar_only(_read_main_window_md()):
                            if _heal_wedge():
                                healed_mid_page = True
                            else:
                                # 自愈被拒（预算耗尽/重启失败）＝ ima 已死且不可恢复，
                                # 本页剩余卡只在死树上空转（每卡磨 50-90s，2026-09-18 实证）。
                                # 与页首被拒同语义：立即中止本库，不磨完剩余卡
                                _abort("    ❌ IMA AX 树已脱落（仅菜单栏）且自愈无效，"
                                       "中止本库提取（已提取文章照常进入保存阶段）")
                                wedge_unhealed = True
                            break
                        # 残留标签页投毒防护：关掉所有文章标签页再重试点击，
                        # 保证重读到的必然是本次点击打开的那篇
                        closed = close_all_article_tabs()
                        if closed:
                            print(f"    ⚠️  已清理 {closed} 个残留标签页后重试")
                        print(f"    ⚠️  打开的不是本篇（幻影）或未读到 URL，重试点击 ({verify_attempt}/{CLICK_VERIFY_ATTEMPTS})...")
                        if not click_element(pid, window_id, elem_idx):
                            print("    ❌ 重试点击失败，刷新状态重试...")
                            abandon_page = True
                            break
                        await asyncio.sleep(WAIT_CLICK_LOAD)
                    url = extract_url_ax(pid, window_id)
                    if not url:
                        continue  # 没读到 URL：可能点击未生效，重试
                    page_title = extract_title_ax()
                    if is_same_article_page(title, page_title, url, prev_verified_url):
                        verified_page_title = page_title
                        break
                    url = None  # 幻影：读到的是其他文章的 URL，丢弃不计

                if not url:
                    # 微信拦截页探测：违规/发布者删除/账号屏蔽页 AXDocument 读不到
                    # URL（launchd/TTY 同），但 AX 正文极短且含平台拦截文案——命中即
                    # 永久标记（与保存器同表同阈值），不计失败、后续页不再重试
                    # （拦截页永不自愈；2026-09-21 实证单篇违规文被磨 17 次）。
                    # 自愈被拒（wedge_unhealed）时 ima 已死，探测无意义
                    dead_reason = None if wedge_unhealed else _detect_dead_page_reason()
                    if dead_reason:
                        norm = normalize_title_for_compare(title)
                        # 落库成功才算删除进展——落库失败时若仍计 page_deleted，会同时
                        # 压制无进展停止与零新增保险丝（279a808 复审 Important），卡会
                        # 每页重试磨到 MAX_PAGES；降级为普通失败，由单轮失败记忆兜底
                        if mark_dead_title(norm, title, dead_reason):
                            dead_titles.add(norm)
                            total_deleted += 1
                            page_deleted += 1
                            print(f"    🗑️  {dead_reason}（微信拦截页），已标记永久跳过: {title[:50]}...")
                        else:
                            print(f"    ⚠️  疑似拦截页（{dead_reason}）但落库失败，按失败处理: {title[:50]}...")
                            total_failed += 1
                            page_failed += 1
                            failed_attempt_counts[title] = failed_attempt_counts.get(title, 0) + 1
                    else:
                        print("    ⚠️  未提取到本篇 URL")
                        total_failed += 1
                        page_failed += 1
                        failed_attempt_counts[title] = failed_attempt_counts.get(title, 0) + 1
                    consecutive_seen = 0  # 失败时重置计数器
                    if abandon_page or healed_mid_page or wedge_unhealed:
                        # 自愈/点击失败后索引缓存已失效：弃本卡，重新解析当前页续走
                        # （已完成卡片由 processed_titles 去重跳过，本卡与未处理卡会补试）
                        break  # finally 负责关闭标签页
                    continue  # finally 负责关闭标签页

                print(f"    ✅ URL: {url[:80]}...")
                article_url = url
                prev_verified_url = url
                # URL 成功提取后才标记已处理——点击/URL 失败的标题
                # 不在此标记，允许分页重叠时在后续页面重试。
                processed_titles.add(title)

                if url_exists(url):
                    print("    ℹ️  已存在，跳过")
                    total_skipped += 1
                    page_skipped += 1
                    consecutive_seen += 1

                    if consecutive_seen >= consecutive_stop_at:
                        print(f"\n  ⚠️  连续 {consecutive_seen} 篇已存在（本页 {len(unknown_titles)} 个"
                              f"疑似未知标题均为误报），可能已全部提取")
                        if stop_on_known:
                            print(_RESCAN_EARLY_STOP_WARNING)
                        should_stop = True
                        break  # finally 负责关闭标签页
                else:
                    # 只有确认 URL 不在数据库中时，才打断连续命中计数。
                    consecutive_seen = 0
                    # 页面标题已在幻影校验时读取并通过匹配，直接复用（省一次 osascript；
                    # launchd 下为 None，落回列表标题，与旧 extract_title_ax 失败路径一致）
                    final_title = verified_page_title or title
                    print(f"    ✅ 标题: {final_title[:60]}...")

                    if save_article(url, final_title, kb_name):
                        total_new += 1
                        page_new += 1
                        print(f"    ✅ 新文章已保存 (总计: {total_new})")
                    else:
                        # save_article 返回 False：白名单拒绝（非微信）或 DB 异常。
                        # 两者靠函数内部打印区分（"跳过非微信" vs "保存失败"）。
                        # review PR#12 #1：total_skipped 累加，汇总不矛盾
                        total_skipped += 1
                        page_skipped += 1
                        print(f"    ⏭️  未保存（本页跳过: {page_skipped}）")
            finally:
                # 无论成功/异常/continue/break，都关闭文章标签页（异常路径不再漏关）
                cmd_w_close(article_url=article_url)
                await asyncio.sleep(WAIT_AFTER_CLOSE)

        if should_stop or wedge_unhealed:
            break

        if healed_mid_page:
            # 自愈后窗口句柄可能全变（重启必变、轻量或变）：刷新 pid/window_id，
            # 重新解析当前页（不滚动）——重解析对轻量复活是保守安全选择（滚动
            # 位置虽保留但重解析零成本）；已完成卡片由 processed_titles 去重
            # 跳过，弃卡与未处理卡自动补试
            if not _heal_and_refresh():
                break
            print("  ↩️  自愈完成，重新解析当前页续走...")
            continue

        if unknown_titles:
            print(f"\n  本页完成: 新增 {page_new}, 跳过 {page_skipped}, 标记删除 {page_deleted}")

            # 本页没有新增、跳过、失败或删除标记，说明列表没有继续推进（通常是滚动
            # 卡住，或页面内容已完全由本次运行处理过）。有失败时继续尝试，避免 AX
            # 临时故障导致整页 URL 提取失败后被误判为列表已卡住；删除标记算真实
            # 进展（候选已定性消化），不算无进展。
            if (page_new == 0 and page_skipped == 0 and page_failed == 0
                    and page_deleted == 0):
                if heal_resume_grace > 0:
                    print("  🩹 自愈宽限中：重走已处理页寻找弃卡，不判无进展")
                else:
                    print("  ⚠️  本页无进展，停止继续滚动")
                    break

            # 标题预检保险丝的第二道：预检判定有候选，但整页走完却零新增——
            # DB 标题与列表标题系统性失配时，候选永远消化不完，会一路走满
            # MAX_PAGES。连续多页「有候选零新增」即判定失配，停止翻页。
            # 有失败页不计入（AX 抖动属临时态，保守继续走）。
            # 自愈宽限期内不计（重走已处理页天然零新增），并复位计数。
            if page_new == 0 and page_failed == 0 and page_deleted == 0:
                if heal_resume_grace > 0:
                    zero_new_walk_pages = 0
                else:
                    zero_new_walk_pages += 1
                    if zero_new_walk_pages >= MAX_ZERO_NEW_WALK_PAGES:
                        print(f"  ⚠️  连续 {zero_new_walk_pages} 页有候选但零新增"
                              f"（标题预检与库系统性失配），停止翻页")
                        if stop_on_known:
                            print(_RESCAN_EARLY_STOP_WARNING)
                        break
            else:
                zero_new_walk_pages = 0

        # 滚动加载更多
        print("  滚动加载更多...")
        burst_failures = 0
        for _ in range(10):
            # scroll_down 契约恒返回 bool（True=滚动成功/False=失败）；非 bool
            # （None）视为「是否滚动未知」不计失败——burst 计数与下方脱落探测
            # 都是翻页死亡信号，只认明确失败，防把未定义返回误报成 AX 脱落
            # 而触发自愈
            if scroll_down(pid, window_id, 3) is False:
                burst_failures += 1
            time.sleep(0.1)
        if burst_failures:
            total_scroll_failures += burst_failures
            # 评审 #5：滚动全败必须可见——20:07 实跑 10/10 连败后同卡重解析，
            # 被零新增保险丝判「列表已走完」，汇总 0/0/0 无任何翻页已死痕迹
            print(f"  ⚠️  本页滚动 {burst_failures}/10 次失败"
                  f"{'（翻页已死，重解析同页将触发无进展停止）' if burst_failures == 10 else ''}")
        if (_SCROLL_CAP_STREAK >= _SCROLL_CAP_ABORT_STREAK
                and wedge_restarts >= 1):
            # 能力签名连败跨自愈仍在：授权/驱动级缺失重启治不了，续走只会重复
            # 「短健康期→标签页开合→再脱落」的风暴。优雅中止（failed 计数武装
            # 17:10 门控），滚动能力恢复（如补上屏幕录制授权）后照常补扫
            _abort("  ❌ 滚动能力缺失（screenshot_context_missing 同签名连败且"
                   "重启自愈无效），中止本库提取：纯树模式下坐标兜底滚动永久失败，"
                   "深列表补扫无法进行；缓存窗口内条目已由 IDB 路径覆盖",
                   reason="scroll_capability")
            break
        if burst_failures >= 5:
            # 滚动连败多为 AX 已死的下游症状：立即探测主窗形态，wedge 则直接进
            # 自愈，避免走完「重解析同页 → 无进展停止」的弯路把死树误判成
            # 「列表已走完」。直读循环现句柄且与 _light_revive 同纪律收短超时
            # timeout=10（评审 I4/M2）——既不走 get_ima_main_window 枚举，也防
            # 读挂死型 wedge 烧满默认 30s 超时
            st = run_cua_call("get_window_state", {
                "pid": pid, "window_id": window_id,
                "include_screenshot": False,
            }, timeout=10)
            if st is not None:
                remember_window_elements(pid, window_id, st)
            if st and (st.get("element_count", 0) == 0
                       or ax_tree_menu_bar_only(st.get("tree_markdown", ""))):
                print("  🩹 滚动连败探测到 AX 脱落，提前进入自愈")
                if _heal_wedge():
                    if not _heal_and_refresh():
                        break
                    continue
        await asyncio.sleep(WAIT_SCROLL)

        # 自愈宽限消耗与解除：走完一页减一；走回新增内容立即解除
        if heal_resume_grace > 0:
            if page_new > 0:
                heal_resume_grace = 0
                print("  ✅ 自愈续走已到达新增内容，解除宽限")
            else:
                heal_resume_grace -= 1
                if heal_resume_grace == 0:
                    print("  ⚠️  自愈宽限耗尽仍未遇新增内容，恢复停止条件")

    # 总结
    stats = get_stats()
    print("\n" + "=" * 60)
    print("提取完成")
    print("=" * 60)
    print(f"  本次新增: {total_new} 篇")
    print(f"  本次跳过: {total_skipped} 篇")
    print(f"  本次失败: {total_failed} 篇")
    print(f"  本次标记删除: {total_deleted} 篇")
    if total_scroll_failures:
        print(f"  ⚠️  滚动失败: {total_scroll_failures} 次"
              f"（翻页受限，可能有文章未被遍历到）")
    print(f"  数据库总计: {stats['total']} 篇 ({stats['kb_count']} 个知识库)")
    return {
        "new": total_new,
        "skipped": total_skipped,
        "failed": total_failed,
        "deleted": total_deleted,
        "aborted": aborted,
        "abort_reason": abort_reason,
        "scroll_failures": total_scroll_failures,
    }


# ==================== 主函数 ====================

async def main():
    # 解析命令行参数
    parser = argparse.ArgumentParser(
        description="IMA 知识库文章 URL 提取器 — AX Tree 版本"
    )
    parser.add_argument(
        "--src",
        default="AI",
        help="IMA 知识库名称（默认: AI）"
    )
    parser.add_argument(
        "--stop-on-known",
        action="store_true",
        help="补扫模式（IDB 回落专用）：扫到「本页标题全在库」即停，不等连续两页确认",
    )
    parser.add_argument(
        "--known-before",
        default=None,
        metavar="UTC",
        help="补扫停止判定只认该时刻之前入库的标题（UTC 'YYYY-MM-DD HH:MM:SS'）："
             "IDB 回落补扫时，本轮 IDB 刚写入的条目不算「已入库」，须继续向下扫",
    )
    args = parser.parse_args()
    try:
        known_before = _validate_known_before(args.known_before)
    except ValueError:
        parser.error(f"--known-before 格式须为 UTC 'YYYY-MM-DD HH:MM:SS'"
                     f"（与 SQLite CURRENT_TIMESTAMP 同格式），收到: {args.known_before!r}")

    kb_name = args.src

    print("\n" + "=" * 60)
    print(f"IMA {kb_name} 知识库提取器（AX Tree 版本）")
    print("=" * 60)
    print()

    # 初始化数据库
    init_database()
    stats = get_stats()
    print(f"✅ 数据库: {DB_FILE} (已有 {stats['total']} 篇)")

    # URL 规范化自检：normalize_url 改格式后，若旧 DB 未迁移，
    # url_exists 会因新/旧 URL 不一致而判定新文章 → 大量重复入库。
    # 此处守卫检测未规范 URL 并终止提取，提示先跑 migrate_normalize_urls.py。
    from ima_common import verify_urls_canonical
    non_canonical = verify_urls_canonical()
    if non_canonical:
        print(f"❌ 检测到 {len(non_canonical)} 行 URL 未规范（normalize_url 口径变更后需迁移）")
        print(f"   示例: id={non_canonical[0][0]}")
        print(f"     当前: {non_canonical[0][1][:80]}")
        print(f"     规范: {non_canonical[0][2][:80]}")
        print(f"   请先运行: python3 migrate_normalize_urls.py")
        print(f"   迁移完成后再执行提取，否则会重复入库。")
        sys.exit(1)
    print("✅ URL 规范化自检通过")

    # 检查 daemon
    if not is_daemon_running():
        print("❌ cua-driver daemon 未运行")
        # 须带门旁路：0.31 起 serve 默认有 TCC 权限门，缺授权会弹系统设置等点击
        print("   请先启动: CUA_DRIVER_RS_PERMISSIONS_GATE=0 cua-driver serve &")
        print("   （用完 cua-driver stop；或改跑 ima_incremental_update.py，它会自动拉起并收尾）")
        sys.exit(1)
    print("✅ cua-driver daemon 运行中")

    # 获取 IMA 窗口
    print(f"\n查找 IMA 窗口（{kb_name} 知识库）...")
    activate_ima()
    time.sleep(0.5)

    window = get_ima_main_window()
    if not window:
        print("❌ 未找到 IMA 窗口")
        sys.exit(1)

    pid = window["pid"]
    window_id = window["window_id"]
    bounds = window.get("bounds", {})
    print(f"✅ 窗口: PID={pid}, window_id={window_id}, {bounds.get('width')}x{bounds.get('height')}")

    # 验证在指定知识库（CG 标题三态判定，与走库漂移守卫同源）
    _verify_kb_or_exit(kb_name)

    # 获取初始状态验证
    state = get_window_state(pid, window_id)
    if not state:
        print("❌ 无法获取窗口状态")
        sys.exit(1)

    elem_count = state.get("element_count", 0)
    print(f"✅ AX 树元素数: {elem_count}")

    if elem_count < 100:
        print("⚠️  元素数过少，可能窗口不在当前 Space 或权限不足")
        sys.exit(1)

    # 测试解析
    articles = parse_articles_from_tree(state, kb_name)
    if not articles:
        print("⚠️  未识别到文章卡片")
        print(f"   请确认当前在 {kb_name} 知识库列表页且列表中有文章")
        sys.exit(1)

    print(f"✅ 识别到 {len(articles)} 篇文章，准备提取")

    # 开始提取
    result = await extract_articles(pid, window_id, kb_name,
                                    stop_on_known=args.stop_on_known,
                                    known_before=known_before)
    # 机器可读结果行（末行）：供 ima_incremental_update 结构化解析，替代/兜底
    # stdout 日志正则。人读汇总已由 extract_articles 打印，此处不重复。
    print(RESULT_PREFIX + json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n\n⚠️  用户中断")
        sys.exit(1)
    except Exception as e:
        print(f"\n❌ 错误: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
