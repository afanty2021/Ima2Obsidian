"""saver 亲手拉起的 cua-driver daemon 的退出收尾。

背景（2026-12-26 实证）：cua-driver 不常驻内存、需要时拉起即可；但
单独跑 saver 时 _ensure_daemon_for_receipt 拉起 daemon 后无收尾，孤儿
进程残留 41 小时（12-24 16:38 起的 pid 1618）。修复：拉起实例记入
_DAEMON_WE_STARTED，入口 __main__ 块 finally 里 _cleanup_daemon_we_started
只清理这个 pid——复用调度侧/用户手动起的 daemon 未记录，不碰。
"""
import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import ima_obsidian_saver as saver


@pytest.fixture
def no_daemon_started(monkeypatch):
    """每个用例从「未亲手拉起」的干净状态出发"""
    monkeypatch.setattr(saver, "_DAEMON_WE_STARTED", None)


class TestCleanupDaemonWeStarted:
    def test_noop_when_not_started(self, no_daemon_started, capsys):
        # 复用调度侧/用户手动起的 daemon：未记录 → 不碰任何进程
        saver._cleanup_daemon_we_started()
        assert "收尾" not in capsys.readouterr().out

    def test_terminates_started_daemon(self, no_daemon_started, monkeypatch,
                                       capsys):
        proc = MagicMock(returncode=0)  # poll() 非 None = 已退出
        monkeypatch.setattr(saver, "_DAEMON_WE_STARTED", proc)
        monkeypatch.setattr(saver.time, "sleep", lambda s: None)
        saver._cleanup_daemon_we_started()
        proc.terminate.assert_called_once_with()
        assert "已退出 saver 拉起的 cua-driver daemon" in capsys.readouterr().out

    def test_still_alive_warns_without_force_kill(self, no_daemon_started,
                                                  monkeypatch, capsys):
        proc = MagicMock()
        proc.poll.returncode = None
        proc.poll.return_value = None  # SIGTERM 后仍活着
        monkeypatch.setattr(saver, "_DAEMON_WE_STARTED", proc)
        monkeypatch.setattr(saver.time, "sleep", lambda s: None)
        saver._cleanup_daemon_we_started()
        # 只告警不强杀（与调度侧收尾同风格）
        proc.kill.assert_not_called()
        assert "仍在运行" in capsys.readouterr().out

    def test_already_gone_is_silent(self, no_daemon_started, monkeypatch,
                                    capsys):
        proc = MagicMock()
        proc.terminate.side_effect = ProcessLookupError
        monkeypatch.setattr(saver, "_DAEMON_WE_STARTED", proc)
        saver._cleanup_daemon_we_started()  # daemon 已自行退出，静默
        assert "收尾" not in capsys.readouterr().out


class TestEnsureDaemonRecordsOwnership:
    """只有亲手 Popen 拉起的实例才记入 _DAEMON_WE_STARTED——这是
    「不误杀别处 daemon」的关键保证"""

    def test_reused_daemon_not_recorded(self, monkeypatch):
        # daemon 已在运行（调度侧/用户手动起的）→ 复用，不记录
        monkeypatch.setattr(saver, "is_daemon_running", lambda: True)
        monkeypatch.setattr(saver, "_DAEMON_WE_STARTED", None)
        assert saver._ensure_daemon_for_receipt() is True
        assert saver._DAEMON_WE_STARTED is None

    def test_started_daemon_recorded(self, monkeypatch):
        # 轮询确认：首次探活 False（触发拉起），拉起后 True
        probe = [False, True]
        monkeypatch.setattr(saver, "is_daemon_running", lambda: probe.pop(0))
        fake_proc = MagicMock()
        monkeypatch.setattr(saver.subprocess, "Popen",
                            lambda *a, **kw: fake_proc)
        monkeypatch.setattr(saver.time, "sleep", lambda s: None)
        monkeypatch.setattr(saver, "_DAEMON_WE_STARTED", None)
        assert saver._ensure_daemon_for_receipt() is True
        assert saver._DAEMON_WE_STARTED is fake_proc

    def test_failed_spawn_leaves_no_record(self, monkeypatch):
        # Popen 抛异常：没有可清理的实例，不能留下 stale 记录
        monkeypatch.setattr(saver, "is_daemon_running", lambda: False)

        def boom(*a, **kw):
            raise OSError("spawn failed")

        monkeypatch.setattr(saver.subprocess, "Popen", boom)
        monkeypatch.setattr(saver, "_DAEMON_WE_STARTED", None)
        assert saver._ensure_daemon_for_receipt() is False
        assert saver._DAEMON_WE_STARTED is None


def test_entry_block_wires_cleanup_in_finally():
    """哨兵：__main__ 块的 finally 必须挂 daemon 收尾——防改入口时删掉
    （SystemExit 的退出码经 finally 透传，中途异常/中断也照常收尾）"""
    src = Path(saver.__file__).read_text(encoding="utf-8")
    m = re.search(r'if __name__ == "__main__":\n(.*)', src, re.S)
    assert m, "找不到 __main__ 入口块"
    block = m.group(1)
    assert re.search(r"try:\s*\n\s*main\(\)", block)
    assert re.search(r"finally:.*_cleanup_daemon_we_started\(\)", block, re.S)
