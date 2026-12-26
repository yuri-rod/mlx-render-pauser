import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from renderpauser import Config, Controller


class JobFilterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.manifest = self.root / "manifest.json"
        self.manifest.write_text(json.dumps({"shots": [
            {"shot": "video-1", "kind": "render"},
            {"shot": "quality", "kind": "clef"},
            {"shot": "smoke", "kind": "mfa"},
            {"shot": "video-2", "kind": "render"},
            {"shot": "unclassified"},
        ]}))
        self.config = {
            "manifest": str(self.manifest),
            "out_dir": str(self.root),
            "state_dir": str(self.root),
            "queue_command": ["/usr/bin/true", "{shot}"],
            "allowed_job_kinds": ["render"],
            "allow_dry_run": False,
        }

    def controller(self):
        path = self.root / "config.json"
        path.write_text(json.dumps(self.config))
        return Controller(Config(path))

    def test_filter_uses_kind_and_preserves_manifest(self):
        original = self.manifest.read_bytes()
        ctrl = self.controller()
        self.assertEqual([s["shot"] for s in ctrl.manifest_shots()], ["video-1", "video-2"])
        self.assertEqual(self.manifest.read_bytes(), original)
        with patch("renderpauser.process_table", return_value={}):
            snap = ctrl.snapshot()
        self.assertEqual(len(snap["shots"]), 2)
        self.assertFalse(snap["allow_dry_run"])

    def test_history_filters_before_limit_and_preserves_records(self):
        ctrl = self.controller()
        render = {"shot": "video-1", "settings": {"dry_run": False}}
        ctrl.state["history"] = [render] + [{"shot": "quality", "settings": {}} for _ in range(12)]
        ctrl.state["history"].append({"shot": "video-2", "settings": {"dry_run": True}})
        self.assertEqual([j["shot"] for j in ctrl.jobs()["latest"]], ["video-1"])
        self.assertEqual(len(ctrl.state["history"]), 14)

    def test_pending_jobs_skip_saved_nonrender_selection(self):
        ctrl = self.controller()
        ctrl.state.update(status="running", selected=["quality", "video-2", "smoke"])
        self.assertEqual(ctrl.jobs()["queued"], ["video-2"])
        ctrl._run_queue()
        self.assertEqual([j["shot"] for j in ctrl.state["history"]], ["video-2"])
        self.assertEqual(ctrl.state["status"], "idle")

    def test_disallowed_start_does_not_launch_or_change_state(self):
        ctrl = self.controller()
        with patch("renderpauser.threading.Thread") as thread:
            with self.assertRaisesRegex(ValueError, "unavailable"):
                ctrl.start({}, ["video-1", "quality"])
            with self.assertRaisesRegex(ValueError, "Dry runs are disabled"):
                ctrl.start({"dry_run": True}, ["video-1"])
            thread.assert_not_called()
        self.assertEqual(ctrl.state["status"], "idle")
        self.assertFalse(ctrl.state["selected"])

    def test_render_start_keeps_manifest_order(self):
        ctrl = self.controller()
        with patch("renderpauser.threading.Thread") as thread:
            ctrl.start({}, ["video-2", "video-1"])
            thread.return_value.start.assert_called_once()
        self.assertEqual(ctrl.state["selected"], ["video-1", "video-2"])

    def test_unfiltered_configs_keep_existing_behavior(self):
        del self.config["allowed_job_kinds"]
        del self.config["allow_dry_run"]
        ctrl = self.controller()
        self.assertEqual(len(ctrl.manifest_shots()), 5)
        ctrl.state["history"] = [{"shot": "removed-old-shot", "settings": {"dry_run": True}}]
        self.assertEqual(len(ctrl.jobs()["latest"]), 1)
        self.assertTrue(ctrl.cfg.allow_dry_run)

    def test_invalid_filter_is_rejected(self):
        self.config["allowed_job_kinds"] = "render"
        with self.assertRaisesRegex(ValueError, "list of nonempty strings"):
            self.controller()

    def test_superseded_job_uses_completed_replacement(self):
        self.config.update(outputs={"qc": "{shot}.json"}, done_output="qc")
        ctrl = self.controller()
        ctrl.state["shots"]["video-1"] = {
            "status": "done", "resolution": "superseded", "completed_by": "video-2",
        }
        self.assertFalse(ctrl.is_done("video-1", {}))
        (self.root / "video-2.json").write_text("{}")
        self.assertTrue(ctrl.is_done("video-1", {}))
        ctrl.state.update(status="running", selected=["video-1"])
        self.assertEqual(ctrl.jobs()["queued"], [])
        self.assertFalse((self.root / "video-1.json").exists())


if __name__ == "__main__":
    unittest.main()
