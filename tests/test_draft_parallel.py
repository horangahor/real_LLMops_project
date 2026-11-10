import json
import os
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from planned_paper import PlannedPaper
from test_hierarchical_drafting import Client
from test_planned_paper import research


class ParallelDraftTests(unittest.TestCase):
    def setUp(self):
        self.settings = patch.dict(os.environ, PAPER_DRAFT_WORKERS="2")
        self.settings.start()
        self.addCleanup(self.settings.stop)
        network = patch("requests.sessions.Session.request", side_effect=AssertionError("offline tests only"))
        network.start()
        self.addCleanup(network.stop)

    def test_leaf_work_overlaps_but_final_results_and_checkpoints_match_serial(self):
        barrier = threading.Barrier(2)
        class OverlapClient(Client):
            def __call__(self, system, packet, schema, path):
                if path.parent.parent.name in ("subsection-s1-p0", "subsection-s1-p1") and "generate-0" in path.name:
                    barrier.wait(timeout=5)
                return super().__call__(system, packet, schema, path)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            caller = threading.get_ident()
            progress = lambda *args: self.assertEqual(threading.get_ident(), caller)
            parallel = PlannedPaper(root / "parallel", OverlapClient()).run(research(), progress=progress)
            with patch.dict(os.environ, PAPER_DRAFT_WORKERS="1"):
                serial = PlannedPaper(root / "serial", Client()).run(research())
            self.assertEqual(parallel["draft_markdown"], serial["draft_markdown"])
            self.assertEqual([s["id"] for s in parallel["workflow"]["stages"]],
                             [s["id"] for s in serial["workflow"]["stages"]])
            for row in parallel["workflow"]["stages"]:
                a = json.loads((Path(parallel["run_dir"]) / "workflow" / row["id"] / "approved.json").read_text(encoding="utf-8"))
                b = json.loads((Path(serial["run_dir"]) / "workflow" / row["id"] / "approved.json").read_text(encoding="utf-8"))
                self.assertEqual(a["value"]["sections"], b["value"]["sections"])

    def test_failed_leaf_does_not_start_parent_and_finished_sibling_resumes_from_checkpoint(self):
        sibling = threading.Event()
        class FailClient(Client):
            failed = False
            def __call__(self, system, packet, schema, path):
                stage = path.parent.parent.name
                if stage == "subsection-s1-p1" and "generate-0" in path.name:
                    sibling.set()
                if stage == "subsection-s1-p0" and "generate-0" in path.name and not self.failed:
                    self.failed = True
                    if not sibling.wait(5):
                        raise AssertionError("sibling was not scheduled")
                    raise RuntimeError("leaf interrupted")
                return super().__call__(system, packet, schema, path)
        with TemporaryDirectory() as tmp:
            client = FailClient()
            engine = PlannedPaper(tmp, client)
            with self.assertRaisesRegex(RuntimeError, "leaf interrupted"):
                engine.run(research())
            self.assertFalse(any(s == "section-s1" for s, _, _ in client.events))
            self.assertEqual(sum(s == "subsection-s1-p1" and k == "generate" for s, k, _ in client.events), 1)
            result = engine.run(research())
            self.assertEqual(sum(s == "subsection-s1-p1" and k == "generate" for s, k, _ in client.events), 1)
            self.assertTrue(result["review"]["approved"])
            self.assertEqual(result["workflow"]["stages"][-1]["id"], "paper")
