"""is_daemon_running 探活正则锚定（2026-12-26 max 评审 M3→Important）。

背景：launchd 语境探针第一轮实证——未锚定的 `pgrep -f "cua-driver serve"`
被**另一个会话**的 shell 命令行字面量假命中（pgrep -f 只排除本进程祖先，
不排除无关进程），ensure_daemon 假通过、daemon 根本没拉起，后续全部弹窗
超时熔断。修复 = 探活与收尾共用锚定正则 DAEMON_PROC_PATTERN（单源）。
"""
import subprocess

import pytest

import ima_common
from ima_common import DAEMON_PROC_PATTERN, is_daemon_running


def test_pattern_is_anchored():
    """正则必须锚定进程名开头（-f 匹配全命令行，不锚定=假命中源）"""
    assert DAEMON_PROC_PATTERN.startswith(r"^(.*/)?")
    assert "cua-driver serve" in DAEMON_PROC_PATTERN


def test_is_daemon_running_uses_shared_pattern(monkeypatch):
    """探活必须用单源锚定正则（与调度器/saver 收尾的 pkill 同款）"""
    captured = {}

    def fake_run(cmd, **kw):
        captured["cmd"] = list(cmd)
        return subprocess.CompletedProcess(cmd, 1, stdout="")  # 未命中

    monkeypatch.setattr(ima_common.subprocess, "run", fake_run)
    assert is_daemon_running() is False
    assert captured["cmd"][:2] == ["pgrep", "-f"]
    assert captured["cmd"][2] == DAEMON_PROC_PATTERN


def test_unanchored_substring_does_not_match(monkeypatch):
    """关键回归：命令行含 'cua-driver serve' 字样但进程名不是它的——锚定后不命中。

    12-26 探针实录形态：外层 shell 的完整命令行是
    `/bin/zsh -c … pgrep -f 'cua-driver serve' …`，旧未锚定 pgrep 命中它。"""
    # 用 -f 的等价验证：python -c 的命令行含字面量，但 argv[0] 是 python3，
    # 锚定正则不应命中
    probe = subprocess.run(
        ["/usr/bin/python3", "-c",
         "import re,sys; sys.exit(0 if re.search(r'%s', ' '.join(sys.argv)) else 1)"
         % DAEMON_PROC_PATTERN,
         "pgrep -f 'cua-driver serve'"],
        capture_output=True,
    )
    assert probe.returncode == 1, "含字面量的命令行不应被锚定正则命中"
