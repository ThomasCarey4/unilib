import threading
from pathlib import Path

import pytest

from unilib import index_jobs


@pytest.fixture(autouse=True)
def clean():
    index_jobs._reset()
    yield
    index_jobs._reset()


def test_runs_reports_progress_and_finishes():
    gate = threading.Event()

    def work(progress):
        progress(1, 2)
        gate.wait(5)
        progress(2, 2)
        return "added 2"

    job, started = index_jobs.start(Path("/lib"), False, work)
    assert started and index_jobs.running()
    again, started2 = index_jobs.start(Path("/lib"), True, work)
    assert again is job and not started2  # single flight per library
    gate.set()
    assert job.finished.wait(5)
    assert (job.state, job.done, job.total, job.summary) == ("ok", 2, 2, "added 2")
    assert not index_jobs.running() and index_jobs.get(job.id) is job


def test_failure_is_recorded():
    def work(progress):
        raise RuntimeError("boom")

    job, _ = index_jobs.start(Path("/lib"), False, work)
    job.finished.wait(5)
    assert job.state == "failed" and job.summary == "Index failed: RuntimeError: boom"


def test_libraries_run_independently_and_unknown_id():
    hold = threading.Event()
    a, _ = index_jobs.start(Path("/a"), False, lambda p: hold.wait(5) and "a")
    b, started = index_jobs.start(Path("/b"), False, lambda p: "b")
    assert started and a is not b
    hold.set()
    a.finished.wait(5)
    assert index_jobs.get("nope") is None


def test_thread_sees_the_callers_library_root(tmp_path):
    from unilib.config import library_root, using_library

    with using_library(tmp_path):
        job, _ = index_jobs.start(tmp_path, False, lambda p: str(library_root()))
    job.finished.wait(5)
    assert job.summary == str(tmp_path.resolve())
