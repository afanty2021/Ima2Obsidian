"""cmd_w_close 发键前置闸回归测试。

背景（2026-10-18 周日定时槽全程监控定稿）：cliclick 是会话级全局键，
activate_ima 是 fire-and-forget——IMA 重启/退出窗口期焦点回落访达时
activate 常不生效，Esc+Cmd+W 盲发打进访达（当日实证 12 次，表现为
访达窗口被逐个关闭）。修复：发键前 ima_is_frontmost() 验证，不过则
再激活复查一次，仍不过跳过发键（残留标签由 close_all_article_tabs /
下轮运行兜底清理）。
"""
import subprocess
from types import SimpleNamespace

import ima_common
import ima_ax_extractor
from ima_common import ima_is_frontmost

URL = "https://mp.weixin.qq.com/s/example"


def _lsappinfo_run(bundle_id):
    """构造 lsappinfo 两段查询的 subprocess.run 替身（front → info bundleID）。"""
    def fake_run(cmd, **_kw):
        if cmd[:2] == ["lsappinfo", "front"]:
            return SimpleNamespace(stdout="ASN:0x0-0x14014:\n", returncode=0)
        return SimpleNamespace(
            stdout=f'bundleID="{bundle_id}"\n', returncode=0,
        )
    return fake_run


class TestImaIsFrontmost:
    def test_lsappinfo_ima_bundle_is_frontmost(self, monkeypatch):
        monkeypatch.setattr(ima_common.subprocess, "run", _lsappinfo_run("com.tencent.imamac"))
        cua_calls = []
        monkeypatch.setattr(ima_common, "cua_call", lambda *a, **k: cua_calls.append(1))
        assert ima_is_frontmost() is True
        assert cua_calls == []   # 通道1 已裁决，不落 cua-driver

    def test_lsappinfo_finder_bundle_not_frontmost(self, monkeypatch):
        monkeypatch.setattr(ima_common.subprocess, "run", _lsappinfo_run("com.apple.finder"))
        cua_calls = []
        monkeypatch.setattr(ima_common, "cua_call", lambda *a, **k: cua_calls.append(1))
        assert ima_is_frontmost() is False
        assert cua_calls == []   # 明确非 IMA 即终判，不走兜底

    def test_lsappinfo_failure_falls_back_to_cua_active(self, monkeypatch):
        def broken_run(cmd, **_kw):
            raise OSError("lsappinfo missing")
        monkeypatch.setattr(ima_common.subprocess, "run", broken_run)
        captured = {}

        def fake_cua(tool, params, timeout=30):
            captured["timeout"] = timeout
            return '{"apps": [{"bundle_id": "com.tencent.imamac", "active": true}]}'

        monkeypatch.setattr(ima_common, "cua_call", fake_cua)
        assert ima_is_frontmost() is True
        # 评审 M2：兜底通道超时收 5s——本查询是发键前置闸，默认 30s 会把
        # 关闭循环在守护进程最忙的脱落窗口期拖死
        assert captured["timeout"] == 5

    def test_both_channels_disagree_negatively(self, monkeypatch):
        def broken_run(cmd, **_kw):
            raise subprocess.TimeoutExpired(cmd, 5)
        monkeypatch.setattr(ima_common.subprocess, "run", broken_run)
        monkeypatch.setattr(
            ima_common, "cua_call",
            lambda *a, **k: '{"apps": [{"bundle_id": "com.tencent.imamac", "active": false}]}',
        )
        assert ima_is_frontmost() is False

    def test_all_channels_dead_fails_closed(self, monkeypatch):
        def broken_run(cmd, **_kw):
            raise OSError("boom")
        monkeypatch.setattr(ima_common.subprocess, "run", broken_run)
        monkeypatch.setattr(ima_common, "cua_call", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("daemon dead")))
        assert ima_is_frontmost() is False

    def test_lsappinfo_empty_front_falls_back_to_cua(self, monkeypatch):
        """评审 M4：lsappinfo front 输出空串 → 落通道2 cua list_apps（timeout=5）。"""
        monkeypatch.setattr(
            ima_common.subprocess, "run",
            lambda cmd, **_kw: SimpleNamespace(stdout="", returncode=0),
        )
        captured = {}

        def fake_cua(tool, params, timeout=30):
            captured["timeout"] = timeout
            return '{"apps": [{"bundle_id": "com.tencent.imamac", "active": true}]}'

        monkeypatch.setattr(ima_common, "cua_call", fake_cua)
        assert ima_is_frontmost() is True
        assert captured["timeout"] == 5

    def test_lsappinfo_unmatched_bundle_falls_back_to_cua(self, monkeypatch):
        """评审 M4：lsappinfo info 未含 bundleID 字段 → 静默落通道2。"""
        def weird_info(cmd, **_kw):
            if cmd[:2] == ["lsappinfo", "front"]:
                return SimpleNamespace(stdout="ASN:0x0-0x14014:\n", returncode=0)
            return SimpleNamespace(stdout="unexpected output\n", returncode=0)

        monkeypatch.setattr(ima_common.subprocess, "run", weird_info)
        captured = {}

        def fake_cua(tool, params, timeout=30):
            captured["timeout"] = timeout
            return '{"apps": [{"bundle_id": "com.tencent.imamac", "active": false}]}'

        monkeypatch.setattr(ima_common, "cua_call", fake_cua)
        assert ima_is_frontmost() is False
        assert captured["timeout"] == 5


class TestCmdWCloseFrontmostGuard:
    def _patch_common(self, monkeypatch, frontmost_seq, url_after_close):
        """统一桩：激活计数 / frontmost 序列 / 发键记录 / still_open 判据。"""
        activated = []
        monkeypatch.setattr(ima_ax_extractor, "activate_ima", lambda: activated.append(1))
        checks = iter(frontmost_seq)
        monkeypatch.setattr(
            ima_ax_extractor, "ima_is_frontmost",
            lambda: next(checks, frontmost_seq[-1]),
        )
        monkeypatch.setattr(ima_ax_extractor, "_CLICLICK_PATH", "/fake/cliclick")
        sent = []
        monkeypatch.setattr(
            ima_ax_extractor.subprocess, "run",
            lambda cmd, **_kw: sent.append(cmd[1:]),
        )
        monkeypatch.setattr(ima_ax_extractor, "WAIT_AFTER_CLOSE", 0)
        monkeypatch.setattr(
            ima_ax_extractor, "extract_url_ax", lambda *_a: url_after_close,
        )
        return activated, sent

    def test_frontmost_never_gained_skips_keystroke(self, monkeypatch):
        """两轮验证均不过 → 不发任何全局键，返回 False（宁可少关标签不打错 app）。"""
        activated, sent = self._patch_common(monkeypatch, [False, False], URL)
        assert ima_ax_extractor.cmd_w_close(URL) is False
        assert sent == []            # 一发都没发
        assert len(activated) == 2   # 首激活 + 复查激活

    def test_recheck_recovery_sends_after_second_activate(self, monkeypatch):
        """首查不过、复查通过 → 发键且校验关闭成功。"""
        activated, sent = self._patch_common(monkeypatch, [False, True], None)
        assert ima_ax_extractor.cmd_w_close(URL) is True
        assert sent == [["kp:esc"], ["kd:cmd", "t:w", "ku:cmd"]]
        assert len(activated) == 2

    def test_happy_path_single_check_single_send(self, monkeypatch):
        activated, sent = self._patch_common(monkeypatch, [True], None)
        assert ima_ax_extractor.cmd_w_close(URL) is True
        assert len(sent) == 2   # esc + cmd:w
        assert len(activated) == 1

    def test_retry_loop_guard_exhaustion_returns_false(self, monkeypatch):
        """首發已发但标签未关；重试轮验证不过 → 跳过发键，总发键数封顶 1 次。"""
        # 序列：首发 True；重试轮 False, False
        activated, sent = self._patch_common(monkeypatch, [True, False, False], URL)
        assert ima_ax_extractor.cmd_w_close(URL) is False
        assert len(sent) == 2   # 仅首发一次（esc + cmd:w 两条命令）
        assert len(activated) == 3   # 首发 1 + 重试轮 2（激活+复查激活）

    def test_retry_success_closes_tab(self, monkeypatch):
        """首发未关成功、重试轮验证通过并发键成功 → 返回 True。"""
        urls = iter([URL, None])   # 首发校验仍在；重试后已关
        activated = []
        monkeypatch.setattr(ima_ax_extractor, "activate_ima", lambda: activated.append(1))
        monkeypatch.setattr(ima_ax_extractor, "ima_is_frontmost", lambda: True)
        monkeypatch.setattr(ima_ax_extractor, "_CLICLICK_PATH", "/fake/cliclick")
        sent = []
        monkeypatch.setattr(
            ima_ax_extractor.subprocess, "run",
            lambda cmd, **_kw: sent.append(cmd[1:]),
        )
        monkeypatch.setattr(ima_ax_extractor, "WAIT_AFTER_CLOSE", 0)
        monkeypatch.setattr(
            ima_ax_extractor, "extract_url_ax", lambda *_a: next(urls),
        )
        assert ima_ax_extractor.cmd_w_close(URL) is True
        assert len(sent) == 4   # 两轮各一次 esc + cmd:w
