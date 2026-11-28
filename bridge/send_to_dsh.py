"""send to dsh — local collaboration CLI."""
from __future__ import annotations

from contextlib import ExitStack

import argparse
import json
import os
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


from bridge import wire_reserve
from bridge.event_spool import dsh_first_route, dsh_preview, dsh_trace_lock, dsh_mode, DshTargetError, dsh_set_target
from bridge.event_spool import (
    ALLOWED_CONTENT_KINDS,
    DEFAULT_TTL,
    GuardRejectionError,
    PolicyUnreadableError,
    ReserveConfigError,
    check_mute,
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
    sha256_text,
    validate_loop_guards,
    write_spool_event,
)
from bridge.wire_reserve import file_lock, ReserveError, atomic_write_json, state_dir

from bridge import dsh_client


def wrapper_state_file() -> Path:
    return state_dir() / "send_to_dsh_state.json"


def load_wrapper_state() -> dict[str, Any]:
    p = wrapper_state_file()
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def save_wrapper_state(changes: dict[str, Any]) -> None:
    with file_lock(wrapper_state_file().with_suffix(".lock")):
        data = load_wrapper_state()
        data.update(changes)
        atomic_write_json(wrapper_state_file(), data)


def emit(obj: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(obj, ensure_ascii=False, indent=2))
    else:
        ans = (obj.get("answer") or "").strip()
        if ans:
            print(ans)
            return
        for k in ("status", "message_id", "wire_id", "request_id", "error"):
            if obj.get(k) not in (None, ""):
                print(f"{k}: {obj[k]}")


def call_client(cli_args, timeout=None):
    from contextlib import redirect_stderr, redirect_stdout
    from io import StringIO
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = dsh_client.main(cli_args)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
            print(exc, file=sys.stderr)
    stdout = out.getvalue().strip()
    try:
        parsed = json.loads(stdout) if stdout else None
    except ValueError:
        parsed = None
    return code, parsed, stdout, err.getvalue().strip()


def cmd_check(args) -> int:
    try:
        muted, reason = check_mute("codex","dsh")
    except (PolicyUnreadableError, ReserveConfigError) as exc:
        code = 5 if isinstance(exc,PolicyUnreadableError) else 6
        emit({"status":"rejected","error":str(exc),"exit_code":code},True)
        return code
    if muted:
        emit({"status":"muted","skipped":True,"reason":reason},True)
        return 0
    args.token = args.token or config.dsh_token()
    cmd = ["--check"]
    if args.url:
        cmd.extend(["--url", args.url])
    if args.token:
        cmd.extend(["--token", args.token])
    code, parsed, stdout, stderr = call_client(cmd, timeout=25)
    res_snap = wire_reserve.snapshot()
    out = {
        "ok": code == 0 and bool(parsed and parsed.get("ok")),
        "entry": "send_to_dsh",
        "strict_wire_reserve": True,
        "dsh_bridge": parsed if parsed is not None else {"raw": stdout, "stderr": stderr},
        "wire_reserve": {
            "active_count": res_snap["active_count"],
            "reserve_file": res_snap["reserve_file"],
        },
    }
    if out["ok"]:
        info = dsh_preview(args.url,args.token)
        out.update(autoTarget=info.get("autoTarget"),uiFocus=info.get("uiFocus"),dsh_target_mode=dsh_mode())
    emit(out, True)
    return 0 if out["ok"] else 4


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
    if getattr(args, "explain", False):
        args.json = True
    sender = args.sender
    receiver = "dsh"
    if args.text_file:
        text = args.text_file.read_text(encoding="utf-8-sig")
        body_path = str(args.text_file.resolve())
    else:
        text = args.text or ""
        body_path = None
    if not text.strip():
        emit({"status": "error", "error": "任务正文为空"}, True)
        return 1

    message_id = args.message_id or new_message_id()
    trace_id = args.trace_id or extract_trace_id(text)
    requested_wid = args.msg_id or extract_wire_id(text)
    visited = [config.member(v) for v in (args.visited or "").split(",") if v.strip()] or [sender]
    audience = [config.member(a) for a in (args.audience or "").split(",") if a.strip()] or [sender, receiver]
    expects_response = not args.no_response
    body_sha = sha256_text(text)

    # 1. A-严格保留器强制检查（未接入或禁用即拒发 exit 6）
    if args.no_reserve or os.environ.get("TRI_BRIDGE_DISABLE_RESERVE") == "1":
        err = "A-严格拦截：禁止绕过共享 wire_reserve.py 保留器发送 DSH 消息"
        write_spool_event(
            message_id=message_id, wire_id=None, sender=sender, receiver=receiver,
            status="failed", channel="dsh-tri-bridge", attempt=args.attempt,
            trace_id=trace_id, reply_to=args.reply_to, audience=audience,
            visited=visited, hop=args.hop, ttl=args.ttl,
            expects_response=expects_response, content_kind=args.content_kind,
            body_preview=text, body_path=body_path, body_sha256=body_sha,
            evidence={"exit_code": 6, "reason": "wire_reserve_not_integrated", "error": err},
        )
        emit({"status": "failed", "reason": "wire_reserve_not_integrated", "error": err,
              "message_id": message_id, "exit_code": 6}, True)
        return 6

    # 2. 先查双向静音（绝不先发后判、绝不排队；策略不可解析时 fail-closed exit 5）
    try:
        muted, mute_reason = check_mute(sender, receiver, direction="outbound", audience=audience)
    except ReserveConfigError as exc:
        emit({"status":"rejected","reason":"wire_reserve_not_integrated","error":str(exc),"exit_code":6},True)
        return 6
    except PolicyUnreadableError as exc:
        write_spool_event(
            message_id=message_id, wire_id=None, sender=sender, receiver=receiver,
            status="rejected", channel="dsh-tri-bridge", attempt=args.attempt,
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
        write_spool_event(
            message_id=message_id, wire_id=None, sender=sender, receiver=receiver,
            status="muted", channel="dsh-http", attempt=args.attempt,
            trace_id=trace_id, reply_to=args.reply_to, audience=audience,
            visited=visited, hop=args.hop, ttl=args.ttl,
            expects_response=expects_response, content_kind=args.content_kind,
            body_preview=None, body_path=None, body_sha256=None,
            evidence={"exit_code": 5, "mute_reason": mute_reason},
        )
        emit({
            "status": "muted", "ok": False, "to": receiver, "from": sender,
            "message_id": message_id, "reason": mute_reason,
        }, args.json)
        return 5

    # 3. 防循环 + 已处理 message_id 去重校验
    try:
        validate_loop_guards(
            sender=sender, receiver=receiver, message_id=message_id,
            attempt=args.attempt, hop=args.hop, ttl=args.ttl,
            visited=visited, expects_response=expects_response,
            content_kind=args.content_kind, is_forward=args.is_forward,
            allow_loop=args.allow_loop,
        )
        lock_message(resources, receiver, message_id)
        prev = is_processed(receiver, message_id)
        if prev is not None:
            raise GuardRejectionError(f"重复消息拦截：message_id={message_id} 已于 {prev.get('processed_at')} 处理")
    except GuardRejectionError as exc:
        write_spool_event(
            message_id=message_id, wire_id=None, sender=sender, receiver=receiver,
            status="rejected", channel="dsh-http", attempt=args.attempt,
            trace_id=trace_id, reply_to=args.reply_to, audience=audience,
            visited=visited, hop=args.hop, ttl=args.ttl,
            expects_response=expects_response, content_kind=args.content_kind,
            body_preview=text, body_path=body_path, body_sha256=body_sha,
            evidence={"exit_code": 7, "error": str(exc)},
        )
        emit({"status": "rejected", "ok": False, "message_id": message_id, "error": str(exc)}, True)
        return 7

    args.token = args.token or config.dsh_token()
    resources.enter_context(dsh_trace_lock(trace_id if not (args.session_id or args.target_addr or args.reply_to) else None))
    try:
        sender_reply_addr = detect_sender_reply_addr(sender, explicit_addr=args.from_addr)
        target_route: dict[str, Any] | None = None
        route_source: str | None = None
        if not args.session_id:
            target_route, route_source = lookup_reply_route(
                target_member=receiver,
                caller_sender=sender,
                reply_to=args.reply_to,
                trace_id=trace_id,
                explicit_addr=args.target_addr,
            )
        else:
            route_source = "cli --session-id"
    except LookupError as exc:
        emit({"status": "error", "ok": False, "message_id": message_id, "error": str(exc)}, True)
        return 4
    except ValueError as exc:
        emit({"status": "error", "ok": False, "message_id": message_id, "error": str(exc)}, True)
        return 1

    if not args.session_id and target_route is None:
        try:
            target_route, route_source = dsh_first_route(args.url, args.token)
        except DshTargetError as exc:
            write_spool_event(
                message_id=message_id, wire_id=None, sender=sender, receiver="dsh",
                status="rejected", channel="dsh-http", trace_id=trace_id,
                attempt=args.attempt, reply_to=args.reply_to, content_kind=args.content_kind,
                evidence={"exit_code": 4, "reason": exc.result.get("reason"), "phase": "preflight"},
            )
            raise

    # 4. 独占申请 4hex wire_id
    try:
        reservation = wire_reserve.reserve(
            message_id,
            channel="dsh-http",
            entry="send_to_dsh",
            requested_wire_id=requested_wid,
            timeout_seconds=args.reserve_timeout,
        )
    except ReserveError as exc:
        write_spool_event(
            message_id=message_id, wire_id=requested_wid, sender=sender, receiver=receiver,
            status="rejected", channel="dsh-http", attempt=args.attempt,
            trace_id=trace_id, reply_to=args.reply_to, audience=audience,
            visited=visited, hop=args.hop, ttl=args.ttl,
            expects_response=expects_response, content_kind=args.content_kind,
            body_preview=text, body_path=body_path, body_sha256=body_sha,
            evidence={
                "reply_addr": sender_reply_addr,
                "route_source": route_source,
                "exit_code": 6,
                "error": str(exc),
            },
        )
        emit({"status": "rejected", "ok": False, "message_id": message_id, "error": str(exc)}, True)
        return 6

    wire_id = reservation["wire_id"]
    wire_text = format_wire(sender, receiver, wire_id, text, trace_id=trace_id, reply_addr=sender_reply_addr)

    payload_dir = state_dir() / "payloads"
    payload_dir.mkdir(parents=True, exist_ok=True)
    tmp_prompt = payload_dir / f"wrap_{sha256_text(message_id)}_{wire_id}.md"
    tmp_prompt.write_text(wire_text, encoding="utf-8")

    effective_session_id = args.session_id or (target_route["target_id"] if target_route else None)
    effective_url = args.url
    if not effective_url and target_route and target_route.get("port"):
        probed = probe_dsh_port_url(target_route["port"], token=args.token)
        if probed:
            effective_url = probed
        else:
            route_source = f"{route_source} (port {target_route['port']}->live)"

    if effective_session_id and effective_session_id != "auto":
        try:
            checked = dsh_preview(effective_url, args.token, effective_session_id).get("checkedSession", {})
            if checked.get("exists") is not True or checked.get("sessionId") != effective_session_id:
                raise LookupError("Target is not present at the published endpoint")
        except (OSError,ValueError,LookupError) as exc:
            wire_reserve.release(wire_id,message_id=message_id,reason="unresolved")
            emit({"status":"unresolved","error":str(exc)},True)
            return 4

    cmd = ["--text-file", str(tmp_prompt), "--msg-id", wire_id, "--json"]
    if effective_session_id and effective_session_id != "auto":
        cmd.append("--pinned")
    if effective_session_id:
        cmd.extend(["--session-id", effective_session_id])
    if effective_url:
        cmd.extend(["--url", effective_url])
    if args.token:
        cmd.extend(["--token", args.token])

    started = time.time()
    try:
        code, resp, stdout, stderr = call_client(cmd, timeout=60)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        code, resp, stdout, stderr = 1, None, "", str(exc)

    ok = code == 0 and isinstance(resp, dict) and (resp.get("status") in {"accepted", "answered"} or resp.get("ok") is True)
    if code == 4 and isinstance(resp, dict) and resp.get("status") == "unresolved":
        wire_reserve.release(wire_id, message_id=message_id, reason="unresolved")
        write_spool_event(message_id=message_id, wire_id=wire_id, sender=sender, receiver=receiver,
            status="rejected", channel="dsh-http", trace_id=trace_id, body_preview=text, evidence={"exit_code":4,"reason":resp.get("reason")})
        emit(resp, True)
        return 4
    if not ok:
        wire_reserve.release(wire_id, message_id=message_id, reason="failed")
        err_msg = (resp.get("error") if isinstance(resp, dict) else None) or stderr or stdout or f"dsh_client 退出码 {code}"
        ev, _ = write_spool_event(
            message_id=message_id, wire_id=wire_id, sender=sender, receiver=receiver,
            status="failed", channel="dsh-http", attempt=args.attempt,
            trace_id=trace_id, reply_to=args.reply_to, audience=audience,
            visited=visited, hop=args.hop, ttl=args.ttl,   # 失败不递减 ttl
            expects_response=expects_response, content_kind=args.content_kind,
            body_preview=text, body_path=body_path or str(tmp_prompt), body_sha256=body_sha,
            evidence={
                "reply_addr": sender_reply_addr,
                "route_source": route_source,
                "exit_code": code if code != 0 else 1,
                "error": err_msg,
                "request_echo_seen": None,
                "msg_id_echoed": None,
            },
        )
        emit({
            "status": "failed", "ok": False, "to": receiver, "from": sender,
            "message_id": message_id, "wire_id": wire_id, "reply_addr": sender_reply_addr,
            "route_source": route_source, "ttl": args.ttl,
            "attempt": args.attempt, "event_id": ev["event_id"], "error": err_msg,
        }, args.json)
        return 1

    request_id = resp.get("requestId")
    session_id = resp.get("sessionId") or effective_session_id
    if route_source == "dsh-auto":
        route_source = "dsh-auto:" + str(resp["routeSource"])
    status = "accepted"
    mark_processed("dsh",message_id,{"wire_id":wire_id,"request_id":request_id})
    wire_reserve.update(wire_id, message_id=message_id, status=status, request_id=request_id)
    next_ttl = max(0, args.ttl - 1)
    next_visited = list(dict.fromkeys([*visited, receiver]))

    record_reply_route(
        wire_id=wire_id,
        message_id=message_id,
        sender=sender,
        receiver=receiver,
        reply_addr=sender_reply_addr,
        trace_id=trace_id,
    )
    used_port = extract_port(effective_url)
    if not used_port and (config.settings()["dsh_bridge_dir"] / "bridge.url").is_file():
        try:
            used_port = extract_port((config.settings()["dsh_bridge_dir"] / "bridge.url").read_text(encoding="utf-8-sig").strip())
        except OSError:
            pass
    if trace_id and session_id:
        record_trace_route(
            trace_id=trace_id,
            member=receiver,
            reply_addr=f"dsh:{used_port or 0}/{session_id}",
            message_id=message_id,
            wire_id=wire_id,
            overwrite=bool(args.session_id or args.target_addr),
        )

    st = {}
    rec = {
        "message_id": message_id,
        "wire_id": wire_id,
        "request_id": request_id,
        "session_id": session_id, "blank": resp.get("blank"), "running": resp.get("running"), "decisionChain": resp.get("decisionChain"),
        "sender": sender,
        "receiver": receiver,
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
        "body_path": body_path or str(tmp_prompt),
        "body_sha256": body_sha,
        "url": effective_url,
        "sent_at": now_iso(),
    }
    st[wire_id] = rec
    st[message_id] = rec
    save_wrapper_state(st)

    ev, _ = write_spool_event(
        message_id=message_id, wire_id=wire_id, sender=sender, receiver=receiver,
        status=status, channel="dsh-http", attempt=args.attempt,
        trace_id=trace_id, reply_to=args.reply_to, audience=audience,
        visited=next_visited, hop=args.hop, ttl=next_ttl,
        expects_response=expects_response, content_kind=args.content_kind,
        body_preview=text, body_path=body_path or str(tmp_prompt), body_sha256=body_sha,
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
    out = {
        "status": status,
        "ok": True,
        "to": receiver,
        "from": sender,
        "message_id": message_id,
        "wire_id": wire_id,
        "trace_id": trace_id,
        "reply_addr": sender_reply_addr,
        "route_source": route_source,
        "request_id": request_id,
        "session_id": session_id, "blank": resp.get("blank"), "running": resp.get("running"), "decisionChain": resp.get("decisionChain"),
        "target_port": used_port,
        "wire_text": wire_text if len(wire_text) <= 500 else wire_text[:500] + "…",
        "attempt": args.attempt,
        "ttl": next_ttl,
        "event_id": ev["event_id"],
        "elapsed_ms": int((time.time() - started) * 1000),
    }
    emit(out, args.json)
    return 0


def cmd_answer(args) -> int:
    args.token = args.token or config.dsh_token()
    st = load_wrapper_state()
    key = (args.message_id or args.msg_id or "").strip()
    rec = st.get(key.lower()) or st.get(key)
    request_id = args.request_id or (rec.get("request_id") if rec else None)
    if not request_id:
        emit({"status": "error", "error": f"找不到 {key} 对应的 request_id"}, True)
        return 4

    cmd = ["--answer", request_id, "--json"]
    if args.poll:
        cmd.append("--poll")
    if args.wait is not None:
        cmd.extend(["--wait", str(args.wait)])
    if args.url or (rec and rec.get("url")):
        cmd.extend(["--url", args.url or rec["url"]])
    if args.token:
        cmd.extend(["--token", args.token])

    code, resp, stdout, stderr = call_client(cmd, timeout=max(30, (args.wait or 0) + 30))
    if not isinstance(resp, dict):
        emit({"status": "failed", "error": stderr or stdout or f"dsh_client --answer 退出码 {code}"}, True)
        return 1

    raw_status = resp.get("status") or "unknown"
    req_echo = resp.get("request_echo_seen") if "request_echo_seen" in resp else None
    msg_echo = resp.get("msg_id_echoed") if "msg_id_echoed" in resp else None
    answer = resp.get("answer")

    wire_id = (rec.get("wire_id") if rec else None) or resp.get("msg_id")
    message_id = (rec.get("message_id") if rec else None) or f"mid-unknown-{request_id}"

    if raw_status in {"answered", "no-assistant-text"}:
        if wire_id:
            wire_reserve.update(wire_id, message_id=rec["message_id"] if rec else None, status="answered", request_id=request_id)
        if rec:
            mark_processed("dsh", rec["message_id"], {"wire_id": wire_id, "request_id": request_id})
        spool_status = "answered"
    elif raw_status == "pending":
        if wire_id:
            new_st = "landed" if req_echo is True else "pending"
            wire_reserve.update(wire_id, message_id=rec["message_id"] if rec else None, status=new_st, request_id=request_id)
        spool_status = "landed" if req_echo is True else "accepted"
    else:
        spool_status = "failed"

    if rec:
        write_spool_event(
            message_id=message_id, wire_id=wire_id,
            sender=rec["sender"], receiver=rec["receiver"],
            status=spool_status, channel="dsh-http", attempt=rec.get("attempt", 0),
            trace_id=rec.get("trace_id"), reply_to=rec.get("reply_to"),
            audience=rec.get("audience"), visited=rec.get("visited"),
            hop=rec.get("hop", 1), ttl=rec.get("ttl", 0),
            expects_response=rec.get("expects_response", True),
            content_kind=rec.get("content_kind", "chat"),
            body_preview=answer if answer else None,
            body_path=str(args.output) if (args.output and answer) else rec.get("body_path"),
            body_sha256=sha256_text(answer) if answer else rec.get("body_sha256"),
            evidence={
                "request_id": request_id,
                "session_id": resp.get("sessionId") or rec.get("session_id"),
                "request_echo_seen": req_echo,
                "msg_id_echoed": msg_echo,
                "exit_code": code,
            },
        )

    if args.output and answer:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(str(answer).strip() + "\n", encoding="utf-8")

    out = {
        "status": raw_status,
        "message_id": message_id,
        "wire_id": wire_id,
        "request_id": request_id,
        "request_echo_seen": req_echo,
        "msg_id_echoed": msg_echo,
        "msg_id_echoed_note": "仅子串命中，非身份校验",
        "answer": answer,
    }
    emit(out, args.json)
    if raw_status in {"answered", "no-assistant-text"}:
        return 0
    if raw_status == "pending":
        return 3
    return 1


def main() -> int:
    ap = argparse.ArgumentParser(description="dsh_client 的 A-严格全入口共享保留包装层")
    ap.epilog = "Global options: " + ", ".join(config.CLI_OPTIONS)
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("check")
    c.add_argument("--json", action="store_true")
    c.add_argument("--url")
    c.add_argument("--token", default=None)

    s = sub.add_parser("send")
    src = s.add_mutually_exclusive_group(required=True)
    src.add_argument("--text")
    src.add_argument("--text-file", type=Path)
    s.add_argument("--from", dest="sender", type=config.member, default="codex")
    s.add_argument("--message-id")
    s.add_argument("--msg-id", help="指定 4hex wire_id（须通过共享保留器校验）")
    s.add_argument("--trace-id")
    s.add_argument("--reply-to")
    s.add_argument("--audience", help="逗号分隔可见成员，默认 sender,dsh")
    s.add_argument("--visited", help="逗号分隔已访问成员，默认 sender")
    s.add_argument("--attempt", type=int, default=0)
    s.add_argument("--hop", type=int, default=1)
    s.add_argument("--ttl", type=int, default=DEFAULT_TTL)
    s.add_argument("--content-kind", choices=ALLOWED_CONTENT_KINDS, default="chat")
    s.add_argument("--no-response", action="store_true")
    s.add_argument("--is-forward", action="store_true")
    s.add_argument("--allow-loop", action="store_true")
    s.add_argument("--no-reserve", action="store_true", help="用于验收测试：验证 A-严格拒绝未接入保留器发送（exit 6）")
    s.add_argument("--reserve-timeout", type=int, default=wire_reserve.DEFAULT_UNLANDED_TIMEOUT_SECONDS)
    s.add_argument("--session-id")
    s.add_argument("--from-addr", help="覆盖发送方回邮窗口地址（默认自动探测，如 codex/<threadId>）")
    s.add_argument("--target-addr", help="指定目标dsh回邮窗口地址（格式 dsh:<端口>/<sessionId>）")
    s.add_argument("--url")
    s.add_argument("--token", default=None)
    s.add_argument("--json", action="store_true")

    a = sub.add_parser("answer")
    a.add_argument("--msg-id")
    a.add_argument("--message-id")
    a.add_argument("--request-id")
    a.add_argument("--poll", action="store_true")
    a.add_argument("--wait", type=int, default=0)
    a.add_argument("--url")
    a.add_argument("--token", default=None)
    a.add_argument("--output", type=Path)
    a.add_argument("--json", action="store_true")

    c.add_argument("--explain", action="store_true")
    s.add_argument("--explain", action="store_true")
    args = ap.parse_args()
    if args.cmd == "check":
        return cmd_check(args)
    if args.cmd == "send":
        return cmd_send(args)
    return cmd_answer(args)


if __name__ == "__main__":
    sys.exit(config.run_cli(main))
