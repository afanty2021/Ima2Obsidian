#!/usr/bin/env python3
"""
Clippings 坟场回收脚本

回收 Obsidian Web Clipper 已 clip 但 saver 未认领而滞留在 Clippings 目录的 .md 文件：
按标题匹配 DB 中 obsidian_saved=0 的文章 → 移入对应知识库文件夹 → 标记已保存。

背景：saver 旧版固定等 6s 找文件，夜间 Web Clipper 写盘慢，文件常在检查窗口外
落盘而未被认领（滞留 Clippings）。本脚本一次性回收这些历史文件，避免重新 clip。

用法:
  python3 reclaim_clippings.py              # dry-run 预览（默认，不改动）
  python3 reclaim_clippings.py --apply      # 实际移动文件 + 标记 DB
"""

import argparse
import hashlib  # ← 新增（review plan #9，_compute_batch_corrupt_skipped 用）
import json
import os
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

from ima_common import now_saved_at, ensure_saver_failures_table
from ima_obsidian_saver import (
    DB_FILE, VAULT_DIR, CLIPPINGS_DIR,
    sanitize_filename, extract_date_from_content,
    _empty_clip_shell_hit, _near_empty_body_hit, _near_empty_body_chars,
    _body_image_count, NEAR_EMPTY_BODY_MIN_CHARS, NEAR_EMPTY_BODY_MIN_IMAGES,
)


def normalize_stem(s: str) -> str:
    """归一化文件名/标题用于匹配：去首尾空白 + Web Clipper 去重后缀（' 1'、' 12'）"""
    s = s.strip()
    s = re.sub(r"\s+\d+$", "", s)  # 末尾的 " <数字>" 去重后缀
    return s


def _compute_batch_corrupt_skipped(clip_files):
    """计算批量 flush 错乱副本集合（md5 去重防御）。

    8/2 故障模式：Web Clipper 批量 flush 积压请求时，用当时 Chrome 活跃标签
    内容生成所有副本 → 多个文件 md5 相同（内容相同）+ 文件名不同（各请求
    记录的标题）。同 md5 + 不同 normalize_stem → 判为批量错乱，整组跳过。

    合法重 clip（同篇重抓）：同 md5 + normalize_stem 后同名 → 不跳过
    （Web Clipper 加的 ' 1' 序号被 normalize_stem 剥掉）。

    Args:
      clip_files: list[Path]，Clippings 目录的 .md 文件列表
    Returns:
      set[Path]，应跳过的批量错乱副本路径集合
    """
    md5_groups = {}
    for f in clip_files:
        try:
            digest = hashlib.md5(f.read_bytes(), usedforsecurity=False).hexdigest()
        except OSError:
            continue
        md5_groups.setdefault(digest, []).append(f)

    skipped = set()
    for digest, files in md5_groups.items():
        if len(files) >= 3:  # 批量 flush 错乱通常 ≥3 副本；2 个同内容可能是合法错误页
            stems = {normalize_stem(f.stem) for f in files}
            if len(stems) > 1:  # 不同文章 + 同内容 → 批量 flush 错乱
                skipped.update(files)
    return skipped


def mtime_yymmd(p: Path) -> str:
    return datetime.fromtimestamp(p.stat().st_mtime).strftime("%y%m%d")


def _safe_rename_back(dst: Path, src: Path) -> list:
    """把文件从 dst 移回 src（回滚用），失败时打印 dead-letter 提示并返回失败元组。

    dst: 当前所在位置（如 vault/AI/260102 文章.md）
    src: 要移回的原位置（如 vault/Clippings/文章.md）

    回滚失败通常意味着文件系统层面的问题（磁盘满 / 权限丢失 / 路径不存在），
    必须明确打印两个路径让运维介入；静默吞掉会导致文件位置不可知且永久漏存。

    Returns:
      [] 成功；[(dst, src, err_str), ...] 失败（供调用方汇总 dead-letter）
    """
    try:
        dst.rename(src)
        return []
    except OSError as rollback_err:
        print(
            f"  ❌ 回滚失败！文件位置不可知，需要手动恢复：\n"
            f"     当前位置: {dst}\n"
            f"     目标位置: {src}\n"
            f"     错误    : {rollback_err}"
        )
        return [(dst, src, str(rollback_err))]


def main():
    ap = argparse.ArgumentParser(description="回收 Clippings 坟场中未认领的 clip 文件")
    ap.add_argument("--apply", action="store_true", help="实际移动文件并标记 DB（默认 dry-run）")
    args = ap.parse_args()

    if not CLIPPINGS_DIR.exists():
        print(f"❌ Clippings 目录不存在: {CLIPPINGS_DIR}")
        _result = {
            "matched": 0, "moved": 0, "marked": 0,
            "no_match": 0, "no_folder": 0, "conflict": 0,
            "batch_corrupt_skipped": 0, "rollback_failures": [],
            "aborted": "CLIPPINGS_DIR not found: {}".format(CLIPPINGS_DIR),
        }
        print("RECLAIM_RESULT: " + json.dumps(_result, ensure_ascii=False))
        sys.exit(1)  # review v4 #8：CLI 退出码让运维/launchd 监控知道

    # 1. 取所有未保存文章，建标题索引
    # closing 包裹整个 DB 会话：SELECT、UPDATE、commit 全部走同一连接，
    # 任何异常（含 UPDATE 失败、commit 失败）路径都会 close，避免 fd 泄漏。
    with closing(sqlite3.connect(DB_FILE)) as conn:
        c = conn.cursor()
        c.execute(
            "SELECT id, title, knowledge_base, url FROM articles "
            "WHERE status='success' AND url LIKE '%mp.weixin.qq.com%' AND obsidian_saved=0"
        )
        unsaved = c.fetchall()  # (id, title, kb, url)

        # 归一化标题 → 文章列表（可能多个文章同标题）
        by_norm: dict[str, list[tuple]] = {}
        for row in unsaved:
            aid, title, kb, url = row
            title = title or ""
            by_norm.setdefault(normalize_stem(title), []).append(row)
        # 同时建 sanitize 形式的索引兜底（Web Clipper 与 sanitize_filename 对引号等处理可能不同）
        by_sani: dict[str, list[tuple]] = {}
        for row in unsaved:
            aid, title, kb, url = row
            by_sani.setdefault(sanitize_filename(title or ""), []).append(row)

        # 2. 预建 KB 文件夹集合（只回收有对应文件夹的 KB）
        kb_folders = {p.name for p in VAULT_DIR.iterdir() if p.is_dir()} if VAULT_DIR.exists() else set()

        aborted_reason = None  # review v4 #9：显式初始化

        # 3. 扫描 Clippings 文件
        # rglob 兼容 Web Clipper 畸形嵌套文件（bug id=2913，\n 进文件名 → 嵌套目录）
        try:
            clip_files = sorted(CLIPPINGS_DIR.rglob("*.md"))
        except PermissionError as e:
            print("⚠️ Clippings 扫描权限错误（{}），本次跳过 reclaim".format(e))
            clip_files = []
            aborted_reason = "Clippings 扫描权限错误: {}".format(e)

        # md5 去重：跳过批量 flush 错乱副本（8/2 故障：23 文件同 md5 不同名）
        batch_corrupt_skipped = _compute_batch_corrupt_skipped(clip_files)
        if batch_corrupt_skipped:
            print("md5 去重：跳过 {} 个批量错乱副本（疑似 Web Clipper 批量 flush 错乱）"
                  .format(len(batch_corrupt_skipped)))

        print(f"Clippings 文件: {len(clip_files)} | DB 未保存文章: {len(unsaved)} | 模式: {'实跑' if args.apply else 'DRY-RUN'}")
        print("=" * 60)

        matched, no_match, no_folder, conflict = [], [], [], []
        shell_skipped = []  # 空壳剪藏：正文从未落盘，回收=把「无正文」标成已保存（评审 I-2）
        near_empty_skipped = []  # 近空正文：渲染失败签名，同上（2026-12-09）
        claimed_article_ids = set()  # 一篇文章只回收一次

        for f in clip_files:
            if f in batch_corrupt_skipped:
                continue
            stem_norm = normalize_stem(f.stem)
            # 优先精确（归一化标题）匹配，其次 sanitize 匹配
            row = None
            for key, idx in ((stem_norm, by_norm), (sanitize_filename(f.stem), by_sani)):
                cands = idx.get(key)
                if not cands:
                    continue  # 本索引无该键 → 试下一索引
                if len(cands) > 1:
                    # 多个 DB 文章映射到同一键 = 歧义：
                    #   by_norm：normalize_stem 剥尾部 ' <数字>' 使 "X 1"/"X 2" 同键——但 by_sani
                    #     用 sanitize_filename（保留 ' 1' 后缀）能精确消歧 → continue 落到 by_sani；
                    #   by_sani：sanitize 截断使长标题共享前缀键，已是末索引无更精确兜底 → break 落 no_match。
                    if idx is by_sani:
                        break
                    continue
                # 单候选：键唯一即无碰撞兄弟，匹配可靠（含 by_sani 下的长标题——其键唯一，
                # 不存在另一篇 sanitize 到同前缀的幸存者，故不按标题字节长度盲跳）。
                # 已知精度边（低危、可接受取舍）：
                #   (a) latent——normalize_stem 保留而 sanitize_filename 替换的字符（/\:*?"<>|）
                #       分歧时，by_norm 单候选已认领而 continue 落到 by_sani 可能记到另一篇；
                #       当前仅由 Web Clipper 预清洗这些字符兜住，不可达。
                #   (b) by_sani 单候选长标题，若 vault 存在同名残留短文件（非本篇 clip），可能被
                #       误标 saved——键对 DB 唯一故判据成立，属 recall/精度取舍。
                if cands[0][0] in claimed_article_ids:
                    continue  # 唯一候选已认领 → 试下一索引
                row = cands[0]
                break

            if not row:
                no_match.append(f)
                continue

            aid, title, kb, url = row
            folder = VAULT_DIR / kb if kb else None
            if not folder or not folder.is_dir():
                no_folder.append((f, kb))
                continue

            # 从正文提取发布日期：内容日期是高质量（Web Clipper 保留 *YYYY年M月D日*），
            # mtime 是低质量兜底（仅用于文件命名，不写入 DB）。
            # 区分两者：只有内容日期才允许覆盖 DB 已有值（避免 mtime 兜底误覆盖）。
            try:
                content = f.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                content = ""
            if _empty_clip_shell_hit(content):
                # 评审 I-2：reclaim 按「文件名=标题」认领并标 saved，正是空壳事故的
                # 旁路——晚到空壳（saver 轮询窗口外落盘）会从这里绕过守卫。空壳留在
                # Clippings 不回收、不删除（reclaim 的 charter 是保守留孤儿），打印
                # 供运维清理。
                shell_skipped.append(f)
                print(f"  {'→' if args.apply else '[DRY]'} ⛔ 空壳剪藏（source 空 + 正文 <100 字），"
                      f"不回收: {f.name[:46]}")
                continue
            if _near_empty_body_hit(content):
                # 近空正文旁路（2026-12-09）：渲染失败剪藏 frontmatter 满值、source
                # 有值，空壳判据不命中——回收=把「正文只有 widget/chrome」标 saved。
                # 同样留 Clippings 不回收。**无人自动清理**：saver 守卫只看 60s 认领
                # 窗口内的落盘文件，晚到近空文件滑出窗口后三层都够不着、会无限滞留
                # （12-09 评审 MIN-2 实证：Clippings/48小时用NotebookLM….md）——
                # 按本函数的「不回收」打印清单由运维处置（删/移 .trash/手工重剪）。
                near_empty_skipped.append(f)
                print(f"  {'→' if args.apply else '[DRY]'} ⛔ 正文近空（去噪 "
                      f"{_near_empty_body_chars(content)} 字/{_body_image_count(content)} 图 < "
                      f"{NEAR_EMPTY_BODY_MIN_CHARS}字·{NEAR_EMPTY_BODY_MIN_IMAGES}图阈值，疑页面渲染失败），"
                      f"不回收: {f.name[:46]}")
                continue
            content_date = extract_date_from_content(content)
            date_str = content_date or mtime_yymmd(f)  # 文件命名用（任意可用日期）
            target_name = f"{date_str} {sanitize_filename(title or '')}.md"
            target = folder / target_name

            # target 在 VAULT_DIR/<kb>、f 在 CLIPPINGS_DIR，二者 resolve() 永不等，故原
            # `and target.resolve() != f.resolve()` 为恒真死代码，已移除——此处等价于"target
            # 已存在即 conflict 跳过"。与 saver 加序号保留两文件的策略相反（reclaim 保守留孤儿，
            # 避免回收路径覆盖已落盘内容）；同日同 sanitize 标题的第二篇会落 conflict 留 Clippings
            # （已知 recall 取舍；若需统一加序号策略需触动下方 rename+UPDATE 回滚事务，另议）。
            if target.exists():
                conflict.append((f, target))
                continue

            # db_date_for_update：内容日期非空时用它（覆盖 DB 兜底/降级值），
            # 内容日期为空时传 None 让 COALESCE 保留 DB 已有值（不用 mtime 覆盖）
            matched.append((f, target, aid, date_str, content_date))
            claimed_article_ids.add(aid)
            flag = "→" if args.apply else "[DRY]"
            print(f"  {flag} {f.stem[:38]!s:40} → {kb}/{target_name[:46]}")

        # 4. 执行（仅 --apply）
        #    rename 与 UPDATE 必须保持一致。失败分类与处理：
        #      (a) UPDATE 单条失败 → 回滚该条 rename
        #      (b) commit() 失败（sqlite3.Error）→ SQLite 自动回滚 UPDATE，
        #          rename 全量回滚
        #      (c) Phase 1 期间的 BaseException（如 Ctrl+C）→ commit 还没尝试过，
        #          rename 全量回滚（事务由 close 时自动 rollback）
        #      (d) Phase 2 commit 成功后的 BaseException → 不能回滚 rename！
        #          SQLite 已提交（DB 标 saved），若把文件移回 Clippings 会变成
        #          "Clippings 孤儿 + DB 标 saved"——saver/reclaim 都只查
        #          obsidian_saved=0 → 永久漏存。修法：commit 拆出独立 try，
        #          BaseException 不在 commit 后回滚文件（保留"丑但一致"状态）。
        #      (e) 回滚 rename 也失败（磁盘满 / 权限）→ dead-letter，打印 src/dst/错误
        moved, marked = 0, 0
        rescued_ids = []  # UPDATE 成功的文章 id（复查 F-3：commit 成功后清其失败计数）
        rollback_failures = []  # 回滚 rename 失败的 (src, dst, err)，供 dead-letter 汇总
        renamed_pairs = []  # [(src_path, dst_path), ...] 已成功的 rename，供全量回滚
        phase1_aborted = False
        if args.apply:
            # Phase 1: rename + UPDATE 循环
            # BaseException 在此期间触发 → commit 还没尝试 → 安全回滚
            try:
                for f, target, aid, date_str, content_date in matched:
                    try:
                        f.rename(target)
                    except OSError as e:
                        print(f"  ⚠️ 移动失败 {f.name}: {e}")
                        continue
                    renamed_pairs.append((f, target))

                    try:
                        # published_date 用 COALESCE(?, published_date)（与 mark_saved 同形式）：
                        #   - content_date 非空 → 用真实日期覆盖 DB 兜底/降级值
                        #   - content_date 为空 → 传 None，COALESCE 保留 DB 已有值
                        #     （不用 mtime 兜底误覆盖，mtime 仅用于文件命名）
                        c.execute(
                            "UPDATE articles SET obsidian_saved=1, obsidian_saved_at=?, "
                            "published_date=COALESCE(?, published_date) WHERE id=?",
                            (now_saved_at(), content_date, aid),
                        )
                    except sqlite3.Error as e:
                        # (a) UPDATE 单条失败：回滚该条 rename
                        print(f"  ⚠️ UPDATE 失败 {f.name}: {e}，回滚文件到 Clippings")
                        renamed_pairs.pop()  # 这条没保住，从已成功列表移除
                        rollback_failures.extend(_safe_rename_back(target, f))
                        continue
                    moved += 1
                    marked += 1
                    rescued_ids.append(aid)
            except BaseException as e:
                # (c) Phase 1 期间的中断：commit 没尝试过，安全回滚
                print(f"  ❌ reclaim 中断（{type(e).__name__}: {e}），回滚已 rename 文件")
                for src, dst in renamed_pairs:
                    rollback_failures.extend(_safe_rename_back(dst, src))
                moved = 0
                marked = 0
                aborted_reason = "Phase 1 中断: {}: {}".format(type(e).__name__, e)
                phase1_aborted = True
                if not isinstance(e, Exception):
                    # __main__ 的 except Exception 捕获不到 KeyboardInterrupt/SystemExit，
                    # 因此在重新抛出前输出唯一一份结果 JSON。
                    _exc_result = {
                        "matched": len(matched), "moved": 0, "marked": 0,
                        "no_match": len(no_match), "no_folder": len(no_folder),
                        "conflict": len(conflict),
                        "batch_corrupt_skipped": len(batch_corrupt_skipped),
                        "rollback_failures": [
                            (str(d), str(s), str(e2))
                            for d, s, e2 in rollback_failures
                        ],
                        "aborted": aborted_reason,
                    }
                    print("RECLAIM_RESULT: " + json.dumps(_exc_result, ensure_ascii=False))
                    raise

            # Phase 2: commit（独立 try，BaseException 不在此回滚文件）
            # sqlite3.Error 时 SQLite 已自动 rollback UPDATE，对应 (b)
            # 成功后 CPython 在 committed=True 之前的字节码窗口若被 BaseException
            # 中断，文件留在 KB + DB 标 saved（一致状态），不再回滚——对应 (d)
            if not phase1_aborted:
                try:
                    conn.commit()
                except sqlite3.Error as e:
                    print(f"  ❌ commit 失败：{e}，开始全量回滚 {len(renamed_pairs)} 个文件到 Clippings")
                    for src, dst in renamed_pairs:
                        rollback_failures.extend(_safe_rename_back(dst, src))
                    moved = 0
                    marked = 0
                    aborted_reason = "commit 失败: {}".format(e)
                else:
                    # 复查 F-3：救回 = 重新保存成功，此前攒下的 empty_clip 失败计数
                    # （乃至已终态移出队列）必须清零——否则残留行让醒目清单/terminal
                    # 统计永远挂着已救回的文章。独立事务：此处失败只退化为本修复前
                    # 的行为（行残留，需人工 DELETE——救回后文章 obsidian_saved=1
                    # 永不回队列，saver 主循环的清零轮不到它；12-10 复查 N-1），
                    # 不影响本次回收。表可能不存在（saver 新版从未运行过）→
                    # ensure 幂等建表后 DELETE。
                    if rescued_ids:
                        try:
                            ensure_saver_failures_table(conn)
                            conn.execute(
                                "DELETE FROM saver_failures WHERE article_id IN (%s)"
                                % ",".join("?" * len(rescued_ids)),
                                rescued_ids,
                            )
                            conn.commit()
                        except sqlite3.Error as e:
                            print(f"  ⚠️ 清理 saver_failures 失败（残留行需人工 DELETE 清理）: {e}")
            # 注意：commit 成功后若发生 BaseException，让其在汇总前正常传播，
            # 文件保留在 KB（与已提交的 DB 一致），避免永久孤儿

    # 5. 汇总
    print("=" * 60)
    print(f"匹配并{'移动' if args.apply else '将移动'}: {len(matched)}")
    print(f"未匹配到未保存文章（保留 Clippings）: {len(no_match)}")
    print(f"匹配但 KB 无对应文件夹（保留）: {len(no_folder)}")
    print(f"目标已存在，跳过避免覆盖: {len(conflict)}")
    print(f"批量错乱副本跳过（md5 去重）: {len(batch_corrupt_skipped)}")
    print(f"空壳剪藏跳过（source 空 + 正文 <100 字，留 Clippings）: {len(shell_skipped)}")
    print(f"正文近空跳过（去噪 <{NEAR_EMPTY_BODY_MIN_CHARS} 字且图 <{NEAR_EMPTY_BODY_MIN_IMAGES}，留 Clippings）: {len(near_empty_skipped)}")
    if args.apply:
        print(f"实际移动文件: {moved} | 标记已保存: {marked}")
        # dead-letter 汇总：commit/异常回滚时若有 rename 也失败，必须明确提示
        # （这些文件位置不可知，且下次 reclaim 因 conflict 跳过 → 永久漏存）
        if rollback_failures:
            print(f"  ⚠️  {len(rollback_failures)} 个文件回滚失败（位置不可知，需手动恢复）：")
            for dst, src, err in rollback_failures:
                print(f"     - 当前: {dst}")
                print(f"       目标: {src}")
                print(f"       错误: {err}")

    # JSON 输出供 saver subprocess 解析（review v4 #1 方案 A：避免循环引用）
    _result = {
        "matched": len(matched), "moved": moved, "marked": marked,
        "no_match": len(no_match), "no_folder": len(no_folder),
        "conflict": len(conflict),
        "batch_corrupt_skipped": len(batch_corrupt_skipped),
        "shell_skipped": len(shell_skipped),
        "near_empty_skipped": len(near_empty_skipped),
        "rollback_failures": [(str(d), str(s), str(e)) for d, s, e in rollback_failures],
        "aborted": aborted_reason,
    }
    print("RECLAIM_RESULT: " + json.dumps(_result, ensure_ascii=False))
    return 1 if aborted_reason else 0


if __name__ == "__main__":
    try:
        sys.exit(main() or 0)
    except Exception as _e:
        # 兜底：sqlite3.connect/SELECT 等在 Phase 1 try 之前的异常（review PR#11 #1）
        # 确保 saver subprocess 总能解析到 RECLAIM_RESULT（含 aborted 原因）
        print("RECLAIM_RESULT: " + json.dumps({
            "matched": 0, "moved": 0, "marked": 0,
            "no_match": 0, "no_folder": 0, "conflict": 0,
            "batch_corrupt_skipped": 0, "rollback_failures": [],
            "aborted": "未捕获异常: {}: {}".format(type(_e).__name__, _e),
        }, ensure_ascii=False))
        sys.exit(1)
