"""Summarize real request logs and saved reviews; no model calls or quality score."""

import argparse
import collections
import json
import re
from datetime import datetime, timedelta
from pathlib import Path


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def summarize(folder, windows):
    attempts = []
    for path in folder.rglob("*.native.request.json"):
        for item in read(path).get("attempts", []):
            started = datetime.fromisoformat(item["started_at"])
            duration = item.get("elapsed_seconds")
            if duration is None or not any(begin <= started <= end for begin, end in windows):
                continue
            stage = path.parent.parent.name
            level = "subsection" if stage.startswith("subsection-") else "chapter" if stage.startswith("section-") else "paper" if stage == "paper" else "planning"
            kind = "review" if path.name.startswith("review-") else "paragraph_batch" if "paragraph-replacement-batches" in path.name else "paragraph_single" if "paragraph-replacement" in path.name else "writing_or_editing"
            attempts.append({"file": path.relative_to(folder).as_posix(), "stage": stage, "level": level,
                "kind": kind, "started_at": started.isoformat(), "seconds": duration,
                "http_status": item.get("http_status"), "usage": item.get("usage", {})})
    groups = {}
    for field in ("level", "kind", "stage"):
        groups[field] = {key: {"attempts": len(rows), "api_seconds": round(sum(r["seconds"] for r in rows), 3)}
            for key in sorted({r[field] for r in attempts})
            for rows in [[r for r in attempts if r[field] == key]]}
    events = []
    for row in attempts:
        start = datetime.fromisoformat(row["started_at"])
        events.extend([(start, 1), (start + timedelta(seconds=row["seconds"]), -1)])
    active, peak, occupied, previous = 0, 0, 0.0, None
    for at, change in sorted(events):
        if previous is not None and active:
            occupied += (at - previous).total_seconds()
        active += change
        peak = max(peak, active)
        previous = at
    review = read(folder / "review.json")
    length = read(folder / "writing-length-report.json")
    sections = read(folder / "sections.json")["final"]
    paragraphs = []
    for sid, body in sections.items():
        for number, paragraph in enumerate(re.split(r"\n\s*\n", body), 1):
            if paragraph.startswith("#"):
                continue
            plain = re.sub(r"\[근거:[^\]]+\]", "", paragraph)
            plain = re.sub(r"\s+", " ", plain).strip()
            if len(plain) >= 80:
                paragraphs.append({"section": sid, "block": number, "text": plain})
    counts = collections.Counter(p["text"] for p in paragraphs)
    duplicates = [{"occurrences": count, "text": text, "locations": [
        {"section": p["section"], "block": p["block"]} for p in paragraphs if p["text"] == text]}
        for text, count in counts.items() if count > 1]
    prefix_duplicates = []
    for i, left in enumerate(paragraphs):
        for right in paragraphs[i + 1:]:
            short, long = sorted((left, right), key=lambda p: len(p["text"]))
            if short["text"] != long["text"] and long["text"].startswith(short["text"]):
                prefix_duplicates.append({"excerpt": short["text"], "sections": [left["section"], right["section"]]})
    review_rounds = collections.Counter()
    for path in folder.glob("workflow/subsection-*/reviews.json"):
        review_rounds[sum("issues" in item for item in read(path))] += 1
    usage = []
    for path in folder.glob("workflow/*/*-evidence-usage.json"):
        summary = read(path).get("summary", {})
        usage.append({"file": path.relative_to(folder).as_posix(),
            "reused_batches": summary.get("reused_batches", 0), "reviewed_batches": summary.get("reviewed_batches", 0)})
    batches = []
    for path in folder.glob("workflow/*/*-paragraph-replacement-batches-v1-*-validation.json"):
        data = read(path)
        batches.append({"file": path.relative_to(folder).as_posix(),
            "accepted": len(data["accepted_slots"]), "fallback": len(data["fallback_slots"])})
    return {"run_dir": str(folder), "time_windows": [[a.isoformat(), b.isoformat()] for a, b in windows],
        "wall_seconds": round(sum((b - a).total_seconds() for a, b in windows), 3),
        "api_attempts": len(attempts), "api_seconds_sum": round(sum(r["seconds"] for r in attempts), 3),
        "api_occupied_wall_seconds": round(occupied, 3), "peak_inflight_attempts": peak,
        "api_overlap_seconds": round(sum(r["seconds"] for r in attempts) - occupied, 3),
        "failed_http_attempts": [r for r in attempts if r["http_status"] != 200],
        "tokens": {key: sum(r["usage"].get(key, 0) for r in attempts) for key in ("prompt_tokens", "completion_tokens")},
        "cached_prompt_tokens": sum(r["usage"].get("prompt_tokens_details", {}).get("cached_tokens", 0) for r in attempts),
        "groups": groups, "attempts": attempts,
        "narrative_chars": length["actual_final_chars"], "chapter_lengths": length["sections"],
        "subsection_lengths": length["subsections"], "composition_status": length["composition_status"],
        "content_status": review.get("content_status"), "editorial_status": review.get("editorial_status"),
        "required_content_coverage": review.get("required_content_coverage"),
        "reference_application": review.get("reference_application"),
        "content_warning_count": len(review.get("content_warnings", [])),
        "editorial_warning_count": len(review.get("editorial_warnings", [])),
        "final_editorial_issue_count": len(review.get("issues", [])),
        "subsection_review_rounds": dict(review_rounds), "paragraph_batches": batches,
        "incremental_usage": usage, "exact_duplicate_paragraphs": duplicates,
        "prefix_duplicate_paragraphs": prefix_duplicates,
        "limits": ["Warning counts include stage snapshots, not unique verified defects.",
            "Coverage comes from subsection model judgments; it is not independently measured factual accuracy.",
            "Prose duplicate checks cover exact text or full paragraph prefixes only."]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--new", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--baseline-job", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    evaluation = read(args.new / "evaluation-run.json")
    if evaluation["status"] != "completed":
        raise ValueError("The actual draft must finish before summarizing it.")
    # Connection attempts blocked by the sandbox are recorded separately, not
    # presented as model execution time or silently added to the benchmark.
    invocations = [i for i in evaluation["invocations"] if i["status"] == "completed"]
    windows = [(datetime.fromisoformat(i["started_at"]), datetime.fromisoformat(i["ended_at"])) for i in invocations]
    job = read(args.baseline_job)
    old_windows = [(datetime.fromisoformat(job["created_at"]), datetime.fromisoformat(job["updated_at"]))]
    result = {"new": summarize(args.new, windows), "baseline": summarize(args.baseline, old_windows),
        "same_research": read(args.new / "research.json") == read(args.baseline / "research.json"),
        "same_plan": read(args.new / "plan.json") == read(args.baseline / "plan.json"),
        "evaluation_invocations": evaluation["invocations"],
        "comparison_limit": "Single observed runs, not a controlled speed or accuracy benchmark. Baseline reused the introduction; the new run wrote it anew. Current writing policies can differ."}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    for name in ("baseline", "new"):
        row = result[name]
        print(name, {k: row[k] for k in ("wall_seconds", "api_attempts", "narrative_chars", "required_content_coverage", "content_warning_count", "editorial_warning_count")})
    print("Saved", args.output)


if __name__ == "__main__":
    main()
