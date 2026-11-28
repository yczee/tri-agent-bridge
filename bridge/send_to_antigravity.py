"""send to antigravity — local collaboration CLI."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bridge import config
if __name__ == "__main__":
    sys.argv[1:] = config.apply_cli_options(sys.argv[1:])


from bridge import antigravity_target
from bridge import wire_reserve
from bridge.event_spool import binding_marker, delivery_index, save_delivery, select_delivery, store_payload
from bridge.event_spool import (
    ALLOWED_CONTENT_KINDS,
    DEFAULT_TTL,
    GuardRejectionError,
    PolicyUnreadableError,
    ReserveConfigError,
    check_mute,
    detect_sender_reply_addr,
    dsh_trace_lock,
    extract_port,
    extract_trace_id,
    extract_wire_id,
    format_wire,
    is_processed,
    lock_message,
    route_index,
    lookup_reply_route,
    mark_processed,
    new_message_id,
    now_iso,
    record_reply_route,
    record_trace_route,
    self_name,
    sha256_text,
    validate_loop_guards,
    write_spool_event,
)
from bridge.wire_reserve import ReserveError, state_dir

SENDERS = ("codex", "dsh")
INLINE_LIMIT = 6000
CONFIRM_SECONDS = 20
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
AUTO_TARGET_TOKENS = frozenset({"auto", "latest"})


def target_file() -> Path:
    return state_dir() / "target_conversation.txt"


def audit_file() -> Path:
    return state_dir() / "bridge.log.jsonl"


def app_dir() -> Path:
    return config.settings()["antigravity_app_data"]


def agentapi_exe() -> Path:
    return config.settings()["antigravity_agentapi_exe"]


def transcript_full(conversation_id: str) -> Path:
    return app_dir() / "brain" / conversation_id / ".system_generated" / "logs" / "transcript_full.jsonl"


def transcript_compact(conversation_id: str) -> Path:
    return app_dir() / "brain" / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"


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
    else:
        for key in ("status", "message_id", "msg_id", "conversation_id", "delivered", "landed_step", "error", "answer"):
            if result.get(key) not in (None, ""):
                print(f"{key}: {result[key]}")


def _pid_alive(pid: Any) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, errors="replace", timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return f'"{pid}"' in out.stdout
    except (OSError, subprocess.TimeoutExpired):
        return False


def _port_open(port: Any) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.5):
            return True
    except (OSError, TypeError, ValueError):
        return False


def candidate_endpoints() -> list[dict[str, Any]]:
    if os.environ.get("TRI_BRIDGE_FORCE_AGENTAPI_FAIL") == "1":
        return []
    found: list[dict[str, Any]] = []
    if os.environ.get("ANTIGRAVITY_LS_ADDRESS") and os.environ.get("ANTIGRAVITY_CSRF_TOKEN"):
        found.append({
            "source": "env",
            "address": os.environ["ANTIGRAVITY_LS_ADDRESS"],
            "token": os.environ["ANTIGRAVITY_CSRF_TOKEN"],
            "version": os.environ.get("ANTIGRAVITY_LS_VERSION", ""),
        })
    for endpoint in found:
        config.loopback(endpoint["address"])
    return found


def run_agentapi(endpoint: dict[str, Any], args: list[str], timeout: int = 30) -> dict[str, Any]:
    env = os.environ.copy()
    env["ANTIGRAVITY_LS_ADDRESS"] = endpoint["address"]
    env["ANTIGRAVITY_CSRF_TOKEN"] = endpoint["token"]
    if endpoint.get("version"):
        env["ANTIGRAVITY_LS_VERSION"] = endpoint["version"]
    proc = subprocess.run(
        [str(agentapi_exe()), "agentapi", *args], env=env, capture_output=True,
        text=True, encoding="utf-8", errors="replace", timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    out = (proc.stdout or "").strip()
    try:
        payload = json.loads(out) if out else {}
    except json.JSONDecodeError:
        raise RuntimeError(f"agentapi 返回非 JSON：{out[:300]}")
    if proc.returncode != 0 or payload.get("error"):
        raise RuntimeError(str(payload.get("error") or proc.stderr.strip() or f"agentapi 退出码 {proc.returncode}"))
    return payload


def pick_endpoint(conversation_id: str, preferred_port: int | None = None, *, require_root=False) -> dict[str, Any]:
    endpoints = candidate_endpoints()
    if preferred_port:
        preferred = [ep for ep in endpoints if extract_port(ep.get("address")) == int(preferred_port)]
        others = [ep for ep in endpoints if extract_port(ep.get("address")) != int(preferred_port)]
        endpoints = preferred + others
    errors = []
    for ep in endpoints:
        try:
            reply = run_agentapi(ep, ["get-conversation-metadata", conversation_id], timeout=15)
            if require_root:
                meta = reply.get("result", reply)
                for key in ("conversationMetadata", "metadata"):
                    if isinstance(meta, dict) and key in meta:
                        meta = meta[key]
                if (not isinstance(meta, dict) or meta.get("nestingDepth") != 0
                        or meta.get("parentConversationId") != ""
                        or meta.get("rootConversationId", conversation_id) != conversation_id):
                    raise RuntimeError("root_conversation_unverified")
            return ep
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            errors.append(f"{ep['source']}: {exc}")
    raise LookupError("请打开目标 Antigravity 会话，并从宿主已授权的环境运行（ANTIGRAVITY_LS_ADDRESS 与 ANTIGRAVITY_CSRF_TOKEN）。" + (" | ".join(errors) or "未发现运行中的服务器"))


def read_target_config() -> tuple[str, str | None]:
    tf = target_file()
    raw = tf.read_text(encoding="utf-8-sig").strip() if tf.is_file() else ""
    if not raw or raw.lower() in AUTO_TARGET_TOKENS:
        return "auto", None
    if UUID_RE.match(raw):
        return "pinned", raw
    raise LookupError(f"目标会话 ID 格式不对：{raw}")


def resolve_target(
    explicit: str | None,
    *,
    require_endpoint: bool = False,
) -> tuple[str, dict[str, Any] | None, dict[str, Any]]:
    if explicit:
        raw = explicit.strip()
        if raw.lower() in AUTO_TARGET_TOKENS:
            mode = "auto"
            pinned = None
        else:
            if not UUID_RE.match(raw):
                raise LookupError(f"目标会话 ID 格式不对：{raw}")
            ep = pick_endpoint(raw) if require_endpoint else None
            return raw, ep, {
                "mode": "explicit", "target_mode": "explicit",
                "target_source": "cli --to",
                "target_last_user_at": None,
            }
    else:
        mode, pinned = read_target_config()

    if mode == "pinned" and pinned:
        ep = pick_endpoint(pinned) if require_endpoint else None
        return pinned, ep, {
            "mode": "pinned", "target_mode": "pinned",
            "target_source": "target_conversation.txt",
            "target_last_user_at": None,
        }

    cid, meta = antigravity_target.select(app_dir())
    ep = pick_endpoint(cid, require_root=meta["requires_root_check"]) if require_endpoint else None
    return cid, ep, meta


def read_target(explicit: str | None) -> str:
    cid, _, _ = resolve_target(explicit, require_endpoint=False)
    return cid


def iter_records(path: Path):
    if not path.is_file():
        return
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict):
                yield rec


def find_landing(conversation_id, wire_id, min_step, marker, wire_prefix):
    match = None
    for rec in iter_records(transcript_full(conversation_id)):
        step = rec.get("step_index")
        if type(step) is not int or step <= min_step or rec.get("type") != "SYSTEM_MESSAGE":
            continue
        _, delimiter, body = str(rec.get("content", "")).partition("[Message]")
        if not delimiter or marker not in body:
            continue
        header = re.search(r"\[[^\[\]\r\n]+→[^\[\]\r\n]+\]\s+\[msg-[0-9a-f]{4}\]", body)
        if not header or header.group() != f"{wire_prefix} [msg-{wire_id}]":
            continue
        if match and match["step_index"] != step:
            raise LookupError("Multiple Antigravity arrivals match the same delivery.")
        match = rec
    return match


def max_step_index(conversation_id: str) -> int:
    last = -1
    for rec in iter_records(transcript_full(conversation_id)):
        step = rec.get("step_index")
        if isinstance(step, int) and step > last:
            last = step
    return last


def agy_state():
    return state_dir() / "antigravity_deliveries.json"


def complete_landing(record, landing):
    mid, wid = record["message_id"], record["wire_id"]
    if record["expects_response"]:
        wire_reserve.update(wid, message_id=mid, status="landed")
    else:
        wire_reserve.release(wid, message_id=mid, reason="one-way-delivered")
    record.update(phase="landed", landed_step=landing["step_index"])
    save_delivery(agy_state(), record)


def observe_delivery(record):
    landing = find_landing(record["conversation_id"], record["wire_id"], record["offset"],
                           binding_marker(record["message_id"]), record.get("wire_prefix") or
                           f"[{config.display(record['sender'])}→{config.display('antigravity')}]")
    if landing and record.get("request_id") and landing.get("requestId") not in (None,record["request_id"]):
        raise LookupError("Antigravity host request IDs disagree")
    return landing


def finish_observed_landing(record, landing):
    mid, wid = record["message_id"], record["wire_id"]
    complete_landing(record, landing)
    record_reply_route(wire_id=wid, message_id=mid, sender=record["sender"], receiver="antigravity",
                       reply_addr=record.get("reply_addr"), trace_id=record.get("trace_id"))
    record_trace_route(trace_id=record.get("trace_id"), member="antigravity", reply_addr=record["target_addr"],
                       message_id=mid, wire_id=wid, overwrite=record.get("explicit_target", False))
    write_spool_event(
        event_id="evt-agy-landed-" + sha256_text(mid)[:48], message_id=mid, wire_id=wid,
        sender=record["sender"], receiver="antigravity", status="landed", channel="agentapi-send-message",
        audience=record["audience"], trace_id=record.get("trace_id"), reply_to=record.get("reply_to"),
        visited=list(dict.fromkeys([*record.get("visited", [record["sender"]]), "antigravity"])),
        attempt=record.get("attempt", 0), hop=record.get("hop", 1), ttl=max(0, record.get("ttl", 1) - 1),
        expects_response=record["expects_response"], content_kind=record.get("content_kind", "chat"),
        body_sha256=record["body_sha256"], body_preview=record.get("body_preview"), body_path=record.get("body_path"),
        evidence={"conversation_id":record["conversation_id"], "landed_step":landing["step_index"], "exit_code":0},
    )
    mark_processed("antigravity", mid, {"wire_id":wid, "landed_step":landing["step_index"]})


def reconcile(record, as_json):
    landing = observe_delivery(record)
    if landing:
        finish_observed_landing(record, landing)
    emit({"status":"delivered" if landing else record["phase"],"delivered":bool(landing),
          "conversation_id":record["conversation_id"], "message_id":record["message_id"],
          "wire_id":record["wire_id"], "reconciled":True}, as_json)
    return 0 if landing else 2


def find_answer(record, landing):
    for rec in iter_records(transcript_full(record["conversation_id"])):
        if rec.get("step_index", -1) <= landing["step_index"]:
            continue
        kind, body = rec.get("type"), str(rec.get("content", ""))
        if kind == "USER_INPUT" or (kind == "SYSTEM_MESSAGE" and "[Message]" in body):
            break
        if (kind == "PLANNER_RESPONSE" and rec.get("status") == "DONE"
                and body.lstrip().startswith(record.get("reply_prefix") or f"[{config.display('antigravity')}→{config.display(record['sender'])}]")
                and re.search(rf"(?<![A-Za-z0-9_])msg-{record['wire_id']}(?![0-9a-fA-F])", body)):
            return rec
    return None


def prepare_body(
    sender: str,
    body: str,
    wire_id: str,
    trace_id: str | None,
    reply_addr: str | None = None,
) -> tuple[str, dict[str, Any]]:
    me = self_name()
    extra: dict[str, Any] = {}
    cleaned = body.strip()
    if len(cleaned) > INLINE_LIMIT:
        path, digest = store_payload(cleaned)
        extra = {"payload_path": str(path), "payload_sha256": digest, "payload_chars": len(cleaned)}
        cleaned = (
            f"正文较长（{len(cleaned)} 字），已存为 {path}（SHA256 {digest}）。"
            f"请读取该文件后处理，回复时回显 msg-{wire_id}。"
        )
    wire = format_wire(sender, me, wire_id, cleaned, trace_id=trace_id, reply_addr=reply_addr)
    return wire, extra


def cmd_send(args) -> int:
    with ExitStack() as resources:
        return send_with_resources(args, resources)


def send_with_resources(args, resources) -> int:
    me = self_name()
    sender = args.sender
    if args.text_file is not None:
        text = args.text_file.read_text(encoding="utf-8-sig")
        body_path = str(args.text_file.resolve())
    else:
        text = args.text or ""
        body_path = None
    if not text.strip():
        raise ValueError("消息为空")

    message_id = args.message_id or new_message_id()
    trace_id = args.trace_id or extract_trace_id(text)
    requested_wid = (args.msg_id or extract_wire_id(text))
    visited = [config.member(v) for v in (args.visited or "").split(",") if v.strip()] or [sender]
    audience = [config.member(a) for a in (args.audience or "").split(",") if a.strip()] or [sender, me]
    expects_response = not args.no_response
    body_sha = sha256_text(text)

    # 1. A-严格保留器强制检查（禁止绕过）
    if args.no_reserve or os.environ.get("TRI_BRIDGE_DISABLE_RESERVE") == "1":
        err = "A-严格拦截：禁止绕过共享 wire_reserve.py 保留器发送消息"
        write_spool_event(
            message_id=message_id, wire_id=None, sender=sender, receiver=me,
            status="failed", channel="agentapi-send-message", attempt=args.attempt,
            trace_id=trace_id, reply_to=args.reply_to, audience=audience,
            visited=visited, hop=args.hop, ttl=args.ttl,
            expects_response=expects_response, content_kind=args.content_kind,
            body_preview=text, body_path=body_path, body_sha256=body_sha,
            evidence={"exit_code": 6, "reason": "wire_reserve_not_integrated", "error": err},
        )
        emit({"status": "failed", "reason": "wire_reserve_not_integrated", "error": err,
              "message_id": message_id, "exit_code": 6}, True)
        return 6

    # 2. 先查双向静音（必须在调用 agentapi 之前；策略不可解析 fail-closed exit 5）
    try:
        muted, mute_reason = check_mute(sender, me, direction="inbound", audience=audience)
    except ReserveConfigError as exc:
        emit({"status":"rejected","reason":"wire_reserve_not_integrated","error":str(exc),"exit_code":6},True)
        return 6
    except PolicyUnreadableError as exc:
        write_spool_event(
            message_id=message_id, wire_id=None, sender=sender, receiver=me,
            status="rejected", channel="agentapi-send-message", attempt=args.attempt,
            trace_id=trace_id, reply_to=args.reply_to, audience=audience,
            visited=visited, hop=args.hop, ttl=args.ttl,
            expects_response=expects_response, content_kind=args.content_kind,
            body_preview=None, body_path=None, body_sha256=None,
            evidence={"exit_code": 5, "reason": "policy_unreadable", "error": str(exc)},
        )
        emit({"status": "rejected", "delivered": False, "reason": "policy_unreadable",
              "message_id": message_id, "error": str(exc), "exit_code": 5}, True)
        return 5
    if muted:
        ev, _ = write_spool_event(
            message_id=message_id, wire_id=None, sender=sender, receiver=me,
            status="muted", channel="agentapi-send-message", attempt=args.attempt,
            trace_id=trace_id, reply_to=args.reply_to, audience=audience,
            visited=visited, hop=args.hop, ttl=args.ttl,
            expects_response=expects_response, content_kind=args.content_kind,
            body_preview=None, body_path=None, body_sha256=None,
            evidence={"exit_code": 5, "mute_reason": mute_reason},
        )
        audit({"time": now_iso(), "op": "send", "status": "muted", "from": sender, "to": me,
               "message_id": message_id, "reason": mute_reason})
        emit({
            "status": "muted", "delivered": False, "from": sender, "to": me,
            "message_id": message_id, "reason": mute_reason, "event_id": ev["event_id"],
        }, args.json)
        return 5

    # 3. 防循环 + 已处理 message_id 去重
    try:
        validate_loop_guards(
            sender=sender, receiver=me, message_id=message_id,
            attempt=args.attempt, hop=args.hop, ttl=args.ttl,
            visited=visited, expects_response=expects_response,
            content_kind=args.content_kind, is_forward=args.is_forward,
            allow_loop=args.allow_loop,
        )
        lock_message(resources, me, message_id)
        route_index()
        prev = is_processed(me, message_id)
        known = delivery_index(agy_state()).get(message_id)
        if known and known.get("phase") in ("pending_verify","accepted","landed") and not prev:
            if (known["sender"] != sender or known["body_sha256"] != body_sha
                    or (args.to and args.to.strip().lower() not in AUTO_TARGET_TOKENS and known["conversation_id"] != args.to)
                    or (args.target_addr and not args.to and args.target_addr not in (known["target_addr"], known.get("requested_addr")))
                    or (trace_id and known.get("trace_id") != trace_id)):
                raise LookupError("Message ID belongs to a different delivery")
            return reconcile(known, args.json)
        if prev is not None:
            raise GuardRejectionError(f"重复消息拦截：message_id={message_id} 已于 {prev.get('processed_at')} 处理")
    except GuardRejectionError as exc:
        write_spool_event(
            message_id=message_id, wire_id=None, sender=sender, receiver=me,
            status="rejected", channel="agentapi-send-message", attempt=args.attempt,
            trace_id=trace_id, reply_to=args.reply_to, audience=audience,
            visited=visited, hop=args.hop, ttl=args.ttl,
            expects_response=expects_response, content_kind=args.content_kind,
            body_preview=text, body_path=body_path, body_sha256=body_sha,
            evidence={"exit_code": 7, "error": str(exc)},
        )
        emit({"status": "rejected", "delivered": False, "message_id": message_id, "error": str(exc)}, True)
        return 7

    sender_reply_addr = detect_sender_reply_addr(sender, explicit_addr=args.from_addr)
    preferred_port = None
    route = None
    route_source = None
    forced_auto = bool(args.to and args.to.strip().lower() in AUTO_TARGET_TOKENS)
    try:
        resources.enter_context(dsh_trace_lock(trace_id))
        if forced_auto and (args.reply_to or args.target_addr):
            raise antigravity_target.Unresolved("auto_route_conflict")
        if not args.to or forced_auto:
            route, route_source = lookup_reply_route(
                target_member=me, caller_sender=sender, reply_to=args.reply_to,
                trace_id=trace_id, explicit_addr=args.target_addr)
        if route:
            if forced_auto:
                raise antigravity_target.Unresolved("auto_route_conflict")
            conversation_id, preferred_port = route["target_id"], route["port"]
            target_meta = {"target_mode": "reply-route", "target_source": route_source,
                           "target_last_user_at": None}
        else:
            conversation_id, _, target_meta = resolve_target(args.to, require_endpoint=False)
            route_source = target_meta["target_source"]
        endpoint = pick_endpoint(conversation_id, preferred_port=preferred_port,
                                 require_root=target_meta.get("requires_root_check", False))
        actual_port = extract_port(endpoint.get("address"))
        if preferred_port and preferred_port != actual_port:
            route_source = f"{route_source} (port {preferred_port}->{actual_port or 'live'})"
            target_meta["target_source"] = route_source
    except (LookupError, OSError, ValueError, RuntimeError) as exc:
        detail = getattr(exc, "details", {"reason": str(exc)})
        ev, _ = write_spool_event(
            message_id=message_id, wire_id=None, sender=sender, receiver=me,
            status="rejected", channel="agentapi-send-message", attempt=args.attempt,
            trace_id=trace_id, reply_to=args.reply_to, audience=audience, visited=visited,
            hop=args.hop, ttl=args.ttl, expects_response=expects_response, content_kind=args.content_kind,
            evidence={"phase": "preflight", "exit_code": 4, "reason": detail["reason"]})
        emit({**detail, "status": "rejected", "delivered": False, "message_id": message_id,
              "wire_id": None, "exit_code": 4, "event_id": ev["event_id"]}, True)
        return 4

    # 4. 独占申请 4hex wire_id
    try:
        reservation = wire_reserve.reserve(
            message_id,
            channel="agentapi-send-message",
            entry=f"send_to_antigravity:{sender}",
            requested_wire_id=requested_wid,
            timeout_seconds=args.reserve_timeout,
        )
    except ReserveError as exc:
        write_spool_event(
            message_id=message_id, wire_id=requested_wid, sender=sender, receiver=me,
            status="rejected", channel="agentapi-send-message", attempt=args.attempt,
            trace_id=trace_id, reply_to=args.reply_to, audience=audience,
            visited=visited, hop=args.hop, ttl=args.ttl,
            expects_response=expects_response, content_kind=args.content_kind,
            body_preview=text, body_path=body_path, body_sha256=body_sha,
            evidence={
                "conversation_id": conversation_id,
                "reply_addr": sender_reply_addr,
                "route_source": route_source,
                "exit_code": 6,
                "error": str(exc),
            },
        )
        emit({"status": "rejected", "delivered": False, "message_id": message_id, "error": str(exc)}, True)
        return 6

    wire_id = reservation["wire_id"]
    effective_body_path = body_path
    started = time.time()
    try:
        wire, extra = prepare_body(sender, text, wire_id, trace_id, reply_addr=sender_reply_addr)
        effective_body_path = extra.get("payload_path") or body_path
        step_before = max_step_index(conversation_id)
        if os.environ.get("TRI_BRIDGE_FORCE_SEND_FAIL") == "1":
            raise RuntimeError("forced send-message failure")
        wire += " " + binding_marker(message_id)
        record = {"message_id":message_id, "wire_id":wire_id, "conversation_id":conversation_id,
                  "sender":sender, "phase":"pending_verify", "offset":step_before, "trace_id":trace_id,
                  "reply_addr":sender_reply_addr, "target_addr":f"agy:{actual_port}/{conversation_id}",
                  "expects_response":expects_response, "body_sha256":body_sha, "audience":audience}
        record.update(wire_prefix=f"[{config.display(sender)}→{config.display(me)}]",
                      reply_prefix=f"[{config.display(me)}→{config.display(sender)}]",
                      body_preview=text[:500], body_path=effective_body_path, content_kind=args.content_kind,
                      hop=args.hop, ttl=args.ttl, attempt=args.attempt, visited=visited, reply_to=args.reply_to,
                      explicit_target=bool(args.to or args.target_addr), requested_addr=args.target_addr)
        save_delivery(agy_state(), record)
        receipt = run_agentapi(endpoint, ["send-message", conversation_id, wire], timeout=60)
        if receipt.get("requestId"):
            record["request_id"] = receipt["requestId"]
        record["phase"] = "accepted"
        save_delivery(agy_state(), record)
    except (LookupError, RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        if "record" in locals() and delivery_index(agy_state()).get(message_id):
            emit({"status":"pending_verify","wire_id":wire_id,"message_id":message_id,
                  "error":str(exc),"delivered":False},args.json)
            return 2
        wire_reserve.release(wire_id, message_id=message_id, reason="failed")
        ev, _ = write_spool_event(
            message_id=message_id, wire_id=wire_id, sender=sender, receiver=me,
            status="failed", channel="agentapi-send-message", attempt=args.attempt,
            trace_id=trace_id, reply_to=args.reply_to, audience=audience,
            visited=visited, hop=args.hop, ttl=args.ttl,   # 失败不递减 ttl
            expects_response=expects_response, content_kind=args.content_kind,
            body_preview=text, body_path=effective_body_path, body_sha256=body_sha,
            evidence={
                "conversation_id": conversation_id,
                "reply_addr": sender_reply_addr,
                "route_source": route_source,
                "exit_code": 1,
                "error": str(exc),
            },
        )
        audit({"time": now_iso(), "op": "send", "status": "failed", "delivered": False,
               "message_id": message_id, "msg_id": wire_id, "from": sender,
               "conversation_id": conversation_id, "reply_addr": sender_reply_addr,
               "route_source": route_source, **target_meta, "error": str(exc)})
        emit({
            "status": "failed", "delivered": False, "message_id": message_id, "msg_id": wire_id,
            "wire_id": wire_id, "from": sender, "conversation_id": conversation_id,
            "reply_addr": sender_reply_addr, "route_source": route_source,
            **target_meta,
            "attempt": args.attempt, "ttl": args.ttl, "event_id": ev["event_id"], "error": str(exc),
        }, args.json)
        return 1

    # 6. 确认落地到 transcript_full.jsonl
    landed = None
    deadline = time.time() + max(1, args.confirm_seconds)
    while time.time() < deadline:
        landed = observe_delivery(record)
        if landed:
            break
        time.sleep(1.0)

    if landed:
        status_spool = "landed"
        status_cli = "delivered"
        complete_landing(record, landed)
        next_ttl = max(0, args.ttl - 1)
        next_visited = list(dict.fromkeys([*visited, me]))
        exit_code = 0
    else:
        status_spool = "accepted"
        status_cli = "accepted"
        wire_reserve.update(wire_id, message_id=message_id, status="accepted")
        next_ttl = args.ttl   # 未确认落地不提前递减 ttl
        next_visited = visited
        exit_code = 2

    record_reply_route(
        wire_id=wire_id,
        message_id=message_id,
        sender=sender,
        receiver=me,
        reply_addr=sender_reply_addr,
        trace_id=trace_id,
    )
    endpoint_port = extract_port(endpoint.get("address"))
    if trace_id:
        record_trace_route(
            trace_id=trace_id,
            member=me,
            reply_addr=f"agy:{endpoint_port or 0}/{conversation_id}",
            message_id=message_id,
            wire_id=wire_id,
            overwrite=bool(args.to or args.target_addr),
        )

    ev, _ = write_spool_event(
        message_id=message_id, wire_id=wire_id, sender=sender, receiver=me,
        event_id="evt-agy-landed-" + sha256_text(message_id)[:48] if landed else None,
        status=status_spool, channel="agentapi-send-message", attempt=args.attempt,
        trace_id=trace_id, reply_to=args.reply_to, audience=audience,
        visited=next_visited, hop=args.hop, ttl=next_ttl,
        expects_response=expects_response, content_kind=args.content_kind,
        body_preview=text, body_path=effective_body_path, body_sha256=body_sha,
        evidence={
            "conversation_id": conversation_id,
            "landed_step": landed.get("step_index") if landed else None,
            "reply_addr": sender_reply_addr,
            "route_source": route_source,
            "exit_code": exit_code,
        },
    )

    if landed:
        mark_processed(me,message_id,{"wire_id":wire_id,"landed_step":landed["step_index"]})

    result = {
        "status": status_cli,
        "spool_status": status_spool,
        "delivered": bool(landed),
        "message_id": message_id,
        "msg_id": wire_id,
        "wire_id": wire_id,
        "trace_id": trace_id,
        "from": sender,
        "to": me,
        "reply_addr": sender_reply_addr,
        "route_source": route_source,
        "attempt": args.attempt,
        "ttl": next_ttl,
        "conversation_id": conversation_id,
        "endpoint_port": endpoint_port,
        **target_meta,
        "wire_text": wire if len(wire) <= 500 else wire[:500] + "…",
        "landed_step": landed.get("step_index") if landed else None,
        "landed_at": landed.get("created_at") if landed else None,
        "endpoint_source": endpoint["source"],
        "event_id": ev["event_id"],
        "elapsed_ms": int((time.time() - started) * 1000),
        **extra,
    }
    audit({"time": now_iso(), "op": "send", **{k: v for k, v in result.items() if k != "wire_text"},
           "chars": len(wire)})
    emit(result, args.json)
    return exit_code


def cmd_answer(args) -> int:
    with ExitStack() as resources:
        records = delivery_index(agy_state())
        ref = args.msg_id
        if re.fullmatch(r"[a-fA-F0-9]{4}",ref):
            selected = select_delivery(records, wire_id=ref)
        else:
            selected = select_delivery(records, message_id=ref)
        mid = selected["message_id"]
        lock_message(resources, "antigravity", mid)
        record = delivery_index(agy_state())[mid]
        cid, wid = record["conversation_id"], record["wire_id"]
        if args.to and args.to != cid:
            raise LookupError("The specified session does not own this message.")
        deadline = time.monotonic() + max(0, args.wait)
        while True:
            landing = observe_delivery(record)
            answer = find_answer(record, landing) if landing else None
            if answer or time.monotonic() >= deadline:
                break
            time.sleep(1)
        if landing and not is_processed("antigravity", mid):
            finish_observed_landing(record, landing)
        if answer and record["phase"] != "answered":
            if record["expects_response"]:
                wire_reserve.update(wid,message_id=mid,status="answered")
            write_spool_event(event_id="evt-answer-"+sha256_text(mid)[:48], message_id=mid,wire_id=wid,
                              sender=record["sender"],receiver="antigravity",status="answered",channel="agentapi-send-message",
                              trace_id=record.get("trace_id"),audience=record["audience"],body_preview=answer["content"],
                              evidence={"landed_step":landing["step_index"],"answer_step":answer["step_index"],"exit_code":0})
            record["phase"] = "answered"
            save_delivery(agy_state(),record)
        body = answer.get("content") if answer else None
        emit({"msg_id":wid,"wire_id":wid,"message_id":mid,"conversation_id":cid,"landed":bool(landing),
              "status":"answered" if answer else ("pending" if landing else "not-landed"),
              "answer":body,"answer_step":answer.get("step_index") if answer else None},args.json)
        if answer and args.output:
            args.output.parent.mkdir(parents=True,exist_ok=True)
            args.output.write_text(body+"\n",encoding="utf8")
        return 0 if answer else 3 if landing else 4


def cmd_check(args) -> int:
    try:
        if all(check_mute(sender, self_name(), direction="inbound")[0] for sender in SENDERS):
            emit({"status":"muted", "skipped":True}, True)
            return 0
    except (PolicyUnreadableError, ReserveConfigError) as exc:
        code = 5 if isinstance(exc, PolicyUnreadableError) else 6
        emit({"status":"rejected","exit_code":code,"error":str(exc)}, True)
        return code
    conversation_id, endpoint, target_meta = resolve_target(args.to, require_endpoint=True)
    assert endpoint is not None
    endpoint_port = extract_port(endpoint.get("address"))
    # Reservations are atomically replaced. Expire entries in this local copy only.
    reservations = wire_reserve._load_unlocked(wire_reserve.reserve_file())
    wire_reserve._prune_expired_unlocked(reservations, time.time())
    result = {
        "status": "ok",
        "receiver": self_name(),
        "conversation_id": conversation_id,
        "endpoint_port": endpoint_port,
        "reply_addr": f"agy:{endpoint_port or 0}/{conversation_id}",
        **target_meta,
        "endpoint_source": endpoint["source"],
        "ls_version": endpoint.get("version"),
        "agentapi_exe": str(agentapi_exe()),
        "transcript_exists": transcript_full(conversation_id).is_file(),
        "wire_reserve_active": len(reservations["active"]),
    }
    emit(result, True)
    return 0


def cmd_target(args) -> int:
    tf = target_file()
    if args.auto or (args.set and args.set.strip().lower() in AUTO_TARGET_TOKENS):
        state_dir().mkdir(parents=True, exist_ok=True)
        tf.write_text("auto", encoding="utf-8")
        cid, _, target_meta = resolve_target(None, require_endpoint=False)
        audit({"time": now_iso(), "op": "set-target", "mode": "auto", "conversation_id": cid})
        if args.json:
            emit({"conversation_id": cid, **target_meta}, True)
        else:
            print(cid)
        return 0
    if args.set:
        tid = args.set.strip()
        if not UUID_RE.match(tid):
            raise LookupError(f"目标会话 ID 格式不对：{tid}")
        state_dir().mkdir(parents=True, exist_ok=True)
        tf.write_text(tid, encoding="utf-8")
        audit({"time": now_iso(), "op": "set-target", "mode": "pinned", "conversation_id": tid})
    cid, _, target_meta = resolve_target(None, require_endpoint=False)
    if args.json:
        emit({"conversation_id": cid, **target_meta}, True)
    else:
        print(cid)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="把消息投递进 Antigravity 当前会话窗口（方案 A-严格）")
    ap.epilog = "Global options: " + ", ".join(config.CLI_OPTIONS)
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("send")
    s.add_argument("--from", dest="sender", type=config.member, choices=SENDERS, required=True)
    src = s.add_mutually_exclusive_group(required=True)
    src.add_argument("--text")
    src.add_argument("--text-file", type=Path)
    s.add_argument("--to", help="覆盖目标会话 UUID，或传 auto 强制跟随最新用户会话")
    s.add_argument("--from-addr", help="覆盖发送方回邮窗口地址（默认自动探测，如 dsh:<端口>/<sessionId> 或 codex/<threadId>）")
    s.add_argument("--target-addr", help="指定目标 Antigravity 回邮窗口地址（格式 agy:<端口>/<UUID>）")
    s.add_argument("--message-id", help="逻辑消息 ID（重试时保持不变）")
    s.add_argument("--msg-id", help="四位十六进制 wire_id（须通过共享保留器）")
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
    s.add_argument("--confirm-seconds", type=int, default=CONFIRM_SECONDS)
    s.add_argument("--json", action="store_true")

    a = sub.add_parser("answer")
    a.add_argument("--msg-id", required=True, help="Full logical message ID or uniquely bound 4-hex wire ID")
    a.add_argument("--to")
    a.add_argument("--wait", type=int, default=0, help="脚本层轮询秒数，默认不等待")
    a.add_argument("--output", type=Path)
    a.add_argument("--json", action="store_true")

    c = sub.add_parser("check")
    c.add_argument("--json", action="store_true")
    c.add_argument("--to")
    c.add_argument("--explain", action="store_true")

    t = sub.add_parser("target")
    g = t.add_mutually_exclusive_group(required=True)
    g.add_argument("--show", action="store_true")
    g.add_argument("--set", help="固定目标会话 UUID，或传 auto 切换为自动跟随最新用户会话")
    g.add_argument("--auto", action="store_true", help="切换为自动跟随最新用户对话窗口")
    t.add_argument("--json", action="store_true")
    t.add_argument("--explain", action="store_true")

    args = ap.parse_args()
    if getattr(args, "explain", False):
        args.json = True
    handlers = {"send": cmd_send, "answer": cmd_answer, "check": cmd_check, "target": cmd_target}
    try:
        return handlers[args.cmd](args)
    except antigravity_target.Unresolved as exc:
        emit({**exc.details, "hint":"Open a main Antigravity chat. For delivery run in an authorized host environment with ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN."}, True)
        return 4
    except (LookupError, wire_reserve.ReservationConflictError) as exc:
        emit({"status": "error", "error": str(exc)}, True)
        return 4
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        emit({"status": "error", "error": str(exc)}, True)
        return 1


if __name__ == "__main__":
    sys.exit(config.run_cli(main))
