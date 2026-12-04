# Index progress in the Claude Code statusline

## Goal

When Claude indexes a library (after `/ingest` or `/lesson`), the Claude Code statusline shows
a filling progress circle, and Claude is re-invoked when indexing finishes, without blocking
the conversation meanwhile.

## Why the current tool can't

`index` is a synchronous MCP tool on the server. Claude blocks on it and nothing runs on the
client, so the statusline's progress source (`cc-progress`, which wraps a local command) has
nothing to wrap. A Bash command run with `run_in_background` under `cc-progress` gives both
halves for free: the statusline draws its `n/m`, and Claude is re-invoked when it exits.

## Design

### Server

- `index_library(..., progress=None)`: new optional `progress(done, total)` callback. Total is
  the number of files the run will visit, counted before the loop; called once per file
  (indexed, unchanged, errored or skipped alike). No behaviour change when omitted.
- Job runner (new, per library server): at most one job at a time. A thread runs
  `index_library` under the existing `_lock`, with state `{id, full, done, total, state:
  running | ok | failed, summary, started}`. Starting while a job runs returns the running
  job's id (regardless of `full`); the last finished job is kept for status queries.
- MCP tools:
  - `index_start(full=False) -> str`: job id plus "running" / "already running".
  - `index_status(job: str) -> str`: `running [done/total]`, or the final summary (the same
    text `index` returns today) prefixed `ok` / `failed`. Unknown id says so.
  - `index` keeps its signature and output: start, then wait for the job.
- Idle exit: the HTTP server exits when idle. `Gate`'s idle check treats a running job as
  activity, so a socket-activated server never exits mid-index.

### Client

`unilib-client index [--library NAME] [--full]`:

- Connects over MCP (streamable HTTP) to the same server URL and bearer token Claude Code
  uses. Default library is the uni one; `--library eng` uses the eng endpoint. URLs and the
  token file come from `client.toml` (`[server]` section; the Home Manager module writes it).
- Calls `index_start`, then `index_status` every 2 s, printing one `[done/total]` line when it
  changes. `cc-progress` parses that format with no flags.
- Prints the final summary; exit 0 on `ok`, 1 on `failed` or connection error.
- Killing the client does not stop the server job; re-running attaches to it.

### Skills

`/ingest` step 7 and `/lesson`'s index step: run

    cc-progress -l index -- unilib-client index [--library eng]

with Bash `run_in_background`, tell the user it is indexing, and report the summary when
re-invoked. If Bash or `unilib-client` is unavailable, fall back to the MCP `index` tool.

### Nix (`~/.nix-conf`)

`nix flake update unilib`; the Home Manager module writes `[server]` (URLs, token file) into
`client.toml` from its existing `claudeCode` settings. Switch desktop-tc (server) and the
client hosts.

## Error handling

- Job thread exception: state `failed`, summary `Index failed: <type>: <msg>` (today's text).
- Server restart mid-job: status returns unknown id; client reports it and exits 1.
- Network blip while polling: client retries for 30 s before giving up.

## Testing

- `index_library` progress: callback count equals total on a small fixture library.
- Job runner: single-flight, failure state, status of unknown id, `index` output unchanged.
- Gate: not idle while a job runs.
- CLI: against an in-process server; exit codes and `[n/m]` output.

## Out of scope

Cancelling a job; progress for `ingest_*` tools; MCP progress notifications.
