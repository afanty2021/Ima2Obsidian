"""空壳剪藏守卫（empty_clip 签名）：Web Clipper 偶发内容负载丢失 → 落盘一个模板渲染后
全空的 .md（生产实测 70B：frontmatter 七字段全空、无正文）。这类文件「完整写入但内容
为空」，能通过 _file_write_settled 稳态检查，被认领改名并 mark_saved → 「DB 已保存、
vault 无正文」静默丢内容（2026-05 起生产至少 10 篇，2026-12-08 一次性清理 10 篇）。

守卫（2026-12-08 评审 I-1 收口后宽严分离）：
- 宽判据 _empty_clip_shell_hit（source 语义为空 + 剥 frontmatter 正文 <100 字）→
  只阻止认领，绝不动文件（防误删用户手写的无 source 短笔记）；
- 严判据 _empty_clip_shell_strict（模板七键齐备且值全空）→ 才允许物理处置：
  移入 vault .trash（不再 unlink），移动失败也阻止认领（M-3）；
- 终局按 empty_clip 失败 + 就地重试一次（I-3：空壳多发生在冷启动首剪）；
- reclaim_clippings 同样加宽判据检查（I-2：按标题认领的旁路）。
--verify-content 为报告式对账兜底，覆盖「文件落盘后消失」这一守卫管不到的场景。
"""
import inspect
import pathlib
import re
import sqlite3
from datetime import datetime, timedelta

import pytest

import ima_obsidian_saver as saver
from tests.clip_fixtures import LONG_TITLE, SHELL_TXT, _make_vault, _normal_txt


@pytest.fixture(autouse=True)
def _reset_shell_flag():
    saver._SHELL_CLIP_REMOVED = False
    saver._SHELL_GUARD_REPORTED.clear()  # 打印去重集合逐用例清空，各用例独立成 run
    yield
    saver._SHELL_CLIP_REMOVED = False
    saver._SHELL_GUARD_REPORTED.clear()


class TestEmptyClipShellHit:
    def test_production_shell_hits(self):
        assert saver._empty_clip_shell_hit(SHELL_TXT) is True

    def test_source_filled_short_body_not_shell(self):
        """source 有值 + 正文短：合法短文（剪藏恒带 source）不误伤"""
        txt = '---\ntitle: "短文"\nsource: "https://mp.weixin.qq.com/s/x"\n---\n很短的正文'
        assert saver._empty_clip_shell_hit(txt) is False

    def test_source_empty_long_body_not_shell(self):
        """source 空 + 正文长：不判空壳（可能只是模板缺 source 的正常剪藏）"""
        txt = '---\ntitle: "长文"\nsource:\n---\n' + "正文内容。" * 40
        assert saver._empty_clip_shell_hit(txt) is False

    def test_no_frontmatter_not_shell(self):
        assert saver._empty_clip_shell_hit("纯文本，没有 frontmatter 块。") is False

    def test_unquoted_source_url_counts_as_filled(self):
        txt = '---\ntitle: t\nsource: https://mp.weixin.qq.com/s/y\n---\n短'
        assert saver._empty_clip_shell_hit(txt) is False

    # ---- 评审 M-1 漏报边界（方向安全=退回旧行为，但空引号最值得修）----

    def test_bom_prefixed_shell_hits(self):
        """UTF-8 BOM 会让 ^--- 失配 → 旧实现漏报；先剥 BOM 再匹配"""
        assert saver._empty_clip_shell_hit("\ufeff" + SHELL_TXT) is True

    def test_empty_quoted_source_hits(self):
        """旧正则 ["\\']?\\S 把闭合引号当内容 → source: "" 被误判有值"""
        assert saver._empty_clip_shell_hit(SHELL_TXT.replace("source:\n", 'source: ""\n')) is True
        assert saver._empty_clip_shell_hit(SHELL_TXT.replace("source:\n", "source: ''\n")) is True

    def test_null_and_block_indicator_source_hit(self):
        for val in ("null", "~", ">-", "|-"):
            txt = SHELL_TXT.replace("source:\n", f"source: {val}\n")
            assert saver._empty_clip_shell_hit(txt) is True, val

    def test_crlf_shell_still_hits(self):
        assert saver._empty_clip_shell_hit(SHELL_TXT.replace("\n", "\r\n")) is True

    def test_quoted_null_string_counts_as_filled(self):
        """复查 Minor-6：引号包住的 "null" 是显式字符串不是 YAML null → 宽判据不命中"""
        txt = SHELL_TXT.replace("source:\n", 'source: "null"\n')
        assert saver._yaml_scalar_empty('"null"') is False
        assert saver._yaml_scalar_empty("'null'") is False
        assert saver._empty_clip_shell_hit(txt) is False  # source 有值 → 按正常认领


class TestShellStrict:
    """严判据（物理处置前置）：模板七键齐备且值全空才允许移 .trash（评审 I-1）"""

    def test_production_shell_strict(self):
        assert saver._empty_clip_shell_strict(SHELL_TXT) is True

    def test_user_note_shape_not_strict(self):
        """用户手写笔记形状（无 source 键 + 短正文）：宽判据命中、严判据不命中"""
        txt = "---\ntags: []\n---\n" + "记" * 40
        assert saver._empty_clip_shell_hit(txt) is True
        assert saver._empty_clip_shell_strict(txt) is False

    def test_half_shell_not_strict(self):
        """半壳（title 有值余全空）：不物理处置，只跳过认领"""
        txt = '---\ntitle: "某文章"\nsource:\nauthor:\npublished:\ncreated:\ndescription:\ntags:\n---\n'
        assert saver._empty_clip_shell_hit(txt) is True
        assert saver._empty_clip_shell_strict(txt) is False

    def test_real_clip_not_strict(self):
        assert saver._empty_clip_shell_strict(_normal_txt()) is False

    def test_quoted_null_source_not_strict(self):
        """复查 Minor-6：source: "null" 有值 → 七键不全空，不物理处置"""
        txt = SHELL_TXT.replace("source:\n", 'source: "null"\n')
        assert saver._empty_clip_shell_strict(txt) is False


class TestFindAndRenameShellGuard:
    def test_new_file_branch_removes_shell(self, tmp_path, monkeypatch):
        """唯一新文件是空壳 → 摘除、不认领、置旗标（生产 12-08 七篇的路径）"""
        _, clippings = _make_vault(tmp_path, monkeypatch)
        shell = clippings / "Untitled.md"
        shell.write_text(SHELL_TXT, encoding="utf-8")

        renamed, date = saver.find_and_rename_in_vault(
            LONG_TITLE, "260101", existing_files=set(),
            target_folder="AI", require_stable=True,
        )
        assert (renamed, date) == (False, None)
        assert not shell.exists()  # 空壳已移入 .trash，不再滞留 vault
        assert saver._SHELL_CLIP_REMOVED is True

    def test_exact_match_branch_removes_shell(self, tmp_path, monkeypatch):
        """文件名带标题（title 变量侥幸写入文件名）但内容是空壳 → 精确匹配分支同样摘除"""
        _, clippings = _make_vault(tmp_path, monkeypatch)
        shell = clippings / f"{LONG_TITLE}.md"
        shell.write_text(SHELL_TXT, encoding="utf-8")

        renamed, _ = saver.find_and_rename_in_vault(
            LONG_TITLE, "260101", existing_files=set(),
            target_folder="AI", require_stable=True,
        )
        assert renamed is False
        assert not shell.exists()
        assert saver._SHELL_CLIP_REMOVED is True

    def test_real_file_still_claimed(self, tmp_path, monkeypatch):
        """守卫不改变合法剪藏的认领：source 有值 + 正文长 → 正常改名进目标文件夹"""
        vault, clippings = _make_vault(tmp_path, monkeypatch)
        real = clippings / f"{LONG_TITLE}.md"
        real.write_text(_normal_txt(), encoding="utf-8")

        renamed, date = saver.find_and_rename_in_vault(
            LONG_TITLE, "260101", existing_files=set(),
            target_folder="AI", require_stable=True,
        )
        assert renamed is True
        assert saver._SHELL_CLIP_REMOVED is False
        moved = list((vault / "AI").glob("*.md"))
        assert len(moved) == 1 and moved[0].read_text(encoding="utf-8") == _normal_txt()
        assert date == "260101"

    def test_ambiguity_shell_removed_then_real_claimed_next_poll(self, tmp_path, monkeypatch):
        """歧义新文件中的空壳仍被摘除；下一轮轮询只剩真文件即可正常认领"""
        vault, clippings = _make_vault(tmp_path, monkeypatch)
        shell = clippings / "Untitled.md"
        shell.write_text(SHELL_TXT, encoding="utf-8")
        real = clippings / "与标题毫无交集的另一段正文片段.md"
        real.write_text(_normal_txt(), encoding="utf-8")

        renamed, _ = saver.find_and_rename_in_vault(
            LONG_TITLE, "260101", existing_files=set(),
            target_folder="AI", require_stable=True,
        )
        assert renamed is False          # 本轮仍歧义（真文件与标题失配）
        assert not shell.exists()        # 但空壳已摘除
        assert real.exists()             # 真文件不动

        renamed, _ = saver.find_and_rename_in_vault(
            LONG_TITLE, "260101", existing_files=set(),
            target_folder="AI", require_stable=True,
        )
        assert renamed is True           # 摘壳后只剩一个新文件 → 正常认领
        assert len(list((vault / "AI").glob("*.md"))) == 1


class TestShellGuardWideVsStrict:
    """宽严分离（评审 I-1）：严判据命中才物理处置（移 .trash），宽判据只挡认领
    且绝不动文件；移动失败也阻止认领（M-3）"""

    def test_strict_shell_moved_to_trash(self, tmp_path, monkeypatch):
        vault, clippings = _make_vault(tmp_path, monkeypatch)
        shell = clippings / "Untitled.md"
        shell.write_text(SHELL_TXT, encoding="utf-8")
        renamed, _ = saver.find_and_rename_in_vault(
            LONG_TITLE, "260101", existing_files=set(),
            target_folder="AI", require_stable=True,
        )
        assert renamed is False
        assert saver._SHELL_CLIP_REMOVED is True
        assert not shell.exists()
        trashed = list((vault / ".trash").glob("*.md"))
        assert len(trashed) == 1 and trashed[0].name == "Untitled.md"

    def test_user_note_blocked_but_not_touched(self, tmp_path, monkeypatch):
        """vault 里用户手写的无 source 短笔记：跳过认领，文件原样保留、旗标不置"""
        _, clippings = _make_vault(tmp_path, monkeypatch)
        note = clippings / "随手记.md"
        note.write_text("---\ntags: []\n---\n" + "记" * 40, encoding="utf-8")
        renamed, _ = saver.find_and_rename_in_vault(
            LONG_TITLE, "260101", existing_files=set(),
            target_folder="AI", require_stable=True,
        )
        assert renamed is False                    # 宽判据命中 → 本轮不认领
        assert note.exists()                       # 但文件绝不动（严判据不命中）
        assert saver._SHELL_CLIP_REMOVED is False  # 不算 empty_clip（终局走 file_not_found）

    def test_half_shell_blocked_but_not_touched(self, tmp_path, monkeypatch):
        _, clippings = _make_vault(tmp_path, monkeypatch)
        shell = clippings / "半壳.md"
        shell.write_text(
            '---\ntitle: "某文章"\nsource:\nauthor:\npublished:\ncreated:\ndescription:\ntags:\n---\n',
            encoding="utf-8")
        renamed, _ = saver.find_and_rename_in_vault(
            LONG_TITLE, "260101", existing_files=set(),
            target_folder="AI", require_stable=True,
        )
        assert renamed is False
        assert shell.exists()
        assert saver._SHELL_CLIP_REMOVED is False

    def test_trash_move_failure_blocks_claim(self, tmp_path, monkeypatch):
        """M-3：移动 .trash 失败时绝不回落成认领——置旗标按 empty_clip 失败"""
        _, clippings = _make_vault(tmp_path, monkeypatch)
        shell = clippings / "Untitled.md"
        shell.write_text(SHELL_TXT, encoding="utf-8")

        def _boom(*_a):
            raise OSError("模拟 .trash 移动失败")

        monkeypatch.setattr(pathlib.Path, "rename", _boom)
        renamed, _ = saver.find_and_rename_in_vault(
            LONG_TITLE, "260101", existing_files=set(),
            target_folder="AI", require_stable=True,
        )
        assert renamed is False
        assert shell.exists()                      # 留在原地（60s 后滑出认领窗口）
        assert saver._SHELL_CLIP_REMOVED is True   # 但必须按 empty_clip 失败待重试

    def test_ambiguity_branch_settles_before_guard(self):
        """复查 Minor-1：歧义分支守卫前也有 _file_write_settled 稳态防护（另两分支同构）"""
        src = inspect.getsource(saver.find_and_rename_in_vault)
        amb = src[src.index("len(new_files) > 1"):]
        amb = amb[:amb.index("newest = new_files")]
        assert "_file_write_settled" in amb
        assert amb.index("_file_write_settled") < amb.index("_block_if_empty_clip_shell")

    def test_ambiguity_skip_print_reported_once_per_run(self, tmp_path, monkeypatch, capsys):
        """复查 Minor-3：歧义宽判据文件逐轮轮询重跑守卫，跳过说明只打印一次（防刷屏）；
        「守卫介入 N 个」摘要同样只在首轮带出（INF-1 措辞：介入=处置或跳过）。
        行为不受影响：每轮都跳过认领。"""
        _, clippings = _make_vault(tmp_path, monkeypatch)
        note = clippings / "歧义疑似壳随手记.md"
        note.write_text("---\ntags: []\n---\n" + "记" * 40, encoding="utf-8")
        other = clippings / "与标题毫无交集的另一段正文片段丙.md"
        other.write_text(_normal_txt(), encoding="utf-8")
        for _ in range(3):  # 模拟 3 轮落盘轮询
            renamed, _ = saver.find_and_rename_in_vault(
                LONG_TITLE, "260101", existing_files=set(),
                target_folder="AI", require_stable=True,
            )
            assert renamed is False
        out = capsys.readouterr().out
        assert out.count("疑似空壳但模板七键不全") == 1
        assert out.count("守卫介入") == 1
        assert note.exists()  # 只跳认领，文件绝不动


class TestSaveOneArticleEmptyClip:
    """save_one_article 端到端：空壳 → failed + empty_clip 签名；正常 → saved 不受影响"""

    def _patch_browser_stack(self, monkeypatch, clip_writes=None):
        """clip_writes：无参回调，在 trigger_quick_clip 时机落盘文件——还原生产时序
        （剪藏产物出现在 save_one_article 的 existing_files 快照之后才算「新文件」，
        快照前就写好的文件会被当旧文件而从未进入认领）。"""
        monkeypatch.setattr(saver, "open_url", lambda *a, **k: None)
        monkeypatch.setattr(saver, "wait_page_ready", lambda *a, **k: 1.0)
        monkeypatch.setattr(saver, "read_page_snapshot", lambda *a, **k: {})
        monkeypatch.setattr(saver, "handle_verify_page", lambda *a, **k: False)
        monkeypatch.setattr(saver, "activate_browser", lambda *a, **k: None)
        monkeypatch.setattr(saver, "get_frontmost_app", lambda: "Google Chrome")

        def _trigger(*a, **k):
            if clip_writes is not None:
                clip_writes()
        monkeypatch.setattr(saver, "trigger_quick_clip", _trigger)
        monkeypatch.setattr(saver, "close_tab", lambda *a, **k: None)
        monkeypatch.setattr(saver, "_reprobe_add_button", lambda: False)
        # 压缩轮询/等待预算，测试不烧真实时间
        monkeypatch.setattr(saver, "WAIT_CLIP_SAVE", 0)
        monkeypatch.setattr(saver, "WAIT_CLIP_TOTAL", 1.5)
        monkeypatch.setattr(saver, "WAIT_CLIP_POLL", 0.1)
        monkeypatch.setattr(saver, "WAIT_PUBLISH_TIME_RETRY", 0.01)
        monkeypatch.setattr(saver, "WAIT_CLOSE_TAB", 0)

    def _article(self):
        return {"url": "https://mp.weixin.qq.com/s/xyz", "title": LONG_TITLE,
                "knowledge_base": "AI", "published_date": None}

    def test_shell_fails_with_empty_clip_signature(self, tmp_path, monkeypatch):
        _make_vault(tmp_path, monkeypatch)
        self._patch_browser_stack(monkeypatch, clip_writes=lambda: (
            (saver.CLIPPINGS_DIR / "Untitled.md").write_text(SHELL_TXT, encoding="utf-8")
        ))

        status, date = saver.save_one_article(
            self._article(), saver.BROWSERS["chrome"], mode="quick",
            target_folder="AI",
        )
        assert status == "failed" and date is None
        assert saver._LAST_FAILURE_SIGNATURE == "empty_clip"
        assert not (saver.CLIPPINGS_DIR / "Untitled.md").exists()

    def test_real_file_saves_normally(self, tmp_path, monkeypatch):
        _make_vault(tmp_path, monkeypatch)
        self._patch_browser_stack(monkeypatch, clip_writes=lambda: (
            (saver.CLIPPINGS_DIR / f"{LONG_TITLE}.md").write_text(_normal_txt(), encoding="utf-8")
        ))

        status, date = saver.save_one_article(
            self._article(), saver.BROWSERS["chrome"], mode="quick",
            target_folder="AI",
        )
        assert status == "saved"
        assert saver._LAST_FAILURE_SIGNATURE == "unknown"  # 未走失败路径
        assert len(list(((tmp_path / "Vault") / "AI").glob("*.md"))) == 1

    # ---- 评审 I-3：empty_clip 就地重试一次 ----

    def test_retry_saves_real_file(self, tmp_path, monkeypatch):
        """空壳摘除后就地重试：真文件在第二次触发时落盘 → saved，恰好触发两次"""
        _make_vault(tmp_path, monkeypatch)
        calls = {"n": 0}

        def _trigger():
            calls["n"] += 1
            if calls["n"] == 1:
                (saver.CLIPPINGS_DIR / "Untitled.md").write_text(SHELL_TXT, encoding="utf-8")
            else:
                (saver.CLIPPINGS_DIR / f"{LONG_TITLE}.md").write_text(_normal_txt(), encoding="utf-8")

        self._patch_browser_stack(monkeypatch, clip_writes=_trigger)
        status, date = saver.save_one_article(
            self._article(), saver.BROWSERS["chrome"], mode="quick",
            target_folder="AI",
        )
        assert status == "saved" and date and len(date) == 6
        assert calls["n"] == 2  # 首触发 + 就地重试，恰好一次
        assert not (saver.CLIPPINGS_DIR / "Untitled.md").exists()
        assert len(list(((tmp_path / "Vault") / "AI").glob("*.md"))) == 1

    def test_retry_exhausted_keeps_empty_clip_signature(self, tmp_path, monkeypatch):
        """重试仍未落盘 → 保持 empty_clip 签名待下轮；两次空壳都被摘走"""
        _make_vault(tmp_path, monkeypatch)
        calls = {"n": 0}

        def _trigger():
            calls["n"] += 1
            if calls["n"] == 1:
                (saver.CLIPPINGS_DIR / "Untitled.md").write_text(SHELL_TXT, encoding="utf-8")

        self._patch_browser_stack(monkeypatch, clip_writes=_trigger)
        status, date = saver.save_one_article(
            self._article(), saver.BROWSERS["chrome"], mode="quick",
            target_folder="AI",
        )
        assert status == "failed" and date is None
        assert saver._LAST_FAILURE_SIGNATURE == "empty_clip"
        assert calls["n"] == 2  # 重试恰好一次，不无限重试
        assert not (saver.CLIPPINGS_DIR / "Untitled.md").exists()

    def test_retry_popup_missing_signature(self, tmp_path, monkeypatch):
        """重试时弹窗未出现 → 归因 popup_missing（环境问题），不覆盖 empty_clip"""
        _make_vault(tmp_path, monkeypatch)
        calls = {"n": 0}

        def _receipt():
            calls["n"] += 1
            if calls["n"] == 1:
                (saver.CLIPPINGS_DIR / "Untitled.md").write_text(SHELL_TXT, encoding="utf-8")
                return True
            return False

        self._patch_browser_stack(monkeypatch)
        monkeypatch.setattr(saver, "trigger_clipper_with_receipt", _receipt)
        status, _ = saver.save_one_article(
            self._article(), saver.BROWSERS["chrome"], mode="clipper",
            target_folder="AI",
        )
        assert status == "failed"
        assert saver._LAST_FAILURE_SIGNATURE == "popup_missing"
        assert calls["n"] == 2

    def test_empty_clip_purges_verify_junk(self, tmp_path, monkeypatch):
        """M-4：empty_clip 失败路径也清本轮新增的验证页剪藏垃圾"""
        _make_vault(tmp_path, monkeypatch)

        def _trigger():
            (saver.CLIPPINGS_DIR / "Untitled.md").write_text(SHELL_TXT, encoding="utf-8")
            (saver.CLIPPINGS_DIR / "微信公众平台.md").write_text(
                '---\ntitle: "微信公众平台"\n---\n当前环境异常，完成验证后即可继续访问。',
                encoding="utf-8")

        self._patch_browser_stack(monkeypatch, clip_writes=_trigger)
        status, _ = saver.save_one_article(
            self._article(), saver.BROWSERS["chrome"], mode="quick",
            target_folder="AI",
        )
        assert status == "failed"
        assert saver._LAST_FAILURE_SIGNATURE == "empty_clip"
        assert not (saver.CLIPPINGS_DIR / "微信公众平台.md").exists()  # 垃圾被 purge

    def test_flag_reset_between_articles(self, tmp_path, monkeypatch):
        """M-2 回归：上一篇 empty_clip 的旗标不得污染下一篇的失败签名。
        （变异验证：删掉 save_one_article 入口的旗标重置，本用例失败——
        第二篇零落盘会被误签为 empty_clip。）"""
        _make_vault(tmp_path, monkeypatch)
        calls = {"n": 0}

        def _trigger():
            calls["n"] += 1
            if calls["n"] == 1:
                (saver.CLIPPINGS_DIR / "Untitled.md").write_text(SHELL_TXT, encoding="utf-8")

        self._patch_browser_stack(monkeypatch, clip_writes=_trigger)
        st, _ = saver.save_one_article(
            self._article(), saver.BROWSERS["chrome"], mode="quick",
            target_folder="AI",
        )
        assert st == "failed" and saver._LAST_FAILURE_SIGNATURE == "empty_clip"

        self._patch_browser_stack(monkeypatch, clip_writes=None)  # 第二篇零落盘
        st, _ = saver.save_one_article(
            self._article(), saver.BROWSERS["chrome"], mode="quick",
            target_folder="AI",
        )
        assert st == "failed"
        assert saver._LAST_FAILURE_SIGNATURE == "file_not_found"


class TestVerifySavedContent:
    """--verify-content 对账：缺失/空壳被报告，窗口外与正常文件不误报，DB 不被改"""

    def _setup(self, tmp_path, monkeypatch):
        vault, clippings = _make_vault(tmp_path, monkeypatch)
        db = tmp_path / "db.sqlite3"
        monkeypatch.setattr(saver, "DB_FILE", str(db))
        con = sqlite3.connect(db)
        con.execute(
            "CREATE TABLE articles (id INTEGER PRIMARY KEY, title TEXT, "
            "knowledge_base TEXT, obsidian_saved INTEGER, obsidian_saved_at TEXT)"
        )
        now = datetime.now().isoformat(timespec="seconds")
        old = (datetime.now() - timedelta(days=60)).isoformat(timespec="seconds")
        rows = [
            # id, title, kb, obsidian_saved, obsidian_saved_at
            (1, "窗口内完好文章呀", "AI", 1, now),
            (2, "窗口内文件丢失的文章", "AI", 1, now),
            (3, "窗口内疑似空壳的文章标题", "Invest", 1, now),
            (4, "窗口外丢失不参与对账的文章标题呀", "AI", 1, old),
        ]
        con.executemany("INSERT INTO articles VALUES (?,?,?,?,?)", rows)
        con.commit()
        con.close()

        kb_dir = vault / "AI"
        kb_dir.mkdir()
        (kb_dir / f"260101 窗口内完好文章呀.md").write_text(_normal_txt(), encoding="utf-8")
        (clippings / "260102 窗口内疑似空壳的文章标题.md").write_text(SHELL_TXT, encoding="utf-8")  # 属文章 3
        # 文章 2 无文件；文章 4 无文件但在窗口外
        return vault

    def test_reports_missing_and_tiny_without_db_mutation(self, tmp_path, monkeypatch, capsys):
        self._setup(tmp_path, monkeypatch)
        n = saver.verify_saved_content(days=30)
        assert n == 2
        out = capsys.readouterr().out
        assert "id=2" in out and "文件缺失" in out
        assert "id=3" in out and "疑似空壳" in out
        assert "id=1" not in out and "id=4" not in out
        assert "UPDATE articles SET obsidian_saved=0" in out  # 给出重置 SQL
        # 报告式：DB 未被修改
        con = sqlite3.connect(saver.DB_FILE)
        saved = [r[0] for r in con.execute("SELECT obsidian_saved FROM articles")]
        con.close()
        assert saved == [1, 1, 1, 1]

    def test_clean_vault_passes(self, tmp_path, monkeypatch):
        self._setup(tmp_path, monkeypatch)
        con = sqlite3.connect(saver.DB_FILE)
        con.execute("DELETE FROM articles WHERE id IN (2, 3, 4)")
        con.commit()
        con.close()
        assert saver.verify_saved_content(days=30) == 0

    def test_db_unreadable_returns_minus_one(self, tmp_path, monkeypatch):
        """M-6：DB 打不开返回 -1（≠0），main 映射退出码 2，不冒充「干净」"""
        _make_vault(tmp_path, monkeypatch)
        monkeypatch.setattr(saver, "DB_FILE", str(tmp_path / "nonexistent" / "x.db"))
        assert saver.verify_saved_content() == -1

    def test_missing_db_not_created_by_verify(self, tmp_path, monkeypatch):
        """复查 Minor-2：对账用只读连接（mode=ro），DB 缺失时报对账未能执行且
        绝不创建空库文件（旧实现裸 connect 会留下 0 字节文件）"""
        _make_vault(tmp_path, monkeypatch)
        db = tmp_path / "nope.sqlite3"
        monkeypatch.setattr(saver, "DB_FILE", str(db))
        assert saver.verify_saved_content() == -1
        assert not db.exists()

    def test_shell_size_threshold_is_named_constant(self):
        """复查 Minor-5：200B 阈值提为常量，防文档（SAVER.md §3.2）与代码漂移"""
        assert saver.VERIFY_SHELL_MAX_BYTES == 200
        assert "VERIFY_SHELL_MAX_BYTES" in inspect.getsource(saver.verify_saved_content)

    def test_empty_title_reported_not_anomaly(self, tmp_path, monkeypatch, capsys):
        """M-6：空标题文章显式报告跳过，不算异常也不静默"""
        self._setup(tmp_path, monkeypatch)
        con = sqlite3.connect(saver.DB_FILE)
        con.execute("DELETE FROM articles WHERE id IN (2, 3, 4)")  # 只留空标题样本
        con.execute("INSERT INTO articles VALUES (?,?,?,?,?)",
                    (9, "", "AI", 1, datetime.now().isoformat(timespec="seconds")))
        con.commit()
        con.close()
        assert saver.verify_saved_content(days=30) == 0
        out = capsys.readouterr().out
        assert "标题归一后为空" in out and "id=9" in out

    def test_truncated_long_title_still_matched(self, tmp_path, monkeypatch, capsys):
        """2026-12-26 实证（id=4281/4448）误报「文件缺失」的两种形态：

        落盘文件名 = f"{published_date} {sanitize_filename(title)}"，超长标题
        被 240 字节截断 → 标题 token 比文件名 token 长（正向 in 败），而文件名
        token 带日期前缀、DB 标题里没有（反向 in 也败）。文件实际都在 vault，
        报缺失会导致恢复 SQL 重置后重复保存。修复后两种形态都须命中。"""
        self._setup(tmp_path, monkeypatch)
        now = datetime.now().isoformat(timespec="seconds")
        # 形态一（id=4448）：超长正文摘录标题（纯中文 >240 字节，截断落盘）
        long_cn = "人类的整个科技文明正在十倍加速" * 12  # 270 字 ≈ 810 字节
        # 形态二（id=4281）：标题抓取失败，整条 URL 成为标题（ASCII 超长截断）
        long_url = ("https://mp.weixin.qq.com/s?chksm=c0e701ccf79088dadc"
                    "7a937bccc6e3ef3212a3d64a3c543d1f5b019118ef75f075d618"
                    "2d62e8&exptype=unsubscribed_card_recommend_article_"
                    "u2i_mainprocess&req_id=1797035715_2&req_id=179703870"
                    "9001303&scene=169&mid=2247500657&sn=914324c837810f5e")
        con = sqlite3.connect(saver.DB_FILE)
        con.execute("DELETE FROM articles WHERE id IN (2, 3)")  # 隔离既有异常样本
        con.executemany("INSERT INTO articles VALUES (?,?,?,?,?)",
                        [(5, long_cn, "Invest", 1, now),
                         (6, long_url, "AI", 1, now)])
        con.commit()
        con.close()
        kb_dir = tmp_path / "Vault" / "Invest"
        ai_dir = tmp_path / "Vault" / "AI"
        kb_dir.mkdir(parents=True, exist_ok=True)
        ai_dir.mkdir(parents=True, exist_ok=True)
        # 文件名与落盘同源：sanitize_filename 真实函数 + 日期前缀（自然被截断）
        (kb_dir / f"261222 {saver.sanitize_filename(long_cn)}.md").write_text(
            _normal_txt(), encoding="utf-8")
        (ai_dir / f"261209 {saver.sanitize_filename(long_url)}.md").write_text(
            _normal_txt(), encoding="utf-8")
        assert saver.verify_saved_content(days=30) == 0
        out = capsys.readouterr().out
        assert "id=5" not in out and "id=6" not in out
        assert "文件缺失" not in out

    def test_series_title_not_cross_matched(self, tmp_path, monkeypatch, capsys):
        """反向用例（12-26 max 评审 I-1）：0ac2820 第一版对**所有**带日期文件
        放开反向子串匹配，系列标题串篇——id 3934（「走出数学学习中的…习得性
        无助…」）被换查 id 3897 的文件 `261105 数学学习中的"习得性无助".md`
        （中间包含）。收紧为「截断 + 前缀」双条件后，本用例三种失效都必须杜绝：
        ① 系列标题不串篇（正向命中自己的文件）；② 别的文章真缺失不被短 token
        带日期文件（如 `261229 AI.md`）掩盖；③ 健康文件不被更大的近空手写笔记
        顶替成误报「正文近空」。"""
        self._setup(tmp_path, monkeypatch)
        now = datetime.now().isoformat(timespec="seconds")
        con = sqlite3.connect(saver.DB_FILE)
        con.execute("DELETE FROM articles WHERE id IN (2, 3)")  # 隔离既有异常样本
        con.executemany("INSERT INTO articles VALUES (?,?,?,?,?)", [
            # ① 系列长标题（正向应命中自己的完整文件）；vault 里有另一篇的
            #    短标题文件（剥前缀 token 是本标题 token 的**中间**子串）
            (7, "走出数学学习中的习得性无助，也取决于是否建立了稳定的关联感呀",
             "Invest", 1, now),
            # ② 文件确实缺失的普通标题；vault 里另有短 token 文件 `260101 AI.md`
            (8, "深度学习框架对比与实践", "AI", 1, now),
            # ③ 健康文件，另有更大的近空手写笔记 `260103 AI.md`
            (9, "AI 入门到精通", "AI", 1, now),
        ])
        con.commit()
        con.close()
        kb_ai = tmp_path / "Vault" / "AI"
        kb_inv = tmp_path / "Vault" / "Invest"
        kb_ai.mkdir(parents=True, exist_ok=True)
        kb_inv.mkdir(parents=True, exist_ok=True)
        # ① 自己的完整文件 + 别篇的短标题文件（串篇诱饵，比自己的大）
        (kb_inv / f"261110 {saver.sanitize_filename('走出数学学习中的习得性无助，也取决于是否建立了稳定的关联感呀')}.md"
         ).write_text(_normal_txt(), encoding="utf-8")
        decoy_big = '---\ntitle: "decoy"\nsource: "https://mp.weixin.qq.com/s/x"\n---\n' + "诱饵正文。" * 60
        (kb_inv / "261105 数学学习中的习得性无助.md").write_text(decoy_big, encoding="utf-8")
        # ② 短 token 诱饵（剥前缀 = "AI"，掩盖缺失）；③ 自己的健康文件
        (kb_ai / "260101 AI.md").write_text(decoy_big, encoding="utf-8")
        (kb_ai / "260102 AI 入门到精通.md").write_text(_normal_txt(), encoding="utf-8")
        # ③ 近空手写笔记诱饵（比自己的大；剥前缀 token 是标题 token 的前缀——
        #   恰好绕过中间包含防线，但 ③ 标题未被截断 → 前缀通道不启用）
        near_empty = '---\ntitle: "n"\n---\n' + "<div class=\"x\"></div>\n" * 300 + "零散的词 " * 5
        (kb_ai / "260103 AI.md").write_text(near_empty, encoding="utf-8")

        n = saver.verify_saved_content(days=30)
        out = capsys.readouterr().out
        # ① ② ③ 各自的期望：①不串篇不误报；②必须报缺失；③不误报近空
        assert n == 1, f"应恰好报 ② 一篇缺失，实际 {n}：\n{out}"
        assert "id=8" in out and "文件缺失" in out          # ② 真缺失必须暴露
        assert "id=7" not in out                            # ① 不串篇（串篇也不报，但不该换查诱饵）
        assert "id=9" not in out                            # ③ 不被近空笔记顶替成误报
        assert "正文近空" not in out                        # ③ 的近空诱饵不得触发
        # 重置 SQL 只该给 ②（真缺失）；①③ 不在其中
        reset_ids = re.findall(r"WHERE id IN \(([\d, ]+)\);", out)
        assert reset_ids and set(re.findall(r"\d+", reset_ids[0])) == {"8"}

    def test_exit_code_mapping(self):
        assert saver._verify_content_exit_code(0) == 0
        assert saver._verify_content_exit_code(3) == 1
        assert saver._verify_content_exit_code(-1) == 2


class TestReclaimSkipsShells:
    """评审 I-2：reclaim 按「文件名=标题」认领并标 saved，晚到空壳会绕过 saver
    守卫——reclaim 必须同样跳过空壳（留 Clippings 不回收，不计入 matched）"""

    def _setup(self, tmp_path, monkeypatch, temp_db):
        vault = tmp_path / "Vault"
        clip_dir = vault / "Clippings"
        (vault / "AI").mkdir(parents=True)
        clip_dir.mkdir()
        monkeypatch.setattr(saver, "VAULT_DIR", vault)
        monkeypatch.setattr(saver, "CLIPPINGS_DIR", clip_dir)
        import reclaim_clippings as rc
        monkeypatch.setattr(rc, "VAULT_DIR", vault)
        monkeypatch.setattr(rc, "CLIPPINGS_DIR", clip_dir)
        from ima_common import init_database
        init_database()
        con = sqlite3.connect(temp_db)
        con.executemany(
            "INSERT INTO articles (url, title, knowledge_base, status, obsidian_saved) "
            "VALUES (?,?,?,?,?)",
            [
                ("https://mp.weixin.qq.com/s?__biz=B&mid=M&idx=1&sn=SA", "测试文章甲", "AI", "success", 0),
                ("https://mp.weixin.qq.com/s?__biz=B&mid=M&idx=1&sn=SB", "测试文章乙", "AI", "success", 0),
            ])
        con.commit()
        con.close()
        # 文件名=标题（reclaim 的认领判据）：甲是空壳、乙有正文
        (clip_dir / "测试文章甲.md").write_text(SHELL_TXT, encoding="utf-8")
        (clip_dir / "测试文章乙.md").write_text("正文\n*2026年1月2日 10:00*\n", encoding="utf-8")
        return vault, clip_dir

    def test_shell_not_reclaimed_normal_still_is(self, temp_db, tmp_path, monkeypatch, capsys):
        vault, clip_dir = self._setup(tmp_path, monkeypatch, temp_db)
        import reclaim_clippings as rc
        monkeypatch.setattr("sys.argv", ["reclaim_clippings.py", "--apply"])
        rc.main()
        con = sqlite3.connect(saver.DB_FILE)
        saved = {r[0]: r[1] for r in con.execute("SELECT title, obsidian_saved FROM articles")}
        con.close()
        assert saved["测试文章甲"] == 0                   # 空壳不得被标 saved
        assert saved["测试文章乙"] == 1                   # 正常文件照常回收
        assert (clip_dir / "测试文章甲.md").exists()      # 留 Clippings 不动
        assert not (clip_dir / "测试文章乙.md").exists()
        out = capsys.readouterr().out
        assert "空壳剪藏" in out and "不回收" in out
        assert '"shell_skipped": 1' in out
