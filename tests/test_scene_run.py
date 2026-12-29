import io
from contextlib import redirect_stderr
from datetime import datetime
import json
import os
from pathlib import Path
import signal
import tempfile
import unittest
from unittest.mock import patch

import osm_city_scene
import shp_city_scene
from scene_run import CACHE_NAME, CANCEL_FILE_ENV, LOG_NAME, SceneRun, check_cancelled, cli_cancellation
from task_spec import build_shp_city_command


class SceneRunTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        # SceneRun resolves the output parent; TEMP may be a junction on CI.
        self.root = Path(temp.name).resolve()
        self.output = self.root / "scene"
        self.source = self.root / "source.shp"
        self.source.touch()
        self.source.with_suffix(".dbf").touch()
        self.layers = [("road", self.source)]
        self.cache = self.root / CACHE_NAME

    def records(self):
        records = [json.loads(line) for line in (self.output / LOG_NAME).read_text(encoding="utf-8").splitlines()]
        for record in records:
            self.assertIsNotNone(datetime.fromisoformat(record["timestamp"]).utcoffset())
            if record["event"] in {"stage_finish", "finish"}:
                self.assertGreaterEqual(record["duration_seconds"], 0)
        return records

    def write_stage(self, _, stage, *args, **kwargs):
        self.assertTrue(stage.is_relative_to(self.cache))
        self.assertFalse(stage.is_relative_to(self.output))
        stage.mkdir(exist_ok=True)
        (stage / "payload").write_text("new")
        return {"building_features": 0, "element_features": 0}

    def test_success_failure_and_retry_preserve_run_history_and_old_cache(self):
        self.cache.mkdir()
        stale = self.cache / "unrelated.run-old"
        stale.mkdir()
        sentinel = stale / "keep"
        sentinel.touch()

        def fail(layers, stage, **options):
            self.write_stage(layers, stage, **options)
            raise ValueError("mesh failed")

        with patch.object(shp_city_scene, "_generate", side_effect=fail):
            with self.assertRaisesRegex(ValueError, "mesh failed"):
                shp_city_scene.build(self.layers, self.output)
        self.assertEqual(list(self.output.iterdir()), [self.output / LOG_NAME])
        self.assertEqual(list(self.cache.glob("*.run-*")), [stale])
        args, error = build_shp_city_command({"out": str(self.output), "shp_city_layers": [
            ("road", str(self.source))]}, [])
        self.assertIsNone(error)
        self.assertIn(str(self.output), args)
        with patch.object(shp_city_scene, "_generate", side_effect=self.write_stage):
            shp_city_scene.build(self.layers, self.output)
        self.assertEqual((self.output / "payload").read_text(), "new")
        self.assertTrue(sentinel.exists())
        self.assertEqual(list(self.cache.glob("*.run-*")), [stale])
        records = self.records()
        failures, success = [r for r in records if r["event"] == "finish"]
        self.assertNotEqual(failures["run_id"], success["run_id"])
        self.assertEqual((failures["status"], failures["message"], success["status"]),
                         ("failed", "mesh failed", "success"))
        self.assertEqual({r["stage"] for r in records if r["event"] == "stage_finish"},
                         {"validate", "build_scene", "publish", "cleanup"})

    def test_cli_token_cancel_inside_shp_generation_never_publishes_partial(self):
        request = self.root / "cancel.request"

        def cancel(layers, stage, **options):
            self.write_stage(layers, stage, **options)
            request.touch()
            check_cancelled()
            self.fail("cancel checkpoint returned")

        cli = ["shp_city_scene.py", "--layer", "road", str(self.source), "--out", str(self.output)]
        with patch.dict(os.environ, {CANCEL_FILE_ENV: str(request)}), patch("sys.argv", cli), \
                patch.object(shp_city_scene, "_generate", side_effect=cancel), redirect_stderr(io.StringIO()):
            self.assertEqual(shp_city_scene.main(), 130)
        self.assertTrue(request.exists())  # Its creator owns removal, not the worker.
        self.assertEqual(list(self.output.iterdir()), [self.output / LOG_NAME])
        self.assertEqual(list(self.cache.glob("*.run-*")), [])
        self.assertEqual(self.records()[-1]["status"], "cancelled")

    def test_ctrl_c_cancellation_is_deferred_to_a_safe_checkpoint(self):
        def cancel(layers, stage, **options):
            self.write_stage(layers, stage, **options)
            signal.raise_signal(signal.SIGINT)
            check_cancelled()
            self.fail("cancel checkpoint returned")

        with cli_cancellation(), patch.object(shp_city_scene, "_generate", side_effect=cancel):
            with self.assertRaises(KeyboardInterrupt):
                shp_city_scene.build(self.layers, self.output)
        self.assertEqual(self.records()[-1]["status"], "cancelled")
        self.assertEqual(list(self.cache.glob("*.run-*")), [])

    def test_osm_cancellation_preserves_previous_scene_and_logs_attempt(self):
        self.output.mkdir()
        manifest = {"generator": "osm_city_scene", "version": 1}
        (self.output / "osm_scene_manifest.json").write_text(json.dumps(manifest))
        (self.output / "payload").write_text("previous")

        def cancel(source, stage, *args):
            self.write_stage(source, stage)
            raise KeyboardInterrupt()

        with patch.object(osm_city_scene, "_build", side_effect=cancel):
            with self.assertRaises(KeyboardInterrupt):
                osm_city_scene.build("unused.pbf", self.output)
        self.assertEqual((self.output / "payload").read_text(), "previous")
        self.assertEqual(self.records()[-1]["status"], "cancelled")
        self.assertEqual(list(self.cache.glob("*.run-*")), [])

    def test_arbitrary_log_filename_is_never_overwritten(self):
        self.output.mkdir()
        user_file = self.output / LOG_NAME
        user_file.write_text("unrelated user data")
        with self.assertRaisesRegex(ValueError, "不会覆盖"):
            shp_city_scene.build(self.layers, self.output)
        self.assertEqual(user_file.read_text(), "unrelated user data")

    def test_failed_rollback_preserves_backup_without_masking_recovery(self):
        self.output.mkdir()
        (self.output / "marker").touch()
        starter = lambda directory: (directory / "marker").is_file()
        run = SceneRun(self.output, "test", starter)
        original_rename = Path.rename

        def broken_rename(path, target):
            if path.name == "scene.staging-output" or ".previous-" in path.name:
                raise OSError("simulated rename failure")
            return original_rename(path, target)

        with patch.object(Path, "rename", autospec=True, side_effect=broken_rename), redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(OSError, "previous-"):
                with run.run():
                    run.make_staging().mkdir()
                    run.publish()
        self.assertFalse(self.output.exists())
        self.assertEqual(list(self.cache.glob("*.run-*")), [])
        backup, = self.cache.glob("*.previous-*")
        self.assertTrue((backup / "marker").exists())
        retry = SceneRun(self.output, "test", starter)
        with retry.run():
            retry.recover()
        self.assertTrue((self.output / "marker").exists())
        self.assertFalse(backup.exists())


if __name__ == "__main__":
    unittest.main()
