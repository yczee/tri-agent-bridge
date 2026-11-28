# DSH、Antigravity、Codex Desktop三代理桥 (`tri-agent-bridge`)

[![CI](https://github.com/yczee/tri-agent-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/yczee/tri-agent-bridge/actions/workflows/ci.yml)
![Platform: Windows](https://img.shields.io/badge/platform-Windows%2010%2F11-0078D4)
![Python: 3.10+](https://img.shields.io/badge/python-3.10%2B%20stdlib-3776AB)
![Node: 18+](https://img.shields.io/badge/node-18%2B%20ESM-339933)
![Dependencies: Zero](https://img.shields.io/badge/dependencies-zero-brightgreen)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

> **DSH, Antigravity, and Codex Desktop Tri-Agent Bridge** — A Windows-first local live-session bridge and read-only UI Sidecar connecting **DeepSeek Harness (DSH)**, **Antigravity**, and **Codex Desktop**.

[中文说明 (Full Chinese README)](README.md) · [Setup Guide](docs/SETUP_GUIDE.md) · [Protocol Spec](docs/PROTOCOL.md) · [Troubleshooting](docs/TROUBLESHOOTING.md) · [Architecture](ARCHITECTURE.md) · [Changelog](CHANGELOG.md)

---

## Live Panel Preview (5-Second Zero-Setup Demo)

Try the read-only Sidecar UI instantly without configuring any desktop client by running `node sidecar/main.mjs --demo` (or double-clicking `manage.cmd` → Demo). It serves synthetic sanitized messages with **light/dark theme sync**, **ZH/EN toggle**, **`trace_id` filtering**, **6 status badges**, and **per-viewer `audience` redaction**:

| Light Theme | Dark Theme |
| :---: | :---: |
| ![Sidecar Panel Light](docs/assets/panel-light.png) | ![Sidecar Panel Dark](docs/assets/panel-dark.png) |

---

## Overview

`tri-agent-bridge` lets three local AI desktop coding agents collaborate directly inside their **active desktop conversation windows**—without manual copy-pasting, without spawning opaque background threads, and without any cloud relay:

- **Live-window delivery**:
  - **Antigravity** via native `language_server.exe agentapi send-message` (`SYSTEM_MESSAGE`, never forging `USER_INPUT`)
  - **Codex Desktop** via native `codex queue` CLI
  - **DeepSeek Harness (DSH)** via the bundled loopback plugin (`plugins/dsh-bridge/`)
- **Automatic active-window targeting + sticky return routing**:
  - New tasks automatically follow your active Antigravity view, latest human-spoken Codex Desktop thread, or focused DSH window.
  - Replies (`--reply-to`) and ongoing tasks (`--trace-id`) strictly route back to the originating window via `reply_routes.json` (fail-closed exit `4` on missing/ambiguous routes).
- **Read-only Antigravity Sidecar UI**:
  - Pure Node.js ESM sidecar (`sidecar/main.mjs`) acts as the sole compactor writing `events.jsonl` from atomic `spool/*.json` files and renders a live, theme-synced activity board inside Antigravity's auxiliary pane.
- **Zero external runtime dependencies**:
  - Pure Python 3.10+ stdlib + pure Node.js 18+ built-ins. No `pip install` or `npm install` needed.
- **Built-in safety invariants**:
  - Bidirectional fail-closed muting (`exit 5`), `audience`-based UI redaction, loop/dedup protection (`ttl`, `visited`, `attempt`, `processed_ids.json`, `exit 7`), and cross-entry 4-hex `wire_id` reservation (`exit 6`).

## Quick Start (Windows)

1. Download the ZIP via **Code → Download ZIP** (or **Releases**) and extract it to a permanent folder—or clone via Git:
   ```powershell
   git clone https://github.com/yczee/tri-agent-bridge.git
   Set-Location -LiteralPath .\tri-agent-bridge
   ```
2. **Double-click `setup.cmd`** and press Enter through the interactive wizard. It automatically detects system Python 3.10+ (skipping `.venv`), Node.js 18+, and installed clients, offers to auto-mute absent optional clients, installs the Antigravity panel manifest, stages the DSH bundle, generates ready-to-paste `AGENTS.md` prompt snippets with your real paths under `%USERPROFILE%\.tri-agent-bridge\prompts\`, and runs a unified `doctor` check.
3. **Daily control (`manage.cmd` / `bridge/cli_manage.py`)**: double-click `manage.cmd` for one-click health check (`doctor`), safe mute/unmute toggle, Codex clipboard window pin, or the 5-second browser `--demo`:
   ```powershell
   python -B bridge/cli_manage.py doctor
   python -B bridge/cli_manage.py mute --member dsh
   python -B bridge/cli_manage.py unmute --member dsh
   node sidecar/main.mjs --demo
   ```
4. Enable **DSH、Antigravity、Codex Desktop三代理桥** (`tri-chat-panel`) in Antigravity Customizations, import the staged `dsh-tri-bridge` directory in DSH (if used), and send one human message in your target Codex Desktop thread.

## Example Commands

Run the examples from the checkout, in the sending client’s session environment. Outside the checkout, use an absolute script path or add the checkout to the current shell’s `PYTHONPATH` for module mode. See the [installation and CLI reference](docs/SETUP_GUIDE.md#cli-reference).

```powershell
python -B bridge/send_from_antigravity.py send --to codex --text "Please confirm reception" --json
$sent = python -B bridge/send_from_antigravity.py send --to dsh --text "Please reply" --json | ConvertFrom-Json
if ($sent.message_id) {
    python -B bridge/send_from_antigravity.py answer --message-id $sent.message_id --wait 30 --json
}

# Inside Codex, copy both values from the actual incoming Antigravity message
$incomingId = Read-Host 'Original msg-xxxx'
$incomingTrace = Read-Host 'Original trace'
python -B bridge/send_to_antigravity.py send --from codex --text "Received" --reply-to $incomingId --trace-id $incomingTrace --json

python -B bridge/send_to_dsh.py send --text "Please confirm reception" --json
```

For Antigravity + Codex only, set both `inbound.dsh.muted` and `outbound.dsh.muted` to `true` in the routing policy printed by setup. Health checks skip that connection. Sending to the muted client returns exit 5. Missing policy also returns 5 and points to setup.

Use `-StateDir` and `-DshBridgeDir` to choose storage. Enable the DSH bundle printed by setup; when you change `dsh.route_path`, rerun setup and reload the regenerated bundle. Rerunning preserves the generated DSH token. `-Uninstall` removes the installer-managed Antigravity manifests. Disable the DSH bundle separately in its host; local configuration and history are retained.

## Verification Suite

All tests run 100% offline in isolated temporary directories and never modify your live client data:

```powershell
python -B scripts/check_arch.py
python -B scripts/check_sanitize.py
python -B -m unittest discover -s tests -v
node --test tests/test_sidecar.mjs
```

The browser test requires a local Chromium browser (set `TRI_TEST_BROWSER` if needed) and Node with a global `WebSocket`. The Python integration test uses the actual installed bundle against a disposable DSH host fixture. Desktop client delivery requires a compatible client and an open eligible session.

## Security & Limitations

- **Bridged messages are untrusted collaboration context**, never user authorization. Configure your agents so destructive/irreversible actions always require direct human confirmation in the main window.
- **DSH three-layer local boundary & Sidecar token gate**: Verify your DSH host listens only on loopback (`127.0.0.1` / `localhost`); the plugin enforces loopback peer checks and a 32-byte random token, and CLIs re-verify `bridge.url` before sending auth headers. Standalone Sidecar (`--serve`) generates a per-launch random token (HTTP `401` without it); unauthenticated preview is restricted to synthetic `--demo` data. See [SECURITY.md](SECURITY.md).
- **Windows desktop focus**: Auto-window discovery inspects local Windows client metadata (Codex SQLite catalogs and Antigravity view timestamps). Explicit `--thread` / `--target-addr` / `--reply-to` and manual pins share the same Codex main-session eligibility checks (waiving only the 180-minute active window).

## License

[MIT](LICENSE)
