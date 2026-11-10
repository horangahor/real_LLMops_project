"""Bounded workers for A-mode calls; commits and UI callbacks stay on the caller."""

import os
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from document_parse import write_json_optional


def worker_count():
    value = os.environ.get("REQUIREMENT_WORKERS", "2")
    try:
        workers = int(value)
    except ValueError as error:
        raise ValueError("REQUIREMENT_WORKERS는 1~8의 정수여야 합니다.") from error
    if not 1 <= workers <= 8:
        raise ValueError("REQUIREMENT_WORKERS는 1~8의 정수여야 합니다.")
    return workers


class WorkerEngine:
    """Do not invoke Streamlit or mutate shared progress from a pool thread."""

    evidence_progress = None

    def __init__(self, engine):
        self.engine = engine

    def __getattr__(self, name):
        return getattr(self.engine, name)


def ordered_results(function, inputs, workers=None):
    """Keep at most workers jobs outstanding, yielding in deterministic input order."""
    workers = worker_count() if workers is None else workers
    if workers == 1:
        for item in inputs:
            yield function(item)
        return
    iterator = iter(inputs)
    pending = deque()
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="requirement") as pool:
        try:
            for _ in range(workers):
                item = next(iterator, None)
                if item is not None:
                    pending.append(pool.submit(function, item))
            while pending:
                yield pending.popleft().result()
                item = next(iterator, None)
                if item is not None:
                    pending.append(pool.submit(function, item))
        finally:
            for future in pending:
                future.cancel()


@contextmanager
def timed_stage(folder, name, workers):
    """One file per invocation; resume/cache time is not presented as cold latency."""
    started = time.perf_counter()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    row = {"stage": name, "started_at": stamp, "workers": workers,
           "includes_cache_reads": True, "status": "failed"}
    try:
        yield row
        row["status"] = "completed"
    finally:
        row["elapsed_seconds"] = round(time.perf_counter() - started, 3)
        write_json_optional(Path(folder) / "performance" / f"{stamp}-{name}.json", row)
