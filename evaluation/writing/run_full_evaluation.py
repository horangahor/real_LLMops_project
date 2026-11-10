"""Run the current full drafting pipeline on a verified saved evidence snapshot."""

import argparse
import hashlib
import json
import os
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE))

from document_parse import write_json
from paper_draft_agent import load_paper_structure
from planned_paper import PlannedPaper
from config import SOLAR_MODEL


def now():
    return datetime.now(timezone.utc).isoformat()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--generate", action="store_true", required=True)
    parser.add_argument("--source-run", required=True)
    parser.add_argument("--run-name", required=True)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    source = (BASE / args.source_run).resolve()
    root = BASE / "draft_history/planned"
    folder = (root / "generic" / args.run_name).resolve()
    if not source.is_relative_to(root) or folder.parent != root / "generic" or source == folder:
        raise ValueError("Use a separate application-owned run folder.")
    metadata_path = folder / "evaluation-run.json"
    if folder.exists() and not (args.resume and metadata_path.is_file()):
        raise ValueError("The evaluation folder already exists; use --resume for its checkpoints.")
    pointer = json.loads((root / "latest.json").read_text(encoding="utf-8"))
    if args.resume:
        record = json.loads(metadata_path.read_text(encoding="utf-8"))
        if Path(record["source_run"]) != source:
            raise ValueError("Resume must use the same source snapshot.")
        expected = record["source_research_sha256"]
    else:
        if Path(pointer["run_dir"]).resolve() != source:
            raise ValueError("The requested source must be the verified latest snapshot on first launch.")
        expected = pointer["research_sha256"]
        record = {"source_run": str(source), "source_research_sha256": expected,
                  "previous_latest": pointer, "created_at": now(), "invocations": []}
    data = (source / "research.json").read_bytes()
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("The saved research snapshot checksum does not match.")
    research = json.loads(data)
    reference = load_paper_structure()
    settings = {"PAPER_DRAFT_WORKERS": "2", "PAPER_PARAGRAPH_BATCH_SIZE": "3", "PAPER_INCREMENTAL_REVIEW": "1"}
    os.environ.update(settings)
    invocation = {"started_at": now(), "status": "running", "model": SOLAR_MODEL,
        "settings": settings, "target_chars": 30000, "fact_count": len(research["facts"]),
        "evidence_collection": "reuse verified snapshot; no extraction calls",
        "planning": "exact-input cache reuse allowed; otherwise current planner",
        "drafting": "fresh stage folders on first launch; own checkpoints on explicit resume",
        "code_sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in BASE.glob("*.py")},
        "writing_policy_sha256": hashlib.sha256((BASE / "writing_policy.json").read_bytes()).hexdigest()}
    record["invocations"].append(invocation)
    record["status"] = "running"
    write_json(metadata_path, record)
    started = time.perf_counter()

    def progress(percent, message):
        event = {"at": now(), "elapsed_seconds": round(time.perf_counter() - started, 3),
                 "progress": percent, "message": message}
        with (folder / "evaluation-progress.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event, ensure_ascii=False) + "\n")
        print(json.dumps(event, ensure_ascii=False), flush=True)

    print("RUN_DIR=" + str(folder), flush=True)
    try:
        result = PlannedPaper(BASE).run(research, reference, "generic", folder,
                                       progress=progress, writing_target_chars=30000)
        invocation.update(status="completed", output_md_path=result["metrics"]["output_md_path"])
    except BaseException as error:
        invocation.update(status="failed", error_type=type(error).__name__, error=str(error))
        (folder / "evaluation-failure.txt").write_text(traceback.format_exc(), encoding="utf-8")
        raise
    finally:
        invocation.update(ended_at=now(), elapsed_seconds=round(time.perf_counter() - started, 3))
        record["status"] = invocation["status"]
        record["total_active_seconds"] = round(sum(i.get("elapsed_seconds", 0) for i in record["invocations"]), 3)
        write_json(metadata_path, record)
        print(json.dumps({"status": record["status"], "total_active_seconds": record["total_active_seconds"]}), flush=True)


if __name__ == "__main__":
    main()
