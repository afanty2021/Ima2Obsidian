"""锁屏预检：调度入口在锁屏/熄屏时必须早退（2026-12-06 实战回归锁）。

背景：锁屏后被拉起的 Chrome 是无头实例（进程存活、AppleScript 逻辑窗口
可读，但真实窗口 0、无 CGS 连接、无法成为前台），saver 连续 popup_missing
熔断 0 落盘且 exit 0 无声，排查耗时且差一步误判 TCC。本组测试钉死：
- 判定信号：首选 Quartz 会话字典的 CGSSessionScreenIsLocked；不可用时回落
  lsappinfo——锁屏时前台是 loginwindow。bundleID 为 NULL / 空 ASN 同判锁屏；
- 2026-12-07 的教训：最初认定的签名「bundleID 为 NULL」在真机锁屏下是错的
  （实为 com.apple.loginwindow），按它真锁屏会放行——用真机逐字抄的锁屏
  输出钉死；
- fail-open：lsappinfo 非零退出 / 缺失 / 超时 → 保守照跑，且必须以「未确认」
  上报——通道坏了不能冒充「检测通过」；Quartz 可用时 lsappinfo 失败不影响结论；
- 只吞环境异常：检测逻辑自身的编程错误照常抛出，不做静默 no-op；
- 通道顺序：先 wake_display（caffeinate -u）再检测；
- main() 集成：锁屏时在闸门处中止（不拉起 cua-driver/IMA）、不写运行状态
  文件；通道异常时放行并留痕；未锁屏时不拦截后续流程。

lsappinfo 夹具都是真机逐字抄的（只去了行尾空格）。注意 info -only <key> 对
未请求的属性一律打印占位符——应用名 [ NULL ]、bundle path=[ NULL ]、
!cgsConnection … Arch=!!none 在健康应用上同样出现；输出里唯一可作判据的
是 bundleID= 那一行。
"""
import shutil
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import ima_common
import ima_incremental_update
from ima_common import screen_lock_status, wake_display
from ima_incremental_update import main

# 未锁屏：健康的前台 Chrome（2026-12-06）
FRONT_UNLOCKED = "ASN:0x0-0xd65d65:\n"
INFO_UNLOCKED = (
    '[ NULL ]  ASN:0x0-0xd65d65: (in front)\n'
    '    bundleID="com.google.Chrome"\n'
    '    bundle path=[ NULL ]\n'
    '    executable path=[ NULL ]\n'
    ' !cgsConnection !signalled type=[ NULL ]  flavor=[ NULL ]  Version=[ NULL ]  Arch=!!none\n'
    '\n'
)
# 锁屏（2026-12-07 凌晨，Quartz 报 CGSSessionScreenIsLocked=True 时抄的）：
# 前台是 loginwindow，bundleID 那一行有值
FRONT_LOCKED = "ASN:0x0-0x2002:\n"
INFO_LOCKED = (
    '[ NULL ]  ASN:0x0-0x2002: (in front)\n'
    '    bundleID="com.apple.loginwindow"\n'
    '    bundle path=[ NULL ]\n'
    '    executable path=[ NULL ]\n'
    ' !cgsConnection !signalled type=[ NULL ]  flavor=[ NULL ]  Version=[ NULL ]  Arch=!!none\n'
    '\n'
)
# 同机一个没有 bundle 的进程（node）：bundleID 缺失时的真实打印形态
INFO_NO_BUNDLE = (
    '[ NULL ]  ASN:0x0-0xe00e00:\n'
    '    bundleID=[ NULL ]\n'
    '    bundle path=[ NULL ]\n'
    '    executable path=[ NULL ]\n'
    ' !cgsConnection !signalled type=[ NULL ]  flavor=[ NULL ]  Version=[ NULL ]  Arch=!!none\n'
    '\n'
)

LOCK_FLAG = "CGSSessionScreenIsLocked"
QUARTZ_STUB_NOTE = "Quartz 不可用（测试替身）"


# ==================== helpers ====================

# autouse 夹具会替换掉 Quartz 探针——先留住原函数，真机冒烟用例要调真的
_REAL_QUARTZ_PROBE = ima_common._quartz_screen_is_locked


@pytest.fixture(autouse=True)
def _quartz_unavailable(monkeypatch):
    """本模块默认按「Quartz 不可用」走回落路径。

    不替换的话结果会随真实的锁屏状态漂移；需要 Quartz 的用例自行覆盖。
    """
    monkeypatch.setattr(ima_common, "_quartz_screen_is_locked",
                        lambda: (None, QUARTZ_STUB_NOTE))


def _quartz(monkeypatch, locked):
    """Quartz 可用，且报 locked。"""
    monkeypatch.setattr(ima_common, "_quartz_screen_is_locked",
                        lambda: (locked, ""))


def _patch_common_subprocess(monkeypatch, fake_run):
    """只替换 ima_common 内的 subprocess 绑定，不污染全局 subprocess 模块。"""
    shim = SimpleNamespace(run=fake_run, SubprocessError=subprocess.SubprocessError)
    monkeypatch.setattr(ima_common, "subprocess", shim)


def _completed(stdout="", rc=0, stderr=""):
    return SimpleNamespace(returncode=rc, stdout=stdout, stderr=stderr)


def _fake_run(front_out="", info_out="", calls=None, raise_on=None, exc=None,
              caffeinate_rc=0, front_rc=0, info_rc=0, stderr=""):
    """按命令路由的 subprocess.run 替身。

    raise_on: 'caffeinate' | 'lsappinfo' | 'info'——命中即抛 exc（默认
    FileNotFoundError，即二进制缺失）。*_rc / stderr 模拟「命令跑了但非零
    退出」：这时不抛异常、stdout 为空，正是 returncode 必须被检查的原因。
    """
    def fake_run(cmd, capture_output=True, text=True, timeout=5, **kw):
        head = cmd[0]
        if calls is not None:
            calls.append(head)
        if raise_on == head or (raise_on == "info" and head == "lsappinfo"
                                and cmd[1] == "info"):
            raise exc or FileNotFoundError(head)
        if head == "caffeinate":
            return _completed(rc=caffeinate_rc, stderr=stderr)
        if head == "lsappinfo" and cmd[1] == "front":
            return _completed(front_out, front_rc, stderr)
        if head == "lsappinfo" and cmd[1] == "info":
            return _completed(info_out, info_rc, stderr)
        raise AssertionError(f"意外命令: {cmd}")
    return fake_run


def _lsappinfo(monkeypatch, front_out, info_out="", **kw):
    _patch_common_subprocess(monkeypatch, _fake_run(
        front_out=front_out, info_out=info_out, **kw))


# ==================== Quartz 锁屏标志 ====================

class TestQuartzLockFlag:

    def test_reads_lock_flag(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "Quartz", SimpleNamespace(
            CGSessionCopyCurrentDictionary=lambda: {LOCK_FLAG: True}))
        assert _REAL_QUARTZ_PROBE() == (True, "")

    def test_missing_key_means_unlocked(self, monkeypatch):
        """未锁屏时会话字典里没有这个键（真机采过样）"""
        monkeypatch.setitem(sys.modules, "Quartz", SimpleNamespace(
            CGSessionCopyCurrentDictionary=lambda: {"kCGSSessionUserNameKey": "x"}))
        assert _REAL_QUARTZ_PROBE() == (False, "")

    def test_empty_session_dict_means_unlocked(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "Quartz", SimpleNamespace(
            CGSessionCopyCurrentDictionary=lambda: None))
        assert _REAL_QUARTZ_PROBE() == (False, "")

    def test_missing_module_reports_unavailable(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "Quartz", None)
        locked, err = _REAL_QUARTZ_PROBE()
        assert locked is None
        assert "ModuleNotFoundError" in err

    def test_call_failure_reports_unavailable(self, monkeypatch):
        def boom():
            raise RuntimeError("boom")
        monkeypatch.setitem(sys.modules, "Quartz", SimpleNamespace(
            CGSessionCopyCurrentDictionary=boom))
        locked, err = _REAL_QUARTZ_PROBE()
        assert locked is None
        assert "RuntimeError" in err

    def test_real_probe_smoke(self):
        """真机冒烟（只有系统 python3 装了 Quartz）：真实调用成功且返回布尔。
        不断言锁屏与否——那会随实际状态变。"""
        pytest.importorskip("Quartz")
        locked, err = _REAL_QUARTZ_PROBE()
        assert isinstance(locked, bool), err


# ==================== 检测判定：Quartz 不可用的回落路径 ====================

class TestScreenLockStatusFallback:
    """Quartz 不可用（Homebrew python3、Quartz 调用失败）时只看 lsappinfo。"""

    def test_locked_when_front_is_loginwindow(self, monkeypatch):
        """真机锁屏采样：前台是 loginwindow，bundleID 有值。这是回落路径唯一
        实测过的锁屏形态——最初的签名（bundleID 为 NULL）在这里会放行。"""
        _lsappinfo(monkeypatch, FRONT_LOCKED, INFO_LOCKED)
        locked, verified, detail = screen_lock_status()
        assert (locked, verified) == (True, True)
        assert "bundleID=com.apple.loginwindow" in detail

    def test_locked_when_bundleid_is_null(self, monkeypatch):
        """bundleID=[ NULL ]（抄自一个无 bundle 的进程）：保守判锁屏"""
        _lsappinfo(monkeypatch, "ASN:0x0-0xe00e00:\n", INFO_NO_BUNDLE)
        locked, verified, detail = screen_lock_status()
        assert (locked, verified) == (True, True)
        assert "无 bundleID" in detail

    def test_locked_when_bundleid_line_absent(self, monkeypatch):
        """bundleID= 那一行整个缺失（事故当晚记录的形态）同样判锁屏"""
        _lsappinfo(monkeypatch, FRONT_LOCKED,
                   info_out='[ NULL ]  ASN:0x0-0x2002: \n    bundle path=[ NULL ] \n')
        assert screen_lock_status()[:2] == (True, True)

    def test_unlocked_real_bundleid(self, monkeypatch):
        """解锁会话：前台是真实 bundled 应用 → 未锁屏。

        夹具里的 [ NULL ] 应用名、bundle path、!cgsConnection 都是 -only 的
        占位符，不得被误读成锁屏——判据只有 bundleID= 那一行。
        """
        _lsappinfo(monkeypatch, FRONT_UNLOCKED, INFO_UNLOCKED)
        locked, verified, detail = screen_lock_status()
        assert (locked, verified) == (False, True)
        assert "bundleID=com.google.Chrome" in detail

    def test_empty_front_output_treated_locked(self, monkeypatch):
        """front rc=0 但无输出：没有前台应用，GUI 自动化不可用 → 锁屏"""
        _lsappinfo(monkeypatch, front_out="")
        locked, verified, detail = screen_lock_status()
        assert (locked, verified) == (True, True)
        assert "无输出" in detail

    def test_empty_info_output_treated_locked_with_evidence(self, monkeypatch):
        """front 给出 ASN、info 却空输出（前台在两次调用之间消失的竞态窗口）
        → 判锁屏；这种成因与真锁屏不同，取证信息必须能把它区分出来"""
        _lsappinfo(monkeypatch, "ASN:0x0-0x1:\n")
        locked, verified, detail = screen_lock_status()
        assert (locked, verified) == (True, True)
        assert "空输出" in detail

    def test_front_nonzero_exit_fails_open_unverified(self, monkeypatch):
        """front 非零退出且 stdout 为空是通道失败，不是锁屏：必须放行，
        且不得报「已确认」"""
        _lsappinfo(monkeypatch, front_out="", front_rc=3,
                   stderr="lsappinfo: could not connect\n")
        locked, verified, detail = screen_lock_status()
        assert (locked, verified) == (False, False)
        assert "退出码 3" in detail
        assert "could not connect" in detail

    def test_info_nonzero_exit_fails_open_unverified(self, monkeypatch):
        """info 非零退出同走 fail-open"""
        _lsappinfo(monkeypatch, "ASN:0x0-0x1:\n", info_rc=4)
        assert screen_lock_status()[:2] == (False, False)

    def test_lsappinfo_missing_fails_open(self, monkeypatch):
        """lsappinfo 不可用：fail-open 保守照跑（误拦代价大于误放）"""
        _lsappinfo(monkeypatch, front_out="", raise_on="lsappinfo")
        locked, verified, detail = screen_lock_status()
        assert (locked, verified) == (False, False)
        assert "FileNotFoundError" in detail
        assert QUARTZ_STUB_NOTE in detail  # Quartz 也不可用这件事一并留痕

    def test_info_query_error_fails_open(self, monkeypatch):
        """front 成功但 info 查询异常：同走 fail-open"""
        _lsappinfo(monkeypatch, "ASN:0x0-0x1:\n", raise_on="info")
        assert screen_lock_status()[:2] == (False, False)

    def test_front_timeout_fails_open(self, monkeypatch):
        """检测超时：fail-open，取证信息点明是超时"""
        _lsappinfo(monkeypatch, front_out="", raise_on="lsappinfo",
                   exc=subprocess.TimeoutExpired(cmd="lsappinfo front", timeout=5))
        locked, verified, detail = screen_lock_status()
        assert (locked, verified) == (False, False)
        assert "TimeoutExpired" in detail

    def test_wake_failure_does_not_block_detection_and_is_reported(self, monkeypatch):
        """caffeinate 缺失只影响点亮，不拦检测本身；但失败要进取证信息"""
        _lsappinfo(monkeypatch, FRONT_UNLOCKED, INFO_UNLOCKED, raise_on="caffeinate")
        locked, verified, detail = screen_lock_status()
        assert (locked, verified) == (False, True)
        assert "wake_display 失败" in detail

    def test_channel_order_wake_before_detect(self, monkeypatch):
        """通道顺序：先 wake_display 点亮（熄屏未锁场景）再查锁屏"""
        calls = []
        _lsappinfo(monkeypatch, FRONT_UNLOCKED, INFO_UNLOCKED, calls=calls)
        screen_lock_status()
        assert calls[0] == "caffeinate"
        assert calls[1:] == ["lsappinfo", "lsappinfo"]

    def test_programming_error_is_not_swallowed(self, monkeypatch):
        """环境异常以外的错误照常抛出：吞掉它，特性就成了永久静默 no-op"""
        _lsappinfo(monkeypatch, front_out="", raise_on="lsappinfo",
                   exc=RuntimeError("boom"))
        with pytest.raises(RuntimeError, match="boom"):
            screen_lock_status()


# ==================== 检测判定：Quartz 可用 ====================

class TestScreenLockStatusWithQuartz:

    def test_locked_when_both_signals_agree(self, monkeypatch):
        _quartz(monkeypatch, True)
        _lsappinfo(monkeypatch, FRONT_LOCKED, INFO_LOCKED)
        locked, verified, detail = screen_lock_status()
        assert (locked, verified) == (True, True)
        assert f"{LOCK_FLAG}=True" in detail
        assert "com.apple.loginwindow" in detail
        assert "不一致" not in detail

    def test_unlocked_when_both_signals_agree(self, monkeypatch):
        _quartz(monkeypatch, False)
        _lsappinfo(monkeypatch, FRONT_UNLOCKED, INFO_UNLOCKED)
        locked, verified, detail = screen_lock_status()
        assert (locked, verified) == (False, True)
        assert f"{LOCK_FLAG}=False" in detail

    def test_quartz_locked_wins_over_front_app(self, monkeypatch):
        """两路不一致：以 Quartz 为准并注明（会话锁屏标志比「前台是谁」直接）"""
        _quartz(monkeypatch, True)
        _lsappinfo(monkeypatch, FRONT_UNLOCKED, INFO_UNLOCKED)
        locked, verified, detail = screen_lock_status()
        assert (locked, verified) == (True, True)
        assert "不一致" in detail

    def test_quartz_unlocked_wins_over_loginwindow(self, monkeypatch):
        _quartz(monkeypatch, False)
        _lsappinfo(monkeypatch, FRONT_LOCKED, INFO_LOCKED)
        locked, verified, detail = screen_lock_status()
        assert (locked, verified) == (False, True)
        assert "不一致" in detail

    @pytest.mark.parametrize("quartz_locked", [True, False])
    def test_quartz_decides_when_lsappinfo_fails(self, monkeypatch, quartz_locked):
        """lsappinfo 通道坏了不影响 Quartz 的结论，但失败原因照常留痕"""
        _quartz(monkeypatch, quartz_locked)
        _lsappinfo(monkeypatch, front_out="", front_rc=3)
        locked, verified, detail = screen_lock_status()
        assert (locked, verified) == (quartz_locked, True)
        assert "lsappinfo 通道异常" in detail
        assert "退出码 3" in detail


class TestWakeDisplay:

    def test_ok(self, monkeypatch):
        _patch_common_subprocess(monkeypatch, _fake_run())
        assert wake_display() is True

    def test_nonzero_exit_returns_false(self, monkeypatch):
        """返回值反映退出状态，不是「没抛异常就算成功」"""
        _patch_common_subprocess(monkeypatch, _fake_run(caffeinate_rc=1))
        assert wake_display() is False

    def test_missing_binary_returns_false(self, monkeypatch):
        _patch_common_subprocess(monkeypatch, _fake_run(raise_on="caffeinate"))
        assert wake_display() is False

    def test_timeout_returns_false(self, monkeypatch):
        _patch_common_subprocess(monkeypatch, _fake_run(
            raise_on="caffeinate",
            exc=subprocess.TimeoutExpired(cmd="caffeinate -u", timeout=10)))
        assert wake_display() is False


# ==================== 真实 subprocess 路径 ====================

LSAPPINFO_LOCKED = r"""if [ "$1" = front ]; then
  printf 'ASN:0x0-0x2002:\n'
  exit 0
fi
printf '%s\n' '[ NULL ]  ASN:0x0-0x2002: (in front)' '    bundleID="com.apple.loginwindow"' '    bundle path=[ NULL ]'
exit 0
"""
LSAPPINFO_FRONT_FAILS = """echo 'lsappinfo: could not connect' >&2
exit 3
"""


class TestRealSubprocessPath:
    """用假二进制走真实 subprocess 路径。

    上面的用例把 subprocess.run 换成了替身；退出码、stderr、文本解码这些
    真实机制只有这里覆盖。PATH 整个替换成只含假脚本的目录——被测代码里
    没有绝对路径，真实 caffeinate / lsappinfo 在这里够不着。
    """

    @pytest.fixture(autouse=True)
    def fake_tools_on_path(self, tmp_path, monkeypatch):
        self.bin_dir = tmp_path / "bin"
        self.bin_dir.mkdir()
        monkeypatch.setenv("PATH", str(self.bin_dir))
        self.write("caffeinate", "exit 0")

    def write(self, name, body):
        path = self.bin_dir / name
        path.write_text(f"#!/bin/sh\n{body}", encoding="utf-8")
        path.chmod(0o755)

    def assert_fakes_resolve(self):
        """调用被测代码前的保险：两个工具都必须解析到假脚本"""
        for tool in ("caffeinate", "lsappinfo"):
            resolved = shutil.which(tool)
            assert resolved is not None and resolved.startswith(str(self.bin_dir)), resolved

    def test_locked_signature_through_real_subprocess(self):
        self.write("lsappinfo", LSAPPINFO_LOCKED)
        self.assert_fakes_resolve()
        locked, verified, detail = screen_lock_status()
        assert (locked, verified) == (True, True)
        assert "bundleID=com.apple.loginwindow" in detail

    def test_front_nonzero_exit_reports_code_and_stderr(self):
        self.write("lsappinfo", LSAPPINFO_FRONT_FAILS)
        self.assert_fakes_resolve()
        locked, verified, detail = screen_lock_status()
        assert (locked, verified) == (False, False)
        assert "退出码 3" in detail
        assert "could not connect" in detail

    def test_wake_display_obeys_exit_status(self):
        self.write("lsappinfo", LSAPPINFO_LOCKED)
        self.assert_fakes_resolve()
        assert wake_display() is True
        self.write("caffeinate", "exit 1")
        assert wake_display() is False


# ==================== main() 集成 ====================

# 取证信息里的可识别片段：断言它进了日志，证明中止时留下了原始证据
LOCK_EVIDENCE = f"{LOCK_FLAG}=True"


def _setup_main_locked(monkeypatch, tmp_path, argv=None):
    """锁屏场景：隔离文件，检测报锁屏，全部 IMA 副作用放哨兵（闸门失效即快速失败）。"""
    if argv is None:
        argv = ["ima_incremental_update.py", "--kb", "AI"]
    monkeypatch.setattr("sys.argv", argv)
    monkeypatch.setattr("ima_incremental_update.LOG_FILE", tmp_path / "l.log")
    monkeypatch.setattr("ima_incremental_update.LOCK_FILE", tmp_path / "l.lock")
    monkeypatch.setattr(
        "ima_incremental_update.screen_lock_status",
        lambda: (True, True, f"Quartz {LOCK_EVIDENCE}；前台 ASN ASN:0x0-0x2002: "
                             "bundleID=com.apple.loginwindow"))
    sentinel = AssertionError("锁屏闸门失效：main 进入 IMA 自动化路径")
    monkeypatch.setattr("ima_incremental_update.ensure_daemon",
                        lambda: (_ for _ in ()).throw(sentinel))
    monkeypatch.setattr("ima_incremental_update.activate_ima",
                        lambda *a, **kw: (_ for _ in ()).throw(sentinel))
    monkeypatch.setattr("ima_incremental_update.update_knowledge_base",
                        lambda *a, **kw: (_ for _ in ()).throw(sentinel))


def _setup_main_proceeds(monkeypatch, tmp_path, temp_db, lock_status, argv=None):
    """放行场景（未锁屏 / 通道异常）：main() 会越过闸门。

    temp_db 必须请求——main() 在闸门之后会真跑 init_database 与
    verify_urls_canonical，不隔离就会开到仓库根的生产库（2026-12-06 评审 I-1）。
    保活进程与 IMA 副作用全部打桩，在 activate_ima 处放哨兵证明 main 走到了这里。
    """
    if argv is None:
        argv = ["ima_incremental_update.py", "--kb", "AI"]
    monkeypatch.setattr("sys.argv", argv)
    monkeypatch.setattr("ima_incremental_update.LOG_FILE", tmp_path / "l.log")
    monkeypatch.setattr("ima_incremental_update.LOCK_FILE", tmp_path / "l.lock")
    monkeypatch.setattr("ima_incremental_update.screen_lock_status",
                        lambda: lock_status)
    monkeypatch.setattr("ima_incremental_update.ensure_daemon", lambda: True)
    monkeypatch.setattr("ima_incremental_update.save_snapshot_and_report_drift",
                        lambda *a, **kw: ([], {}))
    # caffeinate -d 保活进程：测试内不得真拉起（shim 需带 DEVNULL 常量）。
    # 只给这两个属性是刻意的：闸门与哨兵之间若新增别的 subprocess 用途，会以
    # AttributeError 响亮失败，而不是悄悄拉起真实进程。
    fake_proc = MagicMock()
    monkeypatch.setattr(
        "ima_incremental_update.subprocess",
        SimpleNamespace(Popen=lambda *a, **kw: fake_proc,
                        DEVNULL=subprocess.DEVNULL))
    sentinel = AssertionError("到达 IMA 激活 = 闸门已放行（预期）")
    monkeypatch.setattr("ima_incremental_update.activate_ima",
                        lambda *a, **kw: (_ for _ in ()).throw(sentinel))


class TestMainLockGate:

    def test_locked_main_aborts_before_daemon(self, monkeypatch, tmp_path):
        """锁屏：main 在闸门处 return——不拉起 cua-driver/IMA，日志带「疑似锁屏」与取证信息"""
        _setup_main_locked(monkeypatch, tmp_path)
        assert main() is None  # 正常 return（退出 0），非 SystemExit

        log_text = (tmp_path / "l.log").read_text(encoding="utf-8")
        assert "疑似锁屏" in log_text
        assert "本轮中止" in log_text
        assert LOCK_EVIDENCE in log_text
        assert "✅ 锁屏预检通过" not in log_text

    @pytest.mark.parametrize("argv", [
        ["ima_incremental_update.py", "--kb", "AI"],
        ["ima_incremental_update.py", "--dry-run"],
    ], ids=["real-run", "dry-run"])
    def test_locked_abort_leaves_no_run_state(self, monkeypatch, tmp_path, argv):
        """锁屏中止不写运行状态文件：写了且算全成功，17:10 兜底槽就不会补跑"""
        _setup_main_locked(monkeypatch, tmp_path, argv=argv)
        assert main() is None
        assert not ima_incremental_update.RUN_STATE_FILE.exists()

    def test_locked_dry_run_same_gate(self, monkeypatch, tmp_path):
        """dry-run 会激活/拉起 IMA，锁屏闸门同样生效"""
        _setup_main_locked(monkeypatch, tmp_path,
                           argv=["ima_incremental_update.py", "--dry-run"])
        assert main() is None
        log_text = (tmp_path / "l.log").read_text(encoding="utf-8")
        assert "疑似锁屏" in log_text

    def test_channel_anomaly_fails_open_but_is_logged(self, monkeypatch, tmp_path, temp_db):
        """检测通道异常：照跑，但日志打「锁屏预检通道异常」并带原因，
        绝不能打「✅ 锁屏预检通过」"""
        _setup_main_proceeds(
            monkeypatch, tmp_path, temp_db,
            (False, False, "lsappinfo front 退出码 1: could not connect"))
        with pytest.raises(AssertionError, match="闸门已放行"):
            main()
        log_text = (tmp_path / "l.log").read_text(encoding="utf-8")
        assert "锁屏预检通道异常" in log_text
        assert "退出码 1" in log_text
        assert "✅ 锁屏预检通过" not in log_text

    def test_unlocked_main_proceeds_past_gate(self, monkeypatch, tmp_path, temp_db):
        """未锁屏：闸门放行，main 走到 IMA 激活（哨兵证明不被拦截）。

        同时钉死 I-1：闸门之后的建库自检必须落在临时库上，不得碰生产库。
        """
        _setup_main_proceeds(
            monkeypatch, tmp_path, temp_db,
            (False, True, f"Quartz {LOCK_FLAG}=False；前台 ASN ASN:0x0-0xd65d65: bundleID=x"))
        db_seen = []
        real_init = ima_common.init_database
        monkeypatch.setattr(ima_common, "init_database",
                            lambda: (db_seen.append(ima_common.DB_FILE), real_init()))

        with pytest.raises(AssertionError, match="闸门已放行"):
            main()
        log_text = (tmp_path / "l.log").read_text(encoding="utf-8")
        assert "✅ 锁屏预检通过" in log_text
        assert db_seen == [temp_db]
