"""按进程树启动与终止转换子进程。

build_3dtiles.py 还会再拉起 _3dtile.exe：只 kill Python 父进程的话，转换器
仍在后台继续写输出目录，「取消」形同虚设。这里 Windows 用 Job Object
（JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE + TerminateJobObject）把整棵进程树
一起终止；POSIX 用独立进程组 + killpg。

用法与 subprocess.Popen 基本一致：
    proc = process_tree.popen(args, stdout=..., ...)
    proc.kill()      # 终止整棵树
    proc.release()   # 任务正常结束后释放 job 句柄
"""

import os
import signal
import subprocess
import tempfile
from pathlib import Path

# Windows Job Object 常量与结构（ctypes 手工声明，避免引第三方包）
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JobObjectExtendedLimitInformation = 9


def _win_structs():
    import ctypes

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class BASIC(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", ctypes.c_uint32),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.c_uint32),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", ctypes.c_uint32),
                    ("SchedulingClass", ctypes.c_uint32)]

    class EXTENDED(ctypes.Structure):
        # 真实布局：BasicLimitInformation(64) + IoCounters(48) + 4 个 SIZE_T(32) = 144
        _fields_ = [("BasicLimitInformation", BASIC),
                    ("IoCounters", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    return EXTENDED


def _win_kernel():
    import ctypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = ctypes.c_void_p
    k.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k.SetInformationJobObject.restype = ctypes.c_int
    k.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                          ctypes.c_void_p, ctypes.c_uint32]
    k.AssignProcessToJobObject.restype = ctypes.c_int
    k.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k.TerminateJobObject.restype = ctypes.c_int
    k.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k.CloseHandle.restype = ctypes.c_int
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    return k


class TreeProcess:
    """Popen 包装：kill() 终止整棵进程树，其余接口委托给原 Popen。"""

    def __init__(self, args, **kwargs):
        self._job = None
        self._kernel = None
        self._pgid = None
        if os.name == "nt":
            self.proc = subprocess.Popen(args, **kwargs)
            self._kernel = _win_kernel()
            job = self._kernel.CreateJobObjectW(None, None)
            if job:
                import ctypes

                info = _win_structs()()
                info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                ok = self._kernel.SetInformationJobObject(
                    job, JobObjectExtendedLimitInformation,
                    ctypes.byref(info), ctypes.sizeof(info))
                # Popen._handle 是 Windows 进程句柄；加入 job 后其子孙进程默认同 job
                if ok and self._kernel.AssignProcessToJobObject(job, int(self.proc._handle)):
                    self._job = job
                else:
                    self._kernel.CloseHandle(job)
        else:
            kwargs.setdefault("start_new_session", True)
            self.proc = subprocess.Popen(args, **kwargs)
            try:
                self._pgid = os.getpgid(self.proc.pid)
            except OSError:
                self._pgid = None

    @property
    def stdout(self):
        return self.proc.stdout

    @property
    def stderr(self):
        return self.proc.stderr

    @property
    def pid(self):
        return self.proc.pid

    @property
    def returncode(self):
        return self.proc.returncode

    def poll(self):
        return self.proc.poll()

    def wait(self, timeout=None):
        return self.proc.wait(timeout)

    def request_cancel(self):
        """Signal a city build to unwind; retain hard cancellation for other tools."""
        if self.poll() is not None:
            return
        token = getattr(self, "_cancel_file", None)
        if token is not None:
            token.touch(exist_ok=True)
        else:
            self.kill()

    def kill(self):
        """终止整棵进程树（含脚本再拉起的 _3dtile.exe）。"""
        if self._job is not None:
            self._kernel.TerminateJobObject(self._job, 1)
        elif self._pgid is not None:
            try:
                os.killpg(self._pgid, signal.SIGKILL)
            except OSError:
                pass
        # job 加入失败等兜底场景：至少把父进程本身杀掉
        try:
            if self.proc.poll() is None:
                self.proc.kill()
        except OSError:
            pass

    def release(self):
        """任务结束后关闭 job 句柄。KILL_ON_JOB_CLOSE 会顺带清掉残留子进程。"""
        if self._job is not None:
            self._kernel.CloseHandle(self._job)
            self._job = None
        cache = getattr(self, "_cancel_cache", None)
        if cache is not None:
            cache.cleanup()
            self._cancel_cache = None


def popen(args, *, scene_cache=None, **kwargs):
    if scene_cache is None:
        return TreeProcess(args, **kwargs)
    root = Path(scene_cache).resolve()
    root.mkdir(parents=True, exist_ok=True)
    cache = tempfile.TemporaryDirectory(prefix="scene-control-", dir=root)
    token = Path(cache.name) / "cancel.request"
    env = dict(kwargs.pop("env", None) or os.environ)
    env["TILES_SCENE_CANCEL_FILE"] = str(token)
    try:
        proc = TreeProcess(args, env=env, **kwargs)
    except BaseException:
        cache.cleanup()
        raise
    proc._cancel_cache = cache
    proc._cancel_file = token
    return proc