"""ima_idb_extractor 单元测试：blob 定位 / 快照择新 / 回落判定 / run / CLI。

全部用 tests/idb_builder 合成的 blob 写进 tmp_path 模拟的 IndexedDB 目录，
不触碰真实 ~/Library；DB 用 conftest 的 temp_db 隔离。
"""
import json
import os
import sqlite3
import time

import pytest

import ima_idb_extractor as idx
from ima_common import init_database, normalize_url
from tests.idb_builder import build_kb_blob

KB_AI, KB_INV = "7362981897726918", "7362277795710749"
U = "https://mp.weixin.qq.com/s?__biz=MzE&mid={}&idx=1&sn=s{}"
CT = 1796000000000   # 2026-11-30 前后，毫秒


def _url(i):
    return U.format(i, i)


def _arts(n, start=0, with_date=True):
    intro = "发布时间: 2026年11月30日 19:44" if with_date else "无日期文案"
    return [(f"文章{start + i}", _url(start + i), CT + i * 1000, intro) for i in range(n)]


def _blob_dir(root, ext_id="aaaabbbbccccddddeeeeffffgggghhhh", number=1041):
    """模拟真实两级分桶路径：chrome-extension_<id>_0.indexeddb.blob/1/<xx>/<n>"""
    d = root / f"chrome-extension_{ext_id}_0.indexeddb.blob" / "1" / f"{number >> 8:02x}"
    d.mkdir(parents=True)
    return d


def _write(d, name, blob):
    p = d / name
    p.write_bytes(blob)
    return p


@pytest.fixture
def db(temp_db):
    init_database()
    return temp_db


def _seed_db(urls):
    with sqlite3.connect(ima_db_path()) as conn:
        conn.executemany(
            "INSERT INTO articles (url, title, knowledge_base, status) VALUES (?,?,?,'success')",
            [(normalize_url(u), f"t{i}", "AI") for i, u in enumerate(urls)])


def ima_db_path():
    import ima_ax_extractor
    return ima_ax_extractor.DB_FILE


# ==================== locate_blob_dirs ====================

class TestLocateBlobDirs:
    def test_finds_extension_blob_dirs(self, tmp_path):
        _blob_dir(tmp_path, "ext1")
        _blob_dir(tmp_path, "ext2", number=2050)
        found = {p.name for p in idx.locate_blob_dirs(tmp_path)}
        assert found == {"chrome-extension_ext1_0.indexeddb.blob",
                         "chrome-extension_ext2_0.indexeddb.blob"}

    def test_ignores_leveldb_and_unrelated_dirs(self, tmp_path):
        (tmp_path / "chrome-extension_ext1_0.indexeddb.leveldb").mkdir()
        (tmp_path / "https_ima.qq.com_0.indexeddb.leveldb").mkdir()
        assert idx.locate_blob_dirs(tmp_path) == []

    def test_missing_root_returns_empty(self, tmp_path):
        assert idx.locate_blob_dirs(tmp_path / "nonexistent") == []

    def test_ignores_files_named_like_blob_dir(self, tmp_path):
        (tmp_path / "chrome-extension_x_0.indexeddb.blob").write_bytes(b"not a dir")
        assert idx.locate_blob_dirs(tmp_path) == []


# ==================== read_kb_snapshot ====================

class TestReadKbSnapshot:
    def test_reads_single_blob(self, tmp_path):
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(3)))
        snap = idx.read_kb_snapshot("AI", root=tmp_path)
        assert snap is not None
        assert [a["title"] for a in snap.articles] == ["文章0", "文章1", "文章2"]
        assert snap.kb_name == "AI"
        assert snap.is_truncated is True          # 默认 is_end=False
        assert snap.blob_path.name == "1041"

    def test_returns_none_when_kb_absent(self, tmp_path):
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(2)))
        assert idx.read_kb_snapshot("Invest", root=tmp_path) is None

    def test_returns_none_when_root_empty(self, tmp_path):
        assert idx.read_kb_snapshot("AI", root=tmp_path) is None

    def test_skips_corrupt_blob_and_uses_other(self, tmp_path):
        d = _blob_dir(tmp_path)
        _write(d, "0001", b"\xff\x11\x02garbage-but-magic-ok")   # 解码失败
        _write(d, "0002", build_kb_blob(KB_AI, "AI", _arts(2)))
        snap = idx.read_kb_snapshot("AI", root=tmp_path)
        assert snap is not None and len(snap.articles) == 2
        assert len(snap.skipped_blobs) == 1

    def test_skips_truncated_half_written_blob(self, tmp_path):
        d = _blob_dir(tmp_path)
        good = build_kb_blob(KB_AI, "AI", _arts(2))
        _write(d, "0001", good[: len(good) // 2])                  # 半写入
        _write(d, "0002", good)
        snap = idx.read_kb_snapshot("AI", root=tmp_path)
        assert snap is not None and len(snap.articles) == 2

    def test_all_corrupt_returns_none(self, tmp_path):
        d = _blob_dir(tmp_path)
        _write(d, "0001", b"\xff\x11\x02" + b"\x00" * 10)
        assert idx.read_kb_snapshot("AI", root=tmp_path) is None

    def test_picks_newest_when_multiple_blobs_for_same_kb(self, tmp_path):
        """Chromium 删旧写新之间可能并存两份：按根列表最大 createTime 择新。"""
        d = _blob_dir(tmp_path)
        old_arts = _arts(3, start=0)                                  # CT..CT+2s
        new_arts = _arts(5, start=10)                                 # CT+10s..CT+14s
        _write(d, "0001", build_kb_blob(KB_AI, "AI", old_arts))
        _write(d, "0002", build_kb_blob(KB_AI, "AI", new_arts))
        snap = idx.read_kb_snapshot("AI", root=tmp_path)
        assert len(snap.articles) == 5
        assert snap.articles[0]["title"] == "文章10"

    def test_tie_on_create_time_prefers_newer_mtime(self, tmp_path):
        import os
        d = _blob_dir(tmp_path)
        arts = _arts(2)
        p1 = _write(d, "0001", build_kb_blob(KB_AI, "AI", arts))
        p2 = _write(d, "0002", build_kb_blob(KB_AI, "AI", arts))
        os.utime(p1, (1000, 1000))
        os.utime(p2, (2000, 2000))
        snap = idx.read_kb_snapshot("AI", root=tmp_path)
        assert snap.blob_path.name == "0002"

    def test_includes_subfolders_by_default(self, tmp_path):
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(1),
                                        subfolders={"folder_1": _arts(2, start=50)}))
        snap = idx.read_kb_snapshot("AI", root=tmp_path)
        assert len(snap.articles) == 3
        assert sum(1 for a in snap.articles if not a["is_root"]) == 2

    def test_root_only_excludes_subfolders(self, tmp_path):
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(1),
                                        subfolders={"folder_1": _arts(2, start=50)}))
        snap = idx.read_kb_snapshot("AI", root=tmp_path, include_subfolders=False)
        assert [a["title"] for a in snap.articles] == ["文章0"]

    def test_kb_matched_by_basic_info_name_exactly(self, tmp_path):
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(1)))
        # 「A」是「AI」的前缀但不应命中
        assert idx.read_kb_snapshot("A", root=tmp_path) is None
        assert idx.read_kb_snapshot("AI ", root=tmp_path) is None

    def test_subfolder_named_like_target_kb_is_not_a_match(self, tmp_path):
        """KB 归属只认根目录名：别的库里有与目标库**同名的子文件夹**不算命中——
        否则整个 blob（含那个库的根目录条目）会被当成目标库（2026-12-04 Max 评审 M-2）。"""
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_INV, "Invest", _arts(2),
                                        subfolders={"folder_1": _arts(1, start=50)},
                                        subfolder_names={"folder_1": "AI"}))
        assert idx.read_kb_snapshot("AI", root=tmp_path) is None
        snap = idx.read_kb_snapshot("Invest", root=tmp_path)      # 本库照常命中（含子文件夹）
        assert [a["title"] for a in snap.articles] == ["文章0", "文章1", "文章50"]

    def test_same_named_subfolder_loses_to_real_root_even_if_newer(self, tmp_path):
        """两份 blob 并存：目标库自己的根目录 blob 必须胜出——即使同名子文件夹所在的
        那个库条目更新（旧逻辑「任一 folder 名命中 + 按根最大 createTime 择优」会选错）。"""
        d = _blob_dir(tmp_path)
        _write(d, "0001", build_kb_blob(KB_AI, "AI", _arts(2)))                   # 较旧
        _write(d, "0002", build_kb_blob(KB_INV, "Invest", _arts(2, start=10),    # 条目更新
                                        subfolders={"folder_1": _arts(1, start=50)},
                                        subfolder_names={"folder_1": "AI"}))
        snap = idx.read_kb_snapshot("AI", root=tmp_path)
        assert [a["title"] for a in snap.articles] == ["文章0", "文章1"]

    def test_searches_across_multiple_extension_dirs(self, tmp_path):
        d1 = _blob_dir(tmp_path, "ext1")
        d2 = _blob_dir(tmp_path, "ext2", number=2050)
        _write(d1, "0001", build_kb_blob(KB_AI, "AI", _arts(1)))
        _write(d2, "2050", build_kb_blob(KB_INV, "Invest", _arts(1, start=7)))
        assert idx.read_kb_snapshot("AI", root=tmp_path) is not None
        assert idx.read_kb_snapshot("Invest", root=tmp_path) is not None


# ==================== needs_ax_fallback ====================

class TestNeedsAxFallback:
    def _snap(self, articles, is_truncated):
        return idx.KbSnapshot(kb_name="AI", articles=articles,
                              is_truncated=is_truncated, blob_path=None,
                              skipped_blobs=[])

    def test_all_root_new_and_truncated_needs_fallback(self):
        arts = [{"url": _url(1), "is_root": True}, {"url": _url(2), "is_root": True}]
        assert idx.needs_ax_fallback(self._snap(arts, True), {_url(99)}) is True

    def test_any_root_already_in_db_no_fallback(self):
        arts = [{"url": _url(1), "is_root": True}, {"url": _url(2), "is_root": True}]
        assert idx.needs_ax_fallback(self._snap(arts, True), {_url(2)}) is False

    def test_is_end_true_no_fallback(self):
        arts = [{"url": _url(1), "is_root": True}]
        assert idx.needs_ax_fallback(self._snap(arts, False), {_url(99)}) is False

    def test_no_root_articles_no_fallback(self):
        """根目录无微信文章（只有文件夹/PDF）→ 无可补扫对象，不回落。"""
        arts = [{"url": _url(1), "is_root": False}]
        assert idx.needs_ax_fallback(self._snap(arts, True), set()) is False

    def test_only_subfolder_in_db_still_needs_fallback(self):
        """回落判定只看**根目录**：子文件夹命中不算覆盖到上次提取位置。"""
        arts = [{"url": _url(1), "is_root": True},
                {"url": _url(2), "is_root": False}]
        assert idx.needs_ax_fallback(self._snap(arts, True), {_url(2)}) is True

    def test_urls_compared_normalized(self):
        arts = [{"url": "https://mp.weixin.qq.com/s?sn=x&mid=1&idx=1&__biz=B", "is_root": True}]
        db_has = {normalize_url("https://mp.weixin.qq.com/s?__biz=B&mid=1&idx=1&sn=x")}
        assert idx.needs_ax_fallback(self._snap(arts, True), db_has) is False


# ==================== run ====================

class TestRun:
    def test_run_saves_new_articles_with_publish_date(self, tmp_path, db, monkeypatch):
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(2, with_date=True)))
        monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)
        result = idx.run("AI")
        assert (result.new, result.skipped, result.failed) == (2, 0, 0)
        assert result.source == "idb"
        with sqlite3.connect(db) as conn:
            rows = {r[0]: (r[1], r[2], r[3]) for r in conn.execute(
                "SELECT url, title, knowledge_base, published_date FROM articles")}
        assert rows[normalize_url(_url(0))] == ("文章0", "AI", "261130")
        assert rows[normalize_url(_url(1))] == ("文章1", "AI", "261130")

    def test_publish_date_none_when_unparseable(self, tmp_path, db, monkeypatch):
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(1, with_date=False)))
        monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)
        idx.run("AI")
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT published_date FROM articles").fetchone()[0] is None

    def test_run_skips_existing(self, tmp_path, db, monkeypatch):
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(3)))
        _seed_db([_url(1)])
        monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)
        result = idx.run("AI")
        assert (result.new, result.skipped) == (2, 1)
        assert result.fallback_needed is False   # 根列表有已入库条目

    def test_run_never_stores_other_kb_articles_under_target_kb(self, tmp_path, db,
                                                                monkeypatch):
        """张冠李戴防线：磁盘上只有「别的库 + 与目标库同名子文件夹」的 blob 时，目标库
        读盘必须判缓存不可用（回落 AX），一行都不许入库（2026-12-04 Max 评审 M-2）。"""
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_INV, "Invest", _arts(2),
                                        subfolders={"folder_1": _arts(1, start=50)},
                                        subfolder_names={"folder_1": "AI"}))
        monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)
        result = idx.run("AI")
        assert result.source == "ax"
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 0

    def test_run_does_not_overwrite_existing_published_date(self, tmp_path, db, monkeypatch):
        """已入库行（含旧 published_date）不被 INSERT OR IGNORE 覆盖。"""
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(1)))
        with sqlite3.connect(db) as conn:
            conn.execute("INSERT INTO articles (url, title, knowledge_base, status, published_date)"
                         " VALUES (?,?,?,?,?)", (normalize_url(_url(0)), "旧标题", "AI", "success", "200101"))
        monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)
        idx.run("AI")
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT title, published_date FROM articles").fetchone() == ("旧标题", "200101")

    def test_run_fallback_needed_when_all_new_and_truncated(self, tmp_path, db, monkeypatch):
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(3), is_end=False))
        monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)
        result = idx.run("AI")
        assert result.new == 3
        assert result.fallback_needed is True    # 3 篇已落库，仍需 AX 补扫更早条目

    def test_fallback_uses_pre_insert_snapshot_not_post_insert(self, tmp_path, db, monkeypatch):
        """回归：判定须用**入库前**的库内 URL 集合。

        旧 bug：run() 每入库一篇就 db_urls.add，判定时刚落库的条目伪装成
        「已覆盖到上次提取位置」→ 漏掉回落。dry-run 路径不写库所以恰好不暴露，
        只有实跑路径会错——故本用例必须实跑断言。
        """
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(2), is_end=False))
        monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)
        # 第一次：全新且截断 → 回落
        assert idx.run("AI").fallback_needed is True
        # 第二次：此时根目录条目已全部在库 → 不再回落（判定基于运行前的库）
        assert idx.run("AI").fallback_needed is False

    def test_fallback_not_triggered_after_partial_prior_coverage(self, tmp_path, db, monkeypatch):
        """入库前库里已有 1 篇根目录条目 → 窗口已覆盖到上次位置，不回落。"""
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(3), is_end=False))
        _seed_db([_url(1)])
        monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)
        result = idx.run("AI")
        assert result.new == 2
        assert result.fallback_needed is False

    def test_run_no_fallback_when_is_end(self, tmp_path, db, monkeypatch):
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(3), is_end=True))
        monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)
        assert idx.run("AI").fallback_needed is False

    def test_run_source_ax_when_snapshot_unavailable(self, tmp_path, db, monkeypatch):
        monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)   # 空目录
        result = idx.run("AI")
        assert result.source == "ax"
        assert result.fallback_needed is True
        assert (result.new, result.skipped, result.failed) == (0, 0, 0)

    def test_run_dry_run_writes_nothing(self, tmp_path, db, monkeypatch):
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(2)))
        monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)
        result = idx.run("AI", dry_run=True)
        assert result.new == 2 and result.dry_run is True
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 0

    def test_run_aborted_false_on_idb_path(self, tmp_path, db, monkeypatch):
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(1)))
        monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)
        assert idx.run("AI").aborted is False

    def test_run_result_is_json_serializable(self, tmp_path, db, monkeypatch):
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(1)))
        monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)
        data = json.loads(json.dumps(idx.run("AI").to_dict()))
        assert data["source"] == "idb"
        assert set(data) >= {"new", "skipped", "failed", "deleted", "backfilled",
                             "aborted", "fallback_needed", "source"}


# ==================== 日期回填（已入库行日期为空才补） ====================

class TestDateBackfill:
    """已入库行仅当 published_date 为空时回填缓存解析的日期。

    背景：AX 回落与历史提取的行没有 published_date（AI 库 2800+ 篇无日期），
    IDB 缓存能解析出日期——按 URL 命中已存在行后回填空日期；已有日期
    （保存器页面/内容来源）绝不覆盖。
    """

    def _seed_with_date(self, url, date):
        with sqlite3.connect(ima_db_path()) as conn:
            conn.execute(
                "INSERT INTO articles (url, title, knowledge_base, status, published_date)"
                " VALUES (?,?,?,?,?)", (normalize_url(url), "t", "AI", "success", date))

    def _db_date(self, url):
        with sqlite3.connect(ima_db_path()) as conn:
            return conn.execute("SELECT published_date FROM articles WHERE url = ?",
                                (normalize_url(url),)).fetchone()[0]

    def test_backfills_null_date_of_existing_row(self, tmp_path, db, monkeypatch):
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(2, with_date=True)))
        _seed_db([_url(0)])
        monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)
        result = idx.run("AI")
        assert (result.new, result.skipped, result.backfilled) == (1, 1, 1)
        assert self._db_date(_url(0)) == "261130"

    def test_existing_date_is_never_overwritten(self, tmp_path, db, monkeypatch):
        """保存器写入的页面日期更权威：已有日期不算「空」，不回填。"""
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(1, with_date=True)))
        self._seed_with_date(_url(0), "250101")
        monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)
        result = idx.run("AI")
        assert (result.new, result.skipped, result.backfilled) == (0, 1, 0)
        assert self._db_date(_url(0)) == "250101"

    def test_empty_string_date_also_backfilled(self, tmp_path, db, monkeypatch):
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(1, with_date=True)))
        self._seed_with_date(_url(0), "")
        monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)
        assert idx.run("AI").backfilled == 1
        assert self._db_date(_url(0)) == "261130"

    def test_cache_entry_without_date_no_update(self, tmp_path, db, monkeypatch):
        """缓存条目本身解析不出日期 → 不发 UPDATE，保持 NULL。"""
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(1, with_date=False)))
        _seed_db([_url(0)])
        monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)
        result = idx.run("AI")
        assert result.backfilled == 0
        assert self._db_date(_url(0)) is None

    def test_dry_run_counts_would_backfill_without_write(self, tmp_path, db, monkeypatch):
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(2, with_date=True)))
        _seed_db([_url(0)])
        monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)
        result = idx.run("AI", dry_run=True)
        assert (result.new, result.skipped, result.backfilled) == (1, 1, 1)
        assert self._db_date(_url(0)) is None      # 干跑零写库

    def test_backfill_logged_with_date(self, tmp_path, db, monkeypatch, capsys):
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(1, with_date=True)))
        _seed_db([_url(0)])
        monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)
        idx.run("AI")
        out = capsys.readouterr().out
        assert "回填日期" in out
        assert "261130" in out

    def test_backfill_helper_swallows_db_error(self, tmp_path, monkeypatch):
        """回填是 best-effort：DB 异常返回 False，绝不影响提取主路径。"""
        monkeypatch.setattr(idx, "DB_FILE", str(tmp_path / "nonexistent" / "x.db"))
        assert idx._backfill_published_date(normalize_url(_url(0)), "261130") is False


# ==================== 缓存新鲜度 ====================

class _Clock:
    """假时钟：run() 的轮询期限走 time.monotonic，sleep 推进它（零真实等待）。"""

    def __init__(self):
        self.t = 1_000_000.0

    def monotonic(self):
        return self.t

    def time(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


def _age(path, seconds):
    """把 blob 的 mtime 拨回 seconds 秒前（模拟「本次运行之前写入的旧缓存」）。"""
    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp))
    return stamp


@pytest.fixture
def one_blob(tmp_path, db, monkeypatch):
    """根目录 3 篇、isEnd=True 的 AI 缓存（不触发窗口外补扫，结果只看新鲜度）。"""
    monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)
    d = _blob_dir(tmp_path)
    path = _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(3), is_end=True))
    return path


class TestSnapshotMtime:
    def test_snapshot_exposes_blob_mtime(self, tmp_path):
        d = _blob_dir(tmp_path)
        path = _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(1)))
        snap = idx.read_kb_snapshot("AI", root=tmp_path)
        assert snap.blob_mtime == pytest.approx(path.stat().st_mtime)


class TestRunFreshness:
    """fresh_since：只采用「该时刻之后重写过」的 blob，否则回落 AX（source="ax"）。

    调度侧依赖「导航触发 IMA 重拉列表并重写 blob」。blob 文件名是递增序号而非内容
    哈希（实测 1013→1043→1048→1051），故 mtime 是「本轮是否刷新」的可靠信号；
    未刷新的缓存可能缺最新条目——真实发生过（12-03 导航失败的库，blob 停在 12-01）。
    """

    def test_fresh_blob_accepted(self, one_blob):
        result = idx.run("AI", fresh_since=time.time() - 60)
        assert result.source == "idb"
        assert result.stale_cache is False
        assert result.new == 3
        assert result.cache_mtime == pytest.approx(one_blob.stat().st_mtime)

    def test_stale_blob_rejected_without_writing(self, one_blob, db, capsys):
        stamp = _age(one_blob, 3600)
        result = idx.run("AI", fresh_since=time.time() - 60, wait_seconds=0)
        assert result.source == "ax"
        assert result.stale_cache is True
        assert result.fallback_needed is True
        assert result.cache_mtime == pytest.approx(stamp)
        assert (result.new, result.skipped, result.failed) == (0, 0, 0)
        assert "未刷新" in capsys.readouterr().out
        with sqlite3.connect(db) as conn:            # 陈旧缓存一篇都不落库
            assert conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 0

    def test_mtime_within_slack_accepted(self, one_blob):
        """mtime 略早于 fresh_since（同秒写入/时钟粒度）不算陈旧。"""
        _age(one_blob, 0.0)
        result = idx.run("AI", fresh_since=time.time() + 0.5, wait_seconds=0)
        assert result.source == "idb"

    def test_polls_until_blob_refreshed(self, one_blob, db, monkeypatch):
        """先读到旧 blob → 轮询期间新 blob 落盘 → 采用新 blob。"""
        _age(one_blob, 3600)
        clock = _Clock()

        def refresh_on_poll(_seconds):
            # 第 1 次轮询：写新 blob（递增序号 1042）并删旧——模拟 IMA 删旧写新
            d = one_blob.parent
            if not (d / "1042").exists():
                _write(d, "1042", build_kb_blob(KB_AI, "AI", _arts(5, start=10), is_end=True))
                one_blob.unlink()

        monkeypatch.setattr(idx, "time", clock)
        monkeypatch.setattr(idx, "_REFRESH_POLL", 0.5)
        base_sleep = clock.sleep                 # 先存原方法：覆写后再 clock.sleep 会自我递归
        idx.time.sleep = lambda s: (base_sleep(s), refresh_on_poll(s))
        result = idx.run("AI", fresh_since=time.time() - 60, wait_seconds=5)
        assert result.source == "idb"
        assert result.stale_cache is False
        assert result.new == 5

    def test_gives_up_after_wait_budget(self, one_blob, monkeypatch):
        _age(one_blob, 3600)
        clock = _Clock()
        monkeypatch.setattr(idx, "time", clock)
        monkeypatch.setattr(idx, "_REFRESH_POLL", 0.5)
        result = idx.run("AI", fresh_since=time.time() - 60, wait_seconds=2.0)
        assert result.source == "ax" and result.stale_cache is True
        assert clock.monotonic() - 1_000_000.0 == pytest.approx(2.0)   # 恰好等满预算

    def test_half_written_blob_polled_to_completion(self, one_blob, monkeypatch):
        """首读撞上半写入 blob（解码失败）→ 轮询到完整文件再用，不误判不可用。"""
        clock = _Clock()
        good = build_kb_blob(KB_AI, "AI", _arts(4), is_end=True)
        one_blob.write_bytes(good[: len(good) // 2])
        monkeypatch.setattr(idx, "time", clock)
        monkeypatch.setattr(idx, "_REFRESH_POLL", 0.5)
        base_sleep = clock.sleep
        idx.time.sleep = lambda s: (base_sleep(s), one_blob.write_bytes(good))
        result = idx.run("AI", fresh_since=time.time() - 60, wait_seconds=5)
        assert result.source == "idb" and result.new == 4

    def test_missing_blob_polls_until_appears(self, tmp_path, db, monkeypatch):
        monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)     # 空目录
        clock = _Clock()
        monkeypatch.setattr(idx, "time", clock)
        monkeypatch.setattr(idx, "_REFRESH_POLL", 0.5)

        def land_on_second_poll(_seconds):
            if clock.t > 1_000_000.0 + 0.6:
                _write(_blob_dir(tmp_path), "1041",
                       build_kb_blob(KB_AI, "AI", _arts(2), is_end=True))
        base_sleep = clock.sleep
        idx.time.sleep = lambda s: (base_sleep(s), land_on_second_poll(s))
        result = idx.run("AI", fresh_since=time.time() - 60, wait_seconds=5)
        assert result.source == "idb" and result.new == 2

    def test_without_fresh_since_stale_blob_still_used(self, one_blob):
        """独立 CLI / 干跑：无新鲜度要求，旧缓存照用（只读报告）。"""
        _age(one_blob, 3600)
        result = idx.run("AI")
        assert result.source == "idb" and result.stale_cache is False

    def test_prints_cache_age(self, one_blob, capsys):
        _age(one_blob, 3600)
        idx.run("AI")
        assert "缓存更新于" in capsys.readouterr().out


class TestRunFreshnessDbError:
    def test_freshness_rejection_skipped_when_dry_run(self, one_blob, db):
        """陈旧 + dry_run：仍不落库；source 由调用方（dry-run 不传 fresh_since）决定。"""
        _age(one_blob, 3600)
        result = idx.run("AI", dry_run=True, fresh_since=time.time() - 60, wait_seconds=0)
        assert result.source == "ax"
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 0


# ==================== CLI ====================

class TestCli:
    def _argv(self, monkeypatch, *extra):
        import sys
        monkeypatch.setattr(sys, "argv", ["ima_idb_extractor.py", "--src", "AI", *extra])

    def test_cli_prints_result_line_last(self, tmp_path, db, monkeypatch, capsys):
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(2)))
        monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)
        self._argv(monkeypatch)
        assert idx.main() == 0
        lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
        assert lines[-1].startswith("@@RESULT@@ ")
        payload = json.loads(lines[-1][len("@@RESULT@@ "):])
        assert payload["new"] == 2 and payload["source"] == "idb"

    def test_cli_prints_human_anchors(self, tmp_path, db, monkeypatch, capsys):
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(2)))
        monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)
        self._argv(monkeypatch)
        idx.main()
        out = capsys.readouterr().out
        # 与 _parse_extractor_stats 的 grep 锚兼容（正则兜底通道）
        assert "本次新增: 2 篇" in out
        assert "本次跳过: 0 篇" in out
        assert "本次失败: 0 篇" in out

    def test_cli_source_ax_exit_zero(self, tmp_path, db, monkeypatch, capsys):
        monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)
        self._argv(monkeypatch)
        assert idx.main() == 0
        out = capsys.readouterr().out
        assert json.loads(out.strip().splitlines()[-1][len("@@RESULT@@ "):])["source"] == "ax"

    def test_cli_dry_run_flag(self, tmp_path, db, monkeypatch, capsys):
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(1)))
        monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)
        self._argv(monkeypatch, "--dry-run")
        idx.main()
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 0

    def test_cli_root_only_flag(self, tmp_path, db, monkeypatch):
        d = _blob_dir(tmp_path)
        _write(d, "1041", build_kb_blob(KB_AI, "AI", _arts(1),
                                        subfolders={"folder_1": _arts(2, start=50)}))
        monkeypatch.setattr(idx, "IDB_BLOB_ROOT", tmp_path)
        self._argv(monkeypatch, "--root-only")
        idx.main()
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 1
