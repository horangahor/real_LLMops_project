"""Reuse independently checked paragraph evidence usage, never whole-section coverage."""

import json
import os
from pathlib import Path

from config import SOLAR_MODEL
from document_parse import write_json
from evidence_requirements import fingerprint
from paper_plan import VERSION as REQUEST_VERSION

POLICY = "paragraph-evidence-review-cache-v1"


def enabled():
    value = os.environ.get("PAPER_INCREMENTAL_REVIEW", "1")
    if value not in ("0", "1"):
        raise ValueError("PAPER_INCREMENTAL_REVIEW는 0 또는 1이어야 합니다.")
    return value == "1"


def cache_key(packet, pid, request, system, schema):
    section_id = packet["draft_paragraphs"][pid]["section_id"]
    paragraphs = [(key, value) for key, value in packet["draft_paragraphs"].items()
                  if value["section_id"] == section_id]
    index = next(i for i, (key, _) in enumerate(paragraphs) if key == pid)
    # Invalidate neighbours as well; changed cross-paragraph meaning is separately
    # checked on the entire current section by coverage and coherence reviews.
    neighbours = paragraphs[max(0, index - 1):index + 2]
    return fingerprint({"policy": POLICY, "model": SOLAR_MODEL, "request_version": REQUEST_VERSION,
        "system": system, "request": request, "schema": schema, "neighbours": neighbours,
        "plan": packet["plan"], "reference_guides": packet["reference_guides"]})


def load(folder, key, paragraphs, facts):
    from bounded_review import checked_issues
    path = Path(folder) / "usage-review-cache" / f"{key}.json"
    if not path.is_file():
        return None
    saved = json.loads(path.read_text(encoding="utf-8"))
    raw = saved.get("value")
    if saved.get("input_fingerprint") != key or saved.get("sha256") != fingerprint(raw):
        raise ValueError("문단 근거 사용 검토 캐시가 변경됐습니다.")
    return checked_issues(raw, paragraphs, facts)


def save(folder, key, issues):
    raw = {"issues": issues}
    write_json(Path(folder) / "usage-review-cache" / f"{key}.json",
               {"input_fingerprint": key, "sha256": fingerprint(raw), "value": raw})


def review_key(system, packet, schema, plan):
    from bounded_review import AUDIT, COVERAGE_SYSTEM, COHERENCE, _issue_schema
    # A full result also depends on the independent review prompts and schema,
    # not just on the monolithic reviewer's identity.
    review_protocol = {"audit": AUDIT, "coverage": COVERAGE_SYSTEM, "coherence": COHERENCE,
                       "issue_schema": _issue_schema(packet["draft_paragraphs"],
                           {f["id"]: f for f in packet["research"]["facts"]})}
    return fingerprint({"policy": POLICY, "model": SOLAR_MODEL, "request_version": REQUEST_VERSION,
                        "system": system, "packet": packet, "schema": schema, "plan": plan,
                        "review_protocol": review_protocol})


def load_result(folder, key):
    path = Path(folder) / "review-result-cache" / f"{key}.json"
    if not path.is_file():
        return None
    saved = json.loads(path.read_text(encoding="utf-8"))
    raw = saved.get("value")
    if saved.get("input_fingerprint") != key or saved.get("sha256") != fingerprint(raw):
        raise ValueError("소절 검토 결과 캐시가 변경됐습니다.")
    return raw


def save_result(folder, key, raw):
    write_json(Path(folder) / "review-result-cache" / f"{key}.json",
               {"input_fingerprint": key, "sha256": fingerprint(raw), "value": raw})
