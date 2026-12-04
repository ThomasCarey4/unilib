# Index Progress in the Claude Code Statusline — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Indexing runs as a background job on the server, and `unilib-client index` follows it locally, printing `[done/total]`. Run under `cc-progress` in background Bash, that fills the statusline circle and wakes Claude on exit.

**Architecture:** `index_library` gains a `progress(done, total)` callback. A small stdlib-only `index_jobs` module runs one index thread per library and tracks its state. New MCP tools `index_start` / `index_status` expose the job; `index` becomes start-and-wait. The HTTP `Gate` counts a running job as activity, so the idle exit waits for it. The client CLI talks MCP (`mcp.Client` over streamable HTTP with the bearer token) and polls.

**Tech Stack:** Python 3.14, mcp 2.3 (`mcp.Client`, `mcp.client.streamable_http.streamable_http_client`, `httpx2`), pytest, Nix Home Manager module (`nix/client.nix`).

Spec: `docs/superpowers/specs/2026-12-04-index-progress-design.md`.

## Global Constraints

- `index` tool keeps its signature and output text: `added A, updated U, removed R, unchanged N, pages indexed P, errors E` plus up to 30 note lines; on exception `Index failed: <Type>: <msg>`.
- At most one index job per library at a time; starting while one runs returns the running job.
- Client progress lines are exactly `[done/total]` (cc-progress parses this with no flags).
- `unilib-client` must keep importing nothing from the `server` extra.
- `unilib-client index`: exit 0 on ok, 1 on failed/unknown job/connection lost >30 s, 2 on config errors (existing `main` handler).
- Poll interval 2 s.
- Run tests with `uv run pytest -q` from the repo root.

---

### Task 1: progress callback in `index_library`

**Files:**
- Modify: `src/unilib/index.py` (`index_library`, ~line 349 to the lessons loop ~line 497)
- Test: `tests/test_index.py`

**Interfaces:**
- Produces: `index_library(root, embedder, full=False, log=print, progress: Callable[[int, int], None] | None = None) -> IndexStats`. `progress(0, total)` is called once before the first file, then `progress(done, total)` after every file, paper entry and lesson visited (indexed, unchanged, errored or skipped). The last call has `done == total`.

- [ ] **Step 1: Write the failing test** (append to `tests/test_index.py`; reuse its existing imports of `make_pdf`, `FakeEmbedder`, `SCI`, `KRR`, `index_library`. Add any missing ones.)

```python
def test_progress_counts_every_file(lib):
    make_pdf(lib / SCI / "L01_A.pdf", ["alpha"])
    make_pdf(lib / SCI / "L02_B.pdf", ["beta"])
    make_pdf(lib / KRR / "L01_C.pdf", ["gamma"])
    calls = []
    index_library(lib, FakeEmbedder(), log=lambda _: None, progress=lambda d, t: calls.append((d, t)))
    assert calls[0] == (0, 3) and calls[-1] == (3, 3)
    assert [d for d, _ in calls] == [0, 1, 2, 3]
    calls.clear()  # second run: all unchanged, still counted
    index_library(lib, FakeEmbedder(), log=lambda _: None, progress=lambda d, t: calls.append((d, t)))
    assert calls[-1] == (3, 3)
```

- [ ] **Step 2: Run it, expect FAIL** — `uv run pytest -q tests/test_index.py::test_progress_counts_every_file` → `TypeError: ... unexpected keyword argument 'progress'`.

- [ ] **Step 3: Implement.** In `index_library`:

  1. Add the parameter: `log: Callable[[str], None] = print, progress: Callable[[int, int], None] | None = None) -> IndexStats:`
  2. Just before `for module in modules:`, build the work lists up front and a ticker:

```python
        docs = [(pdf, module) for module in modules for pdf in module_docs(root, module)]
        papers = load_papers(root)
        found = _paper_entries(papers, log) if papers is not None else None
        lesson_paths = load_lessons(root)
        total = len(docs) + (len(found[0]) if found else 0) + len(lesson_paths)
        done = 0

        def tick() -> None:
            nonlocal done
            done += 1
            if progress:
                progress(done, total)

        if progress:
            progress(0, total)
```

  3. Replace the three loops so each item calls `tick()` once, whatever path it takes. Keep the bodies otherwise unchanged:

```python
        for pdf, module in docs:
            rel = pdf.relative_to(root).as_posix()
            index_one(pdf, rel, module.code, src=doc_source(sources, pdf, rel))
            tick()

        if papers is not None:
            if found is None:
                seen.update(rel for rel, row in existing.items() if row["module"] == PAPERS)
            else:
                entries, tags = found
                for entry in entries:
                    try:
                        pdf = pdf_for(entry)
                        if pdf is None:
                            continue
                        rel = paper_rel(papers, pdf)  # zotero:storage/…, relative to zotero_dir
                        if rel in seen:
                            log(f"skipped {entry.key}: same PDF as another entry ({rel})")
                            continue
                        meta = _PaperMeta(entry.key, entry.year, "; ".join(entry.authors),
                                          ",".join(sorted(tags.get(entry.key, ()))))
                        index_one(pdf, rel, PAPERS, entry, meta)
                    finally:
                        tick()

        lesson_ids: set[str] = set()
        for path in lesson_paths:
            try:
                try:
                    les = parse_lesson(path)
                except ValueError as e:
                    log(f"skipped lesson {path}: {e}")
                    continue
                if les.id in lesson_ids:
                    log(f"skipped lesson {path}: duplicate lesson id {les.id}")
                    continue
                lesson_ids.add(les.id)
                index_one(path, str(path), LESSONS, meta=_PaperMeta(les.id, les.year, "", "", les.project),
                          src=SourceMeta(version=les.versions or None, superseded=les.superseded), lesson=les)
            finally:
                tick()
```

  Remove the old `papers = load_papers(root)` / `found = _paper_entries(papers, log)` lines inside the papers block. They are now computed above. `_paper_entries` must still be called exactly once per run, because it logs.

- [ ] **Step 4: Run** `uv run pytest -q tests/test_index.py` → all PASS.

- [ ] **Step 5: Commit**

```bash
git add src/unilib/index.py tests/test_index.py
git commit -m "feat(index): progress callback counting every file visited"
```

---

### Task 2: job runner and idle gate

**Files:**
- Create: `src/unilib/index_jobs.py`
- Modify: `src/unilib/serve.py` (`Gate.__init__`, `Gate.idle_for`, `serve_http`)
- Test: `tests/test_index_jobs.py` (new), `tests/test_serve.py`

**Interfaces:**
- Produces (`unilib.index_jobs`, stdlib only):
  - `@dataclass class Job: id: str; root: Path; full: bool; done: int = 0; total: int = 0; state: str = "running"  # running | ok | failed; summary: str = ""; finished: threading.Event`
  - `start(root: Path, full: bool, work: Callable[[Callable[[int, int], None]], str]) -> tuple[Job, bool]`: returns `(job, started)`, where `started=False` means a job for `root` was already running and is returned. `work(progress)` returns the summary text; an exception makes state `failed` with summary `Index failed: <Type>: <msg>`.
  - `get(job_id: str) -> Job | None`: the job with that id among the latest per library.
  - `running() -> bool`: whether any job is running.
  - `_reset() -> None`: test helper, clears all jobs.
- Produces (`unilib.serve`): `Gate(app, token, clock=time.monotonic, busy: Callable[[], bool] = lambda: False)`. `idle_for()` returns 0 while `busy()`.

- [ ] **Step 1: Write the failing tests** — `tests/test_index_jobs.py`:

```python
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
```

Append to `tests/test_serve.py`:

```python
def test_idle_exit_waits_for_busy_jobs():
    now = [0.0]
    busy = [True]
    gate = Gate(None, None, clock=lambda: now[0], busy=lambda: busy[0])
    now[0] = 1000.0
    assert gate.idle_for() == 0.0
    busy[0] = False
    now[0] = 1500.0
    assert gate.idle_for() == 500.0  # idle counts from the last busy observation
```

- [ ] **Step 2: Run, expect FAIL** — `uv run pytest -q tests/test_index_jobs.py tests/test_serve.py` → `ImportError` / `unexpected keyword argument 'busy'`.

- [ ] **Step 3: Implement** `src/unilib/index_jobs.py`:

```python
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
    """Start `work` for `root` in a thread unless a job for it is running (then return that one)."""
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
        except Exception as e:  # noqa: BLE001 — reported to the client, not raised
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
    for j in list(_jobs.values()):
        j.finished.wait(5)
    with _lock:
        _jobs.clear()
```

In `src/unilib/serve.py`:

```python
    def __init__(self, app, token: str | None, clock: Callable[[], float] = time.monotonic,
                 busy: Callable[[], bool] = lambda: False):
        ...
        self._busy = busy

    def idle_for(self) -> float:
        if self._inflight or self._busy():
            self._last = self._clock()  # idle time counts from when the job ends
            return 0.0
        return self._clock() - self._last
```

Update the docstring: "...records activity, so `idle_for` is 0 while a request is in flight or `busy()` (an index job) is true." In `serve_http`: `from . import index_jobs` and `gate = Gate(app, token, busy=index_jobs.running)`.

- [ ] **Step 4: Run** `uv run pytest -q tests/test_index_jobs.py tests/test_serve.py` → PASS.

- [ ] **Step 5: Commit**

```bash
git add src/unilib/index_jobs.py src/unilib/serve.py tests/test_index_jobs.py tests/test_serve.py
git commit -m "feat(serve): background index jobs; idle exit waits for a running job"
```

---

### Task 3: `index_start` / `index_status` MCP tools

**Files:**
- Modify: `src/unilib/ingest_tools.py` (the `index` tool, ~line 183)
- Test: `tests/test_ingest_tools.py`

**Interfaces:**
- Consumes: `index_jobs.start/get` (Task 2), `index_library(..., progress=)` (Task 1).
- Produces MCP tools (on every library server, via `build_servers`):
  - `index_start(full: bool = False) -> str`: first line `job <id> started` or `job <id> already running`.
  - `index_status(job: str) -> str`: `running [done/total]` while running; `ok\n<summary>` or `failed\n<summary>` when finished; `unknown job <id> (server restarted?)` otherwise.
  - `index(full=False) -> str`: unchanged output (the summary only).

- [ ] **Step 1: Write the failing test** (append to `tests/test_ingest_tools.py`):

```python
import re

from unilib import index_jobs


def test_index_start_and_status(lib):
    make_pdf(lib / SCI / "L01_A.pdf", ["alpha"])
    started = text("index_start")
    job = re.match(r"job (\w+) (started|already running)", started)[1]
    index_jobs.get(job).finished.wait(10)
    status = text("index_status", {"job": job})
    assert status.startswith("ok\nadded 1, updated 0, removed 0")
    assert text("index_status", {"job": "zzz"}).startswith("unknown job zzz")


def test_index_failure_text_unchanged(lib, monkeypatch):
    from unilib import ingest_tools

    def boom(*a, **k):
        raise RuntimeError("disk")

    monkeypatch.setattr(ingest_tools, "index_library", boom)
    assert text("index") == "Index failed: RuntimeError: disk"
```

- [ ] **Step 2: Run, expect FAIL** — `uv run pytest -q tests/test_ingest_tools.py -k "index_start or failure_text"` → tool `index_start` not found.

- [ ] **Step 3: Implement.** Replace the `index` tool in `ingest_tools.py` with:

```python
from . import index_jobs


def _index_work(root: Path, full: bool):
    def work(progress) -> str:
        log: list[str] = []
        embedder = _get_embedder()
        with _lock:
            s = index_library(root, embedder, full=full, log=log.append, progress=progress)
        notes = [ln for ln in log if not ln.startswith("indexed ")]  # errors, removals, rebuilds, skips
        out = (f"added {s.added}, updated {s.updated}, removed {s.removed}, unchanged {s.unchanged}, "
               f"pages indexed {s.pages}, errors {s.errors}")
        return "\n".join([out, *notes[:30]] + ([f"… {len(notes) - 30} more"] if len(notes) > 30 else []))
    return work


def _start(full: bool) -> tuple[index_jobs.Job, bool]:
    root = library_root().resolve()
    return index_jobs.start(root, full, _index_work(root, full))


@mcp.tool()
def index(full: bool = False) -> str:
    """Index new and changed library files so search sees them (after ingest_place/ingest_split).
    Blocks until done. Prefer `unilib-client index` in a background shell, which shows progress.

    Args:
        full: rebuild the whole index (slow; only when asked)
    """
    job, _ = _start(full)
    job.finished.wait()
    return job.summary


@mcp.tool()
def index_start(full: bool = False) -> str:
    """Start indexing in the background and return a job id for `index_status`. If a job is
    already running for this library, returns that one.

    Args:
        full: rebuild the whole index (slow; only when asked)
    """
    job, started = _start(full)
    return f"job {job.id} {'started' if started else 'already running'}"


@mcp.tool()
def index_status(job: str) -> str:
    """Progress of an index job: `running [done/total]`, or `ok`/`failed` and the summary."""
    j = index_jobs.get(job)
    if j is None:
        return f"unknown job {job} (server restarted?)"
    if j.state == "running":
        return f"running [{j.done}/{j.total}]"
    return f"{j.state}\n{j.summary}"
```

Note `library_root()` resolves in the tool call (bound by `_bound`). `start` copies the context into the thread too.

Add `index_jobs._reset()` to the autouse fixture `fake_models` in `tests/test_ingest_tools.py` (after `yield`), so jobs never leak between tests:

```python
@pytest.fixture(autouse=True)
def fake_models(monkeypatch):
    monkeypatch.setattr(server, "_embedder", FakeEmbedder())
    monkeypatch.setattr(server.search_mod, "DEFAULT_RANK", server.search_mod.RankConfig(and_first=True))
    yield
    index_jobs._reset()
```

- [ ] **Step 4: Run** `uv run pytest -q` (whole suite: `test_server.py` / `test_multi_library.py` may list tools) → PASS. If a test asserts an exact tool list, add `index_start`, `index_status` to it.

- [ ] **Step 5: Commit**

```bash
git add src/unilib/ingest_tools.py tests/
git commit -m "feat(mcp): index_start and index_status; index waits on the job"
```

---

### Task 4: `unilib-client index`

**Files:**
- Modify: `src/unilib/config.py` (after `client_webdav`), `src/unilib/client_cli.py`
- Test: `tests/test_client_cli.py`, `tests/test_config.py`

**Interfaces:**
- Produces: `config.ServerConfig(url: str, token_file: Path, libraries: dict[str, str])` and `config.client_server(path=None) -> ServerConfig`, reading `client.toml`:

```toml
[server]
url = "http://host:8095/mcp"
token_file = "/run/secrets/unilib_mcp_token"
[server.libraries]
unilib-eng = "http://host:8095/eng/mcp"
```

  `ServerConfig.endpoint(name: str | None) -> str`: `None` gives `url`; otherwise `libraries[name]`, else `libraries["unilib-" + name]`, else `ValueError(f"unknown library {name}; known: …")`.
- Produces: `client_cli.cmd_index(args)` and `client_cli._open_client(url, token)`, an async context manager yielding an `mcp.Client`. Tests monkeypatch it.

- [ ] **Step 1: Write the failing tests.** `tests/test_config.py`:

```python
from unilib.config import client_server


def test_client_server(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text('[server]\nurl = "http://h/mcp"\ntoken_file = "/t"\n[server.libraries]\nunilib-eng = "http://h/eng/mcp"\n')
    s = client_server(cfg)
    assert s.endpoint(None) == "http://h/mcp"
    assert s.endpoint("eng") == s.endpoint("unilib-eng") == "http://h/eng/mcp"
    with pytest.raises(ValueError, match="unknown library x"):
        s.endpoint("x")
```

(add `import pytest` if missing.) `tests/test_client_cli.py`:

```python
import contextlib

from mcp import Client
from mcp.server.mcpserver import MCPServer


def _fake_server(states):
    m = MCPServer("fake")
    it = iter(states)

    @m.tool()
    def index_start(full: bool = False) -> str:
        return "job j1 started"

    @m.tool()
    def index_status(job: str) -> str:
        return next(it)

    return m


def _use(monkeypatch, tmp_path, server):
    tok = tmp_path / "tok"
    tok.write_text("t\n")
    (tmp_path / "client.toml").write_text(f'[server]\nurl = "http://h/mcp"\ntoken_file = "{tok}"\n')
    seen = []

    @contextlib.asynccontextmanager
    async def fake_open(url, token):
        seen.append((url, token))
        async with Client(server) as c:
            yield c

    monkeypatch.setattr(client_cli, "_open_client", fake_open)
    monkeypatch.setattr(client_cli, "POLL_S", 0)
    return seen


def test_index_prints_progress_and_summary(tmp_path, capsys, monkeypatch):
    seen = _use(monkeypatch, tmp_path, _fake_server(
        ["running [0/3]", "running [0/3]", "running [2/3]", "ok\nadded 3, updated 0"]))
    assert client_cli.main(["index"]) == 0
    out = capsys.readouterr().out
    assert out == "job j1 started\n[0/3]\n[2/3]\nadded 3, updated 0\n"
    assert seen == [("http://h/mcp", "t")]


def test_index_failure_exits_1(tmp_path, capsys, monkeypatch):
    _use(monkeypatch, tmp_path, _fake_server(["failed\nIndex failed: RuntimeError: x"]))
    assert client_cli.main(["index"]) == 1
    assert "Index failed" in capsys.readouterr().out


def test_index_unknown_job_exits_1(tmp_path, capsys, monkeypatch):
    _use(monkeypatch, tmp_path, _fake_server(["unknown job j1 (server restarted?)"]))
    assert client_cli.main(["index"]) == 1
```

(`isolate_client` in conftest already points `UNILIB_CLIENT_CONFIG` at `tmp_path / "client.toml"`. Check it does; `_config` in this file relies on it.)

- [ ] **Step 2: Run, expect FAIL** — `uv run pytest -q tests/test_config.py tests/test_client_cli.py` → ImportError `client_server`.

- [ ] **Step 3: Implement.** `config.py`:

```python
@dataclass(frozen=True)
class ServerConfig:
    url: str  # the main library's MCP endpoint
    token_file: Path
    libraries: dict[str, str]  # other libraries' endpoints, by MCP server name (unilib-eng)

    def endpoint(self, name: str | None) -> str:
        if name is None:
            return self.url
        for key in (name, f"unilib-{name}"):
            if key in self.libraries:
                return self.libraries[key]
        raise ValueError(f"unknown library {name}; known: {', '.join(sorted(self.libraries)) or 'none'}")


def client_server(path: Path | None = None) -> ServerConfig:
    data, path = _client_toml(path)
    s = data.get("server")
    if not s or not all(s.get(k) for k in ("url", "token_file")):
        raise ValueError(f"{path}: [server] needs url and token_file")
    return ServerConfig(s["url"], Path(s["token_file"]).expanduser(), dict(s.get("libraries", {})))
```

`client_cli.py`. Update the module docstring to mention `[server]` for `index`, and add:

```python
import asyncio
import contextlib
import time

from .config import client_papers, client_server, client_webdav

POLL_S = 2.0
LOST_S = 30.0  # give up after this long without reaching the server


@contextlib.asynccontextmanager
async def _open_client(url: str, token: str):
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=30) as http:
        async with Client(streamable_http_client(url, http_client=http)) as c:
            yield c


def _text(result) -> str:
    return "\n".join(getattr(c, "text", "") for c in result.content).strip()


async def _follow(url: str, token: str, full: bool) -> int:
    async with _open_client(url, token) as c:
        started = _text(await c.call_tool("index_start", {"full": full}))
        print(started, flush=True)
        job = started.split()[1]
        last, lost_since = None, None
        while True:
            try:
                status = _text(await c.call_tool("index_status", {"job": job}))
                lost_since = None
            except Exception as e:  # noqa: BLE001 — network blip: retry for LOST_S
                lost_since = lost_since or time.monotonic()
                if time.monotonic() - lost_since > LOST_S:
                    print(f"lost the server: {e}", file=sys.stderr)
                    return 1
                await asyncio.sleep(POLL_S)
                continue
            head, _, rest = status.partition("\n")
            if head.startswith("running"):
                prog = head.removeprefix("running ").strip()
                if prog != last:
                    print(prog, flush=True)
                    last = prog
                await asyncio.sleep(POLL_S)
                continue
            if head in ("ok", "failed"):
                print(rest, flush=True)
                return 0 if head == "ok" else 1
            print(status, file=sys.stderr)  # unknown job
            return 1


def cmd_index(args) -> int:
    """Index the server's library and follow the job, printing [done/total]."""
    srv = client_server()
    token = srv.token_file.read_text().strip()
    return asyncio.run(_follow(srv.endpoint(args.library), token, args.full))
```

Parser (in `build_parser`, after `drop`):

```python
    s = sub.add_parser("index", help="index the server's library, printing [done/total] (for cc-progress)")
    s.add_argument("--library", help="another library on the server, e.g. eng (default: the main one)")
    s.add_argument("--full", action="store_true", help="rebuild the whole index (slow)")
    s.set_defaults(func=cmd_index)
```

Check `httpx2` is importable from the client package (it comes with `mcp`). If `Client`'s `call_tool` raises on a tool error rather than returning `is_error`, `_text` still covers both, because the tools return strings.

- [ ] **Step 4: Run** `uv run pytest -q` → PASS. Also smoke-test against a local server, if one starts without models in this env: `uv run --extra server unilib-mcp --help` to find the flags, then skip if it needs models.

- [ ] **Step 5: Commit**

```bash
git add src/unilib/config.py src/unilib/client_cli.py tests/test_config.py tests/test_client_cli.py
git commit -m "feat(client): unilib-client index follows the server's index job"
```

---

### Task 5: Home Manager `[server]`, skills, docs

**Files:**
- Modify: `nix/client.nix` (config block, ~line 130), `skills/ingest/SKILL.md` (step 7), `skills/lesson/SKILL.md` (step 7), `README.md`, `client.example.toml`

- [ ] **Step 1: HM module.** In `config = lib.mkIf cfg.enable {`, add:

```nix
    programs.unilib-client.settings.server = lib.mkIf cfg.claudeCode.register {
      url = cfg.claudeCode.serverUrl;
      token_file = cfg.claudeCode.tokenFile;
      libraries = lib.mapAttrs (_: l: l.url) cfg.claudeCode.extraLibraries;
    };
```

Update the `settings` description to `([papers], [webdav]; [server] is filled in from claudeCode)`.

- [ ] **Step 2: Skills.** `skills/ingest/SKILL.md` step 7 becomes:

```markdown
7. **Index:** with Bash, in the background (`run_in_background`), run
   `cc-progress -l index -- unilib-client index` (add `--library eng` for the engineering library).
   It prints `[done/total]`, which the statusline shows as a progress circle; you are woken when it
   exits. Tell the user it is indexing, then report the summary it prints. If Bash or
   `unilib-client` is not available, run the `index` tool instead (it blocks until done).
```

`skills/lesson/SKILL.md` step 7: replace `or the user can run \`index\` on \`unilib-eng\`` with `or you can run \`cc-progress -l index -- unilib-client index --library eng\` in a background shell (the \`index\` tool on \`unilib-eng\` if there is no shell)`.

- [ ] **Step 3: Docs.** `client.example.toml`: add the `[server]` example from Task 4. `README.md`: in the client section, add one paragraph:

```markdown
`unilib-client index [--library eng] [--full]` starts an index job on the server and follows it,
printing `[done/total]`; the `index_start` / `index_status` tools behind it are what the MCP `index`
tool waits on. It reads `[server]` (url, token_file, libraries) from `client.toml`, which the Home
Manager module fills in from `claudeCode`.
```

- [ ] **Step 4: Check the module evaluates.** `nix flake check` (or this repo's check command in CLAUDE.md), then `uv run pytest -q`.

- [ ] **Step 5: Commit**

```bash
git add nix/client.nix skills README.md client.example.toml
git commit -m "feat(client): [server] in client.toml; skills index through unilib-client"
```

---

### Task 6: roll out from `~/.nix-conf` (manual / main session)

- [ ] Push unilib (ask the user first; the CLAUDE.md git rules forbid pushing unasked).
- [ ] `cd ~/.nix-conf && nix flake update unilib`, then `nix flake check` and eval `homeConfigurations."tcarey@<host>"` for each client host.
- [ ] Commit `flake.lock` (`chore(flake): bump unilib (index progress)`).
- [ ] The user switches desktop-tc (server) and the client hosts' Home Manager.
- [ ] Live check: `cc-progress -l index -- unilib-client index --library eng` in background Bash. The statusline circle shows, and Claude is woken with the summary.
