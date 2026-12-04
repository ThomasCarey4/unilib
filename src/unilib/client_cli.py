"""unilib-client: commands that act on this machine (Zotero, report .bib files, WebDAV uploads).

Imports nothing heavy, so it installs without the `server` extra. Paths come from the client
config (`~/.config/unilib/client.toml`, or $UNILIB_CLIENT_CONFIG): [papers] for Zotero, [webdav]
for `drop`, [server] for `index`.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import zotero
from .bibcheck import check_bib, format_report
from .config import client_papers, client_server, client_webdav

DROP_SUFFIXES = {".pdf", ".pptx", ".ipynb"}
POLL_S = 2.0
LOST_S = 30.0  # give up after this long without reaching the server


def cmd_check_bib(args) -> int:
    print(format_report(check_bib(client_papers(), args.file)))
    return 0


def cmd_zotero_setup(args) -> int:
    bib = zotero.setup(client_papers(), rpc=zotero.rpc)
    print(f"Zotero collection Uni auto-exports to {bib} (on this machine)")
    return 0


def cmd_zotero_sync(args) -> int:
    res = zotero.sync_report(client_papers(), args.dir, args.name, rpc=zotero.rpc)
    print(f"Uni/{res.name}: {len(res.cited)} cited keys from {res.aux}; refs.bib → {res.bib}")
    if not res.tagged:
        print("note: refs.bib is outside [papers] reports (or --name differs from the folder): "
              "the index will not tag papers with this report")
    else:
        print("commit and push refs.bib and .unilib-report with the report so the server's index tags its papers")
    if res.missing:
        print("Not in Zotero: " + ", ".join(res.missing))
        return 1
    return 0


def cmd_zotero_find(args) -> int:
    for r in zotero.find(client_papers(), args.terms, rpc=zotero.rpc):
        print(f"@{r.citekey} · {r.year or 'n.d.'} · {r.title} · "
              f"{'in Uni' if r.in_uni else 'not in Uni'} · {'PDF' if r.has_pdf else 'no PDF'}")
    return 0


def cmd_zotero_status(args) -> int:
    v = zotero.rpc("api.ready")
    print(f"Zotero {v.get('zotero')} · Better BibTeX {v.get('betterbibtex')}")
    papers = client_papers()
    print(f"Uni export: {papers.bib} ({'present' if papers.bib.is_file() else 'MISSING'})")
    print(f"reports ({papers.reports_glob or 'no glob'}): " + (", ".join(r.name for r in papers.reports()) or "none"))
    return 0


def put(url: str, data: bytes, user: str, password: str, timeout: float = 300) -> int:
    auth = base64.b64encode(f"{user}:{password}".encode()).decode()
    req = urllib.request.Request(url, data, method="PUT", headers={"Authorization": f"Basic {auth}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status


def cmd_drop(args) -> int:
    """Upload files to the server's _ingest/ for the /ingest workflow."""
    dav = client_webdav()
    password = dav.password_file.read_text().strip()
    errors = 0
    for f in args.files:
        if not f.is_file() or f.suffix.lower() not in DROP_SUFFIXES:
            print(f"skipped {f}: not a PDF, PPTX or .ipynb file", file=sys.stderr)
            errors += 1
            continue
        url = f"{dav.url}/_ingest/{urllib.parse.quote(f.name)}"
        try:
            put(url, f.read_bytes(), dav.user, password)
        except (urllib.error.URLError, OSError) as e:
            print(f"failed {f.name}: {e}", file=sys.stderr)
            errors += 1
            continue
        print(f"dropped {f.name}")
    if errors < len(args.files):
        print("now run /ingest")
    return 1 if errors else 0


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
            except Exception as e:  # a network blip: retry for LOST_S
                lost_since = lost_since or time.monotonic()
                if time.monotonic() - lost_since > LOST_S:
                    print(f"lost the server: {e}", file=sys.stderr)
                    return 1
                await asyncio.sleep(POLL_S)
                continue
            head, _, rest = status.partition("\n")
            if head.startswith("running"):
                prog = head.removeprefix("running").strip()
                if prog != last:
                    print(prog, flush=True)
                    last = prog
                await asyncio.sleep(POLL_S)
                continue
            if head in ("ok", "failed"):
                print(rest, flush=True)
                return 0 if head == "ok" else 1
            print(status, file=sys.stderr)  # unknown job: the server restarted
            return 1


def cmd_index(args) -> int:
    """Index the server's library and follow the job, printing [done/total] (for cc-progress)."""
    srv = client_server()
    url = srv.endpoint(args.library)
    token = srv.token_file.read_text().strip()
    try:
        return asyncio.run(_follow(url, token, args.full))
    except Exception as e:  # connection refused, 401, …: the MCP client wraps them in groups
        while isinstance(e, BaseExceptionGroup) and len(e.exceptions) == 1:
            e = e.exceptions[0]
        print(f"cannot reach the unilib server at {url}: {e}", file=sys.stderr)
        return 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="unilib-client", description="unilib tools that act on this machine")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("drop", help="upload PDF/PPTX/.ipynb files to the server's _ingest/ (WebDAV)")
    s.add_argument("files", nargs="+", type=Path)
    s.set_defaults(func=cmd_drop)

    s = sub.add_parser("index", help="index the server's library, printing [done/total] (for cc-progress)")
    s.add_argument("--library", help="another library on the server, e.g. eng (default: the main one)")
    s.add_argument("--full", action="store_true", help="rebuild the whole index (slow)")
    s.set_defaults(func=cmd_index)

    s = sub.add_parser("check-bib", help="check a .bib against Crossref/OpenAlex")
    s.add_argument("file", type=Path)
    s.set_defaults(func=cmd_check_bib)

    z = sub.add_parser("zotero", help="drive Zotero via Better BibTeX (Zotero must be running)")
    zsub = z.add_subparsers(dest="zcmd", required=True)
    s = zsub.add_parser("setup", help="once per machine: auto-export the Uni collection to [papers] bib")
    s.set_defaults(func=cmd_zotero_setup)
    s = zsub.add_parser("sync-report", help="Uni/<name> := keys cited in the report's .aux; refresh refs.bib")
    s.add_argument("dir", type=Path)
    s.add_argument("--name", help="report/collection name (default: folder name)")
    s.set_defaults(func=cmd_zotero_sync)
    s = zsub.add_parser("find", help="search the Zotero library")
    s.add_argument("terms")
    s.set_defaults(func=cmd_zotero_find)
    s = zsub.add_parser("status", help="Zotero/Better BibTeX versions and the Uni export")
    s.set_defaults(func=cmd_zotero_status)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (KeyError, ValueError, RuntimeError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
