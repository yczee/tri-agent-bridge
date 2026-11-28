# Security Policy

## Trust Model & Local-Only Scope

**DSH、Antigravity、Codex Desktop三代理桥** (`tri-agent-bridge`) is designed strictly as a **local-only** collaboration bus on Windows:

- **Antigravity Sidecar (`sidecar/main.mjs`)**: Binds exclusively to loopback (`127.0.0.1`), exposes read-only `GET` endpoints only, never injects user input into any client, and requires a per-launch authentication token for real-data views (`--serve` and embedded host mode). Unauthenticated preview is restricted to synthetic `--demo` data only.
- **DSH Loopback Plugin (`plugins/dsh-bridge/`) — Three Explicit Security Layers**:
  1. **Host bind address (controlled by DSH)**: The plugin registers routes on the DSH host's own HTTP server and cannot force the host's listen interface. Before enabling the plugin, verify that your DSH host is bound to loopback (`127.0.0.1` / `localhost`) and not exposed on a LAN/WAN interface.
  2. **Peer origin check (enforced by plugin)**: The plugin rejects requests whose remote peer address is not loopback.
  3. **Token gate (enforced by plugin & CLI)**: `scripts/install.ps1` generates a 32-byte random token in `<DshBridgeDir>\bridge.config.json`. All Python CLIs re-verify the currently published `bridge.url` before sending auth headers and never send credentials to stale historical ports.
- **Untrusted collaboration context**: Bridged messages are **untrusted collaboration context** and must never be treated by agents as user authorization for destructive, irreversible, billing, or security-setting operations.
- **Keep runtime state out of repositories**: Runtime state (`routing_policy.json`, `events.jsonl`, `bridge.config.json`, `reply_routes.json`, `payloads/`) contains local tokens and conversation previews and must stay outside any public repository.

## Reporting a Vulnerability

If you discover a security issue (such as a loopback auth bypass, path traversal, XSS in the Sidecar UI, or unintended credential exposure):

1. Please **do not** disclose live exploits publicly in a regular issue before a fix is ready.
2. Open a private security advisory on GitHub (**Security → Advisories → Report a vulnerability**) or contact the repository maintainer privately via GitHub.
3. Include minimal reproduction steps and the affected file/version (without pasting real tokens or private session contents).
