import pytest

from helpers import make_bib
from unilib import client_cli, zotero


def _config(tmp_path, webdav=True):
    pw = tmp_path / "pw"
    pw.write_text("hunter2\n")
    cfg = tmp_path / "client.toml"  # the path isolate_client points UNILIB_CLIENT_CONFIG at
    cfg.write_text(f'[papers]\nbib = "{tmp_path}/uni.bib"\nreports = "{tmp_path}/*/refs.bib"\n'
                   + (f'[webdav]\nurl = "http://dav:8091/"\nuser = "unilib"\npassword_file = "{pw}"\n' if webdav else ""))


def test_check_bib(tmp_path, capsys):
    bib = make_bib(tmp_path / "refs.bib", [{"key": "k", "type": "online", "title": "T"}])
    assert client_cli.main(["check-bib", str(bib)]) == 0
    assert "SKIPPED" in capsys.readouterr().out


def test_zotero_sync_report_uses_client_papers(tmp_path, capsys, monkeypatch):
    _config(tmp_path)
    calls = []
    monkeypatch.setattr(zotero, "sync_report", lambda papers, d, name=None, rpc=None: calls.append((papers.bib, d, name)) or
                        zotero.SyncResult("r", d / "main.aux", d / "refs.bib", ["a"], ["b"], False))
    assert client_cli.main(["zotero", "sync-report", str(tmp_path), "--name", "r"]) == 1  # missing keys → exit 1
    out = capsys.readouterr().out
    assert calls == [(tmp_path / "uni.bib", tmp_path, "r")] and "Not in Zotero: b" in out and "not tag" in out


def test_zotero_setup_registers_client_export(tmp_path, capsys, monkeypatch):
    _config(tmp_path)
    seen = []
    monkeypatch.setattr(zotero, "rpc", lambda *a, **k: seen.append(a))
    assert client_cli.main(["zotero", "setup"]) == 0
    assert seen == [("autoexport.add", "//Uni", "Better BibLaTeX", str(tmp_path / "uni.bib"), {}, False)]


def test_zotero_not_running(monkeypatch, capsys):
    def down(*a, **k):
        raise zotero.ZoteroError("Zotero is not running")
    monkeypatch.setattr(zotero, "rpc", down)
    assert client_cli.main(["zotero", "status"]) == 2
    assert "not running" in capsys.readouterr().err


def test_drop_puts_files_into_ingest(tmp_path, capsys, monkeypatch):
    _config(tmp_path)
    sent = []
    monkeypatch.setattr(client_cli, "put", lambda url, data, user, pw: sent.append((url, data, user, pw)) or 201)
    a = tmp_path / "slides (1).pdf"
    a.write_bytes(b"%PDF")
    b = tmp_path / "notes.txt"
    b.write_text("x")
    assert client_cli.main(["drop", str(a), str(b)]) == 1  # notes.txt is refused
    assert sent == [("http://dav:8091/_ingest/slides%20%281%29.pdf", b"%PDF", "unilib", "hunter2")]
    cap = capsys.readouterr()
    assert "dropped slides (1).pdf" in cap.out and "skipped" in cap.err


def test_drop_needs_webdav_config(tmp_path, capsys):
    _config(tmp_path, webdav=False)
    f = tmp_path / "a.pdf"
    f.write_bytes(b"%PDF")
    assert client_cli.main(["drop", str(f)]) == 2
    assert "[webdav] needs" in capsys.readouterr().err


def test_client_imports_nothing_heavy():
    import subprocess
    import sys
    code = ("import sys, unilib.client_cli, unilib.local_server; "
            "bad = [m for m in ('torch', 'numpy', 'pymupdf', 'transformers', 'unilib.search', 'unilib.index') "
            "if m in sys.modules]; assert not bad, bad")
    subprocess.run([sys.executable, "-c", code], check=True)


def _fake_server(states):
    from mcp.server.mcpserver import MCPServer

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
    import contextlib

    from mcp import Client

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
    assert capsys.readouterr().out == "job j1 started\n[0/3]\n[2/3]\nadded 3, updated 0\n"
    assert seen == [("http://h/mcp", "t")]


def test_index_failure_exits_1(tmp_path, capsys, monkeypatch):
    _use(monkeypatch, tmp_path, _fake_server(["failed\nIndex failed: RuntimeError: x"]))
    assert client_cli.main(["index"]) == 1
    assert "Index failed" in capsys.readouterr().out


def test_index_unknown_job_exits_1(tmp_path, monkeypatch):
    _use(monkeypatch, tmp_path, _fake_server(["unknown job j1 (server restarted?)"]))
    assert client_cli.main(["index"]) == 1


def test_index_unknown_library_exits_2(tmp_path, capsys, monkeypatch):
    _use(monkeypatch, tmp_path, _fake_server([]))
    assert client_cli.main(["index", "--library", "nope"]) == 2
    assert "unknown library nope" in capsys.readouterr().err


def test_index_unreachable_server_exits_1(tmp_path, capsys, monkeypatch):
    import contextlib

    _use(monkeypatch, tmp_path, _fake_server([]))

    @contextlib.asynccontextmanager
    async def refused(url, token):
        raise ExceptionGroup("unhandled errors in a TaskGroup", [ConnectionError("401 Unauthorized")])
        yield

    monkeypatch.setattr(client_cli, "_open_client", refused)
    assert client_cli.main(["index"]) == 1
    assert "cannot reach the unilib server at http://h/mcp: 401 Unauthorized" in capsys.readouterr().err
