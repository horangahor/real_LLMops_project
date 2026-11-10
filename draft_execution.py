"""Bounded drafting workers with ordered commits and caller-thread progress."""

import os
from collections import deque
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from queue import Empty, Queue


def setting(name, default, maximum):
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError as error:
        raise ValueError(f"{name}는 1~{maximum}의 정수여야 합니다.") from error
    if not 1 <= value <= maximum:
        raise ValueError(f"{name}는 1~{maximum}의 정수여야 합니다.")
    return value


def draft_workers():
    return setting("PAPER_DRAFT_WORKERS", 2, 8)


def ordered_drafts(function, inputs, progress=None):
    """Workers own stage files; the caller owns combined state and UI callbacks."""
    workers = draft_workers()
    if workers == 1:
        for item in inputs:
            yield function(item, progress)
        return
    messages = Queue()
    pending = deque()
    iterator = iter(inputs)
    def notify(*args):
        messages.put(args)
    def drain():
        while True:
            try:
                args = messages.get_nowait()
            except Empty:
                return
            if progress:
                progress(*args)
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="paper-draft") as pool:
        try:
            for _ in range(workers):
                item = next(iterator, None)
                if item is not None:
                    pending.append(pool.submit(function, item, notify))
            while pending:
                future = pending[0]
                while not future.done():
                    drain()
                    try:
                        future.result(timeout=.1)
                    except TimeoutError:
                        continue
                drain()
                pending.popleft()
                yield future.result()
                item = next(iterator, None)
                if item is not None:
                    pending.append(pool.submit(function, item, notify))
        finally:
            for future in pending:
                future.cancel()


class CacheOnlyEngine:
    def __init__(self, engine):
        self.engine = engine

    def call(self, *args, **kwargs):
        return self.engine.call(*args, **{**kwargs, "cache_only": True})
