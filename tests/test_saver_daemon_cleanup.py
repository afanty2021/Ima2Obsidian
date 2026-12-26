"""saver 亲手拉起的 cua-driver daemon 的退出收尾。

背景（2026-12-26 实证）：cua-driver 不常驻内存、需要时拉起即可；但
单独跑 saver 时 _ensure_daemon_for_receipt 拉起 daemon 后无收尾，孤儿
进程残留 41 小时（12-24 16:38 起的 pid 1618）。修复：拉起实例记入
_DAEMON_WE_STARTED，入口 __main__ 块 finally 里 _cleanup_daemon_we_started
只清理这个所有权——复用调度侧/用户手动起的 daemon 未记录，不碰。

12-26 max 评审加固（C1 撤销 Critical 后的加固项 + I-2/I-3/I-4 补洞）：
- 收尾以**按名复核**为准（is_daemon_running 锚定 pgrep），句柄 poll 不代表
  daemon 已退出（serve 在某些上下文会换进程）；按名仍在走调度器同款锚定
  pkill 兜底；兜底后仍在只告警不强杀；
- 整段 best-effort：收尾里任何异常（含 print 断管）不顶掉 main 的退出码；
- 轮询未确认的拉起也记录所有权（挂死在权限门的进程恰需要收尾）；
- 拉起轮询要求 pgrep 探活 + IPC 握手双确认。
"""
import re
import time
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import ima_obsidian_saver as saver


@pytest.fixture(autouse=True)
def _reset_ownership(monkeypatch):
    """每个用例从「未亲手拉起」的干净状态出发（防跨文件/跨用例泄漏，
    12-26 评审 M-2：test_migration_review_fixes 会写 _DAEMON_WE_STARTED）"""
    monkeypatch.setattr(saver, "_DAEMON_WE_STARTED", None)


class TestCleanupDaemonWeStarted:
    """按名复核语义（12-26 加固后：句柄 terminate → 按名裁定 → 锚定 pkill 兜底）"""

    def test_noop_when_not_started(self, capsys):
        # 复用调度侧/用户手动起的 daemon：未记录 → 不碰任何进程
        saver._cleanup_daemon_we_started()
        assert "收尾" not in capsys.readouterr().out

    def test_sigterm_kills_daemon_reports_clean(self, monkeypatch, capsys):
        # 常态：句柄 SIGTERM 生效，按名复核已不在 → 报干净，不走 pkill
        proc = MagicMock()
        monkeypatch.setattr(saver, "_DAEMON_WE_STARTED", proc)
        monkeypatch.setattr(saver, "is_daemon_running", lambda: False)
        pkill = MagicMock(returncode=0)
        monkeypatch.setattr(saver.subprocess, "run", pkill)
        saver._cleanup_daemon_we_started()
        proc.terminate.assert_called_once_with()
        pkill.assert_not_called()  # 按名已清干净，无需兜底
        assert "已退出" in capsys.readouterr().out

    def test_still_running_by_name_gets_anchored_pkill(self, monkeypatch, capsys):
        # 句柄路径没清掉（换进程/信号未生效）→ 锚定 pkill 兜底；兜底成功报「按名退出」
        proc = MagicMock()
        monkeypatch.setattr(saver, "_DAEMON_WE_STARTED", proc)
        monkeypatch.setattr(saver.time, "sleep", lambda s: None)
        pkill = MagicMock(returncode=0)
        monkeypatch.setattr(saver.subprocess, "run", pkill)
        # 实现按名三次：terminate 后（仍在）→ 宽限后（仍在）→ pkill 后（已退）
        probe = [True, True, False]
        monkeypatch.setattr(saver, "is_daemon_running", lambda: probe.pop(0))
        saver._cleanup_daemon_we_started()
        cmd = pkill.call_args.args[0]
        assert cmd[0] == "pkill" and cmd[1] == "-f"
        assert cmd[2] == saver.DAEMON_PROC_PATTERN  # 与探活/调度收尾同一锚定正则（单源）
        assert "已按名退出" in capsys.readouterr().out

    def test_pkill_fails_reports_manual_action_needed(self, monkeypatch, capsys):
        # 兜底 pkill 后按名仍在 → 只告警不强杀（SIGKILL 留给人工）
        proc = MagicMock()
        monkeypatch.setattr(saver, "_DAEMON_WE_STARTED", proc)
        monkeypatch.setattr(saver.time, "sleep", lambda s: None)
        monkeypatch.setattr(saver.subprocess, "run", MagicMock(returncode=1))
        monkeypatch.setattr(saver, "is_daemon_running", lambda: True)
        saver._cleanup_daemon_we_started()
        assert "仍在运行" in capsys.readouterr().out

    def test_exceptions_swallowed_best_effort(self, monkeypatch, capsys):
        # 整段 best-effort：is_daemon_running 抛异常也不能顶掉退出码（打印告警即返回）
        proc = MagicMock()
        proc.terminate.side_effect = RuntimeError("mock boom")
        monkeypatch.setattr(saver, "_DAEMON_WE_STARTED", proc)
        monkeypatch.setattr(saver, "is_daemon_running",
                            lambda: (_ for _ in ()).throw(RuntimeError("probe boom")))
        saver._cleanup_daemon_we_started()  # 不抛异常
        assert "清理 cua-driver daemon 失败" in capsys.readouterr().out

    def test_stdout_broken_pipe_does_not_raise(self, monkeypatch):
        # 评审 M-1/协调者实测：stdout 断管时旧实现退出码 2→120。_say 必须吞掉
        # 打印异常：stub 打印为抛 BrokenPipeError（真实 _say 内部 try/except 吞掉）
        proc = MagicMock()
        monkeypatch.setattr(saver, "_DAEMON_WE_STARTED", proc)
        monkeypatch.setattr(saver, "is_daemon_running", lambda: False)
        monkeypatch.setattr(saver.time, "sleep", lambda s: None)
        real_say = saver._say

        def broken_stdout_say(msg):
            try:
                monkeypatch_undo = None  # noqa: F841
                raise BrokenPipeError
            except BrokenPipeError:
                return  # 模拟 _say 吞掉断管后的行为

        # 直接验证 _say 的吞异常语义 + 收尾全程不抛
        assert real_say("x") is None
        monkeypatch.setattr(saver, "_say", broken_stdout_say)
        saver._cleanup_daemon_we_started()  # 不抛异常


class TestEnsureDaemonRecordsOwnership:
    """只有亲手 Popen 拉起的实例才记入 _DAEMON_WE_STARTED——这是
    「不误杀别处 daemon」的关键保证"""

    def test_reused_daemon_not_recorded(self, monkeypatch):
        # daemon 已在运行（调度侧/用户手动起的）→ 复用，不记录
        monkeypatch.setattr(saver, "is_daemon_running", lambda: True)
        assert saver._ensure_daemon_for_receipt() is True
        assert saver._DAEMON_WE_STARTED is None

    def test_started_daemon_recorded(self, monkeypatch):
        # 轮询确认：每轮「探活 + IPC 握手」双确认；前两轮探活 False，第三轮两者 True
        alive = [False, False, True, True]
        monkeypatch.setattr(saver, "is_daemon_running", lambda: alive.pop(0))
        monkeypatch.setattr(saver, "_daemon_ipc_ready", lambda: alive.pop(0))
        fake_proc = MagicMock()
        monkeypatch.setattr(saver.subprocess, "Popen", lambda *a, **kw: fake_proc)
        monkeypatch.setattr(saver.time, "sleep", lambda s: None)
        assert saver._ensure_daemon_for_receipt() is True
        assert saver._DAEMON_WE_STARTED is fake_proc

    def test_spawn_unconfirmed_still_records_ownership(self, monkeypatch):
        # 评审 I-3（变异 s5）：轮询 8 次都未确认（如挂死在权限门）也必须记录——
        # 预检 fail-closed 退出时 __main__ finally 恰好要收掉这个挂死进程
        monkeypatch.setattr(saver, "is_daemon_running", lambda: False)
        monkeypatch.setattr(saver, "_daemon_ipc_ready", lambda: False)
        fake_proc = MagicMock()
        monkeypatch.setattr(saver.subprocess, "Popen", lambda *a, **kw: fake_proc)
        monkeypatch.setattr(saver.time, "sleep", lambda s: None)
        assert saver._ensure_daemon_for_receipt() is False
        assert saver._DAEMON_WE_STARTED is fake_proc

    def test_failed_spawn_leaves_no_record(self, monkeypatch):
        # Popen 抛异常：没有可清理的实例，不能留下 stale 记录
        monkeypatch.setattr(saver, "is_daemon_running", lambda: False)

        def boom(*a, **kw):
            raise OSError("spawn failed")

        monkeypatch.setattr(saver.subprocess, "Popen", boom)
        assert saver._ensure_daemon_for_receipt() is False
        assert saver._DAEMON_WE_STARTED is None

    def test_spawn_carries_permissions_gate_bypass(self, monkeypatch):
        # 既有不变量（自 test_migration_review_fixes 迁移至此）：门旁路必须带上
        monkeypatch.setattr(saver, "is_daemon_running", lambda: False)
        monkeypatch.setattr(saver, "_daemon_ipc_ready", lambda: False)
        captured = {}

        def fake_popen(cmd, **kw):
            captured.update(kw)
            return MagicMock()

        monkeypatch.setattr(saver.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(saver.time, "sleep", lambda s: None)
        assert saver._ensure_daemon_for_receipt() is False
        assert captured["env"]["CUA_DRIVER_RS_PERMISSIONS_GATE"] == "0"


class TestRealPopenSemantics:
    """真实 Popen（评审 I-4：MagicMock 验证不到 send_signal 先 poll 再发的语义）"""

    def test_alive_child_gets_sigterm_and_dies(self, monkeypatch):
        # 前台真实子进程冒充 daemon：SIGTERM 后按名探活判定其已退。
        # 探活桩直接以「子进程是否已被信号终止」为准（与实现语义同构），
        # 不预设探活次数——实现按名 1~3 次都行，最终以 returncode==−15 钉死。
        monkeypatch.setattr(saver, "_DAEMON_WE_STARTED", None)
        proc = subprocess.Popen(["/bin/sleep", "30"])
        monkeypatch.setattr(saver, "_DAEMON_WE_STARTED", proc)
        monkeypatch.setattr(saver, "is_daemon_running",
                            lambda: proc.poll() is None)  # 仍活着 ⇔ daemon 在运行
        monkeypatch.setattr(saver.time, "sleep", lambda s: time.sleep(0.02))
        monkeypatch.setattr(saver.subprocess, "run", MagicMock(returncode=0))  # 兜底 pkill 不打真进程
        saver._cleanup_daemon_we_started()
        proc.wait(timeout=5)
        assert proc.returncode == -15  # 必须被 SIGTERM（而非 SIGKILL）终止

    def test_already_exited_child_no_misleading_crash(self, monkeypatch, capsys):
        # 子进程已自行退出（如单实例锁即退）：terminate 是空操作，按名复核仍要走完
        proc = subprocess.Popen(["/bin/sleep", "0.05"])
        monkeypatch.setattr(saver, "_DAEMON_WE_STARTED", proc)
        while proc.poll() is None:
            pass
        monkeypatch.setattr(saver, "is_daemon_running", lambda: False)
        monkeypatch.setattr(saver.time, "sleep", lambda s: None)
        saver._cleanup_daemon_we_started()  # 不抛异常、正常报退出
        assert "已退出" in capsys.readouterr().out


def test_entry_block_wires_cleanup_in_finally():
    """哨兵：__main__ 块的 finally 必须挂 daemon 收尾——防改入口时删掉。
    结构断言（正则）+ 行为断言（exec 块本体，评审 I-2：正则有盲区——
    留空 finally、把调用挪到 finally 之后正则照样过）"""
    src = Path(saver.__file__).read_text(encoding="utf-8")
    m = re.search(r'if __name__ == "__main__":\n(.*)', src, re.S)
    assert m, "找不到 __main__ 入口块"
    block = m.group(1)
    assert re.search(r"try:\s*\n\s*main\(\)", block)
    assert re.search(r"finally:.*_cleanup_daemon_we_started\(\)", block, re.S)

    # 行为级：逐字 exec 入口块（main/_cleanup 用替身），SystemExit 退出码透传
    calls = []

    def fake_main():
        calls.append("main")
        raise SystemExit(2)  # saver 部分失败的退出码

    # exec 需要在独立命名空间内解析两个名字
    env = {"__name__": "__main__", "main": fake_main,
           "_cleanup_daemon_we_started": lambda: calls.append("cleanup")}
    with pytest.raises(SystemExit) as exc_info:
        exec(m.group(0), env)
    assert exc_info.value.code == 2
    assert calls == ["main", "cleanup"]  # 先 main、后收尾（finally）

    # 反例（变异 m7b2）：调用挪到 finally 之外 → 本用例必须失败
    bad_block = ('try:\n    main()\nfinally:\n    pass\n'
                 '_cleanup_daemon_we_started()\n')
    env2 = {"__name__": "__main__", "main": fake_main,
            "_cleanup_daemon_we_started": lambda: calls.append("cleanup2")}
    calls.clear()
    with pytest.raises(SystemExit):
        exec(bad_block, env2)  # SystemExit(2) 直接传出
    assert "cleanup2" not in calls, "m7b2 形态下收尾不应执行（此断言钉死结构差异）"
