"""晚到按钮补点（_reprobe_add_button）回归。

「认知投降」篇 2026-09-29、10-01 连续两轮同方式失败：冷启动首弹 + 重页面，
clipper 弹窗在、AX 按钮晚于 WAIT_AX_BUTTONS(12s) 预算未就绪，回车兜底救不
回、晚到的按钮没人点（vault 无文件、真失败非迟到落盘）。修复 = 预算放宽到
30s + 落盘轮询失败后补点一次并重给一轮完整轮询。
"""
import inspect

import pytest

import ima_obsidian_saver as saver
from tests.clip_fixtures import LONG_TITLE, SHELL_TXT, _make_vault, _normal_txt

# 触发回执测试共用的假弹窗（形状对齐生产实测 ~364×554）
POPUP = {"window_id": 9, "pid": 7, "bounds": {"width": 364, "height": 554}}


class TestLateButtonRescue:
    def test_wait_ax_buttons_gives_cold_start_heavy_page_30s(self):
        # 12s 实测不封顶首弹慢就绪（连续两轮同篇未就绪）；就绪弹窗首探即中，
        # 预算只在按钮真缺席时消耗，放宽无热路径成本
        assert saver.WAIT_AX_BUTTONS == 30.0
        # 轮询间隔钉死：探测数类断言与止损预算算术都依赖它
        assert saver.WAIT_AX_BUTTONS_POLL == 0.5

    def test_reprobe_returns_false_without_popup(self, monkeypatch):
        monkeypatch.setattr(saver, "_LAST_CLIPPER_POPUP", None)
        called = []
        monkeypatch.setattr(saver, "_ax_press_add_button",
                            lambda p: called.append(p) or True)
        assert saver._reprobe_add_button() is False
        assert called == []  # 无在案弹窗不得乱点（quick/非 Chrome/触发失败路径）

    def test_reprobe_delegates_to_ax_press_with_recorded_popup(self, monkeypatch):
        popup = {"pid": 7, "window_id": 9}
        monkeypatch.setattr(saver, "_LAST_CLIPPER_POPUP", popup)
        monkeypatch.setattr(saver, "_ADD_BUTTON_CLICKED", False)  # 按钮未点击：补点通道须保持
        got = {}

        def fake_press(p):
            got["p"] = p
            return True

        monkeypatch.setattr(saver, "_ax_press_add_button", fake_press)
        assert saver._reprobe_add_button() is True
        assert got["p"] is popup  # 必须用在案的同一个弹窗句柄

    def test_reprobe_skips_when_add_button_already_clicked(self, monkeypatch, capsys):
        # 12-18 根因修复：按钮已 AX 点击成功 = 弹窗已消费关闭，「按钮迟到」不可能
        # 成立。守卫摘壳路径（renamed=False）必然进补点，不跳过会对已关闭 window_id
        # get_window_state exit 1（window_id_not_found）白轮询满 30s 51-53 条/次风暴
        # （12-18 逐篇实测）
        monkeypatch.setattr(saver, "_ADD_BUTTON_CLICKED", True)
        monkeypatch.setattr(saver, "_LAST_CLIPPER_POPUP", {"pid": 7, "window_id": 9})
        called = []
        monkeypatch.setattr(saver, "_ax_press_add_button",
                            lambda p: called.append(p) or True)
        assert saver._reprobe_add_button() is False
        assert called == []  # 零探测：不得对死窗发起任何调用
        assert "跳过补点" in capsys.readouterr().out  # 跳过须留痕（日志对账）

    # ---- 12-18 max 评审 I-1：旗标改行为级钉死——源码字符串断言钉不住
    # 「置位在哪个分支/是否无条件」，三个置位变异曾全量 988 存活 ----

    def _arm_trigger(self, monkeypatch, press_result):
        """让真实 trigger_clipper_with_receipt 走到弹窗出现：首查窗口基线为空，
        其后出现弹窗；UI 层全部打桩，不触达真实环境。"""
        calls = {"n": 0}

        def windows():
            calls["n"] += 1
            return [] if calls["n"] == 1 else [dict(POPUP)]

        monkeypatch.setattr(saver, "_chrome_windows", windows)
        monkeypatch.setattr(saver, "send_keystroke", lambda *a, **k: None)
        monkeypatch.setattr(saver.time, "sleep", lambda s: None)
        monkeypatch.setattr(saver, "_ax_press_add_button", lambda p: press_result)

    def test_flag_set_only_on_ax_click_success(self, monkeypatch):
        # 置位 = AX 点击成功分支（置位即弹窗已被消费关闭）
        self._arm_trigger(monkeypatch, True)
        assert saver.trigger_clipper_with_receipt() is True
        assert saver._ADD_BUTTON_CLICKED is True

    def test_enter_fallback_leaves_flag_false(self, monkeypatch, capsys):
        # 回车兜底不得置位：18 次历史「晚到按钮已补点」救回全部发生在回车兜底
        # 之后——置位会让补点跳过这条真实救回路径；补点句柄仍须在案
        self._arm_trigger(monkeypatch, False)
        assert saver.trigger_clipper_with_receipt() is True
        assert "回退回车键确认" in capsys.readouterr().out
        assert saver._ADD_BUTTON_CLICKED is False
        assert saver._LAST_CLIPPER_POPUP == POPUP

    @pytest.mark.parametrize("mode", ["clipper", "quick"])
    def test_fire_clipper_resets_flag_each_trigger(self, monkeypatch, mode):
        # 重置点 = _fire_clipper（全模式单一 choke point，空壳就地重试也走它）：
        # 连续两次触发各自重置，上一弹窗的点击状态不得跨篇复用
        monkeypatch.setattr(saver, "send_keystroke", lambda *a, **k: None)
        monkeypatch.setattr(saver, "get_frontmost_app", lambda: "Stub")
        monkeypatch.setattr(saver, "trigger_clipper_and_save", lambda mods: None)
        for _ in range(2):
            monkeypatch.setattr(saver, "_ADD_BUTTON_CLICKED", True)
            assert saver._fire_clipper("Safari", mode, ["command down", "shift down"]) is True
            assert saver._ADD_BUTTON_CLICKED is False

    def test_trigger_resets_then_records_last_popup(self):
        # 触发前重置（防陈旧句柄跨篇复用）+ 弹窗出现即在案
        src = inspect.getsource(saver.trigger_clipper_with_receipt)
        assert "_LAST_CLIPPER_POPUP = None" in src
        assert "_LAST_CLIPPER_POPUP = popup" in src
        assert src.index("_LAST_CLIPPER_POPUP = None") < \
            src.index("_LAST_CLIPPER_POPUP = popup")

    def test_save_one_article_rescues_before_declaring_failure(self):
        # 补点必须插在「未找到文件」宣告之前——晚点就等于没补
        src = inspect.getsource(saver.save_one_article)
        assert "_reprobe_add_button()" in src
        assert src.index("_reprobe_add_button()") < src.index('"file_not_found"')

    def test_rescue_reuses_full_poll_budget(self):
        # 补点后是完整一轮 WAIT_CLIP_TOTAL 轮询，不是一次性探测
        # （轮询循环已抽到 _poll_for_clip 共享：首触发/补点/空壳重试同一实现，
        # 这里同时钉住「helper 是完整轮询」与「补点分支确实走 helper」）
        poll_src = inspect.getsource(saver._poll_for_clip)
        assert "WAIT_CLIP_TOTAL" in poll_src
        assert "find_and_rename_in_vault" in poll_src
        src = inspect.getsource(saver.save_one_article)
        rescue = src[src.index("_reprobe_add_button()"):]
        assert "_poll_for_clip" in rescue


class TestSaveOneArticleFlagSkipIntegration:
    """12-18 max 评审 I-3 集成：旗标置位 + 落盘失败（空壳摘壳路径）→ 补点被
    前置跳过（零 AX 探测 + 日志留痕），空壳就地重试仍发生——跳过只砍死窗
    轮询，不砍空壳重试与回车兜底救回。"""

    def _patch_browser_stack(self, monkeypatch, press_writes):
        """clipper 模式 + Chrome 全桩：trigger_clipper_with_receipt 走真实实现，
        press_writes(n) 在第 n 次 AX 点击时机落盘文件（还原「点击消费弹窗」
        的生产时序）。"""
        monkeypatch.setattr(saver, "open_url", lambda *a, **k: None)
        monkeypatch.setattr(saver, "wait_page_ready", lambda *a, **k: 1.0)
        monkeypatch.setattr(saver, "read_page_snapshot", lambda *a, **k: {})
        monkeypatch.setattr(saver, "handle_verify_page", lambda *a, **k: False)
        monkeypatch.setattr(saver, "get_frontmost_app", lambda: "Google Chrome")
        monkeypatch.setattr(saver, "close_tab", lambda *a, **k: None)

        win_calls = {"n": 0}

        def windows():
            win_calls["n"] += 1
            return [] if win_calls["n"] == 1 else [dict(POPUP)]

        def _activate(*a, **k):
            # 生产时序 activate_browser 后紧跟 _fire_clipper（首触发与就地重试
            # 皆然）：每次触发前把窗口计数归零，下一查即「空基线」——否则第二次
            # 触发的弹窗被当旧窗口、永远找不到新弹窗
            win_calls["n"] = 0

        monkeypatch.setattr(saver, "activate_browser", _activate)
        monkeypatch.setattr(saver, "_chrome_windows", windows)
        monkeypatch.setattr(saver, "send_keystroke", lambda *a, **k: None)
        monkeypatch.setattr(saver.time, "sleep", lambda s: None)

        press = {"n": 0}

        def fake_press(popup):
            press["n"] += 1
            press_writes(press["n"])
            return True

        monkeypatch.setattr(saver, "_ax_press_add_button", fake_press)
        for name, val in (("WAIT_CLIP_SAVE", 0), ("WAIT_CLIP_TOTAL", 1.5),
                          ("WAIT_CLIP_POLL", 0.1), ("WAIT_PUBLISH_TIME_RETRY", 0.01),
                          ("WAIT_CLOSE_TAB", 0), ("WAIT_POPUP_APPEAR", 0.5),
                          ("WAIT_POPUP_POLL", 0.05)):
            monkeypatch.setattr(saver, name, val)
        return press

    def _article(self):
        return {"url": "https://mp.weixin.qq.com/s/xyz", "title": LONG_TITLE,
                "knowledge_base": "AI", "published_date": None}

    def test_flag_skip_zero_reprobe_shell_retry_intact(self, tmp_path, monkeypatch,
                                                       capsys, temp_db):
        # 首触发 AX 点击成功（旗标置位）但落的是空壳 → 守卫摘壳 → 落盘失败：
        # 补点须被跳过（历史上该路径对死窗白轮询 30s 酿成风暴），摘壳就地
        # 重试须照常触发并在第二次触发拿到真文件
        def press_writes(n):
            if n == 1:
                (saver.CLIPPINGS_DIR / "Untitled.md").write_text(SHELL_TXT, encoding="utf-8")
            else:
                (saver.CLIPPINGS_DIR / f"{LONG_TITLE}.md").write_text(_normal_txt(), encoding="utf-8")

        press = self._patch_browser_stack(monkeypatch, press_writes)
        _make_vault(tmp_path, monkeypatch)

        status, date = saver.save_one_article(
            self._article(), saver.BROWSERS["chrome"], mode="clipper",
            target_folder="AI",
        )
        out = capsys.readouterr().out
        assert status == "saved" and date and len(date) == 6
        assert press["n"] == 2  # 两次触发各一次 AX 点击：补点被跳过，零额外探测
        assert "跳过补点" in out  # 跳过须留痕（日志对账）
        assert "空壳重试认领成功" in out  # 摘壳就地重试照常发生（跳过不砍重试）
        assert not (saver.CLIPPINGS_DIR / "Untitled.md").exists()
