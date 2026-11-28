"""send from antigravity — local collaboration CLI."""
from __future__ import annotations

from contextlib import ExitStack

import argparse
import datetime as dt
import glob
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge import config
if __name__ == "__main__":
    sys.argv[1:] = config.apply_cli_options(sys.argv[1:])


from bridge import wire_reserve
from bridge import codex_target
from bridge.event_spool import dsh_first_route, dsh_preview, dsh_trace_lock, dsh_mode, DshTargetError, dsh_set_target
from bridge.event_spool import (
    ALLOWED_CONTENT_KINDS,
    DEFAULT_TTL,
    GuardRejectionError,
    PolicyUnreadableError,
    ReserveConfigError,
    check_mute,
    ensure_routing_policy,
    detect_sender_reply_addr,
    extract_port,
    extract_trace_id,
    extract_wire_id,
    format_wire,
    is_processed,
    lock_message,
    lookup_reply_route,
    mark_processed,
    new_message_id,
    now_iso,
    probe_dsh_port_url,
    record_reply_route,
    record_trace_route,
    self_name,
    sha256_text,
    validate_loop_guards,
    write_spool_event,
)
from bridge.wire_reserve import file_lock, ReserveError, atomic_write_json, state_dir

TARGETS = ("codex", "dsh")

# 只读引用codex/dsh既有发现文件（绝不写这些文件）


INLINE_LIMIT_CODEX = 6000
ALIVE_MINUTES = 180
CODEX_CONFIRM_SECONDS = 45
MAX_POLL_WAIT = 60
UUID_RE = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", re.I)


def outbound_state_file() -> Path:
    return state_dir() / "outbound_state.json"


def codex_cache_file() -> Path:
    return state_dir() / "codex.path"


def codex_target_file() -> Path:
    return state_dir() / "codex_target.txt"


def audit_file() -> Path:
    return state_dir() / "bridge.log.jsonl"


def payload_dir() -> Path:
    return state_dir() / "payloads"


def load_state() -> dict[str, Any]:
    p = outbound_state_file()
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def save_state(changes: dict[str, Any]) -> None:
    with file_lock(outbound_state_file().with_suffix(".lock")):
        data = load_state()
        data.update(changes)
        atomic_write_json(outbound_state_file(), data)


def audit(record: dict[str, Any]) -> None:
    try:
        state_dir().mkdir(parents=True, exist_ok=True)
        with audit_file().open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def emit(result: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    answer = (result.get("answer") or "").strip()
    if answer:
        print(answer)
        return
    for key in ("status", "to", "message_id", "msg_id", "request_id", "thread_id", "session_id", "delivered", "error"):
        if result.get(key) not in (None, ""):
            print(f"{key}: {result[key]}")


def ts_epoch(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def prepare_wire(
    sender: str,
    target: str,
    body: str,
    wire_id: str,
    trace_id: str | None,
    inline_limit: int | None,
    reply_addr: str | None = None,
) -> tuple[str, dict[str, Any]]:
    cleaned = body.strip()
    extra: dict[str, Any] = {}
    if inline_limit is not None and len(cleaned) > inline_limit:
        pdir = payload_dir()
        pdir.mkdir(parents=True, exist_ok=True)
        path = pdir / f"msg-{wire_id}_{sender}_to_{target}.md"
        path.write_text(cleaned + "\n", encoding="utf-8")
        digest = hashlib.sha256(path.read_bytes()).hexdigest().upper()
        extra = {"payload_path": str(path), "payload_sha256": digest, "payload_chars": len(cleaned)}
        cleaned = (
            f"正文较长（{len(cleaned)} 字），已存为 {path}（SHA256 {digest}）。"
            f"请读取该文件后处理，回复时回显 msg-{wire_id}。"
        )
    return format_wire(sender, target, wire_id, cleaned, trace_id=trace_id, reply_addr=reply_addr), extra


# ---------------------------------------------------------------- DSH (dsh)
def dsh_call_url(explicit: str | None = None) -> str:
    if os.environ.get("TRI_BRIDGE_FORCE_DSH_FAIL") == "1":
        return "http://127.0.0.1:1/tri-bridge/call"
    if explicit:
        return explicit.strip()
    url_file = config.settings()["dsh_bridge_dir"] / "bridge.url"
    if url_file.is_file():
        url = url_file.read_text(encoding="utf-8").strip()
        if url:
            return url
    raise LookupError(f"找不到 DSH 桥接地址文件：{url_file}。请在 DSH 导入并启用生成的 dsh-tri-bridge 插件包。")


def dsh_base(url: str) -> str:
    return url[:-5] if url.endswith("/call") else url.rstrip("/")


def dsh_token(explicit: str = "") -> str:
    if explicit:
        return explicit
    return config.dsh_token()


def http_json(url: str, *, method: str = "GET", payload: dict | None = None, token: str = "", timeout: int = 20) -> dict[str, Any]:
    data = None
    headers: dict[str, str] = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["content-type"] = "application/json; charset=utf-8"
    if token:
        headers["x-tri-bridge-token"] = token
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with config.open_local(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        if method == "POST" and exc.code == 409:
            try:
                failure = json.loads(detail)
            except ValueError:
                failure = None
            if isinstance(failure, dict) and failure.get("status") == "unresolved":
                raise DshTargetError(failure) from exc
        raise RuntimeError(f"DSH 桥接 HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise LookupError(f"连不上 DSH 桥接（{url}）：{exc.reason}") from exc
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"DSH 桥接返回非 JSON：{raw[:300]}") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("DSH 桥接返回根节点不是对象")
    return parsed


def dsh_check(url_override: str | None = None, token: str = "") -> dict[str, Any]:
    url = dsh_call_url(url_override)
    info = http_json(f"{dsh_base(url)}/info", token=dsh_token(token), timeout=15)
    return {
        "ok": bool(info.get("ok")),
        "version": info.get("version"),
        "url": url,
        "autoTarget": info.get("autoTarget"), "uiFocus": info.get("uiFocus"), "dsh_target_mode": dsh_mode(),
        "configured_session_id": info.get("configuredSessionId"),
        "resolved_session_id": info.get("resolvedSessionId"),
        "pending_requests": info.get("pending_requests"),
    }


def send_dsh(
    sender: str, text: str, body_path: str | None, body_sha: str,
    message_id: str, wire_id: str, trace_id: str | None,
    audience: list[str], visited: list[str], args,
    sender_reply_addr: str | None = None,
    target_route: dict[str, Any] | None = None,
    route_source: str | None = None,
) -> int:
    expects_response = not args.no_response
    wire, extra = prepare_wire(
        sender, "dsh", text, wire_id, trace_id, inline_limit=None, reply_addr=sender_reply_addr,
    )
    started = time.time()
    effective_session_id = args.session_id or (target_route["target_id"] if target_route else None)

    try:
        token = dsh_token(args.token)
        if args.dsh_url:
            url = dsh_call_url(args.dsh_url)
        elif target_route and target_route.get("port"):
            probed = probe_dsh_port_url(target_route["port"], token=token)
            if probed:
                url = probed
            else:
                url = dsh_call_url(None)
                live_port = extract_port(url)
                route_source = f"{route_source} (port {target_route['port']}->{live_port or 'live'})"
        else:
            url = dsh_call_url(None)
        if effective_session_id and effective_session_id != "auto":
            check = dsh_preview(url,token,effective_session_id).get("checkedSession",{})
            if check.get("exists") is not True or check.get("sessionId") != effective_session_id:
                raise DshTargetError({"status":"unresolved","reason":"target_unavailable"})
        info = http_json(f"{dsh_base(url)}/info?capabilitiesOnly=1", token=token, timeout=15)
        version = int(info.get("version") or 1)
        if version < 2:
            raise RuntimeError(f"DSH 桥接版本过低（version={version}），不支持 v2 异步投递")

        payload: dict[str, Any] = {
            "text": wire,
            "msgId": wire_id,
            "injectMsgId": False,
            "awaitReply": False,
        }
        if effective_session_id:
            payload["sessionId"] = effective_session_id
        if effective_session_id and effective_session_id != "auto":
            payload["targetMode"] = "pinned"
        resp = http_json(url, method="POST", payload=payload, token=token, timeout=30)
        ok = resp.get("status") in {"accepted", "answered"} or resp.get("ok") is True
        if not ok:
            raise RuntimeError(f"DSH /call 返回失败：{resp}")
    except DshTargetError as exc:
        wire_reserve.release(wire_id, message_id=message_id, reason="unresolved")
        write_spool_event(message_id=message_id,wire_id=wire_id,sender=sender,receiver="dsh",status="rejected",
            channel="dsh-tri-bridge",trace_id=trace_id,body_preview=text,evidence={"exit_code":4,"reason":str(exc)})
        emit(exc.result, True)
        return 4
    except (LookupError, RuntimeError, OSError) as exc:
        wire_reserve.release(wire_id, message_id=message_id, reason="failed")
        ev, _ = write_spool_event(
            message_id=message_id, wire_id=wire_id, sender=sender, receiver="dsh",
            status="failed", channel="dsh-tri-bridge", attempt=args.attempt,
            trace_id=trace_id, reply_to=args.reply_to, audience=audience,
            visited=visited, hop=args.hop, ttl=args.ttl,   # 失败不递减 ttl
            expects_response=expects_response, content_kind=args.content_kind,
            body_preview=text, body_path=body_path, body_sha256=body_sha,
            evidence={
                "reply_addr": sender_reply_addr,
                "route_source": route_source,
                "exit_code": 1,
                "error": str(exc),
                "request_echo_seen": None,
                "msg_id_echoed": None,
            },
        )
        audit({"time": now_iso(), "op": "send-dsh", "status": "failed", "ok": False,
               "message_id": message_id, "msg_id": wire_id, "reply_addr": sender_reply_addr,
               "route_source": route_source, "error": str(exc)})
        emit({
            "status": "failed", "ok": False, "to": "dsh", "from": sender,
            "message_id": message_id, "msg_id": wire_id, "wire_id": wire_id,
            "reply_addr": sender_reply_addr, "route_source": route_source,
            "attempt": args.attempt, "ttl": args.ttl, "event_id": ev["event_id"], "error": str(exc),
        }, args.json)
        return 1

    request_id = resp.get("requestId")
    if route_source == "dsh-auto":
        route_source = "dsh-auto:" + str(resp["routeSource"])
    session_id = resp.get("sessionId") or effective_session_id
    mark_processed("dsh",message_id,{"wire_id":wire_id,"request_id":request_id})
    wire_reserve.update(wire_id, message_id=message_id, status="accepted", request_id=request_id)
    next_ttl = max(0, args.ttl - 1)
    next_visited = list(dict.fromkeys([*visited, "dsh"]))
    target_port = extract_port(url)

    record_reply_route(
        wire_id=wire_id,
        message_id=message_id,
        sender=sender,
        receiver="dsh",
        reply_addr=sender_reply_addr,
        trace_id=trace_id,
    )
    if trace_id and session_id:
        record_trace_route(
            trace_id=trace_id,
            member="dsh",
            reply_addr=f"dsh:{target_port or 0}/{session_id}",
            message_id=message_id,
            wire_id=wire_id,
            overwrite=bool(args.session_id or args.target_addr),
        )

    record = {
        "target": "dsh",
        "sender": sender,
        "message_id": message_id,
        "msg_id": wire_id,
        "wire_id": wire_id,
        "trace_id": trace_id,
        "reply_to": args.reply_to,
        "reply_addr": sender_reply_addr,
        "route_source": route_source,
        "audience": audience,
        "visited": next_visited,
        "hop": args.hop,
        "ttl": next_ttl,
        "attempt": args.attempt,
        "expects_response": expects_response,
        "content_kind": args.content_kind,
        "body_path": body_path,
        "body_sha256": body_sha,
        "request_id": request_id,
        "session_id": session_id, "blank": resp.get("blank"), "running": resp.get("running"), "decisionChain": resp.get("decisionChain"),
        "url": url,
        "sent_at": now_iso(),
        "sent_at_epoch": time.time(),
        "status": "accepted",
    }
    st = {}
    st[wire_id] = record
    st[message_id] = record
    save_state(st)

    ev, _ = write_spool_event(
        message_id=message_id, wire_id=wire_id, sender=sender, receiver="dsh",
        status="accepted", channel="dsh-tri-bridge", attempt=args.attempt,
        trace_id=trace_id, reply_to=args.reply_to, audience=audience,
        visited=next_visited, hop=args.hop, ttl=next_ttl,
        expects_response=expects_response, content_kind=args.content_kind,
        body_preview=text, body_path=body_path, body_sha256=body_sha,
        evidence={
            "request_id": request_id,
            "session_id": session_id, "blank": resp.get("blank"), "running": resp.get("running"), "decisionChain": resp.get("decisionChain"),
            "reply_addr": sender_reply_addr,
            "route_source": route_source,
            "request_echo_seen": None,
            "msg_id_echoed": None,
            "exit_code": 0,
        },
    )

    result = {
        "status": "accepted",
        "ok": True,
        "to": "dsh",
        "from": sender,
        "message_id": message_id,
        "msg_id": wire_id,
        "wire_id": wire_id,
        "trace_id": trace_id,
        "reply_addr": sender_reply_addr,
        "route_source": route_source,
        "request_id": request_id,
        "session_id": session_id, "blank": resp.get("blank"), "running": resp.get("running"), "decisionChain": resp.get("decisionChain"),
        "target_port": target_port,
        "cursor": resp.get("cursor"),
        "delivery": resp.get("delivery"),
        "attempt": args.attempt,
        "ttl": next_ttl,
        "event_id": ev["event_id"],
        "wire_text": wire if len(wire) <= 500 else wire[:500] + "…",
        "elapsed_ms": int((time.time() - started) * 1000),
        **extra,
    }
    audit({"time": now_iso(), "op": "send-dsh", **{k: v for k, v in result.items() if k != "wire_text"}, "chars": len(wire)})
    emit(result, args.json)
    return 0


def answer_dsh(rec: dict[str, Any], wait: int, token_arg: str, output: Path | None, as_json: bool) -> int:
    request_id = rec.get("request_id")
    if not request_id:
        raise LookupError(f"msg-{rec.get('msg_id')} 缺少 request_id 记录")
    url = dsh_call_url(rec.get("url"))
    token = dsh_token(token_arg)
    query = urllib.parse.urlencode({"requestId": request_id})
    ans_url = f"{dsh_base(url)}/answer?{query}"

    deadline = time.time() + max(0, min(MAX_POLL_WAIT, wait))
    resp: dict[str, Any] = {}
    while True:
        resp = http_json(ans_url, token=token, timeout=15)
        if resp.get("status") != "pending" or time.time() >= deadline:
            break
        time.sleep(2.0)

    raw_status = resp.get("status") or "unknown"
    req_echo = resp.get("request_echo_seen") if "request_echo_seen" in resp else None
    msg_echo = resp.get("msg_id_echoed") if "msg_id_echoed" in resp else None
    answer = resp.get("answer")
    wire_id = rec.get("wire_id") or rec.get("msg_id")
    message_id = rec.get("message_id") or f"mid-legacy-{wire_id}"

    if raw_status in {"answered", "no-assistant-text"}:
        if wire_id:
            wire_reserve.update(wire_id, message_id=rec.get("message_id"), status="answered", request_id=request_id)
        if rec.get("message_id"):
            mark_processed("dsh", rec["message_id"], {"wire_id": wire_id, "request_id": request_id})
        spool_status = "answered"
    elif raw_status == "pending":
        if wire_id:
            wire_reserve.update(wire_id, message_id=rec.get("message_id"),
                                status="landed" if req_echo is True else "pending", request_id=request_id)
        spool_status = "landed" if req_echo is True else "accepted"
    else:
        spool_status = "failed"

    write_spool_event(
        message_id=message_id, wire_id=wire_id,
        sender=rec.get("sender") or self_name(), receiver="dsh",
        status=spool_status, channel="dsh-tri-bridge", attempt=rec.get("attempt", 0),
        trace_id=rec.get("trace_id"), reply_to=rec.get("reply_to"),
        audience=rec.get("audience"), visited=rec.get("visited"),
        hop=rec.get("hop", 1), ttl=rec.get("ttl", 0),
        expects_response=rec.get("expects_response", True),
        content_kind=rec.get("content_kind", "chat"),
        body_preview=answer if answer else None,
        body_path=str(output) if (output and answer) else rec.get("body_path"),
        body_sha256=sha256_text(answer) if answer else rec.get("body_sha256"),
        evidence={
            "request_id": request_id,
            "session_id": resp.get("sessionId") or rec.get("session_id"),
            "request_echo_seen": req_echo,
            "msg_id_echoed": msg_echo,
            "exit_code": 0 if raw_status in {"answered", "no-assistant-text"} else (3 if raw_status == "pending" else 1),
        },
    )

    result = {
        "to": "dsh",
        "message_id": message_id,
        "msg_id": wire_id,
        "wire_id": wire_id,
        "request_id": request_id,
        "session_id": resp.get("sessionId") or rec.get("session_id"),
        "status": raw_status,
        "request_echo_seen": req_echo,
        "msg_id_echoed": msg_echo,
        "msg_id_echoed_note": "仅子串命中，非身份校验",
        "answer": answer,
        "elapsed_ms": resp.get("elapsedMs"),
    }
    if output and answer:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(str(answer).strip() + "\n", encoding="utf-8")
        result["output_path"] = str(output)
    emit(result, as_json)
    if raw_status in {"answered", "no-assistant-text"}:
        return 0
    if raw_status == "pending":
        return 3
    return 1


# ---------------------------------------------------------------- Codex (codex)
def _codex_from_appx() -> Path | None:
    try:
        proc = subprocess.run(
            [
                "powershell", "-NoProfile", "-NonInteractive", "-Command",
                "(Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1).InstallLocation",
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    if not lines:
        return None
    exe = Path(lines[-1]) / "app" / "resources" / "codex.exe"
    return exe if exe.is_file() else None


def find_codex(explicit: str | None = None) -> Path:
    if os.environ.get("TRI_BRIDGE_FORCE_CODEX_FAIL") == "1":
        raise LookupError("模拟 Codex queue 不可用（TRI_BRIDGE_FORCE_CODEX_FAIL=1）")
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return p
        raise LookupError(f"指定的 codex.exe 不存在：{p}")

    on_path = shutil.which("codex")
    if on_path and Path(on_path).is_file():
        return Path(on_path)

    located = _codex_from_appx()


    if located is None:
        raise LookupError("找不到可用的 codex.exe。请启动 Codex Desktop，或用 --codex 指定支持 queue 的 CLI。")

    try:
        state_dir().mkdir(parents=True, exist_ok=True)
        codex_cache_file().write_text(f"{located}\n", encoding="utf-8")
    except OSError:
        pass
    return located


def codex_session_file(thread_id: str) -> Path | None:
    hits = glob.glob(str(config.settings()["codex_home"] / "sessions" / "**" / f"rollout-*-{thread_id}.jsonl"), recursive=True)
    if not hits:
        return None
    return Path(max(hits, key=os.path.getmtime))


def recent_codex_threads(limit: int = 8) -> list[dict[str, Any]]:
    return codex_target.ranked(config.settings()["codex_home"], audit_file())[:limit]


def resolve_codex_thread(explicit):
    if not explicit:
        row, mode, _ = codex_target.select(config.settings()["codex_home"], audit_file(), codex_target_file(), ALIVE_MINUTES)
        return row, mode
    if not UUID_RE.fullmatch(explicit):
        raise codex_target.Unresolved("codex_thread_invalid")
    path = codex_session_file(explicit)
    if path is None:
        raise codex_target.Unresolved("codex_thread_unavailable")
    # An explicit route does not depend on automatic discovery or its databases.
    with path.open(encoding="utf-8-sig") as stream:
        header = json.loads(stream.readline()).get("payload", {})
    row = {"thread_id": explicit, "path": str(path), "cwd": header.get("cwd"),
           "originator": header.get("originator"), "last_user_age_min": None,
           "last_event_age_min": None}
    return row, "explicit"


def codex_decision(explicit, explain=False):
    if explicit:
        row, mode = resolve_codex_thread(explicit)
        detail = codex_target.diagnostics(config.settings()["codex_home"], audit_file()) if explain else {}
        return row, mode, {"decision": ["specified-thread"], **detail}
    return codex_target.select(config.settings()["codex_home"], audit_file(), codex_target_file(), ALIVE_MINUTES, explain)


def cmd_codex_target(args):
    pin_file = codex_target_file()
    base = config.settings()["codex_home"]
    try:
        if args.list:
            rows = codex_target.list_threads(base, audit_file(), codex_target.mode(pin_file),
                                            ALIVE_MINUTES, args.limit)
            emit({"threads": rows}, True)
            return 0
        if args.match is not None:
            tid = codex_target.match_title(base, args.match)
        elif args.from_clipboard or args.set is not None and args.set != "auto":
            text = codex_target.clipboard_text() if args.from_clipboard else args.set
            tid = codex_target.extract_thread(text)
        else:
            if args.auto or args.set == "auto":
                codex_target.set_mode(pin_file, "auto")
            mode = codex_target.mode(pin_file)
            try:
                row = codex_decision(None)[0]
            except LookupError as exc:
                emit({"mode":mode, "resolved_thread_id":None, "reason":str(exc), "hint":"Open Codex Desktop and send a message in a main chat."}, True)
                return 0
            emit({"mode": mode, "title": row.get("title", ""),
                  "resolved_thread_id": row.get("thread_id")}, True)
            return 0
        row = codex_target.pinned(base, tid, ALIVE_MINUTES)
        codex_target.set_mode(pin_file, tid)
        emit({"mode": tid, "thread_id": tid, "title": row["title"], "cwd": row["cwd"]}, True)
        return 0
    except codex_target.Unresolved as exc:
        emit(exc.result, True)
        return 4


def _check_venv_codex_guard() -> None:
    if getattr(sys, "base_prefix", sys.prefix) != sys.prefix:
        base_py = Path(sys.base_prefix) / "python.exe"
        raise RuntimeError(
            f"检测到当前由虚拟环境启动器 ({sys.executable}) 调用；"
            f"Windows venvlauncher 子进程树派生 codex.exe 可能触发 0xC0000142 (3221225794) DLL 初始化失败。"
            f"请直接改用系统主解释器：\"{base_py}\" -B \"{Path(__file__).resolve()}\" ..."
        )


def codex_check(codex_override: str | None = None, thread_override: str | None = None, explain=False) -> dict[str, Any]:
    exe = find_codex(codex_override)
    _check_venv_codex_guard()
    options = dict(capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    ver_proc = subprocess.run([str(exe), "--version"], **options)
    if ver_proc.returncode:
        raise RuntimeError("Codex CLI did not start. Check the executable with --codex.")
    queue_help = subprocess.run([str(exe), "queue", "--help"], **options)
    if queue_help.returncode:
        raise RuntimeError("This Codex CLI lacks queue support. Select a Desktop-compatible CLI with --codex.")
    info, mode, detail = codex_decision(thread_override, explain)
    return {
        "ok": ver_proc.returncode == 0,
        "codex_exe": str(exe),
        "version": (ver_proc.stdout or "").strip(),
        "thread_id": info["thread_id"],
        "thread_mode": mode,
        **({"explain": detail} if explain else {}),
        "originator": info["originator"],
        "cwd": info["cwd"],
        "last_user_age_min": info["last_user_age_min"],
        "last_event_age_min": info["last_event_age_min"],
    }


def codex_tail_records(path: Path, limit: int = 50) -> list[dict[str, Any]]:
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        lines = fh.readlines()[-limit:]
    out: list[dict[str, Any]] = []
    for line in lines:
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                out.append(obj)
        except json.JSONDecodeError:
            continue
    return out


def codex_msg_landed(path: Path, wire_id: str) -> bool:
    needle = f"msg-{wire_id}"
    for rec in codex_tail_records(path, 60):
        payload = rec.get("payload") or {}
        if payload.get("role") != "user":
            continue
        content = payload.get("content") or []
        joined = " ".join(c.get("text", "") for c in content if isinstance(c, dict))
        if needle in joined:
            return True
    return False


def send_codex(
    sender: str, text: str, body_path: str | None, body_sha: str,
    message_id: str, wire_id: str, trace_id: str | None,
    audience: list[str], visited: list[str], args,
    sender_reply_addr: str | None = None,
    target_route: dict[str, Any] | None = None,
    route_source: str | None = None,
) -> int:
    expects_response = not args.no_response
    wire, extra = prepare_wire(
        sender, "codex", text, wire_id, trace_id, inline_limit=INLINE_LIMIT_CODEX, reply_addr=sender_reply_addr,
    )
    effective_body_path = extra.get("payload_path") or body_path
    started = time.time()
    use_resume = bool(getattr(args, "resume", False))
    queue_warning: str | None = None
    info, mode, detail = args.codex_selection

    try:
        exe = find_codex(args.codex)
        _check_venv_codex_guard()
        if not args.thread and target_route:
            mode = f"reply-route:{route_source}"
        thread_id = info["thread_id"]
        session_path = Path(info["path"])
        cmd = [str(exe), "queue"]
        if use_resume:
            cmd.append("--resume")
        cmd.extend(["--thread", thread_id, "--message", wire])
        proc = subprocess.run(
            cmd,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            hint = (
                "（0xC0000142 STATUS_DLL_INIT_FAILED：请勿使用 venv Scripts\\python.exe，改用系统主解释器 python -B）"
                if proc.returncode == 3221225794 else ""
            )
            raise RuntimeError(f"codex queue 失败（退出码 {proc.returncode}）{hint}：{(proc.stderr or proc.stdout).strip()}")
        queued_out = (proc.stdout or "").strip()
        queue_warning = (proc.stderr or "").strip() or None
    except (LookupError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        wire_reserve.release(wire_id, message_id=message_id, reason="failed")
        ev, _ = write_spool_event(
            message_id=message_id, wire_id=wire_id, sender=sender, receiver="codex",
            status="failed", channel="codex-queue", attempt=args.attempt,
            trace_id=trace_id, reply_to=args.reply_to, audience=audience,
            visited=visited, hop=args.hop, ttl=args.ttl,   # 失败不递减 ttl
            expects_response=expects_response, content_kind=args.content_kind,
            body_preview=text, body_path=effective_body_path, body_sha256=body_sha,
            evidence={
                "reply_addr": sender_reply_addr,
                "route_source": route_source,
                "exit_code": 1,
                "error": str(exc),
            },
        )
        audit({"time": now_iso(), "op": "send-codex", "status": "failed", "delivered": False,
               "message_id": message_id, "msg_id": wire_id, "reply_addr": sender_reply_addr,
               "route_source": route_source, "error": str(exc)})
        emit({
            "status": "failed", "delivered": False, "to": "codex", "from": sender,
            "message_id": message_id, "msg_id": wire_id, "wire_id": wire_id,
            "reply_addr": sender_reply_addr, "route_source": route_source,
            "attempt": args.attempt, "ttl": args.ttl, "event_id": ev["event_id"], "error": str(exc),
        }, args.json)
        return 1

    landed = False
    deadline = time.time() + max(1, args.confirm_seconds)
    while time.time() < deadline:
        time.sleep(1.0)
        if codex_msg_landed(session_path, wire_id):
            landed = True
            break

    if landed:
        spool_status = "landed"
        cli_status = "delivered"
        wire_reserve.update(wire_id, message_id=message_id, status="landed")
        next_ttl = max(0, args.ttl - 1)
        next_visited = list(dict.fromkeys([*visited, "codex"]))
        mark_processed("codex", message_id, {"wire_id": wire_id, "thread_id": thread_id})
        exit_code = 0
    else:
        spool_status = "accepted"
        cli_status = "accepted"
        wire_reserve.update(wire_id, message_id=message_id, status="accepted")
        next_ttl = args.ttl
        next_visited = visited
        exit_code = 2

    record_reply_route(
        wire_id=wire_id,
        message_id=message_id,
        sender=sender,
        receiver="codex",
        reply_addr=sender_reply_addr,
        trace_id=trace_id,
    )
    if trace_id and thread_id:
        record_trace_route(
            trace_id=trace_id,
            member="codex",
            reply_addr=f"codex/{thread_id}",
            message_id=message_id,
            wire_id=wire_id,
            overwrite=bool(args.thread or args.target_addr),
        )

    record = {
        "target": "codex",
        "sender": sender,
        "message_id": message_id,
        "msg_id": wire_id,
        "wire_id": wire_id,
        "trace_id": trace_id,
        "reply_to": args.reply_to,
        "reply_addr": sender_reply_addr,
        "route_source": route_source,
        "audience": audience,
        "visited": next_visited,
        "hop": args.hop,
        "ttl": next_ttl,
        "attempt": args.attempt,
        "expects_response": expects_response,
        "content_kind": args.content_kind,
        "body_path": effective_body_path,
        "body_sha256": body_sha,
        "thread_id": thread_id,
        "session_file": str(session_path),
        "sent_at": now_iso(),
        "sent_at_epoch": started,
        "delivered": landed,
    }
    st = {}
    st[wire_id] = record
    st[message_id] = record
    save_state(st)

    spool_evidence: dict[str, Any] = {
        "thread_id": thread_id,
        "reply_addr": sender_reply_addr,
        "route_source": route_source,
        "exit_code": exit_code,
        "resume": use_resume,
    }
    if queue_warning:
        spool_evidence["queue_warning"] = queue_warning

    ev, _ = write_spool_event(
        message_id=message_id, wire_id=wire_id, sender=sender, receiver="codex",
        status=spool_status, channel="codex-queue", attempt=args.attempt,
        trace_id=trace_id, reply_to=args.reply_to, audience=audience,
        visited=next_visited, hop=args.hop, ttl=next_ttl,
        expects_response=expects_response, content_kind=args.content_kind,
        body_preview=text, body_path=effective_body_path, body_sha256=body_sha,
        evidence=spool_evidence,
    )

    result = {
        "status": cli_status,
        "spool_status": spool_status,
        "delivered": landed,
        "to": "codex",
        "from": sender,
        "message_id": message_id,
        "msg_id": wire_id,
        "wire_id": wire_id,
        "trace_id": trace_id,
        "reply_addr": sender_reply_addr,
        "route_source": route_source,
        "thread_id": thread_id,
        "thread_mode": mode,
        "resume": use_resume,
        "attempt": args.attempt,
        "ttl": next_ttl,
        "queued": queued_out,
        **({"explain": detail} if args.explain else {}),
        **({"queue_warning": queue_warning} if queue_warning else {}),
        "session_file": str(session_path),
        "event_id": ev["event_id"],
        "wire_text": wire if len(wire) <= 500 else wire[:500] + "…",
        "elapsed_ms": int((time.time() - started) * 1000),
        **extra,
    }
    audit({"time": now_iso(), "op": "send-codex", **{k: v for k, v in result.items() if k != "wire_text"}, "chars": len(wire)})
    emit(result, args.json)
    return exit_code


def _scan_codex_reply(path: Path, wire_id: str, sender: str, sent_epoch: float) -> tuple[bool, str | None, bool]:
    needle = f"msg-{wire_id}"
    expected_prefix = f"[{config.display('codex')}→{config.display(sender)}]"
    landed = False
    strict_hits: list[str] = []
    loose_hits: list[str] = []
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if needle not in line and '"assistant"' not in line and '"agentMessage"' not in line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            payload = obj.get("payload") or {}
            role = payload.get("role")
            ptype = payload.get("type")
            if role == "user":
                content = payload.get("content") or []
                joined = " ".join(c.get("text", "") for c in content if isinstance(c, dict))
                if needle in joined:
                    landed = True
                continue
            ep = ts_epoch(obj.get("timestamp"))
            if ep is not None and ep < sent_epoch - 5:
                continue
            text = ""
            if ptype == "message" and role == "assistant":
                content = payload.get("content") or []
                text = " ".join(
                    c.get("text", "") for c in content
                    if isinstance(c, dict) and c.get("type") in ("output_text", "text")
                ).strip()
            elif ptype == "agentMessage":
                text = str(payload.get("message") or "").strip()
            if text and needle in text:
                if text.lstrip().startswith(expected_prefix):
                    strict_hits.append(text)
                else:
                    loose_hits.append(text)
    if strict_hits:
        return landed, strict_hits[-1], True
    if loose_hits:
        return landed, loose_hits[-1], False
    return landed, None, False


def answer_codex(rec: dict[str, Any], wait: int, loose: bool, output: Path | None, as_json: bool) -> int:
    thread_id = rec.get("thread_id")
    path = Path(rec["session_file"]) if rec.get("session_file") else (codex_session_file(thread_id) if thread_id else None)
    if path is None or not path.is_file():
        raise LookupError(f"找不到codex会话文件：{thread_id}")
    wire_id = str(rec.get("wire_id") or rec.get("msg_id"))
    message_id = rec.get("message_id") or f"mid-legacy-{wire_id}"
    sender = str(rec.get("sender") or self_name())
    sent_epoch = float(rec.get("sent_at_epoch") or 0.0)

    deadline = time.time() + max(0, min(MAX_POLL_WAIT, wait))
    landed, reply, prefix_ok = False, None, False
    while True:
        landed, candidate, prefix_ok = _scan_codex_reply(path, wire_id, sender, sent_epoch)
        if candidate and (prefix_ok or loose):
            reply = candidate
            break
        if time.time() >= deadline:
            break
        time.sleep(2.0)

    status = "answered" if reply else ("pending" if landed else "not-landed")
    if reply:
        wire_reserve.update(wire_id, message_id=rec.get("message_id"), status="answered")
        write_spool_event(
            message_id=message_id, wire_id=wire_id, sender=sender, receiver="codex",
            status="answered", channel="codex-queue", attempt=rec.get("attempt", 0),
            trace_id=rec.get("trace_id"), reply_to=rec.get("reply_to"),
            audience=rec.get("audience"), visited=rec.get("visited"),
            hop=rec.get("hop", 1), ttl=rec.get("ttl", 0),
            expects_response=rec.get("expects_response", True),
            content_kind=rec.get("content_kind", "chat"),
            body_preview=reply, body_path=str(output) if output else rec.get("body_path"),
            body_sha256=sha256_text(reply),
            evidence={"thread_id": thread_id, "msg_id_echoed": True, "exit_code": 0},
        )

    result = {
        "to": "codex",
        "message_id": message_id,
        "msg_id": wire_id,
        "wire_id": wire_id,
        "thread_id": thread_id,
        "landed": landed,
        "status": status,
        "prefix_ok": prefix_ok if reply else None,
        "answer": reply,
    }
    if output and reply:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(reply.strip() + "\n", encoding="utf-8")
        result["output_path"] = str(output)
    emit(result, as_json)
    if reply:
        return 0
    return 3 if landed else 4


# ---------------------------------------------------------------- CLI
def cmd_check(args) -> int:
    me = self_name()
    out: dict[str, Any] = {
        "sender": me,
        "sender_reply_addr": detect_sender_reply_addr(me),
        "strict_wire_reserve": True,
    }
    try:
        policy = ensure_routing_policy()
    except (PolicyUnreadableError, ReserveConfigError) as exc:
        code = 5 if isinstance(exc, PolicyUnreadableError) else 6
        emit({"status":"rejected","error":str(exc),"exit_code":code},True)
        return code
    ok = True
    for target in TARGETS:
        if policy["outbound"][target]["muted"] or policy["inbound"][me]["muted"]:
            out[target] = {"status":"muted", "skipped":True}
            continue
        try:
            if target == "dsh":
                out[target] = dsh_check(args.dsh_url, args.token)
            else:
                out[target] = codex_check(args.codex, args.thread, args.explain)
            ok = ok and out[target]["ok"]
        except (LookupError, OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
            hint = ("Import and enable dsh-tri-bridge in DSH, then open a main chat." if target == "dsh"
                    else "Open Codex Desktop and send a message in a main chat. Use --codex for a custom CLI path.")
            out[target] = {"ok":False, "error":str(exc), "hint":hint, **getattr(exc, "result", {})}
            if target == "codex" and args.explain:
                out[target]["explain"] = {"decision":["target-unresolved"], **codex_target.diagnostics(config.settings()["codex_home"],audit_file())}
            ok = False
    out["wire_reserve"] = {"active_count": wire_reserve.snapshot()["active_count"]}
    out["status"] = "ok" if ok else "degraded"
    emit(out, True)
    return 0 if ok else 4


def cmd_send(args) -> int:
    try:
        with ExitStack() as resources:
            return send_with_resources(args, resources)
    except DshTargetError as exc:
        emit(exc.result, True)
        return 4
    except (OSError, RuntimeError) as exc:
        emit({"status":"failed","error":str(exc)}, True)
        return 1


def send_with_resources(args, resources) -> int:
    if args.text_file is not None:
        text = args.text_file.read_text(encoding="utf-8-sig")
        body_path = str(args.text_file.resolve())
    else:
        text = args.text or ""
        body_path = None
    if not text.strip():
        raise ValueError("消息正文为空")

    if getattr(args, "explain", False):
        args.json = True
    sender = args.sender or self_name()
    target = args.to
    channel = "dsh-tri-bridge" if target == "dsh" else "codex-queue"
    message_id = args.message_id or new_message_id()
    trace_id = args.trace_id or extract_trace_id(text)
    requested_wid = args.msg_id or extract_wire_id(text)
    visited = [config.member(v) for v in (args.visited or "").split(",") if v.strip()] or [sender]
    audience = [config.member(a) for a in (args.audience or "").split(",") if a.strip()] or [sender, target]
    expects_response = not args.no_response
    body_sha = sha256_text(text)

    # 1. A-严格保留器强制检查
    if args.no_reserve or os.environ.get("TRI_BRIDGE_DISABLE_RESERVE") == "1":
        err = "A-严格拦截：禁止绕过共享 wire_reserve.py 保留器发送消息"
        write_spool_event(
            message_id=message_id, wire_id=None, sender=sender, receiver=target,
            status="failed", channel=channel, attempt=args.attempt,
            trace_id=trace_id, reply_to=args.reply_to, audience=audience,
            visited=visited, hop=args.hop, ttl=args.ttl,
            expects_response=expects_response, content_kind=args.content_kind,
            body_preview=text, body_path=body_path, body_sha256=body_sha,
            evidence={"exit_code": 6, "reason": "wire_reserve_not_integrated", "error": err},
        )
        emit({"status": "failed", "reason": "wire_reserve_not_integrated", "error": err,
              "message_id": message_id, "exit_code": 6}, True)
        return 6

    # 2. 先查双向静音（绝不先发后判、绝不排队；策略不可解析 fail-closed exit 5）
    try:
        muted, mute_reason = check_mute(sender, target, direction="outbound", audience=audience)
    except ReserveConfigError as exc:
        emit({"status":"rejected","reason":"wire_reserve_not_integrated","error":str(exc),"exit_code":6},True)
        return 6
    except PolicyUnreadableError as exc:
        write_spool_event(
            message_id=message_id, wire_id=None, sender=sender, receiver=target,
            status="rejected", channel=channel, attempt=args.attempt,
            trace_id=trace_id, reply_to=args.reply_to, audience=audience,
            visited=visited, hop=args.hop, ttl=args.ttl,
            expects_response=expects_response, content_kind=args.content_kind,
            body_preview=None, body_path=None, body_sha256=None,
            evidence={"exit_code": 5, "reason": "policy_unreadable", "error": str(exc)},
        )
        emit({"status": "rejected", "ok": False, "reason": "policy_unreadable",
              "message_id": message_id, "error": str(exc), "exit_code": 5}, True)
        return 5
    if muted:
        ev, _ = write_spool_event(
            message_id=message_id, wire_id=None, sender=sender, receiver=target,
            status="muted", channel=channel, attempt=args.attempt,
            trace_id=trace_id, reply_to=args.reply_to, audience=audience,
            visited=visited, hop=args.hop, ttl=args.ttl,
            expects_response=expects_response, content_kind=args.content_kind,
            body_preview=None, body_path=None, body_sha256=None,
            evidence={"exit_code": 5, "mute_reason": mute_reason},
        )
        audit({"time": now_iso(), "op": f"send-{target}", "status": "muted", "from": sender, "to": target,
               "message_id": message_id, "reason": mute_reason})
        emit({
            "status": "muted", "ok": False, "to": target, "from": sender,
            "message_id": message_id, "reason": mute_reason, "event_id": ev["event_id"],
        }, args.json)
        return 5

    # 3. 防循环 + 已处理 message_id 去重
    try:
        validate_loop_guards(
            sender=sender, receiver=target, message_id=message_id,
            attempt=args.attempt, hop=args.hop, ttl=args.ttl,
            visited=visited, expects_response=expects_response,
            content_kind=args.content_kind, is_forward=args.is_forward,
            allow_loop=args.allow_loop,
        )
        lock_message(resources, target, message_id)
        prev = is_processed(target, message_id)
        if prev is not None:
            raise GuardRejectionError(f"重复消息拦截：message_id={message_id} 已于 {prev.get('processed_at')} 处理")
    except GuardRejectionError as exc:
        write_spool_event(
            message_id=message_id, wire_id=None, sender=sender, receiver=target,
            status="rejected", channel=channel, attempt=args.attempt,
            trace_id=trace_id, reply_to=args.reply_to, audience=audience,
            visited=visited, hop=args.hop, ttl=args.ttl,
            expects_response=expects_response, content_kind=args.content_kind,
            body_preview=text, body_path=body_path, body_sha256=body_sha,
            evidence={"exit_code": 7, "error": str(exc)},
        )
        emit({"status": "rejected", "ok": False, "message_id": message_id, "error": str(exc)}, True)
        return 7

    explicit_target = args.session_id if target == "dsh" else args.thread
    resources.enter_context(dsh_trace_lock(trace_id if not (explicit_target or args.target_addr or args.reply_to) else None))
    sender_reply_addr = detect_sender_reply_addr(sender, explicit_addr=args.from_addr)
    target_route = None
    route_source = None
    try:
        if explicit_target:
            route_source = "cli --session-id" if target == "dsh" else "cli --thread"
        else:
            target_route, route_source = lookup_reply_route(
                target_member=target, caller_sender=sender, reply_to=args.reply_to,
                trace_id=trace_id, explicit_addr=args.target_addr)
        if target == "codex":
            selected_id = args.thread or (target_route["target_id"] if target_route else None)
            info, mode, detail = codex_decision(selected_id, args.explain)
            route_source = route_source or mode
            if selected_id:
                detail["decision"].insert(0, route_source)
            args.codex_selection = info, mode, detail
    except (LookupError, ValueError, OSError, sqlite3.Error) as exc:
        if target != "codex":
            raise
        result = {"status": "unresolved", "reason": str(exc), **getattr(exc, "result", {})}
        if args.explain:
            result["explain"] = {"decision": [route_source or "resolve-target", result["reason"]],
                                 **codex_target.diagnostics(config.settings()["codex_home"], audit_file())}
        event, _ = write_spool_event(message_id=message_id, wire_id=None, sender=sender, receiver=target,
                                     status="rejected", channel=channel, trace_id=trace_id,
                                     attempt=args.attempt, reply_to=args.reply_to, content_kind=args.content_kind,
                                     evidence={"exit_code": 4, "reason": result["reason"], "phase": "preflight"})
        emit({**result, "wire_id": None, "event_id": event["event_id"], "exit_code": 4}, True)
        return 4

    if target == "dsh" and not args.session_id and target_route is None:
        try:
            target_route, route_source = dsh_first_route(dsh_call_url(args.dsh_url), dsh_token(args.token))
        except DshTargetError as exc:
            write_spool_event(
                message_id=message_id, wire_id=None, sender=sender, receiver="dsh",
                status="rejected", channel="dsh-tri-bridge", trace_id=trace_id,
                attempt=args.attempt, reply_to=args.reply_to, content_kind=args.content_kind,
                evidence={"exit_code": 4, "reason": exc.result.get("reason"), "phase": "preflight"},
            )
            raise

    # 4. 独占申请 4hex wire_id
    try:
        reservation = wire_reserve.reserve(
            message_id,
            channel=channel,
            entry=f"send_from_antigravity:{target}",
            requested_wire_id=requested_wid,
            timeout_seconds=args.reserve_timeout,
        )
    except ReserveError as exc:
        write_spool_event(
            message_id=message_id, wire_id=requested_wid, sender=sender, receiver=target,
            status="failed", channel=channel, attempt=args.attempt,
            trace_id=trace_id, reply_to=args.reply_to, audience=audience,
            visited=visited, hop=args.hop, ttl=args.ttl,
            expects_response=expects_response, content_kind=args.content_kind,
            body_preview=text, body_path=body_path, body_sha256=body_sha,
            evidence={
                "reply_addr": sender_reply_addr,
                "route_source": route_source,
                "exit_code": 6,
                "reason": "wire_reserve_conflict",
                "error": str(exc),
            },
        )
        emit({"status": "failed", "reason": "wire_reserve_conflict", "message_id": message_id, "error": str(exc)}, True)
        return 6

    wire_id = reservation["wire_id"]
    if target == "dsh":
        return send_dsh(
            sender, text, body_path, body_sha, message_id, wire_id, trace_id,
            audience, visited, args,
            sender_reply_addr=sender_reply_addr,
            target_route=target_route,
            route_source=route_source,
        )
    return send_codex(
        sender, text, body_path, body_sha, message_id, wire_id, trace_id,
        audience, visited, args,
        sender_reply_addr=sender_reply_addr,
        target_route=target_route,
        route_source=route_source,
    )


def cmd_answer(args) -> int:
    st = load_state()
    key = (args.message_id or args.msg_id or "").strip()
    rec = st.get(key.lower()) or st.get(key)
    if not rec:
        raise LookupError(f"在 {outbound_state_file()} 中找不到 {key} 的发送记录")
    if rec.get("target") == "dsh":
        return answer_dsh(rec, args.wait, args.token, args.output, args.json)
    return answer_codex(rec, args.wait, args.loose, args.output, args.json)


def cmd_codex_threads(args) -> int:
    rows = [
        {k: v for k, v in t.items() if not k.startswith("_")}
        for t in recent_codex_threads(args.limit)
    ]
    emit({"threads": rows}, True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Antigravity → codex / dsh 当前会话投递工具（方案 A-严格）")
    ap.epilog = "Global options: " + ", ".join(config.CLI_OPTIONS)
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("check")
    c.add_argument("--json", action="store_true")
    c.add_argument("--dsh-url")
    c.add_argument("--token", default=None)
    c.add_argument("--codex")
    c.add_argument("--thread")

    s = sub.add_parser("send")
    s.add_argument("--to", type=config.member, choices=TARGETS, required=True)
    src = s.add_mutually_exclusive_group(required=True)
    src.add_argument("--text")
    src.add_argument("--text-file", type=Path)
    s.add_argument("--from", dest="sender", type=config.member, help="覆盖发送方名称（默认读 self_name.txt 或 Antigravity）")
    s.add_argument("--message-id", help="逻辑消息 ID（重试时保持不变）")
    s.add_argument("--msg-id", help="指定四位十六进制 wire_id（须通过共享保留器）")
    s.add_argument("--trace-id")
    s.add_argument("--reply-to")
    s.add_argument("--audience", help="逗号分隔可见成员")
    s.add_argument("--visited", help="逗号分隔已访问成员")
    s.add_argument("--attempt", type=int, default=0)
    s.add_argument("--hop", type=int, default=1)
    s.add_argument("--ttl", type=int, default=DEFAULT_TTL)
    s.add_argument("--content-kind", choices=ALLOWED_CONTENT_KINDS, default="chat")
    s.add_argument("--no-response", action="store_true")
    s.add_argument("--is-forward", action="store_true")
    s.add_argument("--allow-loop", action="store_true")
    s.add_argument("--no-reserve", action="store_true", help="测试用：验证 A-严格拒发（exit 6）")
    s.add_argument("--reserve-timeout", type=int, default=wire_reserve.DEFAULT_UNLANDED_TIMEOUT_SECONDS)
    s.add_argument("--thread", help="覆盖codex目标线程 UUID")
    s.add_argument("--session-id", help="覆盖dsh目标 DSH sessionId")
    s.add_argument("--from-addr", help="覆盖发送方回邮窗口地址（默认自动探测，如 agy:<端口>/<UUID>）")
    s.add_argument("--target-addr", help="指定目标回邮窗口地址（dsh dsh:<端口>/<sessionId>，codex codex/<threadId>）")
    s.add_argument("--codex", help="覆盖 codex.exe 路径")
    s.add_argument("--dsh-url", help="覆盖 DSH 桥接 URL")
    s.add_argument("--token", default=None, help="覆盖 DSH 桥接 token")
    s.add_argument("--confirm-seconds", type=int, default=CODEX_CONFIRM_SECONDS, help="codex落地确认秒数")
    s.add_argument("--resume", action="store_true", help="发往codex时显式追加 codex queue --resume（默认不启用，仅用户当次明确要求时开启）")
    s.add_argument("--json", action="store_true")

    a = sub.add_parser("answer")
    a.add_argument("--msg-id")
    a.add_argument("--message-id")
    a.add_argument("--wait", type=int, default=0, help="脚本层轮询秒数（上限 60）")
    a.add_argument("--loose", action="store_true", help="codex回复不强制校验前缀")
    a.add_argument("--token", default=None)
    a.add_argument("--output", type=Path)
    a.add_argument("--json", action="store_true")

    t = sub.add_parser("codex-threads")
    t.add_argument("--limit", type=int, default=6)

    codex_pin = sub.add_parser("codex-target")
    codex_opts = codex_pin.add_mutually_exclusive_group()
    codex_opts.add_argument("--show", action="store_true")
    codex_opts.add_argument("--set")
    codex_opts.add_argument("--auto", action="store_true")

    codex_opts.add_argument("--from-clipboard", action="store_true")
    codex_opts.add_argument("--list", action="store_true")
    codex_opts.add_argument("--match", metavar="关键词")
    codex_pin.add_argument("--limit", type=int, default=10)

    pin = sub.add_parser("dsh-target")
    opts = pin.add_mutually_exclusive_group(required=True)
    opts.add_argument("--show", action="store_true")
    opts.add_argument("--set")
    opts.add_argument("--auto", action="store_true")
    pin.add_argument("--dsh-url")
    pin.add_argument("--token", default=None)
    c.add_argument("--explain", action="store_true")
    s.add_argument("--explain", action="store_true")
    args = ap.parse_args()
    if args.cmd == "dsh-target":
        args.token = dsh_token(args.token)
    handlers = {
        "check": cmd_check,
        "send": cmd_send,
        "answer": cmd_answer,
        "codex-threads": cmd_codex_threads,
        "codex-target": cmd_codex_target,
        "dsh-target": dsh_set_target,
    }
    try:
        return handlers[args.cmd](args)
    except LookupError as exc:
        emit({"status": "error", "error": str(exc)}, True)
        return 4
    except (RuntimeError, OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
        emit({"status": "error", "error": str(exc)}, True)
        return 1


if __name__ == "__main__":
    sys.exit(config.run_cli(main))
