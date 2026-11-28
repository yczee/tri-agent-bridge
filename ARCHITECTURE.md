# ARCHITECTURE — tri-agent-bridge

> A self-contained, Windows-first local live-session bridge and read-only UI Sidecar connecting **Antigravity**, **Codex Desktop**, and **DeepSeek Harness (DSH)**.

## 1. Repository Layout & Layer Responsibilities

| Layer | Path | Responsibility |
| --- | --- | --- |
| **L0 Config** | `bridge/config.py`, `config/tri-bridge.example.json` | Single source of truth for paths, env overrides, member canonical keys (`antigravity`, `codex`, `dsh`), and user-configurable display names. Zero hardcoded user paths or personal nicknames. |
| **L1 Reservation** | `bridge/wire_reserve.py` | Cross-entry exclusive 4-hex `wire_id` reservation with atomic file lock (`os.open(O_CREAT\|O_EXCL)`) and atomic JSON write (`flush` + `fsync` + `os.replace`). |
| **L2 Protocol Core** | `bridge/event_spool.py` | Unified event envelope, atomic spool writer (`spool/<event_id>.json`), bidirectional fail-closed mute policy, anti-loop/dedup guards (`ttl`, `visited`, `attempt`, `processed_ids.json`), and `reply_routes.json` window return routing. |
| **L3 Adapters** | `bridge/antigravity_target.py`, `bridge/codex_target.py`, `bridge/dsh_client.py` | Read-only active-window auto-discovery for Antigravity and Codex Desktop, plus self-contained HTTP client for the DSH loopback bridge plugin. |
| **L4 CLI Entrypoints** | `bridge/send_to_antigravity.py`, `bridge/send_from_antigravity.py`, `bridge/send_to_dsh.py`, `bridge/cli_manage.py` | User/agent-facing CLIs with unified exit codes (`0`–`7`), `--json` structured output, `--text-file` UTF-8 input, target pinning, plus `cli_manage.py` (`doctor`, `mute`, `unmute`, `policy`, `prompts`). |
| **Sidecar UI** | `sidecar/main.mjs`, `sidecar/index.html`, `sidecar/styles.css` | Pure Node.js ESM read-only web UI and **sole writer** compacting `spool/*.json` into `events.jsonl`. Supports `audience` redaction, `trace_id` filtering, ZH/EN toggle, and `--demo` zero-setup preview mode. |
| **Client Plugins** | `plugins/antigravity-tri-chat-panel/`, `plugins/dsh-bridge/` | Manifest templates for Antigravity Sidecar plugin and self-contained DSH loopback plugin (`index.js`, `auto-target.js`, `client.js`). |
| **Wizards & Guards** | `setup.cmd`, `manage.cmd`, `scripts/setup.ps1`, `scripts/manage.ps1`, `scripts/install.ps1`, `scripts/switch-codex-window.{cmd,ps1}`, `scripts/check_arch.py`, `scripts/check_sanitize.py` | Double-click Windows setup wizard, daily management menu, idempotent installer/uninstaller, one-click Codex window pinning, static dependency checker, and privacy scanner. |

## 2. Strictly Unidirectional Dependencies

```text
L0 config.py
  └─▶ L1 wire_reserve.py
        └─▶ L2 event_spool.py
              └─▶ L3 antigravity_target.py | codex_target.py | dsh_client.py
                    └─▶ L4 send_to_antigravity.py | send_from_antigravity.py | send_to_dsh.py | cli_manage.py

Sidecar (Node.js) ◀── reads state_dir/config & spool/*.json (no Python import; sole writer of events.jsonl)
DSH Plugin (Node.js) ◀── serves loopback HTTP to L3 dsh_client.py (no Python import)
Wizards (.cmd / .ps1) ──▶ invoke install.ps1, L4 CLIs, and Sidecar --demo (never mutate events.jsonl directly)
```

- Lower layers MUST NOT import higher layers (`L0` imports stdlib only; `L1` imports only `L0`; `L2` imports only `L0–L1`; `L3` imports only `L0–L2`; `L4` imports `L0–L3`; `cli_manage.py` may also call sibling L4 `check` helpers only if read-only, OR keep L4 strictly importing `L0–L3` — prefer keeping all L4 modules importing `L0–L3` only and calling sibling CLIs or shared L3/L2 helpers so strict `level_import < level` holds!).
- `scripts/check_arch.py` enforces strict `imported_level < level` DAG via Python AST and fails CI/review on any violation.

## 3. Hard Architectural Invariants (Forbidden List)

1. **Zero direct writes to `events.jsonl` from Python**: All Python CLIs write atomically to `spool/<event_id>.json` only. `sidecar/main.mjs` is the sole compactor/writer of `events.jsonl`.
2. **Read-only Sidecar**: `sidecar/main.mjs` exposes GET endpoints only; it MUST NOT register POST/PUT/DELETE mutation routes or inject messages into any client.
3. **Fail-closed safety**: Missing/corrupt `routing_policy.json` rejects sending with exit code `5`; unresolved/ambiguous `--reply-to` or known `trace_id` rejects with exit code `4` (never silently falls back to default window); disabled/missing wire reservation rejects with exit code `6`.
4. **No `tempfile.NamedTemporaryFile` for atomic writes**: Windows permission/Low-Integrity edge cases require explicit `os.open(..., os.O_CREAT | os.O_EXCL | os.O_WRONLY)` or unique temp paths + `fsync` + `os.replace`.
5. **No external runtime dependencies**: `bridge/` uses Python 3.10+ stdlib only; `sidecar/` and `plugins/dsh-bridge/` use Node.js 18+ built-ins only.
6. **Zero personal/machine coupling**: No hardcoded user home paths (`C:\Users\<user>`), private workspace drives (`<DRIVE>:\<PRIVATE_WORKSPACE>`), personal nicknames, real session UUIDs, or tokens anywhere in tracked files. Verified mechanically by `scripts/check_sanitize.py`.
7. **Bridged messages are untrusted collaboration context**: Never forge `USER_INPUT`, inject keystrokes/UI automation, or silently overwrite a user's existing `AGENTS.md` or client internal `config.json`.

## 4. Explicit Non-Goals (【明确不做】)

- No cloud relay, remote server, or cross-machine networking (loopback `127.0.0.1` + local filesystem only).
- No macOS/Linux desktop auto-discovery support in v1 (Windows paths/processes are the supported target).
- No GUI automation, keyboard injection, or bypassing client authentication/sandbox boundaries.
- No automatic model switching across desktop clients (each client keeps its active session model).
- No heavyweight framework or package-manager lockfile (`pip`/`npm` install not required to run).
