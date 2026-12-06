"""锁屏预检：调度入口在锁屏/熄屏时必须早退（2026-12-06 实战回归锁）。

背景：锁屏后被拉起的 Chrome 是无头实例（进程存活、AppleScript 逻辑窗口
可读，但真实窗口 0、无 CGS 连接、无法成为前台），saver 连续 popup_missing
熔断 0 落盘且 exit 0 无声，排查耗时且差一步误判 TCC。本组测试钉死：
- 检测签名：前台 ASN 存在但 bundleID 解析不到 = 锁屏；空 ASN 同判锁屏；
- fail-open：lsappinfo/caffeinate 不可用或异常 → 保守照跑（False），
  检测工具缺失不得拦掉可跑的轮次；
- 通道顺序：先 wake_display（caffeinate -u）再检测；
- main() 集成：锁屏时在闸门处中止（不拉起 cua-driver/IMA）、不写运行
  状态文件；未锁屏时不拦截后续流程。
"""
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import ima_common
import ima_incremental_update
from ima_common import is_screen_locked, wake_display
from ima_incremental_update import main


# ==================== helpers ====================

def _patch_common_subprocess(monkeypatch, fake_run):
    """只替换 ima_common 内的 subprocess 绑定，不污染全局 subprocess 模块。"""
    shim = SimpleNamespace(run=fake_run, SubprocessError=subprocess.SubprocessError)
    monkeypatch.setattr(ima_common, "subprocess", shim)


def _fake_run(front_out="", info_out="", calls=None, raise_on=None):
    """按命令路由的 subprocess.run 替身。raise_on: 'caffeinate'|'lsappinfo'|'info'"""
    def fake_run(cmd, capture_output=True, text=True, timeout=5, **kw):
        head = cmd[0]
        if calls is not None:
            calls.append(head)
        if raise_on == head or (raise_on == "info" and head == "lsappinfo"
                                and cmd[1] == "info"):
            raise FileNotFoundError(head)
        if head == "caffeinate":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if head == "lsappinfo" and cmd[1] == "front":
            return SimpleNamespace(returncode=0, stdout=front_out, stderr="")
        if head == "lsappinfo" and cmd[1] == "info":
            return SimpleNamespace(returncode=0, stdout=info_out, stderr="")
        raise AssertionError(f"意外命令: {cmd}")
    return fake_run


# ==================== 检测签名 ====================

class TestIsScreenLockedSignature:

    def test_locked_null_bundleid(self, monkeypatch):
        """锁屏签名：前台 ASN 存在但 bundleID 为 [ NULL ] → True"""
        _patch_common_subprocess(monkeypatch, _fake_run(
            front_out="ASN:0x0-0x2002:\n",
            info_out='[ NULL ]  ASN:0x0-0x2002: \n    bundle path=[ NULL ] \n',
        ))
        assert is_screen_locked() is True

    def test_unlocked_real_bundleid(self, monkeypatch):
        """解锁会话：前台永远是真实 bundled 应用（Finder 兜底）→ False"""
        _patch_common_subprocess(monkeypatch, _fake_run(
            front_out="ASN:0x0-0x1234:\n",
            info_out='    bundleID="com.apple.finder"\n',
        ))
        assert is_screen_locked() is False

    def test_empty_front_asn_treated_locked(self, monkeypatch):
        """前台 ASN 为空：窗口服务器给不出真实前台，GUI 自动化必然不可用 → True"""
        _patch_common_subprocess(monkeypatch, _fake_run(front_out=""))
        assert is_screen_locked() is True

    def test_lsappinfo_missing_fails_open(self, monkeypatch):
        """lsappinfo 不可用：fail-open 保守照跑 → False（误拦代价大于误放）"""
        _patch_common_subprocess(monkeypatch, _fake_run(raise_on="lsappinfo"))
        assert is_screen_locked() is False

    def test_info_query_error_fails_open(self, monkeypatch):
        """front 成功但 info 查询异常：同走 fail-open → False"""
        _patch_common_subprocess(monkeypatch, _fake_run(
            front_out="ASN:0x0-0x1:\n", raise_on="info"))
        assert is_screen_locked() is False

    def test_wake_failure_does_not_block_detection(self, monkeypatch):
        """caffeinate 缺失只影响点亮，不拦检测本身（fail-open 叠加 fail-open）"""
        _patch_common_subprocess(monkeypatch, _fake_run(
            front_out="ASN:0x0-0x1234:\n",
            info_out='    bundleID="com.apple.finder"\n',
            raise_on="caffeinate",
        ))
        assert is_screen_locked() is False

    def test_channel_order_wake_before_detect(self, monkeypatch):
        """通道顺序：先 wake_display 点亮（熄屏未锁场景）再查锁屏签名"""
        calls = []
        _patch_common_subprocess(monkeypatch, _fake_run(
            front_out="ASN:0x0-0x1234:\n",
            info_out='    bundleID="com.apple.finder"\n',
            calls=calls,
        ))
        is_screen_locked()
        assert calls[0] == "caffeinate"
        assert calls[1:] == ["lsappinfo", "lsappinfo"]


class TestWakeDisplay:

    def test_ok(self, monkeypatch):
        _patch_common_subprocess(monkeypatch, _fake_run())
        assert wake_display() is True

    def test_missing_binary_returns_false(self, monkeypatch):
        _patch_common_subprocess(monkeypatch, _fake_run(raise_on="caffeinate"))
        assert wake_display() is False


# ==================== main() 集成 ====================

def _setup_main_common(monkeypatch, tmp_path, locked,
                       argv=None):
    """公共 mock：隔离文件 + 全部 IMA 副作用 sentinel（闸门失效即快速失败）。"""
    if argv is None:
        argv = ["ima_incremental_update.py", "--kb", "AI"]
    monkeypatch.setattr("sys.argv", argv)
    monkeypatch.setattr("ima_incremental_update.LOG_FILE", tmp_path / "l.log")
    monkeypatch.setattr("ima_incremental_update.LOCK_FILE", tmp_path / "l.lock")
    monkeypatch.setattr("ima_incremental_update.is_screen_locked",
                        lambda: locked)
    sentinel = AssertionError("锁屏闸门失效：main 进入 IMA 自动化路径")
    monkeypatch.setattr("ima_incremental_update.ensure_daemon",
                        lambda: (_ for _ in ()).throw(sentinel))
    monkeypatch.setattr("ima_incremental_update.activate_ima",
                        lambda *a, **kw: (_ for _ in ()).throw(sentinel))
    monkeypatch.setattr("ima_incremental_update.update_knowledge_base",
                        lambda *a, **kw: (_ for _ in ()).throw(sentinel))
    return sentinel


class TestMainLockGate:

    def test_locked_main_aborts_before_daemon(self, monkeypatch, tmp_path):
        """锁屏：main 在闸门处 return——不拉起 cua-driver/IMA，日志打「疑似锁屏」"""
        _setup_main_common(monkeypatch, tmp_path, locked=True)
        assert main() is None  # 正常 return（退出 0），非 SystemExit

        log_text = (tmp_path / "l.log").read_text(encoding="utf-8")
        assert "疑似锁屏" in log_text
        assert "本轮中止" in log_text

    def test_locked_dry_run_same_gate(self, monkeypatch, tmp_path):
        """dry-run 会激活/拉起 IMA，锁屏闸门同样生效"""
        _setup_main_common(monkeypatch, tmp_path, locked=True,
                           argv=["ima_incremental_update.py", "--dry-run"])
        assert main() is None
        log_text = (tmp_path / "l.log").read_text(encoding="utf-8")
        assert "疑似锁屏" in log_text

    def test_unlocked_main_proceeds_past_gate(self, monkeypatch, tmp_path):
        """未锁屏：闸门放行，main 走到 update_knowledge_base（sentinel 证明不被拦截）"""
        sentinel = AssertionError("到达 KB 循环 = 闸门已放行（预期）")
        monkeypatch.setattr("ima_incremental_update.LOG_FILE", tmp_path / "l.log")
        monkeypatch.setattr("ima_incremental_update.LOCK_FILE", tmp_path / "l.lock")
        monkeypatch.setattr("ima_incremental_update.is_screen_locked",
                            lambda: False)
        monkeypatch.setattr("sys.argv",
                            ["ima_incremental_update.py", "--kb", "AI"])
        monkeypatch.setattr("ima_incremental_update.ensure_daemon", lambda: True)
        monkeypatch.setattr("ima_incremental_update.save_snapshot_and_report_drift",
                            lambda *a, **kw: ([], {}))
        # caffeinate -d 保活进程：测试内不得真拉起（shim 需带 DEVNULL 常量）
        fake_proc = MagicMock()
        monkeypatch.setattr(
            "ima_incremental_update.subprocess",
            SimpleNamespace(Popen=lambda *a, **kw: fake_proc,
                            DEVNULL=subprocess.DEVNULL))
        monkeypatch.setattr("ima_incremental_update.activate_ima",
                            lambda *a, **kw: (_ for _ in ()).throw(sentinel))

        with pytest.raises(AssertionError, match="闸门已放行"):
            main()
        log_text = (tmp_path / "l.log").read_text(encoding="utf-8")
        assert "✅ 锁屏预检通过" in log_text
