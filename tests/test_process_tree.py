"""进程树终止回归：取消必须连孙进程（_3dtile.exe 的角色）一起杀掉。"""

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import process_tree

HEARTBEAT_CHILD = (
    "import sys,time\n"
    "p=sys.argv[1]\n"
    "for _ in range(150):\n"
    "    with open(p,'a') as f: f.write('x\\n')\n"
    "    time.sleep(0.2)\n"
)

PARENT = (
    "import subprocess,sys,time\n"
    "child=subprocess.Popen([sys.executable,'-c',sys.argv[2],sys.argv[1]])\n"
    "print(child.pid,flush=True)\n"
    "time.sleep(60)\n"
)


class ProcessTreeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.beat = os.path.join(self.tmp.name, "beat.txt")
        self.parent_py = os.path.join(self.tmp.name, "parent.py")
        with open(self.parent_py, "w", encoding="utf-8") as fh:
            fh.write(PARENT)

    def test_kill_terminates_grandchild(self):
        proc = process_tree.popen(
            [sys.executable, "-u", self.parent_py, self.beat, HEARTBEAT_CHILD],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            child_pid = int(proc.stdout.readline().strip())
            self.assertGreater(child_pid, 0)
            # 等孙进程开始写心跳
            deadline = time.time() + 15
            while time.time() < deadline:
                if os.path.exists(self.beat) and os.path.getsize(self.beat) > 0:
                    break
                time.sleep(0.1)
            self.assertGreater(os.path.getsize(self.beat), 0)
            size_before = os.path.getsize(self.beat)
            time.sleep(0.4)
            self.assertGreater(os.path.getsize(self.beat), size_before)  # 确实在跑

            proc.kill()  # 旧 bug：只杀父进程，孙进程继续写
            proc.wait(timeout=15)
            time.sleep(0.3)
            size_after = os.path.getsize(self.beat)
            time.sleep(1.5)
            self.assertEqual(os.path.getsize(self.beat), size_after,
                             "孙进程在 kill 后仍在运行")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
            try:
                proc.stdout.close()
            except Exception:
                pass
            proc.release()

    def test_release_after_normal_exit(self):
        proc = process_tree.popen([sys.executable, "-c", "print('ok')"],
                                  stdout=subprocess.PIPE)
        self.assertEqual(proc.wait(timeout=15), 0)
        proc.stdout.close()
        proc.release()  # 不应抛异常
        proc.release()  # 幂等

    def test_city_cancel_waits_for_cooperative_exit_and_removes_control_files(self):
        root = Path(self.tmp.name) / "controls"
        child = ("import os,sys,time; from pathlib import Path\n"
                 "token=Path(os.environ['TILES_SCENE_CANCEL_FILE'])\n"
                 "while not token.exists(): time.sleep(0.02)\n"
                 "assert token.name == 'cancel.request'; sys.exit(130)\n")
        proc = process_tree.popen([sys.executable, "-c", child], scene_cache=root)
        try:
            control, = root.iterdir()
            self.assertFalse((control / "cancel.request").exists())
            proc.request_cancel()
            self.assertTrue((control / "cancel.request").is_file())
            self.assertEqual(proc.wait(timeout=15), 130)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
            proc.release()
        self.assertEqual(list(root.iterdir()), [])

    def test_city_launch_failure_removes_control_files(self):
        root = Path(self.tmp.name) / "controls"
        with self.assertRaises(OSError):
            process_tree.popen([str(root / "not-a-python")], scene_cache=root)
        self.assertEqual(list(root.iterdir()), [])

    def test_poll_and_returncode_delegate(self):
        proc = process_tree.popen([sys.executable, "-c", "import sys; sys.exit(3)"])
        self.assertEqual(proc.wait(timeout=15), 3)
        self.assertEqual(proc.poll(), 3)
        self.assertEqual(proc.returncode, 3)
        proc.release()


if __name__ == "__main__":
    unittest.main()