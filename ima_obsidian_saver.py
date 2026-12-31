#!/usr/bin/env python3
"""
IMA 微信文章 → Obsidian 自动保存器

从数据库读取已提取的文章 URL，在浏览器中打开，
通过 Obsidian Web Clipper 扩展保存到 Obsidian，
并自动重命名为 YYMMDD + title 格式。

工作流:
  1. 预提取文章发布日期（从微信页面 create_time 变量）
  2. 在浏览器中打开文章
  3. 触发 Web Clipper quick_clip 保存到 Obsidian
  4. 在 vault 中找到保存的文件，重命名为 YYMMDD title.md

前置条件:
  1. Chrome/Edge/Safari 已安装 Obsidian Web Clipper 扩展
  2. Obsidian 应用已运行并打开目标 Vault
  3. Web Clipper 已在扩展中连接到 Obsidian

使用:
  python3 ima_obsidian_saver.py                       # 保存所有
  python3 ima_obsidian_saver.py --limit 5             # 只处理前 5 篇
  python3 ima_obsidian_saver.py --dry-run             # 预览模式
  python3 ima_obsidian_saver.py --browser safari      # 使用 Safari
  python3 ima_obsidian_saver.py --mode clipper        # 弹窗模式
"""

import argparse
import glob
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import unicodedata
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Set
from urllib.parse import quote

import warnings

# 系统 Python 3.9 + LibreSSL 与 urllib3 v2 不兼容会触发 NotOpenSSLWarning，
# 污染 stderr 被 incremental_update 误冠 "错误:" 前缀。须在 import requests
# （触发 urllib3 首次导入并 warn）之前注册过滤。
# 注意：warnings.filterwarnings 的 message 是正则，用 re.match（行首锚定）匹配，
# 不是子串 search——故这里给的是告警文本的完整前缀。当前 urllib3 措辞命中、
# 全新子进程下有效（已实证 launchd 下被抑制）；若 urllib3 改写告警措辞需同步更新。
warnings.filterwarnings("ignore", message="urllib3 v2 only supports OpenSSL")

import requests

import ima_common
from ima_common import (
    DB_FILE, init_database, now_saved_at, ensure_appnap_disabled, find_cliclick,
    run_cua, get_ime_source, ime_blocks_option_shortcuts,
    read_chrome_profile_info, read_web_clipper_status,
    CUA_DRIVER, is_daemon_running, DAEMON_PROC_PATTERN,
    get_save_wall_cooldown_remaining, set_save_wall_cooldown,
    SAVE_WALL_COOLDOWN_MINUTES,
    SAVE_FAILURE_TERMINAL_AFTER, ensure_saver_failures_table,
    cua_call,
)


# ==================== 配置 ====================

VAULT_DIR = Path("/Users/berton/Obsidian Vault")
CLIPPINGS_DIR = VAULT_DIR / "Clippings"

# 浏览器快捷键映射
BROWSERS = {
    "chrome": {"app": "Google Chrome", "shortcut_mods": ["option", "shift"]},
    "edge": {"app": "Microsoft Edge", "shortcut_mods": ["option", "shift"]},
    "safari": {"app": "Safari", "shortcut_mods": ["option", "shift"]},
}
DEFAULT_BROWSER = "chrome"

# Web Clipper quick_clip 快捷键
QUICK_CLIP_KEY = "o"
CLIPPER_KEY = "o"
CLIPPER_MODS = ["command", "shift"]

# 时间配置（秒）
WAIT_PAGE_LOAD_MAX = 6.0    # 页面加载自适应等待上限：readyState 轮询超时仍未 complete 则睡满兜底（原固定值 6s 每篇白等一半）
WAIT_PAGE_POLL = 0.3        # readyState 轮询间隔
WAIT_PAGE_SETTLE = 0.5      # complete 后微等：innerText/#publish_time 完整渲染补齐（微信服务端直出通常已就绪）
MAX_PAGE_POLLS = 60         # readyState 轮询硬上限：垃圾返回等任何形态都不会无限打 osascript
WAIT_PUBLISH_TIME_RETRY = 2.0  # publish_time 首读为空（冷启动渲染慢）时短等后经 JS 兜底重读
WAIT_CLIP_SAVE = 1.0        # 首轮落盘轮询前的起步间隔；半成品文件由 _file_write_settled 双采样防护
                            # （原固定 4s 起步窗已被稳定性检查替代——实测成功案例首轮即命中）
WAIT_CLIP_TOTAL = 25.0     # 轮询等待文件落盘的总预算（修夜间慢盘时序竞争；交互式秒回）
WAIT_CLIP_POLL = 1.5       # 落盘轮询间隔
WAIT_CLOSE_TAB = 1.0

# ---- clipper 模式弹窗回执 + 同签名熔断（CUA observe→act→verify 理念落地）----
# 10s 而非 6s：Chrome 刚被 ensure_chrome_js_enabled 重启/冷启动时，扩展弹窗
# 首次弹出偏慢（service worker 冷唤醒），过紧会在批前几篇误触发熔断
WAIT_POPUP_APPEAR = 10.0    # 触发 ⇧⌘O 后等待剪藏器弹窗「窗口」出现的超时（秒）
WAIT_POPUP_POLL = 0.5       # 弹窗窗口轮询间隔
WAIT_AX_BUTTONS = 30.0      # 弹窗 AX 按钮就绪等待：Chromium 每轮首个弹窗需数秒开启（实测 ~6s），
                            # 一次探测即放弃会让"每轮第 1 篇"必然走回车且落盘失败（8/27-8/28 复现）；
                            # 12s 仍不封顶首弹慢就绪：重页面冷启动实测可超 12s（9/29-10/1「认知投降」
                            # 连续两轮 12s 内未就绪、回车兜底救不回），放宽到 30s。就绪的弹窗首探即
                            # 中零开销，预算只在按钮真缺席时消耗
WAIT_AX_BUTTONS_POLL = 0.5  # AX 按钮轮询间隔
# get_window_state 连续硬失败止损阈值（_ax_press_add_button）：exit 1 多数对应
# 窗口不存在（window_id_not_found，快速失败 ~0.5s/次）——弹窗已关闭或 Chromium
# 渲染器 AX 已超时关闭；但并非唯一签名（12-17 17:11 弹窗存活仍连续 34 次 exit 1、
# 5s 后回车落盘），两类都读不出按钮、轮询只会烧满 30s 预算刷屏。止损只是提前把
# 控制权交回车兜底（回车不依赖 AX 树），不当作确定性死亡。阈值 3 ≈ 1.5s+ 持续
# 失败才止损，容忍瞬时抖动（daemon 重启瞬间等）
AX_POLL_HARD_FAIL_ABORT = 3
CONSECUTIVE_FAIL_ABORT = 3  # 同签名连续失败熔断阈值（跳过剩余批次，避免整批空转）
VERIFY_WALL_ABORT_THRESHOLD = 2  # verify_page_stuck 达此次数判定风控墙活跃，熔断并写冷却

# 空壳剪藏判定阈值：剥 frontmatter 后正文少于此且 source 为空 → 空壳（Web Clipper
# 偶发负载丢失，落一个模板渲染后全空的 .md，合法微信短文不可能触发——正文含
# 标题/作者/时间元数据，且 source 恒有值）
EMPTY_CLIP_BODY_MIN_CHARS = 100
# Web Clipper 模板七键（2026-12-08 生产 70B 空壳逐字节样本）。**严判据**要求七键
# 齐备且值全空才允许物理处置（移 .trash）——「无 source 键 + 短正文」的用户手写
# 短笔记可命中宽判据（防认领）但不会命中严判据（防误删，评审 I-1）
EMPTY_CLIP_TEMPLATE_KEYS = ("title", "source", "author", "published", "created",
                            "description", "tags")
# 对账「疑似空壳」的文件大小上限（字节）：生产空壳实测 70B，正常剪藏不可能这么小
# （<200B 即垃圾，SAVER.md §3.2）。提为常量防文档与代码漂移（复查 Minor-5）
VERIFY_SHELL_MAX_BYTES = 200
# 近空正文阈值：剥 frontmatter、剔图片/HTML/链接标记/md 标记/空白、再剔微信剪藏尾部
# chrome 与赞赏 widget 短语后，正文字符数低于此且内容图不足 NEAR_EMPTY_BODY_MIN_IMAGES
# 张 → 近空壳。「HTML 有内容但浏览器渲染不出正文」签名（2026-12-09 生产粗心≠大意
# 16 字/0 图；存量同形态 ~20 例 0~123 字）——这类文件 frontmatter 满值、source 有值，
# 现有空壳宽严判据全放行 → mark_saved 假保存。
# 阈值依据（全 vault 3410 篇按同一去噪口径实测）：坏样本最高 123，最短真短文 140
# （Invest/260327 大漠独狼 140、260514 149、260326 167、小蓝本 194 均为连贯第一人称
# 正文）。真短文误伤后果 = 摘壳+就地重试一次、仍短则失败留队列+日志显式告警（可人工
# 救）；漏放后果 = 假 saved 静默丢内容——方向失败安全，取 130。
NEAR_EMPTY_BODY_MIN_CHARS = 130
# 图片豁免（2026-12-09 用户拍板）：内容在图里的合法图片帖不拦——简街篇实证（原文即
# 两张图，网页与 vault 内容一致、剪藏忠实，去噪正文仅 36 字但 3 图）。
# **已知代价（2026-12-09 评审 IMP-1，生产样本证伪初版前提）**：渲染失败产物的图数
# 并非 0-1 图——.trash 里的 Gromov 篇（71 字/7 图）与渲染失败同签名，只是图 CDN
# 独立于正文渲染、部分图正常。凡「去噪 <130 字且 ≥2 图」的渲染失败剪藏都会被豁免
# 漏放（守卫/对账/reclaim 三层同时失明）——用户已接受该漏放以换取图片帖可达。
# 缓解：--verify-content 把这类文件列信息级清单（不计异常、不改退出码）供人工复核。
NEAR_EMPTY_BODY_MIN_IMAGES = 2
# 微信剪藏尾部 chrome 与赞赏 widget 高频短语（≥2 字，全文子串剔除后再计数）：
# 渲染失败文件正文常 100% 由这些短语构成（粗心≠大意 16 字、迁移页 64 字）；正常正文
# 引用这些词只少数字符，对阈值判定影响可忽略。不剔则 chrome 尾巴 ~50 字会统一抬高
# 所有文件计数，压缩坏真两区的间距。
_CLIPPER_CHROME_PHRASES = (
    # 赞赏 widget
    "微信扫一扫赞赏作者", "赠予作者", "喜欢作者", "其它金额", "最低赞赏",
    "赞赏金额", "暂无作品", "作品",
    # 页面 chrome
    "轻点两下取消赞", "轻点两下取消在看", "轻点两下取消推荐",
    "在小说阅读器读本章", "去阅读", "向上滑动看下一个", "继续滑动看下一个",
    "微信扫一扫", "使用小程序", "预览时标签不可点", "不喜欢", "知道了",
    "分享", "留言", "收藏", "听过", "视频", "小程序",
    "微信扫一扫关注该公众号",
)
# --verify-content 对账窗口：只查近期已存文章（全量回溯无必要且拖慢）
VERIFY_CONTENT_WINDOW_DAYS = 30

# 每轮保存上限（防积压爆发触发微信风控）：2026-09-27 一次补 3 天积压连开 ~29 个
# 文章页触发滑块墙（32 次验证页、16 存 3）。正常日每库新增 1-3 篇远碰不到上限。
# 原取 12 靠双槽摊平；2026-12-10 生产实证当日新增 44 > 消化 24、垫底库连槽轮不到，
# 12-11 用户拍板调 36（已超 9-27 事故 ~29 页触发线——撞墙止损靠 VERIFY_WALL_ABORT_
# THRESHOLD 熔断 + 45 分钟冷却，见 SAVER.md §3.6）。
# --limit 可调低不可调高（上限是硬顶）；如需手动强制批量处理改此常量。
MAX_SAVE_PER_RUN = 36

# 人在回路（--human-in-loop）：自动化点完两轮「去验证」后仍停留滑块页时，轮询等
# 真人拖滑块。无人在场时这套等待纯属空转，故只在显式人工模式下启用。
HUMAN_VERIFY_WINDOW = 150.0  # 每篇等人工拖滑块的窗口（秒）
HUMAN_VERIFY_POLL = 5.0     # 窗口内页面快照轮询间隔
VERIFY_WALL_ABORT_THRESHOLD_HUMAN = 3  # 人工模式墙熔断阈值放宽：拖滑块需要时间，2 篇就熔断会把人晾在半路

# 弹窗确认按钮的匹配标签（小写子串匹配）。扩展弹窗 UI 目前为英文；若未来本地化，
# 在此追加对应语言标签即可（匹配不到时已有回车键兜底，不会中断流程）
ADD_BUTTON_LABELS = ("add to obsidian",)
WAIT_BETWEEN = 1.5

DEFAULT_LIMIT = 1300


# ==================== 日期提取 ====================

def extract_publish_date(url: str) -> str:
    """从微信文章页面提取发布日期，返回 YYMMDD 格式（带重试）"""
    import time

    # 指数退避重试：最多3次，超时依次为 15, 20, 25 秒
    for attempt in range(3):
        try:
            timeout = 15 + attempt * 5  # 15, 20, 25 秒
            headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}
            resp = requests.get(url, headers=headers, timeout=timeout)
            html = resp.text

            # 方法1: create_time: JsDecode('YYYY-MM-DD HH:MM')
            m = re.search(r"create_time:\s*JsDecode\('(\d{4}-\d{2}-\d{2})", html)
            if m:
                dt = datetime.strptime(m.group(1), "%Y-%m-%d")
                return dt.strftime("%y%m%d")

            # 方法2: ori_create_time / create_timestamp (Unix 时间戳)
            m = re.search(r"(?:ori_create_time|create_timestamp):\s*'(\d{10})'", html)
            if m:
                dt = datetime.fromtimestamp(int(m.group(1)))
                return dt.strftime("%y%m%d")

            # 方法3: var createTime = 'YYYY-MM-DD HH:MM'
            m = re.search(r"var\s+createTime\s*=\s*'(\d{4}-\d{2}-\d{2})", html)
            if m:
                dt = datetime.strptime(m.group(1), "%Y-%m-%d")
                return dt.strftime("%y%m%d")

            # 方法4: publish_time (Unix 时间戳，在 URL 编码的 JSON 中)
            m = re.search(r"publish_time%22%3A(\d{10})", html)
            if m:
                dt = datetime.fromtimestamp(int(m.group(1)))
                return dt.strftime("%y%m%d")

            # 四种正则均未匹配（页面结构变更或非标准文章），不再重试，降级为当前日期
            print(f"    ⚠️  未匹配到发布日期正则（页面结构可能变更），将降级使用当前日期")
            break

        except requests.RequestException as e:
            print(f"    ⚠️  网络请求失败 (尝试 {attempt + 1}/3): {e}")
            if attempt < 2:  # 前两次失败时重试
                wait_time = 2 ** attempt  # 指数退避: 1, 2 秒
                print(f"    等待 {wait_time} 秒后重试...")
                time.sleep(wait_time)
            else:
                print(f"    ⚠️  网络重试耗尽，使用当前日期")
        except Exception as e:
            print(f"    ⚠️  日期提取失败: {e}")
            break

    # 降级: 使用当前日期
    return datetime.now().strftime("%y%m%d")


def extract_publish_date_js(browser_app: str = "Google Chrome") -> Optional[str]:
    """execute JS 读微信文章页 #publish_time 元素的发布日期（如 '2026年7月15日 09:56'）→ YYMMDD。

    happy-path 不再单独调用（publish_time 已并入 read_page_snapshot 同一往返）；本函数
    保留为快照落空的冷启动兜底——save_one_article 短等 WAIT_PUBLISH_TIME_RETRY 后经
    此重读一次。requests 抓到的是微信精简页（无 create_time 字段，extract_publish_date
    必失败）；浏览器渲染后 #publish_time 才有发布日期。非日期文本/失败返回 None。
    """
    js = "(document.getElementById('publish_time')||{}).textContent"
    raw = execute_chrome_js(js, browser_app)
    if not raw:
        return None
    m = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", raw)
    if not m:
        return None
    return f"{m.group(1)[2:]}{int(m.group(2)):02d}{int(m.group(3)):02d}"


def extract_date_from_content(text: str) -> Optional[str]:
    """从 Web Clipper 保存的文章正文提取发布日期（如 *2026年6月25日 10:00*）

    Returns:
        YYMMDD 字符串；正文无匹配模式时返回 None（不是空串）。

        契约要求：调用方把返回值喂给 SQL COALESCE(?, published_date) 时，
        必须传 None（而非 ""）才能让 COALESCE 跳过保留 DB 已有值——
        SQLite 中空串非 NULL，COALESCE('', 'fallback') 会选中空串覆盖 DB。
        本函数的历史 bug 是返回 "" 导致 reclaim 把 DB 已有真实日期清空。
    """
    m = re.search(r'\*(\d{4})年(\d{1,2})月(\d{1,2})日', text)
    if m:
        try:
            dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            return dt.strftime("%y%m%d")
        except ValueError:
            pass
    return None


_YYMMDD_RE = re.compile(r"\d{6}")


def _valid_yymmdd(value) -> Optional[str]:
    """DB published_date 的格式闸：合法 6 位 YYMMDD（且为真实日历日）原样返回，否则 None。

    published_date 列无 CHECK 约束，历史数据/外部写入可能带脏值；脏值既不能拼进
    文件名（"not-a-date 标题.md"）也不该当日期保留，统一在此过滤。
    """
    if not isinstance(value, str) or not _YYMMDD_RE.fullmatch(value):
        return None
    try:
        datetime.strptime(value, "%y%m%d")
    except ValueError:
        return None
    return value


def published_date_for_mark(date_str: Optional[str], article: dict) -> Optional[str]:
    """main() 调 mark_saved 前的落库日期裁决，保证「今日兜底值不覆盖 DB 真实日期」。

    save_one_article 的 (status, date_str) 二元组不携带「date_str 是否为兜底值」；
    而 mark_saved 是 COALESCE(?, published_date)——新值优先。页面与文件内容都取不到
    日期时 date_str == 今日，直接落库会覆盖 IDB 提取阶段写入的真实发布日期
    （优先级：页面真日期 > DB 日期 > 今日）。故：
      - date_str 为空 → None（保留 DB，与失败路径语义一致）；
      - date_str 非今日 → 真实日期（页面/内容），原样透传；
      - date_str == 今日 且 DB 有另一个合法日期 → 视为兜底值，返回 None 保留 DB；
      - 其余（DB 空 / DB 同为今日 / DB 脏值）→ 透传今日（现状：兜底值照写）。

    已知取舍：文章确在今日发布而 DB 另有日期时按「兜底」处理保留 DB 值——两者
    同源于微信发布时间，冲突仅见于解析异常，损失可忽略。
    """
    if not date_str:
        return None
    db_date = _valid_yymmdd((article or {}).get("published_date"))
    if date_str == datetime.now().strftime("%y%m%d") and db_date and db_date != date_str:
        return None
    return date_str


def sanitize_filename(title: str) -> str:
    """清理文件名中的非法字符，并按字节截断以遵守 macOS 255 字节限制"""
    title = title or ""  # None 安全：re.sub 对 None 抛 TypeError（调用方未必都守卫）
    # 移除或替换不适合文件名的字符
    cleaned = re.sub(r'[/\\:*?"<>|]', '-', title)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    # macOS/APFS 文件名上限为 255 *字节*（非字符）。中文 UTF-8 占 3 字节/字，
    # 旧的字符截断 [:100] 对纯中文标题仍超限（100 中文字 ≈ 300 字节），导致
    # Web Clipper 落盘失败或被系统截断、重命名匹配不上 → 长标题文章变僵尸。
    # 文件名固定开销 "YYMMDD "(7) + ".md"(3) = 10 字节，留余量取 240 字节。
    MAX_BYTES = 240
    encoded = cleaned.encode('utf-8')
    if len(encoded) > MAX_BYTES:
        encoded = encoded[:MAX_BYTES]
        # 截断可能落在多字节字符中间，丢弃残缺尾部字节
        cleaned = encoded.decode('utf-8', errors='ignore')
    # 字节截断可能把末尾恰好落在空格上（上面的 strip 在截断之前执行），
    # 再 strip 一次避免 "260722 标题 .md"（.md 前尾随空格）引发 Finder 隐藏 /
    # Obsidian·iCloud 跨平台同步隐患。
    return cleaned.strip()


# ==================== 数据库 ====================

def get_unsaved_articles(limit: int, kb: str = None):
    """待保存队列（id 升序）。连续 empty_clip 失败达 SAVE_FAILURE_TERMINAL_AFTER
    次的文章已移出（saver_failures 终态机制，与 get_stats / update 侧
    count_unsaved_articles 同口径）——确定性失败无限重试只烧预算，恢复靠人工
    DELETE 计数行。"""
    with closing(sqlite3.connect(DB_FILE)) as conn:
        ensure_saver_failures_table(conn)
        c = conn.cursor()
        terminal_excl = ("AND id NOT IN (SELECT article_id FROM saver_failures "
                         "WHERE consecutive >= ?)",)
        if kb:
            # 按知识库过滤，避免把其他 KB 的文章存进 --des 指定的文件夹
            c.execute("""
                SELECT id, url, title, knowledge_base, published_date
                FROM articles
                WHERE (obsidian_saved = 0 OR obsidian_saved IS NULL)
                  AND status = 'success'
                  AND url LIKE '%mp.weixin.qq.com%'
                  AND knowledge_base = ?
                  {0}
                ORDER BY id ASC
                LIMIT ?
            """.format(terminal_excl[0]), (kb, SAVE_FAILURE_TERMINAL_AFTER, limit))
        else:
            c.execute("""
                SELECT id, url, title, knowledge_base, published_date
                FROM articles
                WHERE (obsidian_saved = 0 OR obsidian_saved IS NULL)
                  AND status = 'success'
                  AND url LIKE '%mp.weixin.qq.com%'
                  {0}
                ORDER BY id ASC
                LIMIT ?
            """.format(terminal_excl[0]), (SAVE_FAILURE_TERMINAL_AFTER, limit))
        rows = c.fetchall()
    # published_date：提取阶段（IDB 缓存）可能已写入，供 save_one_article 页面日期
    # 落空时兜底命名（页面真日期 > DB 日期 > 今日）
    return [{"id": r[0], "url": r[1], "title": r[2], "kb": r[3], "published_date": r[4]}
            for r in rows]


def record_empty_clip_failure(article_id: int) -> int:
    """该文章的连续 empty_clip 失败计数 +1（终态机制的写入端，main 循环在
    empty_clip 签名失败时调用），返回累计连续次数。成功保存/删除时由
    clear_save_failure 清零。UPDATE-then-INSERT 而非 UPSERT：不挑 SQLite 版本。"""
    ts = now_saved_at()
    with closing(sqlite3.connect(DB_FILE)) as conn:
        ensure_saver_failures_table(conn)
        c = conn.cursor()
        c.execute(
            "UPDATE saver_failures SET consecutive = consecutive + 1, "
            "last_signature = 'empty_clip', last_failed_at = ? WHERE article_id = ?",
            (ts, article_id),
        )
        if c.rowcount == 0:
            c.execute(
                "INSERT INTO saver_failures "
                "(article_id, consecutive, last_signature, last_failed_at) "
                "VALUES (?, 1, 'empty_clip', ?)",
                (article_id, ts),
            )
        conn.commit()
        c.execute("SELECT consecutive FROM saver_failures WHERE article_id = ?",
                  (article_id,))
        return c.fetchone()[0]


def clear_save_failure(article_id: int):
    """清空该文章的连续失败计数（保存成功 / 标记删除时调用，终态机制复位）。"""
    with closing(sqlite3.connect(DB_FILE)) as conn:
        ensure_saver_failures_table(conn)
        conn.execute("DELETE FROM saver_failures WHERE article_id = ?", (article_id,))
        conn.commit()


def get_terminal_save_failures():
    """连续失败达终态阈值的全部文章（id 升序）——运行开始时的醒目日志数据源。

    返回 (article_id, title, kb, consecutive, last_failed_at) 列表；标题取不到
    （文章行已被清理）时 title/kb 为 None，仍列出以便人工处置。"""
    with closing(sqlite3.connect(DB_FILE)) as conn:
        ensure_saver_failures_table(conn)
        rows = conn.execute(
            "SELECT f.article_id, a.title, a.knowledge_base, f.consecutive, "
            "       f.last_failed_at "
            "FROM saver_failures f LEFT JOIN articles a ON a.id = f.article_id "
            "WHERE f.consecutive >= ? ORDER BY f.article_id",
            (SAVE_FAILURE_TERMINAL_AFTER,),
        ).fetchall()
    return rows


def mark_saved(article_id: int, published_date: str = None):
    """
    标记文章为已保存到 Obsidian。

    published_date 采用 COALESCE 保护：
      - 调用方传入新日期 → 写入新值
      - 调用方未传（None）→ 保留 DB 中已有的值，避免重试场景误清空
      - DB 中也无值 → 保持 NULL（与 reclaim_clippings 的 UPDATE 口径一致）
    """
    with closing(sqlite3.connect(DB_FILE)) as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE articles SET obsidian_saved = 1, obsidian_saved_at = ?, "
            "published_date = COALESCE(?, published_date) WHERE id = ?",
            (now_saved_at(), published_date, article_id),
        )
        conn.commit()


def mark_deleted(article_id: int):
    """把文章标记为「永久不可恢复」：status 改为 'deleted'，永久跳出待保存队列。

    涵盖四类页面（行为一致，DB 不区分）：
      - 发布者删除（该内容已被发布者删除）
      - 违规不可查看（此内容因违规已删除 / 此内容因违规无法查看）
      - 账号屏蔽（此账号已被屏蔽，内容无法查看）
      - 作者隐私设置（根据作者隐私设置，无法查看该内容）

    与 mark_saved 不同——永久不可恢复是终态，不写 obsidian_saved（保持其 0/NULL 语义
    即「从未成功保存过」），仅改 status。所有待保存查询（get_unsaved_articles /
    get_stats / reclaim_clippings.py / ima_incremental_update.py）都用
    WHERE status='success'，故 status='deleted' 自动从这些查询消失，无需改任何 WHERE。
    不计 failed_count，避免 0 落盘的删除页触发上游告警。
    """
    with closing(sqlite3.connect(DB_FILE)) as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE articles SET status = 'deleted' WHERE id = ?",
            (article_id,),
        )
        conn.commit()


def get_stats(kb: str = None):
    """
    返回 {total, saved, unsaved, deleted, terminal}。

    unsaved 直接用与 get_unsaved_articles 完全相同的 WHERE 计算（含终态排除——
    连续失败达 SAVE_FAILURE_TERMINAL_AFTER 的文章不在待保存队列里），
    避免 max(0, total-saved) 在 obsidian_saved 出现非 {0,1,NULL} 异常值时
    与实际可被处理的文章数分叉（导致 stats 显示有待保存但 main 取不到文章）。
    terminal 单独给出移出队列的文章数，main 显示为独立行（不与 unsaved 混算）。
    """
    with closing(sqlite3.connect(DB_FILE)) as conn:
        ensure_saver_failures_table(conn)
        c = conn.cursor()
        where = "WHERE status = 'success' AND url LIKE '%mp.weixin.qq.com%'"
        params = []
        if kb:
            where += " AND knowledge_base = ?"
            params.append(kb)
        terminal_excl = ("AND id NOT IN (SELECT article_id FROM saver_failures "
                         "WHERE consecutive >= ?)", SAVE_FAILURE_TERMINAL_AFTER)
        c.execute(f"SELECT COUNT(*) FROM articles {where}", params)
        total = c.fetchone()[0]
        # saved 与 total 同口径（都过滤 status+url，可选 kb）
        c.execute(f"SELECT COUNT(*) FROM articles {where} AND obsidian_saved = 1", params)
        saved = c.fetchone()[0]
        # unsaved 必须与 get_unsaved_articles 同口径：
        # (obsidian_saved = 0 OR obsidian_saved IS NULL) + 终态排除，避免异常值导致分叉
        c.execute(
            f"SELECT COUNT(*) FROM articles {where} "
            f"AND (obsidian_saved = 0 OR obsidian_saved IS NULL) {terminal_excl[0]}",
            params + [terminal_excl[1]],
        )
        unsaved = c.fetchone()[0]
        # deleted：status='deleted'（永久不可恢复，含发布者删除/违规/屏蔽）。与 total 同
        # url/kb 口径，但 status 维度独立——不计入 total/unsaved，单独展示有多少文章永久不可恢复。
        c.execute(
            "SELECT COUNT(*) FROM articles "
            "WHERE url LIKE '%mp.weixin.qq.com%' AND status = 'deleted'"
            + (" AND knowledge_base = ?" if kb else ""),
            params,
        )
        deleted = c.fetchone()[0]
        # terminal：连续 empty_clip 失败达阈值被移出队列的文章数（全库口径，
        # 不随 kb 过滤——main 的醒目日志按全库列，提示跨库的滞留）
        c.execute("SELECT COUNT(*) FROM saver_failures WHERE consecutive >= ?",
                  (SAVE_FAILURE_TERMINAL_AFTER,))
        terminal = c.fetchone()[0]
    return {"total": total, "saved": saved, "unsaved": unsaved, "deleted": deleted,
            "terminal": terminal}


# ==================== 浏览器自动化 ====================

def get_frontmost_app() -> str:
    """返回当前前台应用名（GUI session 诊断用）。

    launchd 后台进程可能不在用户 Aqua session 中——osascript keystroke 即使 rc=0
    也可能发到空上下文，Chrome 收不到（systematic-debugging 假设 A5）。本函数
    在 quick_clip 触发时打印前台应用，对比 launchd vs 交互式差异。

    失败返回占位字符串（不抛异常，避免污染主流程）。
    """
    try:
        result = subprocess.run(
            ["osascript", "-e",
             'tell application "System Events" to get name of '
             'first application process whose frontmost is true'],
            capture_output=True, timeout=2,
        )
        if result.returncode == 0:
            return result.stdout.decode("utf-8", errors="replace").strip() or "<empty>"
        err = result.stderr.decode("utf-8", errors="replace").strip()
        return f"<rc={result.returncode}: {err[:100]}>"
    except subprocess.TimeoutExpired:
        return "<timeout>"
    except Exception as e:
        return f"<exception: {type(e).__name__}: {e}>"


def activate_browser(browser_app: str):
    """激活浏览器到前台。osascript 失败时打印诊断（与 send_keystroke 一致）。

    诊断目的（systematic-debugging Phase 4）：launchd 启动的 Python 子进程可能
    被 macOS TCC 拒绝 System Events 控制，原 capture_output=True 静默吞 stderr，
    saver 误以为激活成功继续后续步骤。
    """
    result = subprocess.run(
        ["osascript", "-e", f'tell application "{browser_app}" to activate'],
        capture_output=True, timeout=5,
    )
    if result.returncode != 0:
        err = result.stderr.decode("utf-8", errors="replace").strip()
        print(f"    ⚠️ activate_browser({browser_app!r}) 失败 "
              f"rc={result.returncode}: {err[:200]}", flush=True)
    time.sleep(0.5)


def open_url(browser_app: str, url: str):
    subprocess.run(["open", "-a", browser_app, url], capture_output=True, timeout=10)


# cliclick modifier 名称映射（saver 内部用 option/cmd/shift 等 osascript 风格，
# cliclick 用 alt/cmd/shift —— CoreGraphics CGEventPost 命名约定）
_CLICLICK_MOD_MAP = {
    "option": "alt", "alt": "alt",
    "cmd": "cmd", "command": "cmd",
    "shift": "shift",
    "ctrl": "ctrl", "control": "ctrl",
    "fn": "fn",
}


# 模块级缓存：import 时检测一次，避免每次 send_keystroke 重复 stat。
# launchd 下若未找到，send_keystroke 走提前 return 降级路径。
_CLICLICK_PATH: Optional[str] = find_cliclick()


def send_keystroke(key: str, modifiers: list = None):
    """模拟键盘事件触发 Web Clipper 等扩展快捷键。

    用 cliclick（CGEventPost，CoreGraphics）替代 osascript（Apple Event）——绕过
    macOS TCC AppleEvents 限制（osascript 报错 1002「"osascript"不允许发送按键」，
    因 osascript 完全不在 TCC 库；python3 有 Accessibility 但无 AppleEvents，
    授权不通用）。python3 已有 Accessibility TCC 授权，CGEventPost 通过
    CoreGraphics 路由，不走 Apple Event，绕过限制（systematic-debugging Phase 4）。

    ⚠️ 双层 TCC 要求（PR #7 + follow-up）：
    1. cliclick 走 CGEventPost 不走 Apple Event → 绕过 AppleEvents TCC（PR #7 修复）。
    2. **但 CGEventPost 仍需 Accessibility 授权**——launchd 启动的 cliclick 不继承
       用户 GUI session 的 Accessibility（与 iTerm 启动不同），事件会被 TCC 默默 drop
       （rc=0 但事件无效，Web Clipper 不响应）。**必须在系统设置 → 隐私与安全性 →
       辅助功能里手动添加 `/opt/homebrew/bin/cliclick`**（或 cliclick 实际安装路径，
       见 `ima_common.find_cliclick` 候选列表）。详见 SAVER.md「Web Clipper 自动化依赖」章节。

    已实证（2026-07-28 launchctl start 跑）：
    - 修复前：0 成功 / 18 失败（cliclick 未在辅助功能里）
    - 用户手动添加 cliclick 到辅助功能后：38+ 成功 / 2 失败（独立原因）

    cliclick 语法：`cliclick kd:<mods> t:<key> ku:<mods>`
    - kd: 修饰键 key down（alt/cmd/ctrl/shift/fn）
    - t: 主键（任意可打印字符，触发按键事件）
    - ku: 修饰键 key up

    已实测（systematic-debugging Phase 3）：cliclick kd:alt,shift t:o ku:alt,shift
    能触发 Web Clipper，文件自动落盘 Clippings（无需用户确认对话框）。

    路径解析（launchd 兼容）：cliclick 二进制路径在 import 时由 ima_common.find_cliclick()
    检测并缓存到 _CLICLICK_PATH。launchd 启动的进程不继承用户 shell 的 PATH
    （默认仅 /usr/bin:/bin:/usr/sbin:/sbin），故不能依赖 PATH 查找——必须用绝对
    路径调用。未找到时打印诊断并提前 return（不抛异常）。

    诊断保留：cliclick 失败时打印 returncode + stderr（与原 osascript 诊断一致，
    capture_output=True 保留以避免污染主流程 stdout）。
    """
    if not _CLICLICK_PATH:
        print(f"    ⚠️ send_keystroke 失败：cliclick 未安装（brew install cliclick）",
              flush=True)
        return

    modifiers = modifiers or []
    cliclick_mods = ",".join(_CLICLICK_MOD_MAP.get(m, m) for m in modifiers)

    cmd = [_CLICLICK_PATH]
    if cliclick_mods:
        cmd.append(f"kd:{cliclick_mods}")
    cmd.append(f"t:{key}")
    if cliclick_mods:
        cmd.append(f"ku:{cliclick_mods}")

    result = subprocess.run(cmd, capture_output=True, timeout=5)
    if result.returncode != 0:
        err = result.stderr.decode("utf-8", errors="replace").strip()
        print(f"    ⚠️ send_keystroke(key={key!r}, mods={modifiers}) 失败 "
              f"rc={result.returncode}: {err[:200]}", flush=True)


def close_tab(browser_app: str = None, retry_count: int = 0):
    """
    关闭浏览器标签页，优先使用后台方式

    Args:
        browser_app: 浏览器应用名称（如 "Chrome", "Safari"）
        retry_count: 重试次数（内部使用）
    """
    max_retries = 2

    if browser_app:
        # AppleScript 后台关闭，不激活 Chrome
        # NOTE: AppleScript 字符串中不能有非ASCII注释，会导致 osascript 语法错误
        script = f'''
tell application "{browser_app}"
    if (count of windows) > 0 then
        set w to window 1
        set tabCount to count of tabs of w
        if tabCount > 1 then
            close active tab of w
            return "closed"
        else
            return "single_tab"
        end if
    end if
    return "no_window"
end tell
'''
        try:
            result = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True, text=True, timeout=10
            )
            if result.returncode == 0:
                stdout = result.stdout.strip().lower()
                if "closed" in stdout or "single_tab" in stdout:
                    if "single_tab" in stdout:
                        # 仅剩单个标签：Cmd+W 会关闭整个浏览器窗口（含用户其他标签），保留不动
                        print(f"    ℹ️  浏览器仅剩单标签，保留以避免关闭整个窗口")
                        return
                    print(f"    ✓ 标签页已关闭（AppleScript）")
                    return
            else:
                print(f"    ⚠️ AppleScript 关闭失败: {result.stderr or result.stdout}")
        except subprocess.TimeoutExpired:
            print(f"    ⚠️ AppleScript 执行超时")
        except Exception as e:
            print(f"    ⚠️ AppleScript 异常: {e}")

    # 降级方案：快捷键关闭
    # 优先用 cliclick（CGEventPost，不走 Apple Event）——osascript keystroke 在
    # launchd 后台被 TCC 拦截（osascript 不在 TCC 库，报 errAEEventNotPermitted /
    # 退出码 1），cliclick 有 Accessibility 授权可绕过（与 send_keystroke 同理）。
    print(f"    → 尝试快捷键关闭...")
    closed = False
    if _CLICLICK_PATH:
        try:
            result = subprocess.run(
                [_CLICLICK_PATH, "kd:cmd", "t:w", "ku:cmd"],
                capture_output=True, timeout=5,
            )
            if result.returncode == 0:
                print(f"    ✓ 标签页已关闭（cliclick）")
                closed = True
                time.sleep(0.5)
            else:
                err = result.stderr.decode("utf-8", errors="replace").strip()
                print(f"    ⚠️ cliclick 关闭失败 rc={result.returncode}: {err[:200]}")
        except subprocess.TimeoutExpired:
            print(f"    ⚠️ cliclick 执行超时")
        except Exception as e:
            print(f"    ⚠️ cliclick 异常: {e}")
    else:
        print(f"    ⚠️ cliclick 未安装（brew install cliclick），跳过")

    # 最后降级：osascript keystroke（仅交互式终端可用，launchd 下 TCC 拦截）
    if not closed and browser_app:
        try:
            r = subprocess.run(
                ["osascript", "-e",
                 f'tell application "System Events" to tell process "{browser_app}" to keystroke "w" using command down'],
                capture_output=True, timeout=5
            )
            if r.returncode == 0:
                print(f"    ✓ 标签页已关闭（osascript 快捷键）")
                closed = True
                time.sleep(0.5)
            else:
                err = r.stderr.decode("utf-8", errors="replace").strip()
                print(f"    ⚠️ osascript 快捷键失败 rc={r.returncode}: {err[:200]}")
        except subprocess.TimeoutExpired:
            print(f"    ⚠️ osascript 快捷键超时")
        except Exception as e:
            print(f"    ⚠️ osascript 快捷键异常: {e}")

    if not closed:
        if retry_count < max_retries:
            print(f"    → 重试关闭 ({retry_count + 1}/{max_retries})...")
            time.sleep(1)
            close_tab(browser_app, retry_count + 1)
        else:
            print(f"    ⚠️ 警告：标签页可能未关闭，请手动检查 {browser_app or '浏览器'}")


def trigger_quick_clip(mods: list):
    send_keystroke(QUICK_CLIP_KEY, mods)


def trigger_clipper_and_save(mods: list):
    """非 Chrome 浏览器的 clipper 降级路径：热键 + 固定等待 + 回车（无回执）。"""
    send_keystroke(CLIPPER_KEY, CLIPPER_MODS)
    time.sleep(2.0)
    send_keystroke("return", [])


# 最近一次失败签名（save_one_article 各失败路径写入，主循环熔断读取）：
#   popup_missing  = 剪藏器弹窗未出现（快捷键/扩展/击键送达问题）
#   file_not_found = 触发成功但 Vault 未落盘（Obsidian/Clipper 连接问题）
#   empty_clip     = 落盘无正文（空壳 frontmatter 全空 / 近空正文渲染失败签名，
#                    守卫已摘除；参与熔断与连续失败终态计数）
#   exception      = 未预期异常（main 的 except 分支写入）
_LAST_FAILURE_SIGNATURE = "unknown"

# 守卫摘除空壳剪藏后置 True（save_one_article 据此：失败签名归为 empty_clip 而非
# file_not_found，并就地重试一次。每篇处理前重置。全局旗标是因为 find_and_rename
# 的二元组返回契约被 tests 与文档引用，不动契约）
_SHELL_CLIP_REMOVED = False

# 最近一次 clipper 弹窗句柄（trigger_clipper_with_receipt 在案，晚到按钮补点用；
# 每次触发前重置，quick 模式/非 Chrome 路径恒为 None）
_LAST_CLIPPER_POPUP = None

# 最近一次触发的弹窗 Add 按钮已 AX 点击成功（trigger_clipper_with_receipt 置位，
# _fire_clipper 每次触发前重置——全模式单一重置点）。置位即弹窗已被消费关闭，
# 「按钮迟到」不可能成立，补点前置跳过。修复 2026-12 生产日志风暴：近空/空壳
# 守卫摘壳路径 renamed=False 必然进补点，对已关闭弹窗 get_window_state exit 1
# （window_id_not_found）白轮询满 30s 预算 51-53 条警告/次（12-18 逐篇实测；
# 12-10 起 6→53→104→188
# 条/轮，守卫钉子户文章 4097/4315/4338 逐轮放大）
_ADD_BUTTON_CLICKED = False


def _cua_call(tool, params, timeout=15):
    """cua-driver 调用 → dict | None。

    空 stdout 且 exit 0 视为成功（{}）；超时/非零退出/坏 JSON 返回 None，
    不抛异常（沿用提取器 run_cua_call 的容错口径，单次失败只降级不中断）。
    """
    try:
        out = cua_call(tool, params, timeout=timeout)
    except Exception as e:
        print(f"    ⚠️ cua-driver {tool} 失败: {e}", flush=True)
        return None
    out = (out or "").strip()
    if not out:
        return {}
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return None


def _chrome_windows():
    """list_windows → Chrome 窗口列表（跳过缺 window_id 的异常条目）。

    list_windows 走窗口层（CGWindow）不遍历 AX 树，不受 Chromium 渲染器
    AX「按需开启、超时关闭」的影响（get_window_state 常只回菜单栏元素），
    所以弹窗回执以「窗口集合的增删」判定，稳定可靠。
    """
    try:
        data = json.loads(ima_common.run_cua(["list_windows"], timeout=10))
    except Exception:
        return []
    out = []
    for w in data.get("windows", []):
        if "chrome" not in str(w.get("app_name", "")).lower():
            continue
        if w.get("window_id") is None or w.get("pid") is None:
            continue  # 缺关键字段的脏条目，跳过避免下标崩溃
        out.append(w)
    return out


def _find_clipper_popup(baseline_ids):
    """在 Chrome 窗口中找剪藏器弹窗：基线之外新出现的窄窗口（实测约 364×554）。"""
    for w in _chrome_windows():
        if w["window_id"] in baseline_ids:
            continue
        b = w.get("bounds") or {}
        if 150 <= b.get("width", 0) <= 700:
            return w
    return None


def _ax_press_add_button(popup_win):
    """AX 路径点击弹窗里的确认按钮（语义动作优先于回车键）。

    标签按 ADD_BUTTON_LABELS 小写子串匹配（扩展 UI 本地化时追加常量即可）。
    Chromium 渲染器 AX 按需开启：每轮批处理的**第 1 个弹窗**树为空、需数秒才
    就绪（实测 ~6s）——此前"一次探测→立即回车"让每轮首篇必然落盘失败
    （8/27-8/28 三天复现，与文章内容无关、纯位置问题）。现改为在
    WAIT_AX_BUTTONS 预算内轮询；后续弹窗进程级 AX 已开启，首探即中零开销。
    超时仍未出现按钮才交回车兜底。
    硬失败止损（12-18 根因修复）：_cua_call 返 None（exit 非 0/超时/坏 JSON）
    连续达 AX_POLL_HARD_FAIL_ABORT 提前退出——窗口不存在类失败不可自愈，
    与「AX 预热中返回空树」（可自愈，继续等）严格区分。
    """
    pid, window_id = popup_win.get("pid"), popup_win.get("window_id")
    if pid is None or window_id is None:
        return False
    deadline = time.time() + WAIT_AX_BUTTONS
    started = time.time()
    hard_fails = 0  # get_window_state 连续硬失败计数（成功读取即清零）
    while True:
        st = _cua_call("get_window_state",
                       {"pid": pid, "window_id": window_id,
                        "include_screenshot": False})
        if st is None:
            hard_fails += 1
            if hard_fails >= AX_POLL_HARD_FAIL_ABORT:
                print(f"    ⚠️ get_window_state 连续 {hard_fails} 次硬失败"
                      f"（弹窗已关或渲染器 AX 故障），提前止损")
                return False
        else:
            hard_fails = 0
            # 非 dict 容错回退（12-18 评审 I-1）：旧码 (st or {}).get(...) 对
            # falsy 非 dict（[]/""/0/false）按「读不出按钮」继续等；改成 is None
            # 判断后这类形状会 AttributeError 炸掉轮询。统一容错：非 dict、
            # elements 键缺失或 null 一律按空树（预热中）处理
            elements = st.get("elements", []) if isinstance(st, dict) else []
            for el in elements or []:
                label = str(el.get("label", "")).lower()
                if (any(t in label for t in ADD_BUTTON_LABELS)
                        and "Button" in str(el.get("role", ""))):
                    # 双模点击：token 直接取自本次 state 读取的元素行（0.31+ 优先，
                    # token 自带窗口定位）；失败或无 token（0.8）回退 element_index。
                    # 两条路都走 _cua_call——失败返回 None（非抛异常），与下方
                    # 「点击未确认」口径衔接
                    clicked = None
                    tok = el.get("element_token")
                    if tok:
                        clicked = _cua_call("click", {"pid": pid, "element_token": tok})
                    if clicked is None and el.get("element_index") is not None:
                        clicked = _cua_call("click", {
                            "pid": pid, "window_id": window_id,
                            "element_index": el["element_index"],
                        })
                    if clicked is None:
                        # 与「未就绪」区分：按钮在、命令没送达，免得与后续日志自相矛盾
                        print("    ⚠️ AX 按钮已就绪但点击未确认")
                        return False
                    warmup = time.time() - started
                    if warmup > 1.5:  # 首个弹窗预热：记录真实分布，供调 WAIT_AX_BUTTONS 参考
                        print(f"    ℹ️ AX 按钮等待 {warmup:.1f}s 就绪（首个弹窗预热）")
                    return True
        if time.time() >= deadline:
            print(f"    ⚠️ AX 按钮 {WAIT_AX_BUTTONS:g}s 内未就绪")
            return False
        time.sleep(WAIT_AX_BUTTONS_POLL)


def trigger_clipper_with_receipt():
    """clipper 模式触发（⇧⌘O），带命令层回执（CUA observe→act→verify）：

    1. 触发前记 Chrome 窗口基线，触发后轮询「新弹窗窗口」出现 → 命令已送达扩展；
    2. 弹窗出现后优先 AX 点击 'Add to Obsidian'（语义动作）——按钮搜索在
       WAIT_AX_BUTTONS 预算内轮询：Chromium 每轮**首个弹窗**的渲染器 AX 需数秒
       开启（实测 ~6s），后续弹窗进程级已开启、首探即中；
    3. AX 点击未完成（按钮预算内未就绪 / 连续硬失败提前止损 / 点击未确认）才
       回退回车键（最后手段）；点击成功即置 _ADD_BUTTON_CLICKED（弹窗已消费，
       晚到补点据此前置跳过）。回车仍未落盘时由调用方在宣告失败前做晚到按钮
       补点（_reprobe_add_button）。

    Returns:
      True  = 保存动作已触发，调用方继续轮询落盘；
      False = 弹窗未出现（快捷键未注册/扩展未响应/击键被 TCC 或输入法拦截），
              写 _LAST_FAILURE_SIGNATURE='popup_missing'，调用方快速失败。
    """
    global _LAST_FAILURE_SIGNATURE, _LAST_CLIPPER_POPUP, _ADD_BUTTON_CLICKED

    _LAST_CLIPPER_POPUP = None  # 触发前重置：上一次的弹窗句柄不得跨篇复用
    baseline = {w["window_id"] for w in _chrome_windows()}
    send_keystroke(CLIPPER_KEY, CLIPPER_MODS)

    popup = None
    deadline = time.time() + WAIT_POPUP_APPEAR
    while time.time() < deadline:
        popup = _find_clipper_popup(baseline)
        if popup:
            break
        time.sleep(WAIT_POPUP_POLL)

    if not popup:
        print(f"    ❌ 剪藏器弹窗 {WAIT_POPUP_APPEAR:g}s 内未出现——"
              f"快捷键未注册 / 扩展未响应 / 击键未送达")
        return False

    print(f"    ✅ 剪藏器弹窗已出现（window {popup['window_id']}）")
    _LAST_CLIPPER_POPUP = popup  # 在案：落盘失败时供 _reprobe_add_button 补点
    if _ax_press_add_button(popup):
        print("    ✅ 已 AX 点击 'Add to Obsidian'")
        _ADD_BUTTON_CLICKED = True  # 弹窗已消费：补点路径据此前置跳过（防死窗轮询风暴）
    else:
        print("    ↩️ 回退回车键确认")  # 失败原因已由 _ax_press_add_button 打印
        time.sleep(1.5)
        send_keystroke("return", [])
    return True


def _reprobe_add_button() -> bool:
    """晚到按钮补点：回车回退后落盘轮询仍失败时，最后再探一次弹窗按钮。

    冷启动首弹 + 重页面的渲染器 AX 就绪可晚于 WAIT_AX_BUTTONS 预算——按钮
    迟到没人点，回车兜底救不回（「认知投降」篇 9/29-10/1 连续两轮同方式失败：
    弹窗在、按钮 12s 内未就绪、回车后 25s 无文件）。补点成功由调用方再给一轮
    完整落盘轮询；无在案弹窗（quick 模式 / 非 Chrome / 触发失败）返回 False。

    前置跳过（12-18 根因修复）：_ADD_BUTTON_CLICKED 置位说明按钮已点击成功、
    弹窗已消费关闭——「按钮迟到」不可能成立，补点只会对已关闭 window_id 硬失败
    （exit 1，window_id_not_found）白轮询满 30s 预算（近空/空壳守卫摘壳路径
    renamed=False 必然走到这里，生产风暴 6→53→104→188 条/轮即此）。
    """
    if _ADD_BUTTON_CLICKED:
        print("    ℹ️ Add 按钮本轮已点击（弹窗已消费），无迟到可能，跳过补点")
        return False
    popup = _LAST_CLIPPER_POPUP
    if not popup:
        return False
    return _ax_press_add_button(popup)


class ConsecutiveFailureBreaker:
    """同签名连续失败熔断器（CUA「绝不盲目重放」的批处理版）。

    同一失败签名连续达到 threshold 次说明是系统性环境故障而非单篇问题
    （扩展被禁用/输入法拦截/击键被 TCC 丢弃），继续重试只会空转——
    2026-08 曾一天 94 篇 × ~90s 全失败重试 1.5 小时才被发现。
    """

    def __init__(self, threshold=CONSECUTIVE_FAIL_ABORT):
        self.threshold = threshold
        self._sig = None
        self._count = 0

    def record_success(self):
        """成功（或 deleted 这类确定性结局）重置计数。"""
        self._sig = None
        self._count = 0

    def record_failure(self, signature):
        """记录一次失败，返回是否应熔断（True=停止处理剩余文章）。"""
        if signature == self._sig:
            self._count += 1
        else:
            self._sig = signature
            self._count = 1
        return self._count >= self.threshold


def _print_failure_remediation(signature):
    """熔断时按失败签名给出可执行的排查指引（快速失败 + 可诊断）。"""
    hints = {
        "popup_missing": (
            "弹窗未出现 → 检查 chrome://extensions/shortcuts 快捷键绑定、"
            "chrome://extensions 扩展启用状态；\n"
            "      launchd 运行还需确认 /opt/homebrew/bin/cliclick 在「系统设置→隐私与安全性→辅助功能」\n"
            "      白名单内（TCC 拒绝时 cliclick rc=0 但事件被静默丢弃）"
        ),
        "file_not_found": (
            "保存动作已触发但 Vault 未落盘 → 检查 Obsidian 是否运行并打开目标 Vault、\n"
            "      剪藏器弹窗 Settings 中 Vault 连接是否指向本机 Vault"
        ),
        "empty_clip": (
            "落盘无正文（空壳或渲染失败近空，守卫已摘除并就地重试一次）→\n"
            "      渲染失败页重剪大概率拿到完整正文，仍连续熔断说明系统性异常：\n"
            "      检查 Obsidian 是否打开目标 Vault、剪藏器 Vault 连接与扩展版本\n"
            "      （定时链路已固定 clipper 模式；quick 模式 ⌥⇧O 会被中文输入法拦截，\n"
            "      勿改 quick 对比——对比结果只反映输入法不反映扩展）"
        ),
        "exception": "查看上方错误信息",
    }
    print(f"      {hints.get(signature, '检查上方日志')}", flush=True)


# Chrome Secure Preferences 里修饰键的存储名（saver 常量 → chrome://extensions/
# shortcuts 显示名）：command→Command，option/alt→Alt（Chrome 在 mac 上称 Alt）
_CHROME_MOD_NAME = {"command": "Command", "cmd": "Command",
                    "option": "Alt", "alt": "Alt",
                    "ctrl": "Ctrl", "control": "Ctrl", "shift": "Shift"}


def _expected_chrome_binding(mods, key):
    """由 saver 实际发送的修饰键/主键推导 Chrome 里应绑定的键位串。

    键位比对必须从发送常量推导（单一事实来源）：改 saver 快捷键常量时期望值
    自动跟随，不会出现"saver 发 ⌘⇧O、预检却断言 ⌃⌘O"的口径漂移。
    """
    parts = [_CHROME_MOD_NAME.get(str(m).lower(), str(m).capitalize()) for m in mods]
    parts.append(str(key).upper())
    return "+".join(parts)


# 亲手拉起的 cua-driver daemon（Popen 引用）。退出收尾只在这种情况下动手：
# 复用调度侧/用户手动起的 daemon 时未记录，不碰（避免误杀别处的 daemon）。
# 2026-12-26 实证：单独跑 saver 拉起后无收尾，孤儿 daemon 残留 41 小时
# （12-24 16:38 起的 pid 1618，收尾只在调度入口有、saver 没有）。
_DAEMON_WE_STARTED = None

# 收尾发 SIGTERM 后等 daemon 退出、再做按名复核的宽限（秒）
DAEMON_STOP_GRACE_SECONDS = 2.0


def _say(message: str):
    """收尾专用打印：stdout 断管（如 `saver … | head`）也不能让异常顶掉退出码。"""
    try:
        print(message, flush=True)
    except Exception:
        pass


def _daemon_ipc_ready() -> bool:
    """daemon 的 IPC 握手（与调度器 start_daemon 同口径）：进程在 ≠ socket 就绪。

    挂在权限门/启动中途的 daemon 会被 pgrep 判「在运行」却服务不了请求——
    每篇白等弹窗超时才发现。探活 False 时拉起轮询继续等，不提前报成功。
    """
    try:
        run_cua(["list_windows"], timeout=10)
        return True
    except RuntimeError:
        return False


def _cleanup_daemon_we_started():
    """退出收尾：清理 saver 亲手拉起的 cua-driver daemon。

    - 未亲手拉起（复用已有 daemon）→ no-op，不碰别人的进程；
    - 句柄 SIGTERM 之后**按名复核**，不以句柄 poll 为准：句柄只说明这个 pid
      退了，不等于 daemon 没了——cua-driver 的 serve 在某些上下文会换进程
      （二进制内嵌文档：disclaim re-exec / 经 `open -a CuaDriver` 自动重启），
      那时句柄只是启动器。按名仍在则用调度器收尾同款的锚定 pkill 兜底；
      所有权由「拉起前无 daemon」保证（只在 is_daemon_running() 为 False 时
      才 Popen），按名清掉的必是本进程拉起的那个；
    - 兜底后仍在只告警不强杀（SIGKILL）；
    - best-effort：任何异常（含打印失败）都不影响退出码。
    """
    proc = _DAEMON_WE_STARTED
    if proc is None:
        return
    try:
        try:
            proc.terminate()
        except Exception:
            pass  # 句柄对应的进程已退出/无法发信号：交给按名复核裁定
        if not is_daemon_running():
            _say("🧹 收尾：saver 拉起的 cua-driver daemon 已退出")
            return
        time.sleep(DAEMON_STOP_GRACE_SECONDS)
        if not is_daemon_running():
            _say("🧹 收尾：已退出 saver 拉起的 cua-driver daemon")
            return
        # 句柄路径没清掉（启动器已退而 daemon 换了进程，或 SIGTERM 未生效）
        subprocess.run(["pkill", "-f", DAEMON_PROC_PATTERN], capture_output=True)
        time.sleep(1)
        if is_daemon_running():
            _say("⚠️  收尾：cua-driver daemon（saver 亲手拉起）退出后仍在运行，需手动处理")
        else:
            _say("🧹 收尾：已按名退出 saver 拉起的 cua-driver daemon（句柄路径未清掉）")
    except Exception as e:
        _say(f"⚠️  收尾：清理 cua-driver daemon 失败（不影响退出码）: {e}")


def _ensure_daemon_for_receipt():
    """确保 cua-driver daemon 运行（clipper 弹窗回执的 list_windows 依赖它）。

    增量更新流程调 saver 前已 ensure_daemon；单独跑 saver 时 daemon 可能没起，
    不处理的话每篇要白等 ~WAIT_POPUP_APPEAR 秒弹窗超时才发现。best-effort
    拉起并轮询确认（pgrep 探活 + IPC 握手）；拉不起来返回 False（预检
    fail-closed 处理）。亲手拉起的实例记入 _DAEMON_WE_STARTED，退出时由
    _cleanup_daemon_we_started 清理（cua-driver 不常驻内存、需要时拉起即可，
    2026-12-26 用户确认）。轮询未确认也照样记录所有权：挂死在权限门上的进程
    恰恰最需要收尾，预检 fail-closed 退出时一并 SIGTERM。
    """
    global _DAEMON_WE_STARTED
    if is_daemon_running():
        return True
    print("⚠️ cua-driver daemon 未运行，尝试拉起...", flush=True)
    try:
        # 0.31 起 serve 默认有 TCC 权限门（缺授权会开系统设置等用户点击，
        # 无人值守会永久挂起）。与 update 侧 start_daemon 同一旁路：辅助功能
        # （硬依赖）仍按调用级校验，屏幕录制纯树模式不需要（评审 Important #3）
        env = dict(os.environ)
        env.setdefault("CUA_DRIVER_RS_PERMISSIONS_GATE", "0")
        proc = subprocess.Popen(
            [CUA_DRIVER, "serve"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=env,
        )
        _DAEMON_WE_STARTED = proc
    except Exception as e:
        print(f"❌ 拉起 daemon 失败: {e}", flush=True)
        return False
    for _ in range(8):
        time.sleep(1)
        if is_daemon_running() and _daemon_ipc_ready():
            print("✅ cua-driver daemon 已拉起", flush=True)
            return True
    return False


def preflight_clipper_env(browser_app, mode, chrome_dir=None):
    """保存前环境预检（fail-closed）：扩展安装/启用/快捷键注册/输入法兼容。

    背景（2026-08）：换 Chrome 登录账号后扩展不在激活 Profile、quick_clip 的
    ⌥ 组合被中文输入法拦截——两类故障都让保存 0 落盘且 rc=0 无声，静默了两周。
    预检把环境前提变成显式断言：读得到前提但缺失 → False（main 终止），
    附带可执行修复提示；Local State 读不到（Chrome 未装等罕见场景）仅警告放行。

    Returns:
      True  = 预检通过（或无法检查但已警告）
      False = 存在硬性缺失，继续跑必然全失败
    """
    ok = True

    # cua-driver daemon：clipper 弹窗回执（list_windows 窗口基线/轮询）硬依赖它。
    # daemon 未起时每篇要白等 ~WAIT_POPUP_APPEAR 秒弹窗超时才失败，预检阶段拦下。
    if mode == "clipper" and "Chrome" in browser_app:
        if not _ensure_daemon_for_receipt():
            print("❌ 预检失败：cua-driver daemon 未运行且自动拉起失败，"
                  "弹窗回执依赖它", flush=True)
            print("   手动启动: CUA_DRIVER_RS_PERMISSIONS_GATE=0 cua-driver serve &", flush=True)
            print("   （不带门旁路时缺授权会弹系统设置等点击，无人值守必挂；用完 cua-driver stop）",
                  flush=True)
            ok = False
        else:
            print("✅ 预检：cua-driver daemon 运行中", flush=True)

    if "Chrome" in browser_app:
        prof = read_chrome_profile_info(chrome_dir)
        if not prof:
            print("⚠️ 无法读取 Chrome Profile 信息（Local State），跳过扩展预检", flush=True)
        else:
            desc = f"Profile '{prof['name']}'({prof['dir']})"
            clip = read_web_clipper_status(prof["dir"], chrome_dir)
            if not clip["installed"]:
                print(f"❌ 预检失败：当前激活 {desc} 未安装 Obsidian Web Clipper", flush=True)
                print("   扩展按 Profile 隔离，装在其他 Profile 无效（2026-08-12 换账号后", flush=True)
                print("   即因扩展不在激活 Profile 静默失败 15 天）。请在【该 Profile 的窗口】重装：", flush=True)
                print("   https://chromewebstore.google.com/detail/obsidian-web-clipper/", flush=True)
                ok = False
            elif not clip["enabled"]:
                print(f"❌ 预检失败：{desc} 的 Web Clipper 已安装但未启用", flush=True)
                print("   打开 chrome://extensions 开启该扩展", flush=True)
                ok = False
            else:
                cmd_key = "_execute_action" if mode == "clipper" else "quick_clip"
                binding = clip["commands"].get(cmd_key, "")
                expected = (_expected_chrome_binding(CLIPPER_MODS, CLIPPER_KEY)
                            if mode == "clipper"
                            else _expected_chrome_binding(["option", "shift"], QUICK_CLIP_KEY))
                if not binding:
                    print(f"❌ 预检失败：{desc} 未绑定 '{cmd_key}' 快捷键", flush=True)
                    print("   打开 chrome://extensions/shortcuts 重新绑定", flush=True)
                    ok = False
                elif binding != expected:
                    # 键位被改绑：保存器仍按常量发送旧键位 → 每篇 popup_missing，
                    # 熔断虽能 3 篇止损但当天批次已烧掉，预检阶段直接拦下
                    print(f"❌ 预检失败：{desc} 的 '{cmd_key}' 键位为 {binding}，"
                          f"但保存器发送的是 {expected}", flush=True)
                    print("   打开 chrome://extensions/shortcuts 改回键位，"
                          "或同步修改 saver 的快捷键常量", flush=True)
                    ok = False
                else:
                    print(f"✅ 预检：{desc} Web Clipper v{clip['version']}，"
                          f"{cmd_key}={binding}", flush=True)

    ime = get_ime_source()
    if mode == "quick" and ime_blocks_option_shortcuts(ime):
        print(f"❌ 预检失败：当前输入法 {ime} 会拦截 ⌥+字母 组合，", flush=True)
        print("   quick 模式(⌥⇧O)的按键永远到不了扩展。请改用 --mode clipper"
              "（⌘⇧O 不受输入法影响）", flush=True)
        ok = False
    else:
        print(f"ℹ️  输入法: {ime or '未知'}", flush=True)

    return ok


# ==================== 微信验证页检测 ====================

# 微信「当前环境异常」风控验证页特征词。saver 自动访问会间歇触发该页，导致 quick_clip
# 打在验证页上无文章内容 → 0 落盘（见 Plans/snoopy-pondering-biscuit.md）。
# Chrome execute JS 已开启，故在 quick_clip 前用 JS 检测 + 自动点「确认」。
VERIFY_KEYWORDS = ("当前环境异常", "验证后才能正常访问", "环境异常", "完成验证")
# 「去验证」按钮(id=js_verify)在验证页渲染较慢，click_confirm 首次可能落空，故重试
VERIFY_CLICK_RETRIES = 4


def ensure_chrome_js_enabled(browser_app: str = "Google Chrome") -> bool:
    """确保 Chrome「允许 Apple 事件中的 JavaScript」已开启。

    Chrome 更新后会重置此设置，导致 execute_chrome_js 全部失败（saver 0 落盘）。
    检测到关闭时通过 cua-driver 自动开启（菜单项 AX 点击不生效，须 patch 偏好，
    开启过程会退出并重启 Chrome）。非 Chrome 浏览器直接放行。

    Returns True if JS execution ready（或非 Chrome），False if enabling failed。
    """
    if browser_app != "Google Chrome":
        return True

    # 确保 Chrome 至少有一个窗口（无窗口时 osascript 报 window 错而非 JS 错，无法判断）
    try:
        subprocess.run(
            ["osascript", "-e",
             f'tell application "{browser_app}" to if (count windows) = 0 then make new window'],
            capture_output=True, text=True, timeout=5,
        )
    except Exception:
        pass

    # 测试 JS 是否可执行
    test_script = f'tell application "{browser_app}" to execute active tab of front window javascript "1"'
    try:
        r = subprocess.run(["osascript", "-e", test_script],
                           capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            return True  # 已开启
    except Exception:
        pass

    # JS 执行失败 → 通过 cua-driver 自动开启
    print("⚠️  Chrome「允许 Apple 事件中的 JavaScript」未开启，正在自动开启...")
    cua_driver = Path.home() / ".local" / "bin" / "cua-driver"
    if not cua_driver.exists():
        print("❌ 未找到 cua-driver，无法自动开启。")
        print("   请手动开启：Chrome 菜单栏 → 查看 → 开发者 → 允许 Apple 事件中的 JavaScript")
        return False

    # 0.31 起 cua 调用带权限门，且本函数在预检（_ensure_daemon_for_receipt）之前
    # 执行：launchd 自启禁用后（2026-12-26）单独跑 saver 时 daemon 常不在，
    # 一次性 CLI 调用的 TCC 身份归调用方、又没有门旁路——不先拉起就会在这里
    # fail-closed。先按生产口径拉起带旁路的 daemon（已在运行则直接复用；拉不起
    # 仍继续，改以一次性调用尝试），CLI 调用也显式注入旁路 env 双保险。
    if not _ensure_daemon_for_receipt():
        print("   cua-driver daemon 未能拉起，改以一次性 CLI 调用尝试")
    env = dict(os.environ)
    env.setdefault("CUA_DRIVER_RS_PERMISSIONS_GATE", "0")

    try:
        r = subprocess.run(
            [str(cua_driver), "call", "page",
             json.dumps({"action": "enable_javascript_apple_events",
                         "bundle_id": "com.google.Chrome",
                         "user_has_confirmed_enabling": True})],
            capture_output=True, text=True, timeout=30, env=env,
        )
        if r.returncode != 0:
            print(f"❌ cua-driver 开启失败: {(r.stderr or r.stdout).strip()}")
            return False
    except subprocess.TimeoutExpired:
        print("❌ cua-driver 开启超时")
        return False
    except Exception as e:
        print(f"❌ cua-driver 开启异常: {e}")
        return False

    print("✅ Chrome JavaScript 已开启（Chrome 正在重启）")

    # 等待 Chrome 重启（带标签页恢复时可能 >7s，单次验证会误判失败），重新创建窗口并验证
    try:
        subprocess.run(
            ["osascript", "-e", f'tell application "{browser_app}" to make new window'],
            capture_output=True, text=True, timeout=5,
        )
        for i in range(5):
            time.sleep(5)
            try:
                r = subprocess.run(["osascript", "-e", test_script],
                                   capture_output=True, text=True, timeout=5)
                if r.returncode == 0:
                    print(f"✅ 验证通过：Chrome JS 执行正常（第 {i + 1} 轮）")
                    return True
            except Exception:
                pass
        print(f"⚠️  开启后验证仍失败: {(r.stderr or r.stdout).strip()}")
        return False
    except Exception as e:
        print(f"⚠️  开启后验证异常: {e}")
        return False


def execute_chrome_js(js: str, browser_app: str = "Google Chrome") -> Optional[str]:
    """通过 AppleScript 在 Chrome 当前标签页执行 JS，返回求值结果字符串。

    照 close_tab 的错误处理：text=True + returncode 检查 + 超时/异常仅警告不 raise。
    引号约定：JS 被拼进 osascript 双引号字符串，JS 内部一律用单引号，不得含未转义
    双引号或反斜杠（否则 osascript 语法错）。osascript 字符串内亦不得有非 ASCII 注释。
    """
    script = f'tell application "{browser_app}" to execute active tab of front window javascript "{js}"'
    try:
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            return r.stdout.strip()
        print(f"    ⚠️ execute_chrome_js 失败: {(r.stderr or r.stdout).strip()}")
    except subprocess.TimeoutExpired:
        print("    ⚠️ execute_chrome_js 超时")
    except Exception as e:
        print(f"    ⚠️ execute_chrome_js 异常: {e}")
    return None


def read_page_snapshot(browser_app: str = "Google Chrome") -> Optional[dict]:
    """读当前页 title + 正文前 800 字 + #publish_time，供验证页/删除判定与发布日期共用。

    publish_time 合并进同一次 AppleScript 往返（原 extract_publish_date_js 独立往返，
    happy-path 每篇省一次 osascript 调用）。失败返回 None。
    """
    js = ("JSON.stringify({title:document.title,"
          "text:(document.body&&document.body.innerText||'').slice(0,800),"
          "publish_time:(document.getElementById('publish_time')||{}).textContent||''})")
    raw = execute_chrome_js(js, browser_app)
    if not raw:
        return None
    try:
        snap = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if isinstance(snap, dict) and "publish_time" not in snap:
        snap["publish_time"] = ""  # mock 注入的旧格式快照兼容
    return snap


def _href_matches_url(href: str, url: str) -> bool:
    """活动标签页 href 是否已切到目标文章。

    强判据是微信文章唯一标识 sn=<hash>：open -a 之后 Chrome 切换活动标签页有延迟，
    期间 href 停在上篇文章——而所有微信文章 path 同为 /s，仅比路径无法区分新旧页。
    无 sn 的 URL 退化为「去协议后整体前缀命中」（best-effort：目标本身就是刚交给
    Chrome 的地址，主要防的还是停在别的页）。
    """
    if not href:
        return False
    m = re.search(r"[?&]sn=([^&#]+)", url or "")
    if m:
        return f"sn={m.group(1)}" in href
    canon = re.sub(r"^https?://", "", url or "", flags=re.I)
    return bool(canon) and canon.lower() in href.lower()


def wait_page_ready(browser_app: str, max_wait: float = None,
                    require_url: str = None) -> float:
    """open_url 后轮询直到页面就绪，返回实际等待秒数。

    require_url 非空时（save_one_article 主路径），单次往返同取 readyState 和
    location.href，就绪条件为 complete 且活动标签已切到本篇——否则首轮轮询可能打在
    还没切走的上篇文章上（它必然 complete），后续快照读旧页面、删除判定有误伤风险。
    require_url 为空保持只问 readyState 的轻量行为。

    以下情况退化为睡满 max_wait（行为不劣于旧版固定等待）：非 Chrome 内核、连续
    4 次拿不到结果（权限丢失等环境异常）、轮询达 MAX_PAGE_POLLS 硬上限或时间到上限。
    """
    if max_wait is None:
        max_wait = WAIT_PAGE_LOAD_MAX
    start = time.time()
    if "Chrome" not in browser_app:
        time.sleep(max_wait)
        return max_wait
    deadline = start + max_wait
    misses = 0
    polls = 0

    def _degrade() -> float:
        remain = deadline - time.time()
        if remain > 0:
            time.sleep(remain)
        return time.time() - start

    while True:
        polls += 1
        js = ("document.readyState+'|'+location.href"
              if require_url else "document.readyState")
        raw = execute_chrome_js(js, browser_app)
        state, _, href = (raw or "").partition("|")
        ready = bool(state) and "complete" in state.lower()
        matched = True if not require_url else _href_matches_url(href, require_url)
        if ready and matched:
            time.sleep(WAIT_PAGE_SETTLE)
            return time.time() - start
        if raw is None:
            misses += 1
            if misses >= 4:  # 环境异常：不空转烧 CPU，直接把余量睡掉
                return _degrade()
        elif polls >= MAX_PAGE_POLLS:  # 有返回但迟迟不满足（含垃圾字符串空转面）
            return _degrade()
        now = time.time()
        if now >= deadline:
            return now - start
        time.sleep(min(WAIT_PAGE_POLL, deadline - now))


def extract_date_from_snapshot(snapshot: Optional[dict]) -> Optional[str]:
    """从 read_page_snapshot 的 publish_time 字段提取 YYMMDD（如 '2026年7月15日 09:56'→260715）。

    非日期文本/字段缺失返回 None，让上游维持命名兜底日期。
    """
    m = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日",
                  (snapshot or {}).get("publish_time") or "")
    if not m:
        return None
    try:
        dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    return dt.strftime("%y%m%d")


# Web Clipper 渐进写入保护：两次采样间隔。实测文章落盘 <1s，双采样一致即可安全认领。
FILE_SETTLE_GAP = 0.35


def _file_write_settled(path: Path, gap: float = None) -> bool:
    """两次采样 size+mtime 一致才认为写盘完成，防认领半成品文件后 rename 撕裂内容。

    取代原固定 WAIT_CLIP_SAVE=4s 起步窗——稳定性检查只在目标候选出现时才付 0.35s，
    文件早已完整时总成本更低且对夜间慢盘同样安全。
    """
    if gap is None:
        gap = FILE_SETTLE_GAP
    try:
        s1 = path.stat()
    except OSError:
        return False
    time.sleep(gap)
    try:
        s2 = path.stat()
    except OSError:
        return False
    return (s1.st_size, s1.st_mtime) == (s2.st_size, s2.st_mtime)


# ==================== 渐进验证：body 长度 debug print 节流 ====================

# 已打印过的 body 长度集合：相同长度只打印一次，避免 launchd/cron 长期跑（1000 篇）
# 累积大量重复 [debug] len(body)=N 噪声（spec §5 实证语义是「采集几个不同长度样本」，
# 相同长度重复打印无信息增益）。
_DEBUG_BODY_LEN_SEEN: Set[int] = set()


# 已打印过疑似漏检自取证的 body 集合：相同 body 只打印一次（单次 run 内去重；
# 跨 launchd run 因进程重启不持久化——这是设计选择：跨 run 重复报警反而对运维友好，
# 不漏报漏检 URL）。
# key 用 body 全文（Set[str]）而非 hash(body)（Set[int]）——消除理论碰撞风险
# （PR #6 review v3 #5）。内存代价可控：只有"含 DELETED 关键词的 body"才被记录
# （合法文章不计），实测每 run < 10 条。
_POSSIBLE_MISS_SEEN: Set[str] = set()


def _log_possible_miss(body: str, url: Optional[str] = None, title: Optional[str] = None) -> None:
    """body >= `_DELETED_REASON_LEN_THRESHOLD`（100）字但含 DELETED 关键词时打自取证诊断（v7 §3.2）。

    不承诺「精准触发排除合法文章」——子串匹配无法区分合法引用整句 vs 真实漏检。
    讨论审查的媒体文章会触发噪声，已知 tradeoff（靠节流 + 接受）。
    body[:200] 截断（对 ≤200 字漏检页覆盖全文含文末 chrome；对 >200 字只截开头，
    chrome 行若在文末仍会丢失——v8 需采集更长样本判断）。

    节流：同一 body 只打一次（单次 run 内去重）。key 用 body 全文（Set[str]）而非
    hash(body)，消除理论碰撞风险（PR #6 review v3 #5）。`_POSSIBLE_MISS_SEEN.add`
    在关键词扫描**后**（仅含关键词才记录）——集合语义清晰（只含可疑漏检 body），
    CPU 影响可忽略；PR #6 review v3 决策保留此模式。

    日志含 url/title 供运维定位漏检文章（PR #6 review v3 #4）。
    不受 IMA_DEBUG_BODY_LEN 门控（PR #6 review v3 #2）——漏检诊断独立于降噪开关，
    两类日志用途相反：[debug] len(body)=N 高频低值（应门控），[疑似漏检自取证]
    低频高值（不应门控）。
    """
    hits = [k for k, _ in _DELETED_REASON_MAP if k in body]
    if not hits:
        return
    is_new = body not in _POSSIBLE_MISS_SEEN
    _POSSIBLE_MISS_SEEN.add(body)  # PR #6 review v3 #5：用 body 全文 key 消除碰撞
    if not is_new:
        return
    url_repr = repr(url) if url else "None"
    title_repr = repr(title)[:80] if title else "None"
    print(f"    [疑似漏检自取证] url={url_repr} title={title_repr} "
          f"len(body)={len(body)} 命中关键词={hits} body[:200]={body[:200]!r}")


# ==================== 永久不可恢复页判定（单源） ====================

# 词表与阈值单源于 ima_common（2026-09-21 提取侧违规探测共用同一表）；
# 语义与防误杀依据（阈值 = 防误杀关键）见 ima_common.DELETED_REASON_MAP 注释。
from ima_common import (
    DELETED_REASON_LEN_THRESHOLD as _DELETED_REASON_LEN_THRESHOLD,
    DELETED_REASON_MAP as _DELETED_REASON_MAP,
)


def _deleted_reason(snapshot: Optional[dict]) -> Optional[str]:
    """永久不可恢复页判定 + reason 映射（单源实现）。

    返回 None ⇔ 非删除页（含普通文章、验证页、空快照）；返回 reason 字符串 ⇔ 是
    永久不可恢复页（发布者删除 / 违规不可查看 / 账号屏蔽 / 作者隐私设置）。

    判定：len(body) < `_DELETED_REASON_LEN_THRESHOLD`（100）阈值 + _DELETED_REASON_MAP
    关键词子串匹配（k in body，非正则）。只查 body（snapshot['text']），不并 title——
    删除页 title 恒为「微信公众平台」不含关键词，并 title 无益；而合法文章 title 可能含
    「此账号已被屏蔽」等名词性短语（如「评此账号已被屏蔽现象」），并 title 会在慢加载
    body='' 时误杀合法文章。

    阈值是防误判的关键——合法讨论审查的文章前 800 字正文 ≫ 100，靠阈值防 mark_deleted
    永久跳过导致不可逆数据丢失。不得简化成纯关键词匹配（丢阈值 = 误杀合法文章）。
    """
    if not snapshot:
        return None
    body = snapshot.get("text") or ""    # 只查 body，不并 title（防标题误杀）
    if len(body) >= _DELETED_REASON_LEN_THRESHOLD:
        return None
    for keyword, reason in _DELETED_REASON_MAP:    # 顺序敏感：首条命中决定 reason
        if keyword in body:                         # 子串匹配（非正则）
            return reason
    return None


def is_verify_page(snapshot: Optional[dict]) -> bool:
    """判断页面快照是否为微信风控验证页（纯函数）。

    前置 _deleted_reason 排除——在 _deleted_reason 判定范围内（body < _DELETED_REASON_LEN_THRESHOLD（100）字且含
    _DELETED_REASON_MAP 关键词）的永久不可恢复页不是验证页，避免 handle_verify_page
    对屏蔽/违规页浪费 ~12-14s 重试（click_confirm 误点通用按钮 + 两轮 attempt sleep）。
    验证页 body 不含 _DELETED_REASON_MAP 关键词 → _deleted_reason 返回 None → 原逻辑不变。

    text 或 title 含验证词 → 强信号；或 title='微信公众平台' 且 text 短（<50字，验证页
    没渲染——慢加载文章 text 已有长正文时不误判，避免 click_confirm 误点正文按钮）。
    """
    if not snapshot:
        return False
    if _deleted_reason(snapshot) is not None:       # 前置排除：删除页不是验证页
        return False
    title = snapshot.get("title") or ""
    text = snapshot.get("text") or ""
    if any(k in text + title for k in VERIFY_KEYWORDS):
        return True
    return title == "微信公众平台" and len(text) < 50


def click_confirm(browser_app: str = "Google Chrome") -> bool:
    """点掉验证页「去验证」按钮，返回是否点到。

    优先 getElementById('js_verify')——验证页「去验证」a 的稳定 id，不依赖 selector 时机
    （实测 selector 遍历在 saver 自动跑时偶发漏点）。js_verify 不在时退回 selector 文本匹配。
    execute_chrome_js 返回 '1' 表示点到。

    JS 用 IIFE（立即执行函数表达式）而非语句序列——Chrome AppleScript `execute javascript`
    期望单一表达式，语句序列 `var v=...; if(v){v.click();'1'}else{...}` 的 '1' 没被作为
    返回值（systematic-debugging 假设 A10 修复；commit 0babc10 诊断证实 js_verify 存在但
    旧 JS 返回非 '1'）。IIFE `(function(){...})()` 明确 return，是单一表达式。

    诊断（systematic-debugging 假设 A9）：点击失败时 dump DOM 验证「去验证」按钮是否在
    iframe 内。已知矛盾：read_page_snapshot 用 body.innerText 能看到「去验证」，但
    getElementById/querySelectorAll 找不到——疑似 iframe 隔离。修复 A10 后此分支应不再
    触发（js_verify 存在 + IIFE 正确 return '1'）；若仍触发说明 A10 不完整或根因在别处。
    """
    # IIFE：单一表达式，明确 return '1' / '0'
    js_click = ("(function(){"
                "var v=document.getElementById('js_verify');"
                "if(v){v.click();return '1'}"
                "var b=[...document.querySelectorAll('button,a,[role=button],input[type=button],input[type=submit]')];"
                "var k=['确认','继续访问','继续','确定','去验证'];"
                "for(var e of b){var t=(e.textContent||e.value||'').trim();"
                "if(k.some(function(x){return t.indexOf(x)>=0})){e.click();return '1'}}"
                "return '0'"
                "})()")
    result = execute_chrome_js(js_click, browser_app)
    if result == "1":
        return True

    # 诊断（systematic-debugging）：点击失败时 dump DOM。修复 A10 后此分支应不再触发
    # （js_verify 存在 + IIFE 正确 return '1'）；若仍触发说明 A10 不完整或根因在别处
    # result_value 用 would-click-1 不触发二次点击（避免 v.click() 副作用）
    js_diag = ("JSON.stringify({"
               "js_verify_exists: !!document.getElementById('js_verify'),"
               "result_value: (function(){var v=document.getElementById('js_verify');if(v){return 'would-click-1'}return '0'})(),"
               "iframe_count: document.querySelectorAll('iframe').length,"
               "iframe_paths: [...document.querySelectorAll('iframe')].map(f => f.src || f.getAttribute('src') || '<no-src>').slice(0, 5),"
               "iframe_texts: [...document.querySelectorAll('iframe')].map(f => { try { return ((f.contentDocument && f.contentDocument.body && f.contentDocument.body.innerText) || '').slice(0, 200) } catch(e) { return '<cross-origin>' } }),"
               "iframe_has_quyanzheng: [...document.querySelectorAll('iframe')].some(f => { try { return ((f.contentDocument && f.contentDocument.body && f.contentDocument.body.innerText) || '').indexOf('去验证') >= 0 } catch(e) { return false } }),"
               "clickable_texts: [...document.querySelectorAll('button,a,[role=button],input[type=button],input[type=submit]')].map(e => (e.textContent || e.value || '').trim()).filter(t => t).slice(0, 10),"
               "body_text_snippet: ((document.body && document.body.innerText) || '').slice(0, 200)"
               "})")
    diag_raw = execute_chrome_js(js_diag, browser_app)
    print(f"    [诊断 click_confirm 失败 DOM] {diag_raw}", flush=True)

    return False


def handle_verify_page(browser_app: str = "Google Chrome",
                       initial_snap: Optional[dict] = None) -> bool:
    """检测并处理微信验证页。返回是否遇到过验证页（True=遇到过，False=非验证页）。

    initial_snap：调用方若已持有 read_page_snapshot 快照则传入复用，首轮免一次
    AppleScript 往返；不传时行为与旧版完全一致（自行探测）。注意传 None 与不传等价。

    在 quick_clip 前调用：非验证页直接放行；验证页则自动点「确认」，最多 2 轮（应对二次
    确认）。点不掉则放弃——quick_clip 会在验证页失败，save_one_article 返回 False，
    obsidian_saved 保持 0，下次 get_unsaved_articles 自动重试，不丢数据。
    每次命中打印 title+text 片段用于自取证（迭代 VERIFY_KEYWORDS / click_confirm）。
    """
    encountered = False
    pending_snap = initial_snap
    for attempt in range(2):
        # 首轮可用调用方快照；此后页面可能因确认点击跳转，必须重新探测
        snap = pending_snap if pending_snap is not None else read_page_snapshot(browser_app)
        pending_snap = None
        if not snap or not is_verify_page(snap):
            return encountered  # 非验证页：首次则 False；点确认后离开则 True
        encountered = True
        print(f"    ⚠️ 检测到微信验证页，尝试自动确认（轮 {attempt + 1}/2）")
        print(f"       [自取证] title={snap.get('title')!r} text={(snap.get('text') or '')[:120]!r}")
        # 「去验证」a(id=js_verify)渲染慢，click_confirm 首次可能落空 → 重试等渲染
        clicked = False
        for _ in range(VERIFY_CLICK_RETRIES):
            if click_confirm(browser_app):
                clicked = True
                break
            time.sleep(1.0)
        if not clicked:
            print("    ⚠️ 未找到确认按钮，放弃（保持未保存，下次重试）")
            return True
        time.sleep(3.0)  # 等点确认后页面跳转到真文章
    return True


def _notify_human(subtitle: str, message: str = "") -> None:
    """macOS 通知铃：滑块出现/超时时提醒在场真人（含提示音）。

    通知是锦上添花——任何异常静默吞掉，绝不能影响保存链路。
    """
    try:
        def _esc(s: str) -> str:
            return s.replace("\\", "\\\\").replace('"', '\\"')

        script = (f'display notification "{_esc(message[:120])}" '
                  f'with title "IMA 保存器" subtitle "{_esc(subtitle[:60])}" '
                  f'sound name "Glass"')
        subprocess.run(["osascript", "-e", script], timeout=5, capture_output=True)
    except Exception:
        pass


def wait_human_solve_captcha(browser_app: str, title: str, window: float):
    """人在回路：轮询等真人拖滑块，返回解除后的新鲜快照；超时返回 None。

    窗口内自动化零击键（纯读快照），不影响用户操作；解除后调用方拿返回的
    快照走正常流程（删除判定/发布日期/剪藏）。返回的快照可能是 None（用户
    拖完但复读失败）——调用方以 is_verify_page 判定，None 不触发放弃路径。
    """
    deadline = time.time() + window
    print(f"    🙋 请在 Chrome 中拖动滑块完成验证（最长 {window:.0f}s）: {title[:40]}...")
    _notify_human("滑块验证，请拖动", f"请在 {window:.0f}s 内拖动滑块：{title[:40]}")
    while time.time() < deadline:
        time.sleep(HUMAN_VERIFY_POLL)
        snap = read_page_snapshot(browser_app)
        if snap and not is_verify_page(snap):
            print("    ✅ 验证已解除，继续保存")
            return snap
    print("    ⚠️ 人工验证窗口超时")
    _notify_human("验证窗口超时", f"本篇计失败留待重试：{title[:40]}")
    return None


# ==================== Vault 文件重命名 ====================

def _non_conflicting_path(target: Path, source: Path) -> Path:
    """若 target 已存在且非 source 自身，追加 ' 2'/' 3' 序号后缀避免覆盖。

    Path.rename 在 POSIX 上原子覆盖目标；无守卫时两篇 sanitize 后同名的文章，
    第二篇会静默覆盖第一篇已落盘的 .md（永久丢数据）。此函数把目标改到不冲突路径，
    追加序号保留两文件。

    注意：与 reclaim_clippings 的冲突策略相反——reclaim 命中冲突直接跳过、把孤儿
    留在 Clippings；本函数追加序号保留两文件（saver 场景下两篇都是刚 clip 的有效内容，
    不能丢）。两者对同一 exists()+resolve() 条件采取不同动作，并非"对齐"。
    """
    if not target.exists() or target.resolve() == source.resolve():
        return target
    stem, suffix = target.stem, target.suffix
    n = 2
    while True:
        cand = target.with_name(f"{stem} {n}{suffix}")
        # macOS 文件名 255 字节上限：序号递增使名字变长，超限时 Path.exists() 会把
        # ENAMETOOLONG 静默当"可用"返回非法路径 → 随后 rename 崩。超限即按字节截断
        # stem 给 " N<suffix>" 留余量后重试（触发需数千同名冲突，属防御性兜底）。
        if len(cand.name.encode("utf-8")) > 255:
            stem = stem.encode("utf-8")[:240].decode("utf-8", errors="ignore")
            n = 2  # stem 缩短后从序号 2 重新找，避免 n 冻结导致的理论死循环（物理不可触发：
                   # 240B stem 需 ~10^12 同名冲突才会使后缀再超限，属防御性兜底，无单测覆盖）
            continue
        if not cand.exists() or cand.resolve() == source.resolve():
            return cand
        n += 1


# Web Clipper 落盘的干扰页内容特征。saver 在验证页/删除页上 quick_clip 会把干扰页存成 md
# （title=微信公众平台），find_and_rename 须排除这类文件，防止把干扰页当文章认领。
# 删除页命中后已短路不 clip，此处为防御性兜底（时序异常/短路未生效时仍能拦截）。
VERIFY_CLIPPING_MARKERS = ("环境异常", "完成验证", "去验证")
# 与 _DELETED_REASON_MAP 分离：CLIPPING 场景 .md 文件检测，全用整句更保守。
# 前 3 条与 _DELETED_REASON_MAP 有意保持一致（微信改文案时维护者须同步两处）；
# 不抽取公共子集——抽象成本 > 低频同步成本（YAGNI）。
# 注意：生产 CLIPPING 路径上，_is_verify_clipping ① title=='微信公众平台' 第一检抢先
# 命中（微信系统提示页落盘 title 恒为此），② 对屏蔽/违规页是概率性兜底（应对 title 变种）。
DELETED_CLIPPING_MARKERS = (
    "该内容已被发布者删除",
    "此内容因违规已删除",
    "此内容因违规无法查看",
    "此账号已被屏蔽，内容无法查看",  # sentence（_DELETED_REASON_MAP 第 4 条用 prefix；策略不同）
)


def _wechat_platform_title_hit(txt: str) -> bool:
    """frontmatter title 精确等于「微信公众平台」⇔ Web Clipper 把验证/滑块页剪藏成了 .md。

    文章落盘 title 恒为文章名，微信系统提示页（验证页/滑块页）落盘 title 恒为此值，
    是无歧义强标志——认领跳过与本轮落盘垃圾清理共用此判据（单一事实源）。
    只在首个 frontmatter 块（--- ... ---）内搜，避免正文 YAML 代码块（讲 Web Clipper 等
    技术文章引用 frontmatter 示例）误判。兼容 YAML 引号变体（双引号/单引号/无引号；
    纯中文 title 常态无引号）。
    """
    fm = re.match(r'^---\s*\n(.*?)\n---', txt, re.DOTALL)
    fm_text = fm.group(1) if fm else ""
    return bool(re.search(r'^title:\s*["\']?微信公众平台["\']?\s*$', fm_text, re.MULTILINE))


def _is_wechat_platform_clipping(md_path: Path) -> bool:
    """路径版：读文件后判 frontmatter title 是否「微信公众平台」（OSError → False）。"""
    try:
        txt = md_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return _wechat_platform_title_hit(txt)


def _is_verify_clipping(md_path: Path) -> bool:
    """检测 Web Clipper 落盘的 .md 是否为验证页/删除页等干扰内容（非文章）。

    title=微信公众平台 是验证页落盘强标志（文章 title 是文章名）→ 直接判定。
    DELETED marker（整句）仅在正文短（剥 frontmatter 后 <200 字）时单命中可靠——删除页 .md 仅一句提示，
    合法文章即便引用整句正文也很长，避免误判 → 跳过认领 → 静默保存失败。
    VERIFY marker（环境异常等短词）正文也可能含 → 要求 ≥2 个同时命中，避免误伤合法文章。
    """
    try:
        txt = md_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    # 验证页落盘 frontmatter title 恒为"微信公众平台"（文章 title 是文章名）→ 直接判定。
    if _wechat_platform_title_hit(txt):
        return True
    # 删除页 .md 仅一句提示（正文很短）；合法文章即便正文引用整句，.md 正文也很长 →
    # 要求正文短才判删除页落盘，避免误伤引用整句的合法文章（静默跳过认领 = 永久卡队列）。
    # 剥 frontmatter 后算长度：真实 Web Clipper frontmatter（source URL 150+字 + author +
    # published + tags）已 ~200 字，含 frontmatter 算长度会让 path ② 永不触发（fix #4）。
    fm = re.match(r'^---\s*\n(.*?)\n---', txt, re.DOTALL)
    body_text = txt[fm.end():] if fm else txt
    if len(body_text) < 200 and any(k in txt for k in DELETED_CLIPPING_MARKERS):
        return True
    return sum(1 for k in VERIFY_CLIPPING_MARKERS if k in txt) >= 2


_YAML_EMPTY_SCALARS = ("null", "Null", "NULL", "~", ">", ">-", ">+", "|", "|-", "|+")


def _yaml_scalar_empty(raw: str) -> bool:
    """YAML 标量是否语义为空：裸空 / 成对引号包空 / null|~|块标量指示符。

    评审 M-1：旧正则 `["\\']?\\S` 会把 `source: ""` 的闭合引号当内容，漏报空壳。
    引号内的值视为显式字符串，引号内全空才算空（复查 Minor-6：`"null"` 是字面
    字符串不是 YAML null——误判方向也是失败安全：只跳认领/严判据，不动文件）。
    """
    v = raw.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        return v[1:-1].strip() == ""
    return v == "" or v in _YAML_EMPTY_SCALARS


def _frontmatter_source_empty(fm_text: str) -> bool:
    """frontmatter 文本里 source 键是否「语义为空」：键缺失 / 裸空 / 引号包空 /
    null / ~ / 块指示符都算空；引号内是显式字符串（`"null"` 有值，复查 Minor-6）。

    单源供两处共用（空壳宽判据 + 近空处置闸），保证「有 source 值」的口径不漂移。
    [ \\t] 限键后同行空白：\\s* 会跨行吃掉换行后匹配到下一字段首字符，把空 source
    误判为有值（写守卫时踩过的坑）。
    """
    m_src = re.search(r'^source:[ \t]*(.*)$', fm_text, re.MULTILINE)
    return m_src is None or _yaml_scalar_empty(m_src.group(1))


def _empty_clip_shell_hit(txt: str) -> bool:
    """空壳剪藏**宽判据**（只用于阻止认领，不用于物理处置）：frontmatter source
    语义为空 且 剥 frontmatter 后正文过短。

    Web Clipper 偶发在内容负载丢失时落一个模板渲染后全空的 .md（生产实测 70B：
    title/source/author/published/created/description/tags 七字段全空、无正文）。
    这类文件是「完整写入但内容为空」，能通过 _file_write_settled 稳态检查（它防的
    是半成品），被认领改名后 mark_saved → 「DB 已保存、vault 无正文」静默丢内容
    （2026-05 起生产至少 10 篇）。双条件都命中才判空壳：source 有值的合法短文
    （正文含标题等元数据且剪藏恒带 source）不误伤。

    评审 I-1：宽判据会命中「无 source 键 + 短正文」的用户手写笔记形状——所以
    物理处置必须另过 _empty_clip_shell_strict 严判据，本函数只决定「本轮不认领」。
    """
    txt = txt.removeprefix("\ufeff")  # 评审 M-1：BOM 会让 ^--- 失配（实测漏报）
    fm = re.match(r'^---\s*\n(.*?)\n---', txt, re.DOTALL)
    if not fm:
        return False
    body_text = txt[fm.end():]
    return (_frontmatter_source_empty(fm.group(1))
            and len(body_text.strip()) < EMPTY_CLIP_BODY_MIN_CHARS)


def _empty_clip_shell_strict(txt: str) -> bool:
    """空壳剪藏**严判据**（物理处置的前置条件）：Web Clipper 模板七键齐备且值全空。

    调用前宽判据（_empty_clip_shell_hit）必已命中；本函数把「用户手写的无 source
    短笔记」「半壳（title 有值余全空）」排除在物理处置之外（评审 I-1）。生产 70B
    空壳七键全空必命中；正常剪藏任意一键有值即不命中。
    """
    txt = txt.removeprefix("\ufeff")
    fm = re.match(r'^---\s*\n(.*?)\n---', txt, re.DOTALL)
    if not fm:
        return False
    values = {}
    for line in fm.group(1).splitlines():
        m_key = re.match(r'^([A-Za-z][\w-]*)[ \t]*:(.*)$', line)
        if m_key and m_key.group(1) not in values:
            values[m_key.group(1)] = m_key.group(2)
    if not all(k in values for k in EMPTY_CLIP_TEMPLATE_KEYS):
        return False
    return all(_yaml_scalar_empty(values[k]) for k in EMPTY_CLIP_TEMPLATE_KEYS)


def _strip_md_noise(body: str) -> str:
    """正文去结构噪声：图片 / HTML 标签 / md 标记 / 空白，链接保留锚文本，再全文
    剔除微信剪藏尾部 chrome 与赞赏 widget 短语。返回「可见正文字符」串供计数。"""
    s = re.sub(r'!\[[^\]]*\]\([^)]*\)', '', body)          # ![alt](url) 图片
    s = re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', s)          # [text](url) 链接留文字
    s = re.sub(r'<[^>]+>', '', s)                            # <iframe …> 等 HTML 标签
    s = re.sub(r'[*_~`>#|]+', '', s)                         # md 标记字符
    s = re.sub(r'\s+', '', s)
    for ph in _CLIPPER_CHROME_PHRASES:
        s = s.replace(ph, '')
    return s


def _near_empty_body_chars(txt: str) -> int:
    """剥 frontmatter 后的去噪正文字符数（无 frontmatter 按原文计）。

    --verify-content 对账复用（报告里带出字数），守卫判定走 _near_empty_body_hit。
    """
    txt = txt.removeprefix("\ufeff")
    fm = re.match(r'^---\s*\n(.*?)\n---', txt, re.DOTALL)
    return len(_strip_md_noise(txt[fm.end():] if fm else txt))


def _body_image_count(txt: str) -> int:
    """剥 frontmatter 后正文的内容图数量（`![]()` 图片语法计数，无 frontmatter 按原文计）。

    图片豁免用（2026-12-09 简街实证：原文即图片帖、剪藏忠实，去噪正文仅 36 字
    但 3 图——图 ≥ NEAR_EMPTY_BODY_MIN_IMAGES 视为图片帖放行）。
    已知代价：渲染失败产物图数不定（生产实证 0-7 图，Gromov 71 字/7 图），
    ≥2 图的渲染失败剪藏会被豁免漏放——用户接受的取舍，详见常量注释。
    """
    txt = txt.removeprefix("\ufeff")
    fm = re.match(r'^---\s*\n(.*?)\n---', txt, re.DOTALL)
    body = txt[fm.end():] if fm else txt
    return len(re.findall(r'!\[[^\]]*\]\([^)]*\)', body))


def _near_empty_body_hit(txt: str) -> bool:
    """近空正文判据：有 frontmatter，且（去噪正文 < NEAR_EMPTY_BODY_MIN_CHARS 字
    且内容图 < NEAR_EMPTY_BODY_MIN_IMAGES 张）。

    「HTML 有内容但浏览器渲染不出正文」签名（2026-12-09 粗心 16 字/0 图）：
    frontmatter 满值、source 有值，_empty_clip_shell_hit 宽判据（要求 source 空）
    必不命中 → 旧链路直接 mark_saved。图片豁免（同日用户拍板）：内容在图里的
    合法图片帖不拦——简街 36 字/3 图实证；渲染失败产物图数不定（生产实证 0-7 图），
    ≥2 图即漏放——用户接受的已知代价（详见 NEAR_EMPTY_BODY_MIN_IMAGES 注释）。
    要求有 frontmatter：剪藏产物恒有；无 fm 的用户手写笔记不判（守卫不碰）。
    对账口径不要求 fm（DB 标 saved 而文件无 fm 且近空正是异常），但同样过图片豁免。
    调用方须保证宽判据已先行短路（70B 全空壳走空壳严判据处置——保 I-1 语义）。
    """
    if not re.match(r'^---\s*\n(.*?)\n---', txt.removeprefix("\ufeff"), re.DOTALL):
        return False
    return (_near_empty_body_chars(txt) < NEAR_EMPTY_BODY_MIN_CHARS
            and _body_image_count(txt) < NEAR_EMPTY_BODY_MIN_IMAGES)


# 守卫打印去重（单次 run 内）：歧义分支的守卫在落盘轮询里逐迭代重跑（~16 次/轮），
# 同一文件不去重会把「疑似空壳跳过认领」刷屏 30+ 行（复查 Minor-3）。跨 run 因进程
# 重启不持久化，与 _DEBUG_BODY_LEN_SEEN 同设计选择。键用完整路径而非文件名：
# 同 run 内同名第二份产物（如就地重试的第二个 Untitled.md，落在不同目录）各有
# 明细行（12-09 评审 MIN-4），同路径的逐迭代重跑仍只打一次。
_SHELL_GUARD_REPORTED: Set[str] = set()


def _print_shell_guard_once(path_key: str, line: str) -> None:
    """同一文件的守卫处置/跳过说明每次 run 只打印一次；行为（返回值）不受影响。"""
    if path_key not in _SHELL_GUARD_REPORTED:
        _SHELL_GUARD_REPORTED.add(path_key)
        print(line)


def _block_if_empty_clip_shell(md_file: Path) -> bool:
    """无正文剪藏守卫：空壳（frontmatter 全空）+ 近空正文（渲染失败签名）双判据。

    宽判据 _empty_clip_shell_hit 或近空判据 _near_empty_body_hit 命中 → 阻止认领
    （返回 True）；对应处置条件（严判据 / frontmatter 有 source 键）命中 → 另移入
    vault .trash 并置 _SHELL_CLIP_REMOVED（save_one_article 终局按 empty_clip 失败
    + 就地重试一次）。OSError（读失败）→ False，按非空壳走正常认领。

    评审 I-1/M-3 收口：
    - 宽严分离——宽判据会命中「无 source 键 + 短正文」的用户手写笔记，那种文件
      只跳过认领（60s 认领窗口自然过期，不影响后续轮询），绝不动文件；近空分支
      同构：source 键存在（剪藏产物恒带）才物理处置，无 source 键只跳认领；
    - 物理处置改移 .trash（Obsidian 删除文件的默认去处；认领扫描与
      --verify-content 都不看 .trash），不再 unlink；
    - 移动失败也置旗标并阻止认领——绝不回落成认领改名（旧行为会 mark_saved，
      正是守卫要防的「DB 已保存、vault 无正文」）。
    """
    try:
        txt = md_file.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    if _empty_clip_shell_hit(txt):
        # 空壳分支优先：70B 全空壳按七键严判据处置，不走近空分支（保 I-1 语义）
        if not _empty_clip_shell_strict(txt):
            _print_shell_guard_once(str(md_file),
                f"    ⚠️ 疑似空壳但模板七键不全（防误删不处置），本轮跳过认领: {md_file.name[:50]}")
            return True
        shell_desc = "空壳剪藏（frontmatter 全空、正文未写入）"
    elif _near_empty_body_hit(txt):
        fm = re.match(r'^---\s*\n(.*?)\n---', txt.removeprefix("\ufeff"), re.DOTALL)
        # 处置闸与宽判据同一 source 口径（_frontmatter_source_empty 单源）：键缺失
        # 或值为空（裸 `source:` 空键）都算「没有可信剪藏来源」→ 疑手写笔记/残稿，
        # 只跳认领绝不动文件（12-09 评审探针 B：裸空键旧实现会被误判成剪藏形状摘除）
        if _frontmatter_source_empty(fm.group(1)):
            # 分类口径（12-09 复查 F-2，文档化决策）：本分支不置 _SHELL_CLIP_REMOVED
            # → save_one_article 终局按 file_not_found（环境类）归类——不计 empty_clip
            # 终态计数、无就地重试。与半壳「模板七键不全」先例同构：疑手写笔记不能动
            # 文件，也不该把「疑似」当确定性失败推向终态；重复出现靠本守卫打印（每
            # run 一次）+ reclaim 不回收清单暴露。
            _print_shell_guard_once(str(md_file),
                f"    ⚠️ 正文近空但无 source 值（疑手写短笔记不处置），本轮跳过认领: {md_file.name[:50]}")
            return True
        shell_desc = (f"正文近空（去噪 {_near_empty_body_chars(txt)} 字/"
                      f"{_body_image_count(txt)} 图，低于 {NEAR_EMPTY_BODY_MIN_CHARS}字"
                      f"·{NEAR_EMPTY_BODY_MIN_IMAGES}图阈值，疑页面渲染失败）")
    else:
        return False
    global _SHELL_CLIP_REMOVED
    trash = VAULT_DIR / ".trash"
    try:
        trash.mkdir(exist_ok=True)
        dst = _non_conflicting_path(trash / md_file.name, md_file)
        md_file.rename(dst)
        _print_shell_guard_once(str(md_file),
            f"    ⚠️ {shell_desc}：已移入 .trash {md_file.name[:50]}")
    except OSError as e:
        # 摘除失败：文件留在原地（60s 后自然滑出认领窗口），但本篇必须按 empty_clip
        # 失败待重试，绝不能把已知空壳认领进 KB
        _print_shell_guard_once(str(md_file),
            f"    ⚠️ {shell_desc}移入 .trash 失败（{e}），本轮不认领: {md_file.name[:50]}")
    _SHELL_CLIP_REMOVED = True
    return True


def _purge_new_verify_clippings(existing_files: set) -> int:
    """认领失败后清理本轮新落盘的验证页剪藏垃圾（frontmatter title=微信公众平台）。

    quick_clip 打在验证/滑块页上会落盘此类 .md：认领按文章标题匹配必然失配 → 计失败，
    但垃圾滞留 Clippings 永不清理（2026-09-27 实测单轮 12 个；认领路径只跳过不删除，
    最早的同类垃圾已潜伏 7 周）。仅删 title 精确命中的文件——不可逆操作收窄到无歧义
    强标志，删除页/宽口径命中仍走认领跳过兜底，不做物理删除。
    existing_files：打开文章前的 (Path, mtime) 快照，只清本轮新增，不碰存量文件。

    返回删除的文件数。
    """
    purged = 0
    if not CLIPPINGS_DIR.exists():
        return 0
    seen_paths = {p for (p, _m) in existing_files}
    for f in CLIPPINGS_DIR.rglob("*.md"):
        if f in seen_paths or not _is_wechat_platform_clipping(f):
            continue
        try:
            f.unlink()
            purged += 1
            print(f"    🧹 已清理验证页剪藏垃圾: {f.name}")
        except OSError:
            pass
    return purged


def _snapshot_claimable_files() -> set:
    """(Path, mtime) 快照，与 find_and_rename 的认领扫描同口径：
    CLIPPINGS_DIR rglob（含畸形嵌套深处）+ VAULT_DIR 顶层 glob（不递归全 vault）。
    从 save_one_article 抽出：空壳摘除后的就地重试（评审 I-3）需要重新快照，
    防两次触发的产物互成歧义。"""
    existing = set()
    for d in [CLIPPINGS_DIR, VAULT_DIR]:
        if d.exists():
            # 与 find_and_rename 一致：CLIPPINGS_DIR 用 rglob，否则快照漏记深层文件，
            # 轮询时会把旧的畸形目录文件误判为"新文件"而错认领。
            matcher = d.rglob if d == CLIPPINGS_DIR else d.glob
            for f in matcher("*.md"):
                try:
                    existing.add((f, os.path.getmtime(f)))
                except OSError:
                    pass
    return existing


def _fire_clipper(browser_app, mode, shortcut_mods) -> bool:
    """按模式触发一次剪藏。False = clipper 弹窗未出现（popup_missing，调用方快速失败）。

    从 save_one_article 抽出：空壳摘除后的就地重试（评审 I-3）需要再触发一次，
    触发逻辑必须与首触发完全同构。"""
    global _ADD_BUTTON_CLICKED
    _ADD_BUTTON_CLICKED = False  # 每次触发前重置：上一弹窗的点击状态不得跨篇复用
    if mode == "quick":
        print(f"    触发 quick_clip ({'+'.join(shortcut_mods)}+{QUICK_CLIP_KEY})...")
        # 诊断（systematic-debugging 假设 A5）：打印当前前台应用，验证 launchd 跑时
        # Chrome 是否真的获得焦点。预期：交互式跑 → 'Google Chrome'；launchd 跑若
        # 返回其他值或 <empty>，则 A5 成立（GUI session 隔离）。
        print(f"    [诊断] quick_clip 触发时前台应用={get_frontmost_app()!r}", flush=True)
        trigger_quick_clip(shortcut_mods)
        return True
    print(f"    触发 clipper (Cmd+Shift+{CLIPPER_KEY})...")
    if "Chrome" in browser_app:
        return trigger_clipper_with_receipt()
    trigger_clipper_and_save(shortcut_mods)
    return True


def _poll_for_clip(title, date_str, existing_files, target_folder):
    """轮询等待剪藏落盘并认领（一轮完整 WAIT_CLIP_TOTAL 预算）。返回
    find_and_rename_in_vault 的二元组 (renamed, actual_date)。"""
    deadline = time.time() + WAIT_CLIP_TOTAL
    while time.time() < deadline:
        renamed, actual_date = find_and_rename_in_vault(
            title, date_str, existing_files, target_folder=target_folder,
            require_stable=True,
        )
        if renamed:
            return renamed, actual_date
        time.sleep(WAIT_CLIP_POLL)
    return False, None


def find_and_rename_in_vault(
    title: str,
    date_str: str,
    existing_files: set,
    search_dirs: list = None,
    target_folder: str = None,
    require_stable: bool = False,
):
    """
    在 Obsidian vault 中找到 Web Clipper 刚保存的文件，
    重命名为 YYMMDD title.md 格式，并移动到目标文件夹。

    existing_files: set of (Path, mtime) tuples captured before opening article
    target_folder: 目标文件夹名称（如 "AI"），如果为 None 则保持在原位置
    require_stable: True 时认领前用 _file_write_settled 双采样确认写盘完成，
      半成品文件本轮跳过由外层轮询重试（唯一调用方 _poll_for_clip 传 True，
      空壳守卫的歧义分支同样先验稳态）

    返回 (renamed: bool, actual_date_used: Optional[str])：
      - renamed=True 时 actual_date_used 是实际用于命名的日期
        （可能从文件内容 *YYYY年M月D日* 提取，覆盖了降级为"今天"的输入 date_str）
      - renamed=False 时 actual_date_used 为 None
    调用方（save_one_article → mark_saved）必须用此返回值把真实日期存进 DB published_date，
    避免 DB 存今天、文件名存真实日期的不一致。
    """
    if search_dirs is None:
        search_dirs = [CLIPPINGS_DIR, VAULT_DIR]

    target_name = f"{date_str} {sanitize_filename(title)}.md"

    # 确定目标路径
    if target_folder:
        # 创建目标文件夹路径
        folder_path = VAULT_DIR / target_folder
        folder_path.mkdir(parents=True, exist_ok=True)
        final_target_path = folder_path / target_name
    else:
        # 不移动，只重命名
        final_target_path = None

    # 一次性扫描所有目录的近 60s 内 .md 文件（避免第一步、第二步各 glob 整个 vault）
    now = time.time()
    existing_paths = {ef[0] for ef in existing_files}
    recent_files = []  # (path, mtime, is_new)
    for search_dir in search_dirs:
        if not search_dir.exists():
            continue
        # CLIPPINGS_DIR 用 rglob：Web Clipper 偶发把含 \n 的 title 当文件名 → 畸形嵌套
        # 目录，glob("*.md") 只扫顶层会漏掉深处完好的 .md（见 id=2913）。
        # VAULT_DIR 保持 glob，避免递归扫全 vault 拖慢。
        matcher = search_dir.rglob if search_dir == CLIPPINGS_DIR else search_dir.glob
        for md_file in matcher("*.md"):
            try:
                mtime = os.path.getmtime(md_file)
            except OSError:
                continue
            if now - mtime > 60:
                continue
            if _is_verify_clipping(md_file):
                continue  # 验证页落盘，非文章，跳过认领（防错误数据）
            recent_files.append((md_file, mtime, md_file not in existing_paths))

    # 第一步：精确匹配 —— 标题与文件名互为子串（substring gate 已足够强，移除对中文无效的字符集启发式）
    candidates = [
        (f, m) for f, m, _ in recent_files
        if now - m <= 30 and (title in f.stem or f.stem in title)
        and len(f.stem) > 10 and len(title) > 10
    ]
    if candidates:
        candidates.sort(key=lambda x: x[1], reverse=True)
        md_file = candidates[0][0]
        if require_stable and not _file_write_settled(md_file):
            print("    ⏳ 候选文件仍在写盘，本轮跳过待下轮轮询")
            return False, None
        if _block_if_empty_clip_shell(md_file):
            return False, None  # 空壳已摘除：继续轮询（真文件可能晚到），终局按 empty_clip 失败
        stem = md_file.stem
        # 从文件内容提取真实发布日期（Web Clipper 保留 *YYYY年M月D日*），覆盖降级值
        try:
            file_date = extract_date_from_content(md_file.read_text(encoding="utf-8", errors="ignore"))
            if file_date and file_date != date_str:
                date_str = file_date
                target_name = f"{date_str} {sanitize_filename(title)}.md"
                if target_folder:
                    final_target_path = folder_path / target_name
        except OSError:
            pass
        if target_folder:
            if md_file != final_target_path:
                final_target_path = _non_conflicting_path(final_target_path, md_file)
                target_name = final_target_path.name
                md_file.rename(final_target_path)
                print(f"    移动: {stem[:40]}... → {target_folder}/{target_name[:50]}...")
        else:
            new_path = _non_conflicting_path(md_file.parent / target_name, md_file)
            if md_file != new_path:
                target_name = new_path.name
                md_file.rename(new_path)
                print(f"    重命名: {stem[:40]}... → {target_name[:50]}...")
        return True, date_str

    # 第二步：新文件兜底 —— 仅当恰好一个新文件时才认领；多个则歧义，不自动认领以免错配
    new_files = [(f, m) for f, m, is_new in recent_files if is_new]
    if new_files:
        if len(new_files) > 1:
            # 歧义新文件中的空壳仍要处置：否则滞留 vault 永不清理（认领路径只跳过
            # 不删除）；摘壳后下一轮轮询若只剩一个新文件即可正常认领。
            # 稳态防护与另两个认领分支同构（复查 Minor-1）：守卫读文件、严判据命中
            # 还会移 .trash，半成品先跳过守卫，下轮轮询再看。
            reported_before = len(_SHELL_GUARD_REPORTED)
            acted = []
            for f, _ in new_files:
                if require_stable and not _file_write_settled(f):
                    continue  # 仍在写盘：本轮不守卫不认领，下轮再看
                if _block_if_empty_clip_shell(f):
                    acted.append(f.name[:40])
            # 去重后「见上行」只在真有新说明时才带出（复查 Minor-3），否则纯重复
            if acted and len(_SHELL_GUARD_REPORTED) > reported_before:
                print(f"    ⚠️ 守卫介入 {len(acted)} 个空壳/疑似空壳（处置或跳过，明细见上行），其余仍不自动认领")
            elif not acted:
                print(f"    ⚠️  发现 {len(new_files)} 个新文件，无法确定本文对应文件，跳过自动重命名")
            return False, None
        newest = new_files[0][0]
        if require_stable and not _file_write_settled(newest):
            print("    ⏳ 新文件仍在写盘，本轮跳过待下轮轮询")
            return False, None
        if _block_if_empty_clip_shell(newest):
            return False, None  # 空壳已摘除：继续轮询（真文件可能晚到），终局按 empty_clip 失败
        # 从文件内容提取真实发布日期（Web Clipper 保留 *YYYY年M月D日*），覆盖降级值
        try:
            file_date = extract_date_from_content(newest.read_text(encoding="utf-8", errors="ignore"))
            if file_date and file_date != date_str:
                date_str = file_date
                target_name = f"{date_str} {sanitize_filename(title)}.md"
                if target_folder:
                    final_target_path = folder_path / target_name
        except OSError:
            pass
        if target_folder:
            if newest != final_target_path:
                final_target_path = _non_conflicting_path(final_target_path, newest)
                target_name = final_target_path.name
                newest.rename(final_target_path)
                print(f"    移动(新文件): {newest.stem[:40]}... → {target_folder}/{target_name[:50]}...")
        else:
            new_path = _non_conflicting_path(newest.parent / target_name, newest)
            if newest != new_path:
                target_name = new_path.name
                newest.rename(new_path)
                print(f"    重命名(新文件): {newest.stem[:40]}... → {target_name[:50]}...")
        return True, date_str

    return False, None


# ==================== 核心保存逻辑 ====================

def save_one_article(
    article: dict,
    browser_config: dict,
    mode: str = "quick",
    dry_run: bool = False,
    target_folder: str = None,

    human_verify_window: float = 0.0,):
    """
    返回 (status: str, date_str: Optional[str])，status ∈ {'saved','failed','deleted'}。

    - 'saved'：文件已落盘并改名，date_str 为用于命名的 YYMMDD（调用方传给 mark_saved）
    - 'failed'：未落盘（验证页/未找到文件等可重试失败），date_str=None，下次自动重试
    - 'deleted'：永久不可恢复页（发布者删除/违规不可查看/账号屏蔽/作者隐私设置），date_str=None（调用方调 mark_deleted）
    调用方据 status 分流：saved→mark_saved，deleted→mark_deleted，failed→仅计数。
    """
    global _LAST_FAILURE_SIGNATURE, _SHELL_CLIP_REMOVED
    _LAST_FAILURE_SIGNATURE = "unknown"
    _SHELL_CLIP_REMOVED = False

    url = article["url"]
    title = article.get("title", "Unknown") or "Unknown"
    browser_app = browser_config["app"]
    shortcut_mods = browser_config["shortcut_mods"]

    if dry_run:
        date_str = extract_publish_date(url)
        folder_info = f" → {target_folder}/" if target_folder else ""
        new_name = f"{date_str} {sanitize_filename(title)}.md"
        print(f"  [DRY RUN] {title[:50]}...")
        print(f"    发布日期: {date_str}")
        print(f"    目标位置: {folder_info}{new_name[:60]}")
        return "saved", date_str

    # 1. 命名兜底日期——不再 requests 预取：微信精简页对四种正则必失配（旧日志每篇
    #    「未匹配到发布日期正则」都是这次白付的 HTTP，网络抖动还会触发指数退避）。
    #    真实日期逐级覆盖：页面 snapshot.publish_time > DB 日期（IDB 提取缓存）> 今日；
    #    重命名阶段从文件内容 *YYYY年M月D日* 取到的日期仍最高优先（find_and_rename）。
    #    全部落空仍回落今日（与旧行为一致）。dry-run 预览仍走 extract_publish_date。
    date_str = datetime.now().strftime("%y%m%d")
    print(f"  提取日期...")
    print(f"    命名兜底日期: {date_str}（真实发布日期待页面/内容覆盖）")

    # 记录 vault 中当前 .md 文件列表（用于后续检测新文件）
    existing_files = _snapshot_claimable_files()

    # 2. 打开文章
    print(f"  打开: {title[:50]}...")
    open_url(browser_app, url)
    waited = wait_page_ready(browser_app, require_url=url)
    if waited >= WAIT_PAGE_LOAD_MAX - 0.05:
        # 达上限才告警：readyState 提前 complete 时这里静默通过（省时的主路径）
        print(f"    ⚠️ 页面就绪等待达上限 {waited:.1f}s"
              f"（AppleScript 失败/慢渲染/标签页未切换），降级继续")

    # 2.5 快照一次到手：验证页检测、删除判定、发布日期共用同一次 AppleScript 往返
    #   （原链路 handle_verify_page 自探测 + 独立 read_page_snapshot + extract_publish_date_js
    #    共三次往返；合并 + URL 守卫保证读到的是本篇后，happy-path 真正只此一次）
    snap = read_page_snapshot(browser_app)
    # 2.5a 微信验证页检测 + 自动确认（风控验证页会让 quick_clip 打在空页上 → 0 落盘）
    #   is_verify_page 前置 _deleted_reason 排除，屏蔽/违规页不会被误判为验证页 → 不浪费重试
    if handle_verify_page(browser_app, initial_snap=snap):
        snap = read_page_snapshot(browser_app)  # 点确认跳转后复读真页面
        if is_verify_page(snap) and human_verify_window > 0:
            # 人在回路：两轮自动确认后仍停留滑块页 → 轮询等真人拖滑块（拖完跳转
            # 真文章，拿新鲜快照走正常流程）；无人拖则超时走下方放弃路径
            snap = wait_human_solve_captcha(browser_app, title, human_verify_window) or snap
        if is_verify_page(snap):
            # 两轮自动确认后仍停留在验证页/滑块页（如滑块拼图无人拖动）。此时 quick_clip
            # 只会剪藏出 title=微信公众平台 的垃圾 .md：认领按文章标题匹配必然失配 →
            # 计失败，但垃圾滞留 Clippings（9/27 实测单轮 12 个）→ 放弃剪藏保持未保存，
            # 下次重试；认领失败分支另有本轮落盘垃圾清理兜底（防时序竞争漏网）。
            print("    ⚠️ 自动确认后仍停留在验证页/滑块页，放弃剪藏（保持未保存，下次重试）")
            print(f"       [自取证] title={(snap or {}).get('title')!r} "
                  f"text={((snap or {}).get('text') or '')[:120]!r}")
            _LAST_FAILURE_SIGNATURE = "verify_page_stuck"
            close_tab(browser_app)
            time.sleep(WAIT_CLOSE_TAB)
            return "failed", None

    # 2.55 永久不可恢复页检测（发布者删除 / 违规不可查看 / 账号屏蔽 / 作者隐私设置）：命中即短路返回，不触发 quick_clip
    #   （此类页 quick_clip 只会 0 落盘；保持未保存会被每次运行反复打开 → failed_count 假告警）
    body = (snap or {}).get("text") or ""  # PR #6 review #5：提取一次，下游复用
    # 渐进验证：<_DELETED_REASON_LEN_THRESHOLD 字阈值对真实屏蔽/违规页是否有效（spec §5 + v7 §3.1）
    # 默认开启；运维嫌吵可设 IMA_DEBUG_BODY_LEN=0/false/no/off 关闭
    # TODO(渐进验证)：首篇屏蔽/违规 URL 命中后，根据日志确认 len(body) 真实长度；
    #   若 ≥阈值过紧需调整 _deleted_reason；若确认阈值有效，移除此 print 与门控
    _debug_body_len_enabled = os.environ.get("IMA_DEBUG_BODY_LEN", "1").lower() not in ("0", "false", "no", "off", "")  # PR #6 review #4：提取一次避免复制粘贴漂移
    if _debug_body_len_enabled:
        body_len = len(body)
        if body_len not in _DEBUG_BODY_LEN_SEEN:
            _DEBUG_BODY_LEN_SEEN.add(body_len)
            print(f"    [debug] len(body)={body_len}")
    reason = _deleted_reason(snap)
    if reason is not None:
        print(f"    🗑️  {reason}，标记 status='deleted' 永久跳过")
        print(f"       [自取证] title={(snap or {}).get('title')!r} "
              f"text={body[:120]!r}")
        close_tab(browser_app)
        time.sleep(WAIT_CLOSE_TAB)
        return "deleted", None

    # v7：漏检自取证——_deleted_reason 返回 None 但 body>=阈值，调 _log_possible_miss
    #     （调用点显式判；不在 _deleted_reason 内部——避免 is_verify_page 双调用时重复打印）
    # PR #6 review v3 #1 #2：_log_possible_miss 调用移出 IMA_DEBUG_BODY_LEN 门控——
    #     两类日志用途相反（[debug] len(body)=N 高频低值 vs [疑似漏检自取证] 低频高值），
    #     不应共享开关；运维降噪时漏检诊断证据源不能丢。
    if len(body) >= _DELETED_REASON_LEN_THRESHOLD:
        _log_possible_miss(body, url=url, title=title)

    # 2.6 发布日期（同一快照内读 #publish_time，免单独 osascript 往返）。
    #     冷启动渲染慢时快照可能取到空 publish_time——短等后经 extract_publish_date_js
    #     兜底重读一次；再落空用 DB 日期（IDB 提取阶段写入）；三级都落空必须显式告警，
    #     否则文件以今日命名且无任何信号。
    js_date = extract_date_from_snapshot(snap)
    date_source = "publish_time"
    if js_date is None and "Chrome" in browser_app:
        time.sleep(WAIT_PUBLISH_TIME_RETRY)
        js_date = extract_publish_date_js(browser_app)
        date_source = "publish_time 重试"
    #     三级优先（用户确认）：页面真日期 > DB 日期（IDB 提取缓存）> 今日。
    if js_date:
        date_str = js_date
        print(f"    发布日期({date_source}): {date_str}")
    else:
        db_date = _valid_yymmdd(article.get("published_date"))
        if db_date:
            date_str = db_date
            print(f"    发布日期(DB 提取缓存): {date_str}")
        else:
            print("    ⚠️ 真实发布日期未取到（快照与 JS 兜底皆空），先按今日命名兜底；"
                  "文件内容含 *YYYY年M月D日* 时重命名阶段仍会覆盖")

    # 3. 触发 Web Clipper
    activate_browser(browser_app)
    if not _fire_clipper(browser_app, mode, shortcut_mods):
        # 弹窗未出现：命令层未响应，文件轮询必然空等，快速失败止损
        _LAST_FAILURE_SIGNATURE = "popup_missing"
        close_tab(browser_app)
        time.sleep(WAIT_CLOSE_TAB)
        return "failed", None

    # 4. 轮询查找新保存的文件（替代固定 sleep，修复夜间 Web Clipper 写盘慢的时序竞争）
    #    交互式通常 2-4s 落盘；launchd 夜间场景（屏幕休眠 / Chrome 后台）常 >6s，
    #    固定等待会误判"未找到"→ 文件稍后落盘滞留 Clippings。改为轮询：文件一到即认领。
    print(f"    查找并重命名（轮询等待落盘，最长 {WAIT_CLIP_TOTAL:g}s）...")
    time.sleep(WAIT_CLIP_SAVE)  # 起步间隔仅 1s：半成品由 require_stable 双采样防护
    renamed, actual_date = _poll_for_clip(title, date_str, existing_files, target_folder)

    if not renamed and _reprobe_add_button():
        # 晚到按钮补点：首弹 AX 预算内未就绪、回车兜底也没落盘——按钮可能只是
        # 迟到（冷启动重页面）。点中后重新给一轮完整落盘轮询。
        print("    🔁 晚到按钮已补点，再轮询落盘...")
        renamed, actual_date = _poll_for_clip(title, date_str, existing_files, target_folder)

    if not renamed and _SHELL_CLIP_REMOVED:
        # I-3 就地重试一次：空壳多发生在「运行间歇后的首剪」（Chrome 冷启动），等
        # 下一时槽重试大概率还是首剪、再吃一次同样的冷启动；页面还开着，就地重剪
        # 只需 ~30s。仅 empty_clip、仅一次。重试用**新快照**：旧空壳已移 .trash，
        # 两次触发的产物不会互成歧义；原 existing_files 保留给下方 purge（清首触发
        # 的本轮新增垃圾）。
        print("    ⚠️ 无正文剪藏（空壳/近空）已摘除，就地重试一次...")
        retry_existing = _snapshot_claimable_files()
        activate_browser(browser_app)
        if _fire_clipper(browser_app, mode, shortcut_mods):
            time.sleep(WAIT_CLIP_SAVE)
            renamed, actual_date = _poll_for_clip(title, date_str, retry_existing, target_folder)
            if renamed:
                print("    ✅ 空壳重试认领成功")
        else:
            # 重试触发弹窗未出现：按 popup_missing 归因（环境问题而非内容问题）
            _LAST_FAILURE_SIGNATURE = "popup_missing"
            print("    ⚠️ 重试触发剪藏器弹窗未出现（popup_missing）")

    if not renamed:
        if _SHELL_CLIP_REMOVED:
            # 空壳剪藏已摘除且重试仍未认领到真文件：按 empty_clip 失败，文章保持
            # 未保存下轮自动重试（重试触发失败时签名已是 popup_missing，不覆盖）。
            if _LAST_FAILURE_SIGNATURE != "popup_missing":
                print("    ⚠️ 无正文剪藏（空壳/近空）重试后仍未落盘，本篇按失败处理待重试")
                _LAST_FAILURE_SIGNATURE = "empty_clip"
        else:
            folder_info = f"{target_folder}/" if target_folder else ""
            print(f"    ⚠️  未找到保存的文件，可能需要手动移动到: {folder_info}{date_str} {sanitize_filename(title)}.md")
            _LAST_FAILURE_SIGNATURE = "file_not_found"
        # M-4：两条失败路径都清本轮新增的验证页剪藏垃圾（purge 只删 title=微信公众平台
        # 精确命中的新文件，语义安全；存量垃圾与宽口径命中不物理删除）
        _purge_new_verify_clippings(existing_files)

    # 5. 关闭标签页（尝试后台关闭，不激活浏览器）
    close_tab(browser_app)
    time.sleep(WAIT_CLOSE_TAB)

    # 返回 (status, date_str)：status ∈ {'saved','failed','deleted'}，二元组契约。
    # 仅当文件确实已保存并改名/移动时才算 'saved'，否则 'failed'（不 mark_saved 以便下次重试）。
    # actual_date 优先取 find_and_rename_in_vault 从文件内容提取的真实日期
    # （覆盖 extract_publish_date 降级为今天的值），让 DB published_date 与文件名一致
    if renamed:
        return "saved", (actual_date or date_str)
    return "failed", None


# ==================== 对账：已存文章内容完整性 ====================

def verify_saved_content(days: int = VERIFY_CONTENT_WINDOW_DAYS) -> int:
    """对账近期已存文章的 vault 文件完整性（缺失 / 空壳 / 正文近空）。报告式：只打印不改 DB。

    覆盖守卫管不到的三类静默丢失：文件落盘后被删除/移走（2026-12-08 id=4114：
    DB 已保存、全 vault 无文件），历史空壳残留，以及「文件不小但正文近空」的
    渲染失败形态（2026-12-09 粗心≠大意 16 字/简街 36 字——>200B 逃过字节阈值，
    与守卫同口径判据兜底）。标题匹配用去符号 token 归一
    ——文件名中 |"/: 等已净化为 -，朴素子串匹配会把合法文件误报为缺失。
    只读连接（mode=ro）：报告式只打印，不改 DB、缺库也不创建空文件。
    另列「近空但 ≥2 图」的图片豁免信息级清单（不计异常、不影响退出码，评审 IMP-1）。
    返回异常文章数；DB 不可读返回 -1（main 映射为退出码 2，评审 M-6）。
    """
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
    try:
        # 只读连接（复查 Minor-2）：裸 connect 在 DB 缺失时会静默创建 0 字节空库
        # 文件，与 --verify-content「不改 DB」的承诺相悖；mode=ro 缺库直接报错
        # 走下方对账未能执行分支。quote 处理路径中的空格/#/? 等特殊字符。
        uri = f"file:{quote(str(DB_FILE))}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as con:
            rows = con.execute(
                "SELECT id, title, knowledge_base FROM articles "
                "WHERE obsidian_saved=1 AND obsidian_saved_at >= ? "
                "ORDER BY knowledge_base, id",
                (cutoff,),
            ).fetchall()
    except sqlite3.Error as e:
        # M-6：DatabaseError（file is not a database 等）与 OperationalError 一并处理，
        # 且不得返回 0 冒充「干净」——对账未能执行要走独立退出码
        print(f"⚠️ DB 读取失败（{e}），对账未能执行")
        return -1

    def _tok(s: str) -> str:
        # 仅保留字母/数字/CJK：两侧同构净化，文件名净化字符（- 替换）不破坏匹配
        return re.sub(r"[\W_]+", "", unicodedata.normalize("NFC", s or ""), flags=re.UNICODE)

    # 一次性建 vault 文件索引（rglob 覆盖 KB 子文件夹与 Clippings）。
    # 每个文件存两个 token：stem 原样 + 剥「YYMMDD」日期前缀——saver 落盘
    # 文件名 = f"{published_date} {sanitize_filename(title)}"，超长标题再被
    # 240 字节截断：此时标题 token 比文件名 token 长（正向 in 必败），而
    # 文件名 token 带日期前缀、DB 标题里没有（反向 in 也必败）——2026-12-26
    # 实证 id=4281/4448 被误报「文件缺失」，文件实际都在 vault（标题是整条
    # URL/超长正文摘录，标题抓取失败的产物）。
    # 0ac2820 的第一版曾把反向子串对所有带日期文件放开，引入串篇/漏报/误报
    # （12-26 max 评审实证：id 3934 被换查别的文章文件；短 token 文件掩盖真
    # 缺失/空壳；更大的近空手写笔记顶替健康文件）。收紧为「截断 + 前缀」
    # 双条件（真实数据验证：误报 7→0、串篇 3→0）：
    # 仅当该文章标题落盘会被截断时，才启用剥前缀 token 的前缀匹配
    # t.startswith(nd_tok)——截断恒为前缀截断，中间包含（串篇根源）被排除。
    skip_parts = {".obsidian", ".trash"}
    index = []  # (stem_token, stem_token_no_date, path, size)
    for p in VAULT_DIR.rglob("*.md"):
        if any(part in skip_parts for part in p.parts):
            continue
        try:
            size = p.stat().st_size
        except OSError:
            continue
        stem = p.stem
        no_date = re.sub(r"^\d{6}[\s\-_]*", "", stem) or stem
        index.append((_tok(stem), _tok(no_date), p, size))

    anomalies = []  # (id, kb, title, 说明)
    image_exempt = []  # (id, kb, title, 字数, 图数) 近空但 ≥2 图被豁免的（信息级清单）
    no_title_ids = []  # 标题归一后为空，无法匹配（M-6：显式报告而非静默跳过）
    for id_, title, kb in rows:
        t = _tok(title)
        if not t:
            no_title_ids.append(id_)
            continue
        # 该标题落盘会被 240 字节截断 ⇔ 重建的落盘名 token 与标题 token 不同
        # （sanitize_filename 是落盘的同一函数，单一事实来源）。截断标题的
        # 文件名 token 恒为标题 token 的前缀，故用前缀匹配补正向通道的缺口。
        truncated = _tok(sanitize_filename(title)) != t
        cands = [(p, size) for s_tok, nd_tok, p, size in index
                 if (s_tok and (t in s_tok or s_tok in t))
                 or (nd_tok and truncated and t.startswith(nd_tok))]
        if not cands:
            anomalies.append((id_, kb, title, "文件缺失"))
        else:
            best_path, best_size = max(cands, key=lambda c: c[1])
            if best_size < VERIFY_SHELL_MAX_BYTES:
                anomalies.append((id_, kb, title, f"疑似空壳（最大同名文件 {best_size}B）"))
            else:
                # 空壳字节阈值抓不到的「渲染失败」形态：文件不小但正文近空
                # （2026-12-09 粗心≠大意 16 字/0 图，>200B 逃脱旧对账）。
                # 对账不要求 frontmatter（守卫侧要求，保护手写笔记）：DB 标 saved
                # 而文件无 fm 且正文近空（存量实测：王蔷篇纯图片堆 0 字）正是异常。
                # 图片豁免与守卫同口径：≥2 图的图片帖（简街 36 字/3 图）是合法
                # 剪藏，不报
                try:
                    best_txt = best_path.read_text(encoding="utf-8", errors="ignore")
                except OSError as e:
                    # 读失败按异常报（fail-loud），不折叠成空串冒充「近空 0 字/0 图」
                    # 误导运维方向——那是 IO 问题不是渲染失败（12-09 评审 MIN-1：
                    # 旧 _read_md_safe 的 docstring 与行为相反）
                    anomalies.append((id_, kb, title, f"文件无法读取（{e}）"))
                    continue
                n = _near_empty_body_chars(best_txt)
                m = _body_image_count(best_txt)
                if n < NEAR_EMPTY_BODY_MIN_CHARS and m < NEAR_EMPTY_BODY_MIN_IMAGES:
                    anomalies.append((id_, kb, title,
                                      f"正文近空（去噪 {n} 字/{m} 图 < "
                                      f"{NEAR_EMPTY_BODY_MIN_CHARS}字·{NEAR_EMPTY_BODY_MIN_IMAGES}图阈值）"))
                elif n < NEAR_EMPTY_BODY_MIN_CHARS:
                    # 图片豁免的信息级可见性（评审 IMP-1）：近空但 ≥2 图的已存文件
                    # 里，渲染失败剪藏（Gromov 71 字/7 图）与合法图片帖（简街 36 字/
                    # 3 图）同形状、无法自动区分——不计异常、不改退出码，只列清单
                    # 供「日后自行取舍」
                    image_exempt.append((id_, kb, title, n, m))

    print(f"\n对账：最近 {days} 天已保存文章 × vault 文件完整性（{len(rows)} 篇）")
    if anomalies:
        print(f"⚠️ {len(anomalies)} 篇异常：")
        for id_, kb, title, what in anomalies:
            print(f"  [{kb}] id={id_} {title[:44]} — {what}")
        ids = ", ".join(str(a[0]) for a in anomalies)
        print("重置待重存：")
        print(f"  UPDATE articles SET obsidian_saved=0, obsidian_saved_at=NULL WHERE id IN ({ids});")
    else:
        print("✅ 全部文章都能在 vault 找到非空壳文件")
    if image_exempt:
        print(f"\nℹ️ {len(image_exempt)} 篇近空但 ≥{NEAR_EMPTY_BODY_MIN_IMAGES} 图"
              f"（图片帖豁免，未计入异常——渲染失败剪藏与图片帖同形状无法自动区分，"
              f"供自行取舍）：")
        for id_, kb, title, n, m in image_exempt:
            print(f"  [{kb}] id={id_} {title[:44]} — 去噪 {n} 字/{m} 图")
    if no_title_ids:
        print(f"⚠️ {len(no_title_ids)} 篇标题归一后为空，无法匹配文件（跳过）: "
              f"id={', '.join(map(str, no_title_ids))}")
    return len(anomalies)


def _verify_content_exit_code(anomalies: int) -> int:
    """对账结果 → 进程退出码：0=干净，1=有异常，-1（DB 不可读）→ 2。"""
    if anomalies < 0:
        return 2
    return 1 if anomalies > 0 else 0


# ==================== 主函数 ====================

def main():
    parser = argparse.ArgumentParser(description="IMA 微信文章 → Obsidian 自动保存器")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="每次最多处理的文章数")
    parser.add_argument("--dry-run", action="store_true", help="预览模式")
    parser.add_argument(
        "--browser", choices=list(BROWSERS.keys()), default=DEFAULT_BROWSER,
        help=f"浏览器 (默认: {DEFAULT_BROWSER})",
    )
    parser.add_argument("--mode", choices=["quick", "clipper"], default="quick",
                        help="保存模式: quick=快速保存, clipper=弹窗确认")
    parser.add_argument("--des", default=None,
                        help="Obsidian 目标文件夹名称（如 AI），文件将保存到该文件夹")
    parser.add_argument("--kb", default=None,
                        help="只保存指定知识库的文章（避免不同 KB 混入同一文件夹）")
    parser.add_argument("--skip-reclaim", action="store_true",
                        help="跳过启动时 reclaim（由增量更新流程用于避免重复扫描）")
    parser.add_argument("--skip-preflight", action="store_true",
                        help="跳过环境预检（扩展安装/启用/快捷键/输入法）")
    parser.add_argument("--verify-content", action="store_true",
                        help="对账模式：报告窗口期内已存文章的缺失/空壳/正文近空文件，"
                             "另列近空但图片豁免的信息级清单（不保存、不改 DB；"
                             "退出码 0=干净 1=有异常 2=DB 不可读）")
    parser.add_argument(
        "--human-in-loop", action="store_true",
        help="人在回路：撞到微信滑块验证页时等待真人拖动滑块"
             "（每篇最长 90s；无人在场勿用，自动化空转无意义）",
    )
    args = parser.parse_args()

    browser_config = BROWSERS[args.browser]
    browser_app = browser_config["app"]

    print("\n" + "=" * 60)
    print("IMA 微信文章 → Obsidian 自动保存器")
    print("=" * 60)

    # fail-loud: 启动即校验 Vault 可读。glob() 遇 PermissionError 会静默返回空，
    # 无此校验时 ~/Documents 的 TCC 权限丢失会伪装成"每篇未找到文件"（曾静默故障一周）。
    try:
        next(VAULT_DIR.iterdir())
    except PermissionError:
        print(f"\n❌ 无权限读取 Obsidian Vault: {VAULT_DIR}", file=sys.stderr)
        print("   请在「系统设置 > 隐私与安全性 > 完全磁盘访问」中授权 /usr/bin/python3。", file=sys.stderr)
        print("   （~/Documents 受 TCC 保护；glob 静默吞权限错，致认领永远空、每篇误判未找到）", file=sys.stderr)
        sys.exit(1)
    except StopIteration:
        pass  # Vault 空但可读，放行

    # 对账模式：只报告，不进保存流程（无需浏览器/预检/DB 写入）。
    # 退出码 0=干净 / 1=有异常 / 2=对账未能执行（M-6：DB 打不开不得冒充「干净」）
    if args.verify_content:
        sys.exit(_verify_content_exit_code(verify_saved_content()))

    # review PR#11 #3：saver 独立运行时也确保 AppNap 禁用（不依赖 incremental_update 预调）
    ensure_appnap_disabled()

    # Chrome「允许 Apple 事件中的 JavaScript」检查：Chrome 更新后会重置此设置，
    # 导致 execute_chrome_js 全部失败（saver 0 落盘）。检测到关闭时自动通过
    # cua-driver 开启。非交互模式下尤其关键（无法人工干预）。
    if not args.dry_run:
        if not ensure_chrome_js_enabled(browser_app):
            print("❌ Chrome JS 执行不可用，保存将全部失败，终止。", file=sys.stderr)
            sys.exit(1)

    # 环境预检（fail-closed）：扩展安装/启用/快捷键注册/输入法兼容。
    # dry-run 也执行（信息性输出）但仅在实跑时阻断；--skip-preflight 可强制跳过。
    if not args.skip_preflight:
        preflight_ok = preflight_clipper_env(browser_app, args.mode)
        if preflight_ok is False and not args.dry_run:
            print("❌ 环境预检未通过，继续跑必然全失败，终止。"
                  "（修复后重试，或 --skip-preflight 强制运行）", file=sys.stderr)
            sys.exit(1)

    init_database()

    if not args.skip_reclaim:
        # reclaim 兜底：subprocess 调 reclaim_clippings.py 认领滞留文件
        # （review v4 #1 方案 A：subprocess 避免 saver↔reclaim_clippings 循环引用）
        # review v4 #2 dry-run 门控
        _reclaim_cmd = [sys.executable, str(Path(__file__).parent / "reclaim_clippings.py")]
        if not args.dry_run:
            _reclaim_cmd.append("--apply")
        try:
            _proc = subprocess.run(_reclaim_cmd, capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            _proc = None
            print("⚠️ reclaim 超时（120s），跳过本次认领")
        except OSError as _e:  # review plan #4：reclaim_clippings.py 缺失等
            _proc = None
            print("⚠️ reclaim 启动失败（{}），跳过本次认领".format(_e))
        if _proc:
            if _proc.returncode != 0:
                print("⚠️ reclaim 异常退出（code={}），检查以下输出".format(_proc.returncode))
            if _proc.stdout:
                print(_proc.stdout, end="")
            if _proc.stderr:
                print(_proc.stderr, end="", file=sys.stderr)
            # 解析 RECLAIM_RESULT JSON 行
            _reclaim_stats = {}
            for _line in (_proc.stdout or "").splitlines():
                if _line.startswith("RECLAIM_RESULT: "):
                    try:
                        _reclaim_stats = json.loads(_line[len("RECLAIM_RESULT: "):])
                    except json.JSONDecodeError:
                        pass
                    break
            # reclaim stdout 已含汇总，saver 只补充需要关注的异常信息。
            if _reclaim_stats.get("batch_corrupt_skipped"):
                print("跳过 {} 个批量错乱副本".format(_reclaim_stats["batch_corrupt_skipped"]))
            for _item in _reclaim_stats.get("rollback_failures") or []:
                print("⚠️ reclaim 回滚失败（文件位置不可知）：{}".format(_item))
            if _reclaim_stats.get("aborted"):
                print("⚠️ reclaim 中止：{}（剩余滞留下次再认领）".format(_reclaim_stats["aborted"]))

    stats = get_stats(args.kb)

    print(f"\n数据库统计:")
    print(f"  微信文章总数: {stats['total']}")
    print(f"  已保存到 Obsidian: {stats['saved']}")
    print(f"  待保存: {stats['unsaved']}")
    if stats.get("terminal"):
        print(f"  ⛔ 移出队列(连续保存失败): {stats['terminal']} 篇")
    if stats.get("deleted"):
        print(f"  已删除(永久跳过): {stats['deleted']}")
    print(f"\nObsidian Vault: {VAULT_DIR}")
    if args.des:
        print(f"目标文件夹: {args.des}")
    print(f"浏览器: {browser_app}")

    mode_desc = "快速保存" if args.mode == "quick" else "弹窗确认"
    print(f"保存模式: {mode_desc}")
    if args.dry_run:
        print("运行模式: 预览 (DRY RUN)")

    # 终态机制的醒目出口：连续 empty_clip 失败被移出队列的文章每次运行都列出
    # （全库口径，不限 --kb）——移出后它们不再产生失败/告警，唯一的提醒在这里；
    # 全静默的话被漏放的文章就再无自动信号（12-09 评审 I-3）。必须在 unsaved==0
    # 早退之前：队列只剩终态文章时 main 在此处直接返回，清单放在保存主流程里
    # 就永远轮不到打印（12-09 复查 F-1）
    terminal_rows = get_terminal_save_failures()
    if terminal_rows:
        print(f"⛔ 以下文章连续 ≥{SAVE_FAILURE_TERMINAL_AFTER} 次保存失败（empty_clip），"
              f"已移出待保存队列，不再自动重试：")
        for _aid, _t, _kb, _n, _at in terminal_rows:
            print(f"   id={_aid} [{_kb}] {(_t or '?')[:40]}（连续 {_n} 次，最近 {_at}）")
        print("   人工确认 vault 文件正文完整后恢复入队：")
        print("   DELETE FROM saver_failures WHERE article_id=<id>;")
        print()

    if stats["unsaved"] == 0:
        print("\n✅ 没有待保存的文章")
        return

    # 风控冷却检查（验证墙熔断后写 saver_state；update 侧每库前置检查为主，
    # 此处是手动直跑 saver 的兜底）。冷却中跳过保存按成功退出——熔断当轮已
    # 非零退出告过警，冷却跳过是设计内行为不应重复告警。
    if not args.dry_run and not args.human_in_loop:
        cooldown = get_save_wall_cooldown_remaining()
        if cooldown > 0:
            print(f"\n⛔ 微信风控冷却中（剩 {cooldown // 60} 分钟），本轮跳过保存。")
            print("   验证墙熔断时已写冷却截止时刻；冷却结束后的下一轮自动恢复重试。")
            sys.exit(0)

    # 每轮上限：--limit 只能收窄不能放大（风控节流是硬顶，防积压日一口气全开）
    effective_limit = min(args.limit, MAX_SAVE_PER_RUN)
    articles = get_unsaved_articles(effective_limit, args.kb)
    stats_before = get_stats(args.kb)
    if len(articles) < stats_before["unsaved"]:
        print(f"ℹ️  待保存 {stats_before['unsaved']} 篇 > 本轮节流上限 {MAX_SAVE_PER_RUN} 篇"
              f"（防微信风控），剩余 {stats_before['unsaved'] - len(articles)} 篇留待下轮")
    print(f"\n本次处理: {len(articles)} 篇\n")

    if not args.dry_run:
        print("请确保:")
        print(f"  1. {browser_app} 已安装 Obsidian Web Clipper 扩展")
        print("  2. Obsidian 应用已运行并打开了目标 Vault")
        print("  3. Web Clipper 已在扩展中连接到 Obsidian")
        print("  4. 保存期间不要操作键盘和鼠标")
        print()

        # 只在交互式终端（stdin 是 tty）时要求用户确认
        if sys.stdin.isatty():
            try:
                input("按 Enter 开始，Ctrl+C 取消...")
            except KeyboardInterrupt:
                print("\n已取消")
                return
        else:
            # 非交互模式（如从 subprocess 调用），自动继续执行
            print("⚠️  检测到非交互模式，自动开始执行...")
            print()

    saved_count = 0
    failed_count = 0
    deleted_count = 0
    aborted_by_breaker = False
    aborted_by_wall = False
    wall_cooldown_written = True  # 熔断时 set_save_wall_cooldown 的落库结果
    wall_hits = 0  # verify_page_stuck 计数：达阈值判定风控墙活跃（滑块拼图无人拖）
    breaker = ConsecutiveFailureBreaker()

    def _abort_batch(sig):
        """同签名连续失败熔断：打印指引并终止本批（剩余文章留待下次运行）。"""
        print(f"\n⚠️  熔断：连续 {CONSECUTIVE_FAIL_ABORT} 篇同签名失败（{sig}），"
              f"为系统性故障，跳过剩余文章")
        _print_failure_remediation(sig)

    for i, article in enumerate(articles, 1):
        print(f"\n[{i}/{len(articles)}]", end=" ")
        try:
            status, date_str = save_one_article(
                article, browser_config, mode=args.mode, dry_run=args.dry_run,
                target_folder=args.des
            ,
            human_verify_window=HUMAN_VERIFY_WINDOW if args.human_in_loop else 0.0,)
            if status == "saved":
                if not args.dry_run:
                    # 今日兜底值不得覆盖 DB 里提取阶段写入的真实日期（见 published_date_for_mark）
                    mark_saved(article["id"], published_date=published_date_for_mark(date_str, article))
                    # 保存成功 → 连续失败计数复位（终态机制，2026-12-09 I-3）
                    clear_save_failure(article["id"])
                saved_count += 1
                print(f"    ✅ 完成")
                breaker.record_success()
                wall_hits = 0  # 成功证明页能开（墙间歇/人工拖滑块），墙计数同通用熔断按连续计
            elif status == "deleted":
                # 永久不可恢复页（发布者删除/违规/屏蔽）：永久跳过，不计 failed（避免触发上游告警）
                if not args.dry_run:
                    mark_deleted(article["id"])
                    clear_save_failure(article["id"])  # 计数行随终局一并清掉（卫生）
                deleted_count += 1
                print(f"    🗑️  已删除（标记 status='deleted' 永久跳过）")
                breaker.record_success()  # 确定性结局，重置熔断计数
                wall_hits = 0
            else:  # failed
                failed_count += 1
                print(f"    ❌ 失败")
                # 终态计数（2026-12-09 I-3）：确定性失败（empty_clip）跨 run 累计，
                # 达阈值起移出待保存队列。只计 empty_clip——popup_missing/
                # file_not_found 是环境问题，换轮自愈，不该把文章推向终态。
                if _LAST_FAILURE_SIGNATURE == "empty_clip" and not args.dry_run:
                    _consec = record_empty_clip_failure(article["id"])
                    if _consec >= SAVE_FAILURE_TERMINAL_AFTER:
                        print(f"    ⛔ 该文章已连续 {_consec} 次 empty_clip 失败，"
                              f"移出待保存队列（终态）。")
                        print(f"       恢复：DELETE FROM saver_failures "
                              f"WHERE article_id={article['id']};")
                # 验证墙熔断（先于通用熔断：2 < 3 次即止损，且须写跨运行冷却）——
                # 滑块拼图自动化解不了，继续开页只会喂风控、可能延长标记期
                if _LAST_FAILURE_SIGNATURE == "verify_page_stuck":
                    wall_hits += 1
                    if wall_hits >= (VERIFY_WALL_ABORT_THRESHOLD_HUMAN if args.human_in_loop else VERIFY_WALL_ABORT_THRESHOLD):
                        aborted_by_wall = True
                        wall_cooldown_written = set_save_wall_cooldown(SAVE_WALL_COOLDOWN_MINUTES)
                        print(f"\n⛔ 熔断：本轮 {wall_hits} 篇卡在验证页/滑块页，微信风控墙活跃，"
                              f"跳过剩余文章并写 {SAVE_WALL_COOLDOWN_MINUTES} 分钟冷却")
                        print("   冷却期内增量更新将跳过各库保存阶段（提取不受影响）；"
                              "人工在场可拖滑块解除后立即重跑")
                        break
                if breaker.record_failure(_LAST_FAILURE_SIGNATURE):
                    aborted_by_breaker = True
                    _abort_batch(_LAST_FAILURE_SIGNATURE)
                    break
        except KeyboardInterrupt:
            print("\n\n⚠️  用户中断")
            break
        except Exception as e:
            failed_count += 1
            print(f"    ❌ 错误: {e}")
            # 先关标签页再判熔断——熔断 break 后这篇的残留标签页无人清理
            try:
                close_tab(browser_app)
            except Exception:
                pass
            if breaker.record_failure("exception"):
                aborted_by_breaker = True
                _abort_batch("exception")
                break

        if i < len(articles):
            time.sleep(WAIT_BETWEEN)

    stats = get_stats(args.kb)
    print("\n" + "=" * 60)
    print("处理完成")
    print("=" * 60)
    print(f"  本次成功: {saved_count} 篇")
    print(f"  本次失败: {failed_count} 篇")
    if aborted_by_breaker:
        print(f"  ⚠️  本批已熔断（连续 {CONSECUTIVE_FAIL_ABORT} 篇同签名失败），"
              f"剩余文章留待修复环境后重试")
    if aborted_by_wall:
        if wall_cooldown_written:
            print(f"  ⛔ 验证墙熔断：风控冷却已写入（{SAVE_WALL_COOLDOWN_MINUTES} 分钟），"
                  f"冷却内各轮跳过保存，剩余文章留待冷却结束后重试")
        else:
            print(f"  ⛔ 验证墙熔断：风控写入失败（见上方告警），本轮剩余文章留待重试；"
                  f"冷却未生效，下轮保存仍会尝试")
    print(f"  本次已删除: {deleted_count} 篇")
    print(f"  剩余待保存: {stats['unsaved']}")
    if stats.get("terminal"):
        print(f"  ⛔ 移出队列(连续失败): {stats['terminal']} 篇（见上方清单与恢复 SQL）")
    if stats.get("deleted"):
        print(f"  累计已删除(永久跳过): {stats['deleted']} 篇")

    # 退出码：让上游（incremental_update / launchd）能据失败数告警
    #   dry-run 不告警；全部失败 exit 1；部分失败 exit 2；否则 0
    #   deleted 不计入 failed（文章本身已不存在，非系统故障，不应告警）
    if not args.dry_run and failed_count > 0:
        sys.exit(1 if saved_count == 0 else 2)


if __name__ == "__main__":
    try:
        main()
    finally:
        # sys.exit 的退出码经 finally 透传不变；中途异常/中断也照常收尾
        _cleanup_daemon_we_started()
