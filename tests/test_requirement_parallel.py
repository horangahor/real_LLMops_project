import copy
import hashlib
import json
import os
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from document_parse import write_json
from evidence_requirements import fingerprint
from requirement_execution import ordered_results, worker_count
from requirement_extraction import (INDEPENDENT_PROTOCOL, LEGACY_PROTOCOL, assess_requirements,
    collect_independent_page, collection_run, extract_requirement_evidence, ground,
    recover_pending_pages, verify_batches)
from requirement_intervention import RequirementInterruption
from test_evidence_requirements import raw_fact
import test_requirement_collection_progress as collection_fixtures


def fixture(root, pages=4):
    pdf = root / "journal.pdf"
    pdf.write_bytes(b"parallel offline fixture")
    source = {"run_dir": str(root / "draft_history/parse-api-v1/document/research-sources-v3"),
        "page_count": pages, "source": {"file": pdf.name, "sha256": hashlib.sha256(pdf.read_bytes()).hexdigest()},
        "elements": [{"element_id": f"p{p}:e1", "page": p, "category": "paragraph",
                      "origin": "standard_parse", "text": "메모리를 재사용한다."} for p in range(1, pages + 1)],
        "pdf_image_inventory": []}
    question = {"id": "Q1", "question": "구현 방법은?", "expected_fields": ["구현 방법"], "priority": "required",
                "applicability": {"kind": "universal", "condition": "모든 연구"}}
    requirements = {"scope": "topic_independent", "requirements": [question, {**question, "id": "Q2"}]}
    applicability = {key: {"status": "applicable", "reason": "모든 연구"} for key in ("Q1", "Q2")}
    return pdf, source, requirements, applicability


class ParallelRequirementTests(unittest.TestCase):
    def setUp(self):
        settings = patch.dict(os.environ, REQUIREMENT_WORKERS="2", REQUIREMENT_COLLECTION_PROTOCOL="independent")
        settings.start()
        self.addCleanup(settings.stop)
        network = patch("requests.sessions.Session.request", side_effect=AssertionError("No external API in tests"))
        network.start()
        self.addCleanup(network.stop)

    def test_bounded_workers_overlap_but_commit_in_input_order(self):
        second_done = threading.Event()
        finished = []
        def job(n):
            if n == 0:
                self.assertTrue(second_done.wait(3), "second job must run concurrently")
            finished.append(n)
            if n == 1:
                second_done.set()
            return n
        results = ordered_results(job, range(5), workers=2)
        self.assertEqual(next(results), 0)
        self.assertEqual(finished, [1, 0])  # No unbounded eager submission.
        self.assertEqual([0, *results], list(range(5)))

    def test_independent_collection_has_no_accumulation_and_preserves_exact_duplicates_and_conditions(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf, source, requirements, applicability = fixture(root)
            engine = Mock(base_dir=root)
            seen = []
            second_done = threading.Event()
            def call(folder, name, system, packet, schema, **kwargs):
                if name.startswith("requirement-page-"):
                    page = packet["target_page"]
                    self.assertEqual(packet["preserved_evidence"], [])
                    self.assertEqual(schema["properties"]["existing_links"]["maxItems"], 0)
                    self.assertEqual({e["page"] for e in packet["elements"]},
                                     set(range(max(1, page - 1), min(4, page + 1) + 1)))
                    if page == 1:
                        self.assertTrue(second_done.wait(3))
                    seen.append(page)
                    if page == 2:
                        second_done.set()
                    fact = raw_fact(page)
                    if page == 2:
                        fact["requirement_ids"] = ["Q2"]
                    if page >= 3:
                        fact["conditions"] = [f"실험 조건 {page}"]
                    return {"facts": [fact], "existing_links": []}
                return {"status": "sufficient", "evidence_ids": ["E00001"], "missing_fields": [], "reason": "원문 대조"}
            engine.call.side_effect = call
            main = threading.get_ident()
            engine.evidence_progress.side_effect = lambda *a: self.assertEqual(threading.get_ident(), main)
            with patch("requirement_extraction.load_complete_sources", return_value=source), \
                    patch("requirement_extraction.assess_applicability", return_value=applicability), \
                    patch("requirement_extraction.verify_page", side_effect=collection_fixtures.CollectionProgressTests.verified):
                result = extract_requirement_evidence(pdf, engine, requirements)
            self.assertEqual(seen[:2], [2, 1])
            self.assertEqual([f["id"] for f in result["items"]], ["E00001", "E00002", "E00003"])
            self.assertEqual(result["items"][0]["requirement_ids"], ["Q1", "Q2"])
            self.assertEqual([s["element_id"] for s in result["items"][0]["sources"]], ["p1:e1", "p2:e1"])
            self.assertTrue(result["completion"]["ready_for_drafting"])
            self.assertEqual(result["collection_protocol"], INDEPENDENT_PROTOCOL)

    def test_page_cache_reuses_completed_work_after_an_earlier_page_fails(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf, source, requirements, applicability = fixture(root, 2)
            engine = Mock(base_dir=root)
            page_two_done = threading.Event()
            fail_first = [True]
            calls = []
            def collect(e, folder, page, *args, **kwargs):
                calls.append(page)
                if page == 1 and fail_first[0]:
                    self.assertTrue(page_two_done.wait(3))
                    fail_first[0] = False
                    raise RuntimeError("interrupted")
                if page == 2:
                    page_two_done.set()
                return {"facts": [raw_fact(page)], "existing_links": []}
            engine.call.return_value = {"status": "sufficient", "evidence_ids": ["E00001"], "missing_fields": [], "reason": "원문 대조"}
            with patch("requirement_extraction.load_complete_sources", return_value=source), \
                    patch("requirement_extraction.assess_applicability", return_value=applicability) as assess, \
                    patch("requirement_extraction.collect_page", side_effect=collect), \
                    patch("requirement_extraction.verify_page", side_effect=collection_fixtures.CollectionProgressTests.verified):
                with self.assertRaisesRegex(RuntimeError, "interrupted"):
                    extract_requirement_evidence(pdf, engine, requirements)
                result = extract_requirement_evidence(pdf, engine, requirements)
            self.assertEqual(calls.count(1), 2)
            self.assertEqual(calls.count(2), 1)
            self.assertEqual(assess.call_count, 1)
            self.assertEqual(result["completion"]["pending_extraction_pages"], [])

    def test_only_changed_page_context_invalidates_cache_and_tampering_stops(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, source, requirements, applicability = fixture(root)
            active = {q["id"]: q for q in requirements["requirements"]}
            elements = {e["element_id"]: e for e in source["elements"]}
            engine = Mock(base_dir=root)
            engine.call.return_value = {"facts": [raw_fact()], "existing_links": []}
            def run():
                return collect_independent_page(engine, root / "run", 1, source, elements, active, applicability)
            first = run()
            elements["p4:e1"]["text"] = "unrelated page change"
            self.assertEqual(run(), first)
            self.assertEqual(engine.call.call_count, 1)
            elements["p2:e1"]["text"] = "changed adjacent context"
            run()
            self.assertEqual(engine.call.call_count, 2)
            for path in (root / "draft_history/requirement-page-cache-v1").glob("*/validated.json"):
                saved = json.loads(path.read_text(encoding="utf-8"))
                saved["value"]["facts"][0]["statement"] = "tampered"
                write_json(path, saved)
            with self.assertRaisesRegex(ValueError, "변경"):
                run()
            self.assertEqual(engine.call.call_count, 2)

    def test_review_parallelism_preserves_batch_inputs_and_returns_same_results(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = [{"id": f"E{i:05}", "numeric_issues": []} for i in range(17)]
            engine = Mock()
            barrier = threading.Barrier(2)
            def review(e, folder, elements, packet, **kwargs):
                if packet["page"] <= 2:
                    barrier.wait(timeout=3)
                self.assertIsNone(e.evidence_progress)
                return {"facts": [{**f, "support": "supported"} for f in packet["facts"]]}
            with patch("requirement_extraction.verify_page", side_effect=review) as checked:
                result = verify_batches(engine, root, {}, copy.deepcopy(original), "requirements")
            self.assertEqual(result, [{**f, "support": "supported"} for f in original])
            packets = sorted((c.args[3] for c in checked.call_args_list), key=lambda p: p["page"])
            self.assertEqual([p["facts"] for p in packets], [original[:8], original[8:16], original[16:]])
            self.assertNotIn("support", original[0])

    def test_multiple_pending_questions_write_only_first_in_order_from_coordinator(self):
        from test_requirement_intervention import fact, question, row
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            engine = Mock()
            barrier = threading.Barrier(2)
            def call(*args, **kwargs):
                barrier.wait(timeout=3)
                return row()
            engine.call.side_effect = call
            q1, q2 = question(), {**question(), "id": "Q2"}
            candidate = {**fact(), "requirement_ids": [q1["id"], "Q2"]}
            with self.assertRaises(RequirementInterruption) as caught:
                assess_requirements(engine, root, {"requirements": [q1, q2]}, [candidate],
                                    {key: {"status": "applicable"} for key in (q1["id"], "Q2")})
            self.assertEqual(caught.exception.pending["question"]["id"], q1["id"])
            saved = json.loads((root / "pending-question.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["question"]["id"], q1["id"])

    def test_auto_resumes_existing_legacy_run_and_explicit_new_run_does_not_copy_decisions(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, source, requirements, _ = fixture(root)
            with patch.dict(os.environ, REQUIREMENT_COLLECTION_PROTOCOL="legacy"):
                _, old, protocol = collection_run(source, requirements)
            write_json(old / "human-decisions.json", [{"instruction": "preserved"}])
            with patch.dict(os.environ, REQUIREMENT_COLLECTION_PROTOCOL="auto"):
                self.assertEqual(collection_run(source, requirements)[1:], (old, LEGACY_PROTOCOL))
            _, new, protocol = collection_run(source, requirements)
            self.assertNotEqual(old, new)
            self.assertEqual(protocol, INDEPENDENT_PROTOCOL)
            self.assertFalse((new / "human-decisions.json").exists())
            self.assertEqual(json.loads((old / "human-decisions.json").read_text()), [{"instruction": "preserved"}])

    def test_worker_limit_is_validated(self):
        for value in ("0", "9", "invalid"):
            with patch.dict(os.environ, REQUIREMENT_WORKERS=value), self.assertRaises(ValueError):
                worker_count()

    def test_invalid_independent_page_remains_pending_and_blocks_drafting(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf, source, requirements, applicability = fixture(root, 2)
            engine = Mock(base_dir=root)
            def call(folder, name, system, packet, schema, **kwargs):
                if name.startswith("requirement-page-"):
                    page = packet["target_page"]
                    # A valid neighbouring source is still not evidence for target page 1.
                    return {"facts": [raw_fact(2)], "existing_links": []}
                return {"status": "sufficient", "evidence_ids": ["E00001"], "missing_fields": [], "reason": "원문 대조"}
            engine.call.side_effect = call
            with patch("requirement_extraction.load_complete_sources", return_value=source), \
                    patch("requirement_extraction.assess_applicability", return_value=applicability), \
                    patch("requirement_extraction.verify_page", side_effect=collection_fixtures.CollectionProgressTests.verified):
                result = extract_requirement_evidence(pdf, engine, requirements)
            self.assertEqual(result["completion"]["pending_extraction_pages"], [1])
            self.assertFalse(result["completion"]["ready_for_drafting"])
            self.assertEqual(len(list((root / "draft_history/requirement-page-cache-v1").glob("*/validated.json"))), 1)

    def test_resume_accepts_a_processed_page_with_valid_next_page_context(self):
        from requirement_extraction import _save_collection_progress, _load_collection_progress
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, source, requirements, applicability = fixture(root, 2)
            raw = {**raw_fact(), "id": "E00001", "element_ids": ["p2:e1", "p1:e1"]}
            path = root / "progress.json"
            _save_collection_progress(path, "input", 1, [raw], [1], [], applicability)
            state = _load_collection_progress(path, "input", source, requirements)
            self.assertEqual(state["raw_items"], [raw])

    def test_recovery_rechecks_changed_sources_and_keeps_unrelated_review_records(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, source, requirements, applicability = fixture(root, 3)
            elements = {e["element_id"]: e for e in source["elements"]}
            first = ground({**raw_fact(), "id": "E00001"}, elements)
            other = ground({**raw_fact(3), "id": "E00002", "conditions": ["별도 실험"]}, elements)
            reviewed = collection_fixtures.CollectionProgressTests.verified(None, None, None, {"facts": [first, other]})["facts"]
            checkpoint = {"source": source, "requirements": requirements, "items": reviewed,
                          "applicability": applicability, "scanned_pages": [1, 2, 3], "pending_pages": [2],
                          "collection_protocol": INDEPENDENT_PROTOCOL}
            engine = Mock(base_dir=root)
            engine.call.return_value = {"facts": [raw_fact(2)], "existing_links": []}
            def checked(*args, **kwargs):
                packet = args[3]
                self.assertEqual([f["id"] for f in packet["facts"]], ["E00001"])
                self.assertEqual([s["element_id"] for s in packet["facts"][0]["sources"]], ["p1:e1", "p2:e1"])
                result = collection_fixtures.CollectionProgressTests.verified(*args, **kwargs)
                result["facts"][0]["support_note"] = "expanded source checked"
                return result
            with patch("requirement_extraction.verify_page", side_effect=checked) as verify:
                result = recover_pending_pages(engine, root, checkpoint)
            self.assertEqual(verify.call_count, 1)
            self.assertEqual(result["items"][1], reviewed[1])
            self.assertEqual(result["items"][0]["support_note"], "expanded source checked")
            self.assertEqual(result["pending_pages"], [])


if __name__ == "__main__":
    unittest.main()
