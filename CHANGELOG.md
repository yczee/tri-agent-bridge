# Changelog

All notable changes to **DSH、Antigravity、Codex Desktop三代理桥** (`tri-agent-bridge`) are documented in this file.

## [0.1.0] - 2026-11-28

### Added
- **Three-way live-session bridge (`bridge/`)**: Pure Python 3.10+ stdlib CLIs connecting Antigravity (`agentapi`), Codex Desktop (`codex queue` + read-only SQLite auto-targeting), and DeepSeek Harness (`dsh-tri-bridge` loopback plugin).
- **Protocol v1 safety invariants**: Shared 4-hex `wire_id` atomic reservation (`exit 6`), fail-closed bidirectional mute & `audience` redaction (`exit 5`), anti-loop/TTL/visited/dedup guards (`exit 7`), and sticky `[reply-addr:...]` return routing (`exit 4`).
- **One-click Windows setup wizard & daily management menu**: Double-click `setup.cmd` (auto-detects Python/Node/installed clients, auto-mutes absent optional clients, generates ready-to-paste `AGENTS.md` prompt snippets with real local paths) and `manage.cmd` (unified `doctor` check, safe mute toggle, one-click Codex window pin, and zero-setup `--demo` panel preview).
- **Read-only Antigravity Sidecar (`sidecar/`)**: Pure Node.js ESM sole compactor for `events.jsonl` with `trace_id` filtering, status badges, ZH/EN toggle, theme sync, audience redaction, and `--demo` preview mode.
- **Automated quality gates & CI**: AST architecture guard (`scripts/check_arch.py`), zero-exemption sanitization guard (`scripts/check_sanitize.py`), comprehensive offline Python & Node/headless-browser test suites, and Windows GitHub Actions CI.
