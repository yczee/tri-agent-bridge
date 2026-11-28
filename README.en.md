# tri-agent-bridge

> A Windows-first local live-session bridge and read-only UI Sidecar connecting **Antigravity**, **Codex Desktop**, and **DeepSeek Harness (DSH)**.

[中文说明 (Full Chinese README)](README.md) · [Setup Guide](docs/SETUP_GUIDE.md) · [Protocol Spec](docs/PROTOCOL.md) · [Troubleshooting](docs/TROUBLESHOOTING.md) · [Architecture](ARCHITECTURE.md)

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

Download the ZIP from the repository’s **Code** menu, extract it and open PowerShell in the folder containing `scripts`. Alternatively, copy the clone URL from that menu and run the first three lines below. Keep this checkout in place after installing the panel.

```powershell
# 1. Clone
$repoUrl = Read-Host 'Paste the clone URL'
git clone $repoUrl tri-agent-bridge
Set-Location -LiteralPath .\tri-agent-bridge

# 2. Preview setup (dry run)
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install.ps1 -DryRun

# 3. Initialize config, state dir, and optionally install the Antigravity Sidecar manifest
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install.ps1 -InstallAntigravityPlugin

# 4. Enable Tri-agent messages in Antigravity. Import the generated dsh-tri-bridge
# directory in DSH and open a main chat. Open Codex Desktop and send one human message.
# 5. Run health checks (always use system python.exe -B, not a venv launcher)
python -B bridge/send_from_antigravity.py check
python -B bridge/send_to_antigravity.py check
python -B bridge/send_to_dsh.py check
```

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
- **Windows desktop focus**: Auto-window discovery inspects local Windows client metadata (Codex SQLite catalogs and Antigravity view timestamps). If a future client release changes internal metadata schemas, use manual pinning (`target --set`, `codex-target --set`, `dsh-target --set`) or explicit flags.

## License

[MIT](LICENSE)
