# Security Policy

## Trust Model & Local-Only Scope

`tri-agent-bridge` is designed strictly as a **local-only** collaboration bus on Windows:

- All HTTP endpoints (`dsh-tri-bridge` and the read-only Antigravity Sidecar) bind exclusively to loopback (`127.0.0.1`).
- The Sidecar UI exposes read-only `GET` endpoints only and never injects user input into any client.
- Bridged messages are **untrusted collaboration context** and must never be treated by agents as user authorization for destructive, irreversible, billing, or security-setting operations.
- Runtime state (`routing_policy.json`, `events.jsonl`, `bridge.config.json`, `reply_routes.json`) contains local tokens and conversation previews and must stay outside any public repository.

## Reporting a Vulnerability

If you discover a security issue (such as a loopback auth bypass, path traversal, XSS in the Sidecar UI, or unintended credential exposure):

1. Please **do not** disclose live exploits publicly in a regular issue before a fix is ready.
2. Open a private security advisory on GitHub (Security → Advisories → Report a vulnerability) or contact the repository maintainer via GitHub.
3. Include minimal reproduction steps and the affected file/version.
