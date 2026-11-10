"""Batch independent paragraph replacements while retaining each paragraph's contract."""

import copy
from pathlib import Path

from document_parse import write_json
from draft_execution import CacheOnlyEngine, setting
from drafting_budget import DraftingBudgetError, fits_request, call_bounded
from paper_plan import object_schema
from paragraph_revision import (replace_paragraph, scope_request, replacement_input,
                                replacement_system, render_replacement, schema_for)

POLICY = "paragraph-replacement-batches-v1"
INSTRUCTION = """\n여러 문단을 독립적으로 보완한다. paragraphs의 각 고정 칸에 위의 한 문단 교체 규칙을 각각 적용한다.
facts는 공통 근거 저장소다. 각 문단의 fact_ids에 있는 근거만 그 문단에 사용한다.
문단별 source_body, source_evidence_ids, revision, replacement_max_chars를 지킨다.
다른 문단의 주장·인용·지적을 옮기거나 문단을 합치지 않는다. 지정된 모든 칸을 정확히 한 번 반환한다."""


def _packet(entries):
    facts, paragraphs, schemas = {}, {}, {}
    for index, name, request in entries:
        slot = f"paragraph_{index}"
        wire = replacement_input(request)
        ids = []
        for fact in wire.pop("facts"):
            key = fact["id"]
            if key in facts and facts[key] != fact:
                raise ValueError("같은 ID의 서로 다른 근거는 한 수정 묶음에 넣을 수 없습니다.")
            facts[key] = copy.deepcopy(fact)
            ids.append(key)
        wire["fact_ids"] = ids
        paragraphs[slot] = wire
        schemas[slot] = schema_for(request)
    return {"operation": POLICY, "paragraphs": paragraphs, "facts": list(facts.values())}, \
        object_schema({"paragraphs": object_schema(schemas)})


def replace_tasks(engine, folder, name, system, tasks):
    """Return replacements by task index, preserving valid old single-call caches."""
    limit = setting("PAPER_PARAGRAPH_BATCH_SIZE", 3, 6)
    selected = [(i, f"{name}-split-{sid}-{key}-{index}", scope_request(request))
                for i, (sid, key, index, request, schema) in enumerate(tasks)
                if schema is not None and request.get("fragment", {}).get("operation") == "revise_paragraph"]
    if len(selected) < 2 or limit == 1:
        return {}
    result, missing = {}, []
    for index, request_name, request in selected:
        try:
            result[index] = replace_paragraph(CacheOnlyEngine(engine), folder, request_name, system, request)
        except FileNotFoundError:
            missing.append((index, request_name, request))
        except RuntimeError as error:
            if "완결된 JSON" not in str(error):
                raise
            missing.append((index, request_name, request))
    batched_system = replacement_system(system) + INSTRUCTION
    groups, group = [], []
    for entry in missing:
        proposed = [*group, entry]
        same_part = not group or all(entry[2]["fragment"][k] == group[0][2]["fragment"][k]
                                     for k in ("section_id", "part"))
        try:
            packet, schema = _packet(proposed)
            fits = fits_request(batched_system, packet, schema)
        except ValueError:
            fits = False
        if group and (len(proposed) > limit or not same_part or not fits):
            groups.append(group)
            group = []
        group.append(entry)
    if group:
        groups.append(group)
    for number, entries in enumerate(groups):
        if len(entries) == 1:
            index, request_name, request = entries[0]
            result[index] = replace_paragraph(engine, folder, request_name, system, request)
            continue
        packet, schema = _packet(entries)
        batch_name = f"{name}-{POLICY}-{number}"
        raw, errors = None, {}
        try:
            raw = call_bounded(engine, folder, batch_name, batched_system, packet, schema)
        except (RuntimeError, DraftingBudgetError) as error:
            if not isinstance(error, DraftingBudgetError) and "완결된 JSON" not in str(error):
                raise
            errors["batch"] = str(error)
        expected = {f"paragraph_{i}" for i, _, _ in entries}
        shape_ok = (isinstance(raw, dict) and set(raw) == {"paragraphs"}
                    and isinstance(raw["paragraphs"], dict) and set(raw["paragraphs"]) == expected)
        fallback = []
        for index, request_name, request in entries:
            slot = f"paragraph_{index}"
            try:
                if not shape_ok:
                    raise ValueError("문단 수정 묶음의 고정 칸이 누락·추가되었거나 응답이 완결되지 않았습니다.")
                result[index] = render_replacement(raw["paragraphs"][slot], request), None
            except (ValueError, KeyError, TypeError) as error:
                errors[slot] = str(error)
                fallback.append((index, request_name, request))
        write_json(Path(folder) / f"{batch_name}-validation.json", {
            "policy": POLICY, "paragraph_ids": [r["fragment"]["paragraph_id"] for _, _, r in entries],
            "accepted_slots": [f"paragraph_{i}" for i, _, _ in entries if i in result],
            "fallback_slots": [f"paragraph_{i}" for i, _, _ in fallback], "errors": errors})
        # Only invalid slots fall back; valid siblings are never regenerated.
        # Transport failures propagate instead of fanning out new requests.
        for index, request_name, request in fallback:
            result[index] = replace_paragraph(engine, folder, request_name, system, request)
    return result
