import copy
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from bounded_drafting import generation_fragments
from paragraph_batches import POLICY, replace_tasks
from paragraph_revision import replace_paragraph
from planned_paper import GROUNDING, WRITER, PlannedPaper
import test_paragraph_replacement as fixtures


def tasks():
    packet, _ = fixtures.fixture()
    original = next(t for t in generation_fragments(GROUNDING + WRITER, packet, {"s0": packet}) if t[4] is not None)
    result = []
    for index, fact_id in enumerate(("F3", "F4", "F5")):
        sid, key, _, request, schema = copy.deepcopy(original)
        request["facts"] = [f for f in request["facts"] if f["id"] == fact_id]
        request["section_plan"]["evidence_ids"] = [fact_id]
        request["fragment"]["paragraph_id"] = f"s0_p{index + 1}"
        request["source_body"] = f"관측 범위의 추정이다. [근거:{fact_id}]"
        result.append((sid, key, str(index), request, schema))
    return result


def reply(ids):
    return {"parts": {"p0": {"text": "관측 범위의 추정이다.", "evidence_ids": ids}}}


class ParagraphBatchTests(unittest.TestCase):
    def setUp(self):
        settings = patch.dict(os.environ, PAPER_PARAGRAPH_BATCH_SIZE="3")
        settings.start()
        self.addCleanup(settings.stop)

    def test_three_replacements_use_one_call_and_each_keeps_its_own_citations(self):
        calls = []
        def client(system, packet, schema, path):
            calls.append(packet)
            self.assertEqual(packet["operation"], POLICY)
            return {"paragraphs": {slot: reply(row["fact_ids"]) for slot, row in packet["paragraphs"].items()}}
        with TemporaryDirectory() as tmp:
            engine = PlannedPaper(tmp, client)
            results = replace_tasks(engine, Path(tmp), "generate-1", GROUNDING + WRITER, tasks())
            self.assertEqual(len(calls), 1)
            for i, fact_id in enumerate(("F3", "F4", "F5")):
                self.assertEqual(results[i], (f"관측 범위의 추정이다. [근거:{fact_id}]", None))
            again = replace_tasks(engine, Path(tmp), "generate-1", GROUNDING + WRITER, tasks())
            self.assertEqual(results, again)
            self.assertEqual(len(calls), 1)

    def test_invalid_slot_falls_back_alone_without_rewriting_valid_siblings(self):
        calls = []
        def client(system, packet, schema, path):
            calls.append(packet)
            if packet.get("operation") == POLICY:
                value = {slot: reply(row["fact_ids"]) for slot, row in packet["paragraphs"].items()}
                value["paragraph_1"] = reply(["F3"])  # Allowed in another slot only.
                return {"paragraphs": value}
            self.assertEqual(packet["source_evidence_ids"], ["F4"])
            return reply(["F4"])
        with TemporaryDirectory() as tmp:
            result = replace_tasks(PlannedPaper(tmp, client), Path(tmp), "generate-1", GROUNDING + WRITER, tasks())
            self.assertEqual(len(calls), 2)
            self.assertIn("[근거:F4]", result[1][0])
            saved = json.loads(next(Path(tmp).glob(f"*-{POLICY}-*-validation.json")).read_text(encoding="utf-8"))
            self.assertEqual(saved["fallback_slots"], ["paragraph_1"])
            self.assertEqual(saved["accepted_slots"], ["paragraph_0", "paragraph_2"])

    def test_existing_single_replacement_is_reused_before_batching_remaining_slots(self):
        calls = []
        def client(system, packet, schema, path):
            calls.append(packet)
            if packet.get("operation") == POLICY:
                self.assertEqual(len(packet["paragraphs"]), 2)
                return {"paragraphs": {slot: reply(row["fact_ids"]) for slot, row in packet["paragraphs"].items()}}
            return reply(packet["source_evidence_ids"])
        with TemporaryDirectory() as tmp:
            engine = PlannedPaper(tmp, client)
            entries = tasks()
            replace_paragraph(engine, Path(tmp), "generate-1-split-s0-p0-0", GROUNDING + WRITER, entries[0][3])
            result = replace_tasks(engine, Path(tmp), "generate-1", GROUNDING + WRITER, entries)
            self.assertEqual(len(result), 3)
            self.assertEqual(len(calls), 2)

    def test_transport_failure_does_not_trigger_single_request_fanout(self):
        calls = []
        def client(*args):
            calls.append(1)
            raise RuntimeError("external transport error")
        with TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(RuntimeError, "transport"):
                replace_tasks(PlannedPaper(tmp, client), Path(tmp), "generate-1", GROUNDING + WRITER, tasks())
        self.assertEqual(len(calls), 1)

    def test_budget_splits_groups_without_dropping_any_paragraph(self):
        calls = []
        def client(system, packet, schema, path):
            calls.append(packet)
            return reply(packet["source_evidence_ids"])
        with TemporaryDirectory() as tmp, patch("paragraph_batches.fits_request", return_value=False):
            result = replace_tasks(PlannedPaper(tmp, client), Path(tmp), "generate-1", GROUNDING + WRITER, tasks())
        self.assertEqual(len(calls), 3)
        self.assertEqual(set(result), {0, 1, 2})
