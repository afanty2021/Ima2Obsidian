#!/usr/bin/env python3
"""IMA 知识库文章 URL 提取器 — IndexedDB 快速版。

背景（2026-12-04 spike）：IMA 把每个知识库的条目列表（最新 50 条）明文缓存
在本地 IndexedDB blob 里，且**打开知识库即刷新**——无需逐卡点击、无需开合
文章标签页。提取因此从「UI 自动化」（5 库 20–40 分钟，开合标签页正是 AX
脱落 wedge 的诱因）变为「导航触发同步 + 读盘」（秒级）。

与 AX 提取器（ima_ax_extractor.py）的关系：
  - 本模块只读盘、零 UI 交互、零 cua-driver 依赖；
  - 读不到 / 格式不符 / 解码失败，或调度给了 fresh_since 而缓存在其后未重写
    （见 run()）→ source="ax"，由调用方回落 AX 提取器；
  - 根目录条目**全部**未入库且列表未取完（isEnd=False）→ fallback_needed，
    说明单次积压超过缓存窗口，调用方回落 AX 补扫更早条目（已落库的保留）。
    补扫必须让 AX 带 --stop-on-known + --known-before <本次入库前的 UTC 时刻>：
    缓存里那批条目此刻已经入库，AX 只有把「已入库」收窄为「此前已入库」才能越过
    它们继续向下，否则补扫在第 1 页就截停。

CLI（通常由 ima_incremental_update 进程内调用，亦可独立运行）：
    python3 ima_idb_extractor.py --src AI [--dry-run] [--root-only]
独立 CLI 不带新鲜度要求（读到什么用什么，日志打印缓存更新时间）。

stdout 末行固定为机器可读结果：
    @@RESULT@@ {"new": N, "skipped": N, "failed": N, "deleted": N,
                "backfilled": N, "aborted": false, "fallback_needed": bool,
                "source": "idb"|"ax", "cache_mtime": epoch|null, "stale_cache": bool}
人读日志保留「本次新增/跳过/失败」锚点，兼容日志正则兜底。
"""
import argparse
import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Set

from ima_common import DB_FILE, normalize_url, RESULT_PREFIX
from ima_idb_decoder import (
    IDBFormatError,
    decode_blob,
    extract_articles,
    is_truncated_root,
    is_wechat_url,
)

# IMA（com.tencent.imamac，内嵌 Chromium）的 IndexedDB 根目录
IDB_BLOB_ROOT = Path(
    os.environ.get("IMA_IDB_ROOT") or
    (Path.home() / "Library" / "Application Support" / "com.tencent.imamac"
     / "Default" / "IndexedDB"))
# 扩展 blob 目录命名：chrome-extension_<id>_0.indexeddb.blob（不硬编码扩展 ID，
# IMA 升级换 ID 或多扩展并存时按结构特征择优）
_BLOB_DIR_GLOB = "chrome-extension_*_0.indexeddb.blob"
# 单文件大小上限：真实 blob 约 75–95KB；防御性上限防读到异常巨文件拖死读盘
_MAX_BLOB_BYTES = 8 * 1024 * 1024

# 缓存刷新轮询：fresh_since 给定时只采用「该时刻之后重写过」的 blob；未见到的每
# _REFRESH_POLL 秒重读，至多 wait_seconds（覆盖重拉慢 / 半写入 / 删旧写新窗口期）
_REFRESH_POLL = 0.5
# mtime 与 fresh_since 比较的容差（同秒写入 / 文件系统时间粒度）
_MTIME_SLACK_SECONDS = 1.0


@dataclass
class KbSnapshot:
    """某个知识库在 IndexedDB 缓存里的快照。"""
    kb_name: str
    articles: List[Dict]
    is_truncated: bool          # 根列表 isEnd=False：缓存外还有更早条目
    blob_path: Optional[Path]   # 命中的 blob 文件
    blob_mtime: float = 0.0     # 该 blob 的 mtime（epoch）——「本轮是否刷新」的判据
    skipped_blobs: List[str] = field(default_factory=list)   # 解码失败的 blob 名


@dataclass
class ExtractResult:
    """结构化提取结果（替代 stdout 日志正则解析）。

    source：idb = 本模块读盘完成；ax = 缓存不可用，调用方须回落 AX 提取器。
    fallback_needed：IDB 已完成但需调用方再跑 AX 补扫更早条目。
    """
    new: int = 0
    skipped: int = 0
    failed: int = 0
    deleted: int = 0
    backfilled: int = 0                  # 已入库行 published_date 为空 → 补缓存解析日期
    aborted: bool = False
    fallback_needed: bool = False
    source: str = "idb"
    dry_run: bool = False
    cache_mtime: Optional[float] = None   # 命中的 blob mtime（epoch）；无快照为 None
    stale_cache: bool = False             # 缓存在 fresh_since 之后未重写，未采用

    def to_dict(self) -> Dict:
        return asdict(self)


# ==================== blob 定位 ====================

def locate_blob_dirs(root: Path) -> List[Path]:
    """列出 root 下所有扩展 IndexedDB blob 目录（忽略 leveldb 与普通文件）。"""
    try:
        candidates = sorted(root.glob(_BLOB_DIR_GLOB))
    except (OSError, AttributeError, TypeError):
        return []
    return [p for p in candidates if p.is_dir()]


def _iter_blob_files(blob_dir: Path):
    """遍历 blob 目录下所有文件（真实布局：<dir>/1/<xx>/<hash> 两级分桶）。"""
    try:
        for p in sorted(blob_dir.rglob("*")):
            if p.is_file():
                yield p
    except OSError:
        return


def _root_max_create_time(value: Dict) -> int:
    """根目录列表的最大 createTime（毫秒），用于多份 blob 间择新。"""
    folders = value.get("value", value).get("folders") if isinstance(value, dict) else None
    if not isinstance(folders, dict):
        return 0
    best = 0
    for fid, folder in folders.items():
        if not isinstance(folder, dict) or folder.get("knowledgeBaseId") != fid:
            continue
        for item in folder.get("list") or []:
            try:
                best = max(best, int(float(item.get("createTime") or 0)))
            except (AttributeError, TypeError, ValueError):
                continue
    return best


def read_kb_snapshot(kb_name: str, root: Optional[Path] = None,
                     include_subfolders: bool = True) -> Optional[KbSnapshot]:
    """读取某个知识库的缓存快照；读不到返回 None（调用方回落 AX）。

    - 同一 KB 可能并存多份 blob（Chromium 删旧写新的窗口期）→ 择「根列表
      最大 createTime」最新者，平手取 mtime 新者；
    - 单个 blob 解码失败（损坏/半写入）记入 skipped_blobs 后继续，全部失败
      或找不到目标 KB → None；
    - KB 按 basicInfo.name **精确**匹配（防「A」误命中「AI」）。
    """
    root = Path(root) if root is not None else IDB_BLOB_ROOT
    best: Optional[KbSnapshot] = None
    best_key = (0, 0.0)
    skipped: List[str] = []
    for blob_dir in locate_blob_dirs(root):
        for path in _iter_blob_files(blob_dir):
            try:
                size = path.stat().st_size
                if size == 0 or size > _MAX_BLOB_BYTES:
                    skipped.append(path.name)
                    continue
                raw = path.read_bytes()
                value = decode_blob(raw)
                articles = extract_articles(value, include_subfolders=include_subfolders)
            except (IDBFormatError, OSError):
                skipped.append(path.name)
                continue
            # KB 归属：以根目录 basicInfo.name 为准（子文件夹条目的 kb_name
            # 与根相同；根目录无微信文章时仍需靠根 folder 判定归属）
            folders = value.get("value", value).get("folders", {})
            names = {
                (f.get("basicInfo") or {}).get("name")
                for f in folders.values() if isinstance(f, dict)
                and f.get("knowledgeBaseId") is not None
            }
            root_names = {
                (f.get("basicInfo") or {}).get("name")
                for fid, f in folders.items()
                if isinstance(f, dict) and f.get("knowledgeBaseId") == fid
            }
            if kb_name not in root_names and kb_name not in names:
                continue
            try:
                mtime = path.stat().st_mtime
            except OSError:
                mtime = 0.0
            key = (_root_max_create_time(value), mtime)
            if key > best_key:
                best_key = key
                best = KbSnapshot(
                    kb_name=kb_name,
                    articles=articles,
                    is_truncated=is_truncated_root(value),
                    blob_path=path,
                    blob_mtime=mtime,
                    skipped_blobs=list(skipped),
                )
    return best


# ==================== 入库 ====================

def save_article(url: str, title: str, kb: str,
                 published_date: Optional[str] = None) -> bool:
    """INSERT OR IGNORE 一篇文章（带可选 published_date）。

    与 ima_ax_extractor.save_article 同口径：微信 hostname 白名单 + 规范化 URL；
    已存在的行不被覆盖（旧标题保留）。已入库行的**空** published_date 由 run()
    循环另行回填（见 _backfill_published_date），本函数不做 UPDATE。
    """
    if not is_wechat_url(url):
        print(f"  ⚠️  跳过非微信 URL（疑似非文章条目）：{str(url)[:60]}")
        return False
    try:
        normalized_url = normalize_url(url)
        with closing(sqlite3.connect(DB_FILE)) as conn:
            c = conn.cursor()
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


def _load_db_urls() -> Set[str]:
    """库内全部规范化 URL（回落判定用）。"""
    try:
        with closing(sqlite3.connect(DB_FILE)) as conn:
            return {row[0] for row in conn.execute("SELECT url FROM articles")}
    except sqlite3.Error:
        return set()


def _backfill_published_date(normalized_url: str, published_date: str) -> bool:
    """已入库行 published_date 为空（NULL/''）时回填；已有日期不动。

    缓存解析的日期是 best-effort 补充：保存器将来写入的页面/内容真日期优先级
    更高（见 ima_obsidian_saver 的三级兜底），故绝不覆盖非空值。DB 异常返回
    False，绝不影响提取主路径。
    """
    try:
        with closing(sqlite3.connect(DB_FILE)) as conn:
            c = conn.cursor()
            c.execute(
                "UPDATE articles SET published_date = ? "
                "WHERE url = ? AND (published_date IS NULL OR published_date = '')",
                (published_date, normalized_url))
            changed = c.rowcount == 1
            conn.commit()
        return changed
    except (sqlite3.Error, OSError) as e:
        print(f"  ⚠️  回填日期失败（不影响提取）: {e}")
        return False


def _db_date_is_backfillable(normalized_url: str) -> bool:
    """该 URL 已入库且 published_date 为空 → 可回填（dry-run 预检用，不写库）。"""
    try:
        with closing(sqlite3.connect(DB_FILE)) as conn:
            row = conn.execute(
                "SELECT 1 FROM articles WHERE url = ? "
                "AND (published_date IS NULL OR published_date = '')",
                (normalized_url,)).fetchone()
        return row is not None
    except sqlite3.Error:
        return False


# ==================== 回落判定 ====================

def needs_ax_fallback(snapshot: KbSnapshot, db_urls: Set[str]) -> bool:
    """根目录条目 ≥1 且**全部**未入库且列表未取完 → 需回落 AX 补扫。

    只看根目录（is_root）：子文件夹命中不算「覆盖到上次提取位置」。
    db_urls 必须是**本次入库前**的库内 URL 快照——回答的问题是「IDB 之前
    上次提取覆盖到了哪里」，用入库后的集合判定会让刚落库的条目伪装成
    「已覆盖」，从而漏掉回落。
    """
    roots = [a for a in snapshot.articles if a.get("is_root")]
    if not roots or not snapshot.is_truncated:
        return False
    return all(normalize_url(a["url"]) not in db_urls for a in roots)


# ==================== 入口 ====================

def _is_fresh(snapshot: Optional[KbSnapshot], fresh_since: Optional[float]) -> bool:
    """快照是否满足新鲜度要求；fresh_since 为 None 表示不作要求。"""
    if fresh_since is None:
        return True
    if snapshot is None:
        return False
    return snapshot.blob_mtime >= fresh_since - _MTIME_SLACK_SECONDS


def _fmt_age(mtime: Optional[float]) -> str:
    """blob mtime 距今的人读时长（日志自取证：一眼看出缓存有多旧）。"""
    if not mtime:
        return "时间未知"
    seconds = max(0, int(time.time() - mtime))
    if seconds < 60:
        return "刚刚"
    if seconds < 3600:
        return f"{seconds // 60} 分钟前"
    if seconds < 86400:
        return f"{seconds // 3600} 小时前"
    return f"{seconds // 86400} 天前"


def _wait_for_snapshot(kb_name: str, include_subfolders: bool,
                       fresh_since: Optional[float], wait_seconds: float) -> Optional[KbSnapshot]:
    """读快照直至满足新鲜度或等满 wait_seconds（返回最后一次读到的快照，可能为 None）。"""
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    while True:
        snapshot = read_kb_snapshot(kb_name, include_subfolders=include_subfolders)
        if _is_fresh(snapshot, fresh_since) or time.monotonic() >= deadline:
            return snapshot
        time.sleep(_REFRESH_POLL)


def run(kb_name: str, dry_run: bool = False,
        include_subfolders: bool = True, fresh_since: Optional[float] = None,
        wait_seconds: float = 0.0) -> ExtractResult:
    """读取某知识库的 IndexedDB 缓存并把新文章入库。

    返回 ExtractResult。source=="ax" 表示缓存不可用（或未刷新，见下），调用方须
    回落 AX 提取器（本函数不写库）；fallback_needed 表示已落库但须再补扫更早条目。

    fresh_since（epoch）：只采用「该时刻之后重写过」的 blob。调度侧依赖「导航触发
    IMA 重拉列表并重写 blob」——blob 文件名是递增序号而非内容哈希，mtime 是「本轮
    是否刷新」的可靠信号。未刷新的缓存可能缺最新条目（导航失败 / 写入慢 / IMA 行为
    变更），宁回落 AX 也不静默漏提：此时返回 source="ax" + stale_cache=True。
    wait_seconds：未满足新鲜度时的轮询预算（每 _REFRESH_POLL 秒重读）。
    """
    started = time.monotonic()
    print(f"\n📚 IDB 快速提取（{kb_name}）...")
    snapshot = _wait_for_snapshot(kb_name, include_subfolders, fresh_since, wait_seconds)
    cache_mtime = snapshot.blob_mtime if snapshot is not None else None
    if snapshot is None:
        print("  ⚠️  未找到可用的 IndexedDB 缓存（未打开过该库 / 格式变更 / "
              "解码失败），回落 AX 提取器")
        return ExtractResult(source="ax", fallback_needed=True, dry_run=dry_run)
    if not _is_fresh(snapshot, fresh_since):
        stamp = datetime.fromtimestamp(snapshot.blob_mtime).strftime("%m-%d %H:%M:%S")
        print(f"  ⚠️  缓存在本次运行期间未刷新（blob 更新于 {stamp}，"
              f"{_fmt_age(snapshot.blob_mtime)}），可能缺少最新条目，"
              "不采用，回落 AX 提取器")
        return ExtractResult(source="ax", fallback_needed=True, dry_run=dry_run,
                             stale_cache=True, cache_mtime=cache_mtime)
    if snapshot.skipped_blobs:
        print(f"  ℹ️  跳过 {len(snapshot.skipped_blobs)} 个无法解码的 blob"
              f"（{', '.join(snapshot.skipped_blobs[:3])}…）")
    roots = sum(1 for a in snapshot.articles if a.get("is_root"))
    stamp = datetime.fromtimestamp(snapshot.blob_mtime).strftime("%m-%d %H:%M:%S")
    print(f"  缓存命中: {snapshot.blob_path.name if snapshot.blob_path else '?'}"
          f" · 缓存更新于 {stamp}（{_fmt_age(snapshot.blob_mtime)}）"
          f" · 根目录 {roots} 篇 / 子文件夹 {len(snapshot.articles) - roots} 篇"
          f" · 列表{'未取完' if snapshot.is_truncated else '已取完'}")
    if not snapshot.articles:
        print("  ℹ️  缓存中无公众号文章条目")
        return ExtractResult(dry_run=dry_run, cache_mtime=cache_mtime)
    db_urls = _load_db_urls()
    # 回落判定用入库前快照（见 needs_ax_fallback docstring）
    pre_existing_urls = set(db_urls)
    result = ExtractResult(dry_run=dry_run, cache_mtime=cache_mtime)
    for article in snapshot.articles:
        normalized = normalize_url(article["url"])
        if normalized in db_urls:
            result.skipped += 1
            # 顺带回填：历史/AX 补进的行没有日期，缓存解析得出就补上（仅空日期）
            pub = article.get("publish_date")
            if pub:
                if dry_run:
                    if _db_date_is_backfillable(normalized):
                        result.backfilled += 1
                        print(f"  [DRY RUN] 将回填日期: {article['title'][:50]} · {pub}")
                elif _backfill_published_date(normalized, pub):
                    result.backfilled += 1
                    print(f"  ↩️  回填日期: {article['title'][:50]} · {pub}")
            continue
        if dry_run:
            print(f"  [DRY RUN] 将新增: {article['title'][:50]}")
            result.new += 1
            continue
        if save_article(normalized, article["title"], kb_name,
                        published_date=article.get("publish_date")):
            result.new += 1
            db_urls.add(normalized)
            print(f"  ✅ 新增: {article['title'][:50]}"
                  f"{' · ' + article['publish_date'] if article.get('publish_date') else ''}")
        else:
            result.failed += 1
            print(f"  ❌ 入库失败: {article['title'][:50]}")
    result.fallback_needed = needs_ax_fallback(snapshot, pre_existing_urls)
    if result.fallback_needed:
        print("  ℹ️  根目录条目全部为新文且列表未取完（单次积压 >50 篇），"
              "需 AX 补扫更早条目")
    if result.backfilled:
        print(f"  ℹ️  本次回填日期: {result.backfilled} 篇（此前已入库、当时无日期）")
    print(f"  IDB 提取耗时 {time.monotonic() - started:.2f}s")
    return result


def _print_summary(result: ExtractResult) -> None:
    """人读汇总（保留 _parse_extractor_stats 的 grep 锚点作正则兜底）。"""
    print("\n" + "=" * 60)
    print("提取完成（IndexedDB 快速路径）")
    print("=" * 60)
    print(f"  本次新增: {result.new} 篇")
    print(f"  本次跳过: {result.skipped} 篇")
    print(f"  本次回填日期: {result.backfilled} 篇")
    print(f"  本次失败: {result.failed} 篇")
    print(f"  本次标记删除: {result.deleted} 篇")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="IMA 知识库文章 URL 提取器 — IndexedDB 快速版")
    parser.add_argument("--src", default="AI", help="IMA 知识库名称（默认: AI）")
    parser.add_argument("--dry-run", action="store_true", help="只报告，不写库")
    parser.add_argument("--root-only", action="store_true",
                        help="只提取根目录（默认连同已缓存子文件夹）")
    args = parser.parse_args()
    from ima_common import init_database
    init_database()
    result = run(args.src, dry_run=args.dry_run,
                 include_subfolders=not args.root_only)
    _print_summary(result)
    print(RESULT_PREFIX + json.dumps(result.to_dict(), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n\n⚠️  用户中断")
        sys.exit(1)
    except Exception as e:
        print(f"\n❌ 错误: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
