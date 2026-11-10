import copy
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from bounded_drafting import cited_ids
from bounded_review import review_bounded
from incremental_review import cache_key
from planned_paper import PlannedPaper, index_paragraphs, review_schema
from test_planned_paper import plan, research


def fixture():
    value = plan(2)
    value["sections"] = value["sections"][:1]
    value["generation_order"] = ["s0"]
    section = value["sections"][0]
    section["evidence_ids"] = ["F1", "F2"]
    section["required_items"][0]["evidence_ids"] = ["F1", "F2"]
    bodies = {"s0": "\n\n".join(f"관측 범위 {label}를 설명한다. [근거:{'F2' if label == 'E' else 'F1'}]"
                                  for label in "ABCDE")}
    packet = {"research": research(), "plan": value, "draft_paragraphs": index_paragraphs(bodies),
              "reference_guides": {}}
    return value, bodies, packet


class IncrementalReviewTests(unittest.TestCase):
    def setUp(self):
        settings = patch.dict(os.environ, PAPER_INCREMENTAL_REVIEW="1")
        settings.start()
        self.addCleanup(settings.stop)
        # Exercise the independently validated split path, as on large inputs.
        from review_response import fits_review_request
        split = patch("bounded_review.fits_review_request", side_effect=lambda system, packet, schema, plan:
                      fits_review_request(system, packet, schema, plan) if packet.get("coverage_policy") else False)
        split.start()
        self.addCleanup(split.stop)
        network = patch("requests.sessions.Session.request", side_effect=AssertionError("offline tests only"))
        network.start()
        self.addCleanup(network.stop)
        self.calls = []
        self.error_paragraph = None

    def client(self, system, packet, schema, path):
        self.calls.append(copy.deepcopy(packet))
        if packet.get("evidence_usage_targets"):
            pid = packet["evidence_usage_targets"][0]["paragraph_id"]
            issues = []
            if pid == self.error_paragraph:
                issues = [{"section_id": "s0", "paragraph_id": pid, "severity": "error",
                           "reason": "관측을 인과로 과장했다.", "evidence_ids": ["F2"]}]
            return {"issues": issues}
        if packet.get("coverage_policy"):
            paragraphs = packet["draft_paragraphs"]
            used = sorted(set().union(*(cited_ids(p["text"]) for p in paragraphs.values())))
            return {"checks": {item["id"]: {"verdict": "met", "paragraph_ids": list(paragraphs),
                        "evidence_ids": used} for s in packet["plan"]["sections"] for item in s["required_items"]},
                    "reference_checks": {}, "issues": []}
        self.assertEqual(set(schema["properties"]), {"issues"})  # Whole-current-text coherence.
        return {"issues": []}

    def run_review(self, engine, root, name, value, bodies, packet):
        packet["draft_paragraphs"] = index_paragraphs(bodies)
        return review_bounded(engine, root, name, "same reviewer", packet,
                              review_schema(value, packet["draft_paragraphs"]), value, bodies)

    def test_changed_middle_paragraph_rechecks_it_and_neighbours_and_whole_coverage(self):
        value, bodies, packet = fixture()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            engine = PlannedPaper(root, self.client)
            self.run_review(engine, root, "review-0", value, bodies, packet)
            self.calls.clear()
            bodies["s0"] = bodies["s0"].replace("범위 C", "수정 범위 C")
            _, report = self.run_review(engine, root, "review-1", value, bodies, packet)
            audited = [p["evidence_usage_targets"][0]["paragraph_id"] for p in self.calls if p.get("evidence_usage_targets")]
            self.assertEqual(audited, ["s0_p2", "s0_p3", "s0_p4"])
            coverage = [p for p in self.calls if p.get("coverage_policy")]
            self.assertEqual(len(coverage), 1)
            self.assertEqual(len(coverage[0]["draft_paragraphs"]), 5)
            self.assertEqual(len(self.calls), 5)  # 3 local + 1 coverage + 1 coherence.
            self.assertTrue(report["approved"])
            saved = json.loads((root / "review-1-evidence-usage.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["summary"]["reused_batches"], 2)

    def test_reused_error_remains_blocking_despite_positive_coverage(self):
        self.error_paragraph = "s0_p5"
        value, bodies, packet = fixture()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            engine = PlannedPaper(root, self.client)
            self.run_review(engine, root, "review-0", value, bodies, packet)
            self.calls.clear()
            bodies["s0"] = bodies["s0"].replace("범위 A", "수정 범위 A")
            _, report = self.run_review(engine, root, "review-1", value, bodies, packet)
            self.assertFalse(report["approved"])
            self.assertTrue(any(i["paragraph_id"] == "s0_p5" and i["severity"] == "error" for i in report["issues"]))
            self.assertFalse(any(p.get("evidence_usage_targets", [{}])[0].get("paragraph_id") == "s0_p5" for p in self.calls))

    def test_fact_condition_change_invalidates_its_review_without_text_changes(self):
        value, bodies, packet = fixture()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            engine = PlannedPaper(root, self.client)
            self.run_review(engine, root, "review-0", value, bodies, packet)
            self.calls.clear()
            packet["research"]["facts"][1]["limits"] += " 변경된 비교 조건."
            self.run_review(engine, root, "review-1", value, bodies, packet)
            audited = [p["evidence_usage_targets"][0]["paragraph_id"] for p in self.calls if p.get("evidence_usage_targets")]
            self.assertEqual(audited, ["s0_p5"])

    def test_unchanged_review_reuses_complete_result_across_attempt_names(self):
        value, bodies, packet = fixture()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            engine = PlannedPaper(root, self.client)
            before = self.run_review(engine, root, "review-0", value, bodies, packet)
            self.calls.clear()
            after = self.run_review(engine, root, "review-1", value, bodies, packet)
            self.assertEqual(before, after)
            self.assertEqual(self.calls, [])

    def test_changed_audit_prompt_invalidates_complete_result_and_paragraph_caches(self):
        value, bodies, packet = fixture()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            engine = PlannedPaper(root, self.client)
            self.run_review(engine, root, "review-0", value, bodies, packet)
            self.calls.clear()
            with patch("bounded_review.AUDIT", "Changed approved-fact audit instructions."):
                self.run_review(engine, root, "review-1", value, bodies, packet)
            audited = [p for p in self.calls if p.get("evidence_usage_targets")]
            self.assertEqual(len(audited), 5)
            self.assertTrue(any(p.get("coverage_policy") for p in self.calls))

    def test_cache_tampering_is_rejected_before_any_reuse(self):
        value, bodies, packet = fixture()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            engine = PlannedPaper(root, self.client)
            self.run_review(engine, root, "review-0", value, bodies, packet)
            for path in (root / "usage-review-cache").glob("*.json"):
                data = json.loads(path.read_text(encoding="utf-8"))
                data["value"]["issues"] = ["tampered"]
                path.write_text(json.dumps(data), encoding="utf-8")
            self.calls.clear()
            bodies["s0"] = bodies["s0"].replace("범위 A", "수정 범위 A")
            with self.assertRaisesRegex(ValueError, "캐시가 변경"):
                self.run_review(engine, root, "review-1", value, bodies, packet)
            self.assertEqual(self.calls, [])

    def test_reviewer_and_criteria_and_user_scope_changes_cannot_reuse_old_keys(self):
        value, bodies, packet = fixture()
        request = {"facts": packet["research"]["facts"], "human_guidance": []}
        key = cache_key(packet, "s0_p1", request, "audit", {})
        for field in ("guides", "plan", "user_scope", "model", "audit"):
            altered, req = copy.deepcopy(packet), copy.deepcopy(request)
            system = "audit"
            if field == "guides":
                altered["reference_guides"] = {"g": {"criteria": ["new condition"]}}
            if field == "plan":
                altered["plan"]["sections"][0]["required_items"][0]["description"] += " 새로운 비교 조건"
            if field == "user_scope":
                req["human_guidance"] = [{"action": "exclude", "instruction": "exclude this claim"}]
            if field == "audit":
                system = "changed audit"
            with patch("incremental_review.SOLAR_MODEL", "different-model" if field == "model" else __import__('incremental_review').SOLAR_MODEL):
                self.assertNotEqual(key, cache_key(altered, "s0_p1", req, system, {}))
