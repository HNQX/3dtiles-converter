# -*- coding: utf-8 -*-
"""OSGB 非 ASCII 输入镜像与空产物兜底自检的回归测试。

背景：_3dtile.exe 会把输入 junction 规范化成真实路径，中文经 ANSI 转码后
每个 osgb 都 file not found 且退出码仍为 0；旧版 patch_osgb 遇到工具的
1e+38 占位包围盒会在 enu_basis 抛 math domain error。
"""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import build_3dtiles as B  # noqa: E402


class MirrorTreeTests(unittest.TestCase):
    def _make_src(self, base):
        src = os.path.join(base, "科学岛")     # 故意用中文名
        tile = os.path.join(src, "Data", "Tile_-1_+2")
        os.makedirs(tile)
        with open(os.path.join(tile, "Tile_.osgb"), "wb") as fh:
            fh.write(b"osgb-data")
        return src, os.path.join(tile, "Tile_.osgb")

    def test_hardlink_same_volume(self):
        with tempfile.TemporaryDirectory() as d:
            src, _ = self._make_src(d)
            dst = os.path.join(d, "ascii_stage", "in")
            n_link, n_copy = B._mirror_tree(src, dst)
            self.assertEqual((n_link, n_copy), (1, 0))
            out = os.path.join(dst, "Data", "Tile_-1_+2", "Tile_.osgb")
            with open(out, "rb") as fh:
                self.assertEqual(fh.read(), b"osgb-data")

    def test_fallback_to_copy_when_link_fails(self):
        with tempfile.TemporaryDirectory() as d:
            src, _ = self._make_src(d)
            dst = os.path.join(d, "stage2", "in")
            real_link = os.link

            def boom(a, b):
                raise OSError(18, "cross-device link")

            os.link = boom
            try:
                n_link, n_copy = B._mirror_tree(src, dst)
            finally:
                os.link = real_link
            self.assertEqual((n_link, n_copy), (0, 1))
            out = os.path.join(dst, "Data", "Tile_-1_+2", "Tile_.osgb")
            with open(out, "rb") as fh:
                self.assertEqual(fh.read(), b"osgb-data")

    def test_delete_mirror_keeps_original(self):
        import shutil

        with tempfile.TemporaryDirectory() as d:
            src, orig = self._make_src(d)
            dst = os.path.join(d, "stage3", "in")
            B._mirror_tree(src, dst)
            shutil.rmtree(dst)
            self.assertTrue(os.path.isfile(orig))   # 删的是链接，原文件还在


class BvCornerTests(unittest.TestCase):
    def test_placeholder_box_excluded(self):
        bv = {"box": [0.0, 0.0, 0.0, 1e38, 0.0, 0.0, 0.0, 1e38, 0.0, 0.0, 0.0, 1e38]}
        self.assertEqual(B._bv_corners(bv), [])

    def test_nan_excluded(self):
        bv = {"box": [0.0, float("nan"), 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]}
        self.assertEqual(B._bv_corners(bv), [])

    def test_normal_box_has_8_corners(self):
        bv = {"box": [1.0, 2.0, 3.0, 2.0, 0.0, 0.0, 0.0, 4.0, 0.0, 0.0, 0.0, 6.0]}
        corners = B._bv_corners(bv)
        self.assertEqual(len(corners), 8)


class AssertToolOutputTests(unittest.TestCase):
    def _write_root(self, d, root):
        with open(os.path.join(d, "tileset.json"), "w", encoding="utf-8") as fh:
            json.dump({"root": root}, fh)

    PLACEHOLDER = {"boundingVolume": {"box": [0, 0, 0, 1e38, 0, 0, 0, 1e38, 0, 0, 0, 1e38]},
                   "children": [], "geometricError": 0.0}

    def test_empty_placeholder_fails(self):
        with tempfile.TemporaryDirectory() as d:
            self._write_root(d, self.PLACEHOLDER)
            with self.assertRaises(SystemExit) as ctx:
                B._assert_tool_output(d)
            self.assertIn("一个瓦片", str(ctx.exception))

    def test_no_tileset_fails(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(SystemExit):
                B._assert_tool_output(d)

    def test_valid_output_passes(self):
        with tempfile.TemporaryDirectory() as d:
            self._write_root(d, {"content": {"uri": "./t.json"}, "children": [], "geometricError": 100})
            with open(os.path.join(d, "tile.b3dm"), "wb") as fh:
                fh.write(b"b3dm")
            B._assert_tool_output(d)   # 不抛即通过


if __name__ == "__main__":
    unittest.main()
