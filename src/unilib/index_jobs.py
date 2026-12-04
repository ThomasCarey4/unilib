"""Background index jobs: one thread per library, polled by `index_status`.

Stdlib only, so serve.py can ask whether a job is running (the idle exit waits for it)
without importing the index stack.
"""
from __future__ import annotations

import contextvars
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

Work = Callable[[Callable[[int, int], None]], str]


@dataclass
class Job:
    id: str
    root: Path
    full: bool
    done: int = 0
    total: int = 0
    state: str = "running"  # running | ok | failed
    summary: str = ""
    finished: threading.Event = field(default_factory=threading.Event)


_lock = threading.Lock()
_jobs: dict[Path, Job] = {}  # latest job per library root


def start(root: Path, full: bool, work: Work) -> tuple[Job, bool]:
    """Run `work(progress)` for `root` in a thread, unless a job for `root` is already running:
    then return that one. `started` (second item) says which."""
    with _lock:
        cur = _jobs.get(root)
        if cur is not None and cur.state == "running":
            return cur, False
        job = Job(uuid.uuid4().hex[:12], root, full)
        _jobs[root] = job

    def progress(done: int, total: int) -> None:
        job.done, job.total = done, total

    def run() -> None:
        try:
            job.summary = work(progress)
            job.state = "ok"
        except Exception as e:  # reported through index_status, not raised
            job.summary = f"Index failed: {type(e).__name__}: {e}"
            job.state = "failed"
        finally:
            job.finished.set()

    ctx = contextvars.copy_context()  # keeps library_root() bound in the thread
    threading.Thread(target=ctx.run, args=(run,), name=f"index-{job.id}", daemon=True).start()
    return job, True


def get(job_id: str) -> Job | None:
    with _lock:
        return next((j for j in _jobs.values() if j.id == job_id), None)


def running() -> bool:
    with _lock:
        return any(j.state == "running" for j in _jobs.values())


def _reset() -> None:
    """Tests: wait for running jobs, then forget all."""
    for j in list(_jobs.values()):
        j.finished.wait(5)
    with _lock:
        _jobs.clear()
