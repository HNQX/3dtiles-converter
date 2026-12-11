"""GUI 回归：桌面布局/联动/启动失败恢复/任务快照，Web 启动失败回滚与端到端。"""

import os
import sys
import tempfile
import time
import unittest
from unittest import mock

import task_spec

try:
    import shapefile
except ImportError as exc:
    raise unittest.SkipTest(f"缺少 GIS 依赖（请用 .temp/venv 运行）：{exc}")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def make_shp(path):
    w = shapefile.Writer(os.path.splitext(path)[0], shapeType=shapefile.POLYGONZ)
    w.field("Height", "N", 18, 8)
    pts = [(112.5, 37.8), (112.501, 37.8), (112.501, 37.801), (112.5, 37.801)]
    w.polyz([[(x, y, 0.0) for x, y in pts + [pts[0]]]])
    w.record(10.0)
    w.close()


class DesktopGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import tkinter as tk

            cls.root = tk.Tk()
            cls.root.withdraw()
        except Exception as exc:
            raise unittest.SkipTest(f"tkinter 不可用：{exc}")
        import build_3dtiles_gui as gui

        cls.gui = gui
        cls.app = gui.App(cls.root)
        cls.tmp = tempfile.TemporaryDirectory()
        cls.shp = os.path.join(cls.tmp.name, "bldg.shp")
        make_shp(cls.shp)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()
        cls.root.destroy()

    def setUp(self):
        self.app.var_mode.set("shp")
        self.app.vars["engine"].set(self.gui.ENGINES[0][0])
        self.app.vars["out_format"].set(self.gui.FORMATS[0][0])
        self.app._apply_mode()
        self.app.root.update()

    def test_visible_km_and_tool_args_no_overlap(self):
        a = self.app.widgets["visible_km"].grid_info()
        b = self.app.widgets["tool_args"].grid_info()
        # 旧 bug：两者都在 row=7,column=1，控件重叠
        self.assertNotEqual((a["row"], a["column"]), (b["row"], b["column"]))

    def test_osgb_mode_resets_native_engine(self):
        self.app.vars["engine"].set(self.gui.ENGINES[2][0])  # native
        self.app.var_mode.set("osgb")
        self.app._apply_mode()
        # 旧 bug：隐藏引擎残留 native，OSGB 启动直接报错
        self.assertEqual(self.app.vars["engine"].get(), self.gui.ENGINES[0][0])

    def test_mode_switch_syncs_tool_args_default(self):
        self.app.var_mode.set("osgb")
        self.app._apply_mode()
        self.assertEqual(self.app.vars["tool_args"].get(), task_spec.TOOL_ARGS["osgb"])
        self.app.var_mode.set("shp")
        self.app._apply_mode()
        self.assertEqual(self.app.vars["tool_args"].get(), task_spec.TOOL_ARGS["shp"])

    def test_native_locks_tool_only_params(self):
        self.app.vars["engine"].set(self.gui.ENGINES[2][0])
        self.app._sync_engine_state()
        self.assertEqual(str(self.app.widgets["tool_args"].cget("state")), "disabled")
        self.assertEqual(str(self.app.widgets["margin"].cget("state")), "disabled")
        self.assertEqual(str(self.app.chk_draco.cget("state")), "disabled")
        self.assertEqual(str(self.app.chk_convert.cget("state")), "disabled")
        self.assertEqual(str(self.app.widgets["tile_size"].cget("state")), "normal")
        self.app.vars["engine"].set(self.gui.ENGINES[0][0])
        self.app._sync_engine_state()
        self.assertEqual(str(self.app.widgets["tool_args"].cget("state")), "normal")

    def test_native_unchecks_no_convert(self):
        self.app.var_no_convert.set(True)
        self.app.vars["engine"].set(self.gui.ENGINES[2][0])
        self.app._sync_engine_state()
        self.assertFalse(self.app.var_no_convert.get())

    def test_glb_with_auto_keeps_auto(self):
        self.app.vars["engine"].set(self.gui.ENGINES[0][0])  # auto
        self.app.vars["out_format"].set(self.gui.FORMATS[1][0])  # glb
        self.app._sync_format()
        # auto+glb 现在合法（解析为 native），不应被强行改回
        self.assertEqual(self.app.vars["out_format"].get(), self.gui.FORMATS[1][0])

    def test_glb_with_tool_switches_native(self):
        self.app.vars["engine"].set(self.gui.ENGINES[1][0])  # tool
        self.app.vars["out_format"].set(self.gui.FORMATS[1][0])
        self.app._on_format()
        self.assertEqual(self.app.vars["engine"].get(), self.gui.ENGINES[2][0])

    def test_start_failure_recovers_state(self):
        self.app.vars["shp"].set(self.shp)
        self.app.vars["out"].set(os.path.join(self.tmp.name, "out"))
        self.app.vars["engine"].set(self.gui.ENGINES[2][0])  # native，无需转换器
        with mock.patch.object(self.gui.process_tree, "popen",
                               side_effect=OSError("模拟启动失败")), \
                mock.patch.object(self.gui.messagebox, "showerror"):
            self.app._start()
        # 旧 bug：先置运行态再 Popen，异常后开始按钮永远 disabled
        self.assertTrue(self.app.done)
        self.assertEqual(str(self.app.start_btn.cget("state")), "normal")
        self.assertEqual(str(self.app.cancel_btn.cget("state")), "disabled")

    def test_form_locked_while_running(self):
        self.app._set_form_locked(True)
        self.assertEqual(str(self.app.widgets["shp"].cget("state")), "disabled")
        self.assertEqual(str(self.app.chk_draco.cget("state")), "disabled")
        self.app._set_form_locked(False)
        self.assertEqual(str(self.app.widgets["shp"].cget("state")), "normal")
        self.assertEqual(str(self.app.widgets["engine"].cget("state")), "readonly")

    def test_finished_uses_task_snapshot(self):
        snap_out = os.path.join(self.tmp.name, "snapshot_out")
        self.app._task = {"out": snap_out, "no_convert": False, "mode": "shp"}
        self.app.vars["out"].set(os.path.join(self.tmp.name, "changed_out"))
        self.app.done = False
        self.app._finished(0)
        text = self.app.log_text.get("1.0", "end")
        # 旧 bug：收尾读当前变量，运行中改过的值会污染完成提示
        self.assertIn(snap_out, text)
        self.assertNotIn("changed_out", text)


class WebGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import web_gui

        cls.web = web_gui
        cls.tmp = tempfile.TemporaryDirectory()
        cls.shp = os.path.join(cls.tmp.name, "bldg.shp")
        make_shp(cls.shp)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.web.STATE.update(running=False, code=None, cancelled=False, phase="idle",
                              started=0.0, out="", tiles=0)
        self.web.LOG.clear()
        self.web.LOG_SEQ[0] = 0
        self.web.PROC[0] = None

    def _fields(self, **over):
        v = task_spec.spec(shp=self.shp, out=os.path.join(self.tmp.name, "out"),
                           engine="native")
        v.update(over)
        return v

    def test_start_failure_rolls_back(self):
        with mock.patch.object(self.web.process_tree, "popen",
                               side_effect=OSError("模拟启动失败")):
            ok, err = self.web.start(self._fields())
        # 旧 bug：先置 running=True 再 Popen，异常后界面永远卡在「运行中」
        self.assertIsNone(ok)
        self.assertIn("启动子进程失败", err)
        self.assertFalse(self.web.STATE["running"])

    def test_cancel_without_task(self):
        err = self.web.cancel()
        self.assertIn("没有正在运行", err)

    def test_start_native_end_to_end(self):
        ok, err = self.web.start(self._fields())
        self.assertTrue(ok, err)
        self.assertTrue(self.web.STATE["running"])
        deadline = time.time() + 120
        while time.time() < deadline and self.web.STATE["running"]:
            time.sleep(0.2)
        self.assertFalse(self.web.STATE["running"], "任务超时未结束")
        self.assertEqual(self.web.STATE["code"], 0)
        self.assertEqual(self.web.STATE["phase"], "done")
        self.assertTrue(os.path.isfile(os.path.join(self.web.STATE["out"], "tileset.json")))

    def test_page_container_hint_uses_data_mount(self):
        # docker-compose 挂载点是 /data，旧提示写成 /in 会误导容器用户
        self.assertIn("/data/buildings.shp", self.web.PAGE)
        self.assertNotIn("/in/buildings.shp", self.web.PAGE)

    def test_page_has_form_lock_and_mode_sync(self):
        self.assertIn("function setLocked", self.web.PAGE)
        self.assertIn("function syncEngine", self.web.PAGE)
        self.assertIn("autoOut", self.web.PAGE)


if __name__ == "__main__":
    unittest.main()