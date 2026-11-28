"""Local message envelopes, delivery guards and bound reply routes."""
from __future__ import annotations
from bridge import config

from contextlib import contextmanager
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from bridge.wire_reserve import ReserveError, atomic_write_json, file_lock, state_dir

DEFAULT_SELF_NAME = "antigravity"
MAX_TTL = 6
MAX_ATTEMPT = 3
DEFAULT_TTL = 1
ALLOWED_CONTENT_KINDS = ("chat", "task", "review", "ack", "error")
ALLOWED_STATUSES = ("accepted", "landed", "answered", "failed", "muted", "rejected")

WIRE_MSG_RE = re.compile(r"\[msg-([0-9a-f]{4})\]", re.I)
TRACE_TAG_RE = re.compile(r"\[trace:([^\[\]\s]+)\]", re.I)
REPLY_ADDR_RE = re.compile(r"\[reply-addr:([^\[\]\s]+)\]", re.I)
ADDR_SPEC_RE = re.compile(r"^(agy|dsh|codex)(?::(\d+))?/([^\s/\[\]]+)$", re.I)
UUID_RE = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", re.I)



class GuardRejectionError(RuntimeError):
    """Anti-loop / dedup / retry-limit rejection (exit 7)."""


class MutedError(RuntimeError):
    """Target or sender is muted by routing_policy.json (exit 5)."""


class ReserveConfigError(RuntimeError):
    """A-严格 reservation policy violation (exit 6)."""


class PolicyUnreadableError(RuntimeError):
    """routing_policy.json unreadable or invalid structure (fail-closed exit 5)."""


def now_dt() -> dt.datetime:
    return dt.datetime.now(config.settings()["timezone"])


def now_iso() -> str:
    return now_dt().isoformat(timespec="microseconds")


def new_event_id() -> str:
    return f"evt-{now_dt().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(12)}"


def new_message_id() -> str:
    return f"mid-{now_dt().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(12)}"


def self_name() -> str:
    path = state_dir() / "self_name.txt"
    return config.member(path.read_text(encoding="utf-8-sig")) if path.is_file() else DEFAULT_SELF_NAME


def spool_dir() -> Path:
    return state_dir() / "spool"


def routing_policy_file() -> Path:
    return state_dir() / "routing_policy.json"


def processed_ids_file() -> Path:
    return state_dir() / "processed_ids.json"


def processed_ids_lock() -> Path:
    return state_dir() / "processed_ids.lock"


def default_routing_policy() -> dict[str, Any]:
    members = config.settings()["members"]
    return {
        "version": 1,
        "strict_wire_reserve": True,
        "default_auto_forward": False,
        "outbound": {m: {"muted": False} for m in members},
        "inbound": {m: {"muted": False} for m in members},
    }


def ensure_routing_policy() -> dict[str, Any]:
    p = routing_policy_file()
    if not p.is_file():
        raise PolicyUnreadableError("Missing routing_policy.json. Run scripts/install.ps1 from the repository root or check TRI_BRIDGE_STATE_DIR.")
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict) or not isinstance(data.get("outbound"), dict) or not isinstance(data.get("inbound"), dict):
            raise ValueError("routing_policy.json 缺少合法的 inbound/outbound 对象")
        for direction in ("outbound", "inbound"):
            raw = data[direction]
            normalized = {config.member(k): v for k, v in raw.items()}
            if (len(raw) != len(normalized) or normalized.keys() != config.MEMBERS.keys() or
                    any(not isinstance(v, dict) or type(v.get("muted")) is not bool for v in normalized.values())):
                raise ValueError("Incomplete or ambiguous routing policy")
            data[direction] = normalized
        if data.get("strict_wire_reserve") is False:
            raise ReserveConfigError("Wire reservation is disabled")
        if data.get("strict_wire_reserve") is not True:
            raise ValueError("strict_wire_reserve must be true")
        return data
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise PolicyUnreadableError(f"routing_policy.json 无法解析（fail-closed 拒绝放行）：{exc}") from exc


def check_mute(sender: str, receiver: str, direction: str = "outbound", audience=None) -> tuple[bool, str | None]:
    """双向静音检查：必须在调任何底层接口之前执行。

    - outbound: 检查 ``outbound.<receiver>.muted`` 与 ``inbound.<sender>.muted``
    - inbound:  检查 ``inbound.<sender>.muted`` 与 ``outbound.<receiver>.muted``
    """
    sender, receiver = config.member(sender), config.member(receiver)
    policy = ensure_routing_policy()
    if audience is not None and receiver not in {config.member(m) for m in audience}:
        return True, "receiver_not_in_audience"
    outbound = policy.get("outbound") or {}
    inbound = policy.get("inbound") or {}
    if isinstance(outbound.get(receiver), dict) and outbound[receiver].get("muted") is True:
        return True, f"outbound.{receiver}.muted=true"
    if isinstance(inbound.get(sender), dict) and inbound[sender].get("muted") is True:
        return True, f"inbound.{sender}.muted=true"
    if direction == "inbound" and isinstance(inbound.get(receiver), dict) and inbound[receiver].get("muted") is True:
        return True, f"inbound.{receiver}.muted=true"
    return False, None


def validate_loop_guards(
    *,
    sender: str,
    receiver: str,
    message_id: str,
    attempt: int,
    hop: int,
    ttl: int,
    visited: list[str],
    expects_response: bool,
    content_kind: str,
    is_forward: bool = False,
    allow_loop: bool = False,
) -> None:
    if not sender or not receiver:
        raise GuardRejectionError("sender 与 receiver 不能为空")
    if sender == receiver:
        raise GuardRejectionError(f"禁止自回：sender == receiver == {sender}")
    if attempt < 0 or attempt > MAX_ATTEMPT:
        raise GuardRejectionError(f"attempt={attempt} 超出上限（0..{MAX_ATTEMPT}）")
    if hop < 1:
        raise GuardRejectionError(f"hop 必须 >= 1（收到 {hop}）")
    if ttl <= 0:
        raise GuardRejectionError(f"ttl={ttl} <= 0，已耗尽剩余跳数，拒绝发送")
    if ttl > MAX_TTL:
        raise GuardRejectionError(f"ttl={ttl} 超过脚本硬上限 max_ttl={MAX_TTL}")
    if content_kind not in ALLOWED_CONTENT_KINDS:
        raise GuardRejectionError(f"非法 content_kind={content_kind}")
    if not allow_loop and receiver in visited:
        raise GuardRejectionError(f"防环拦截：目标 {receiver} 已在 visited={visited} 中且未获显式环路授权")
    if is_forward and (content_kind == "ack" or not expects_response):
        raise GuardRejectionError("ack 或 expects_response=false 的消息禁止自动触发下一跳转发")


def lock_message(stack, receiver, message_id):
    digest = hashlib.sha256((receiver + "\0" + message_id).encode()).hexdigest()
    try:
        stack.enter_context(file_lock(state_dir() / "message_locks" / digest, timeout=0))
    except ReserveError as exc:
        raise GuardRejectionError("Message is already in progress") from exc


def read_index(path, default):
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as exc:
        raise LookupError(f"Cannot read {path}. Restore a valid index before retrying.") from exc
    if not isinstance(data, dict):
        raise LookupError(f"Invalid index in {path}. Restore a valid copy.")
    return data


def delivery_index(path):
    records = read_index(path, {})
    canonical = {}
    for key, rec in records.items():
        if not isinstance(rec, dict) or not isinstance(rec.get("message_id"), str) or not rec["message_id"]:
            raise LookupError(f"Invalid delivery in {path}. Restore the index before sending.")
        if not isinstance(rec.get("wire_id"), str) or not re.fullmatch("[0-9a-f]{4}", rec["wire_id"]):
            raise LookupError(f"Invalid wire ID in {path}. Restore the index before sending.")
        if key not in (rec["message_id"], rec["wire_id"]):
            raise LookupError(f"Invalid delivery alias in {path}. Restore the index.")
        for field in ("sender", "session_id", "thread_id", "url", "request_id", "session_file"):
            if rec.get(field) is not None and not isinstance(rec[field], str):
                raise LookupError(f"Invalid {field} in {path}. Restore the index.")
        if rec.get("phase") is not None and rec["phase"] not in ("pending_verify","accepted","landed","answered","failed"):
            raise LookupError(f"Invalid delivery phase in {path}. Restore the index.")
        for field in ("audience","visited"):
            if field in rec and (not isinstance(rec[field],list) or any(not isinstance(x,str) for x in rec[field])):
                raise LookupError(f"Invalid {field} in {path}. Restore the index.")
        if "expects_response" in rec and type(rec["expects_response"]) is not bool:
            raise LookupError(f"Invalid response flag in {path}. Restore the index.")
        if "phase" in rec:
            target = rec.get("target","antigravity")
            required = ("thread_id","session_file") if target == "codex" else ("conversation_id","target_addr")
            if (not all(isinstance(rec.get(f),str) and rec[f] for f in (*required,"sender","body_sha256"))
                    or "offset" not in rec or "expects_response" not in rec or "audience" not in rec):
                raise LookupError(f"Incomplete delivery binding in {path}. Restore the index.")
        if "offset" in rec and type(rec["offset"]) is not int:
            raise LookupError(f"Invalid transcript offset in {path}. Restore the index.")
        mid = rec["message_id"]
        if mid in canonical and canonical[mid] != rec:
            raise LookupError(f"Conflicting aliases for a delivery in {path}. Restore the index.")
        canonical[mid] = rec
    return canonical


def save_delivery(path, rec):
    with file_lock(path.with_suffix(".lock")):
        records = delivery_index(path)
        records[rec["message_id"]] = rec
        atomic_write_json(path, records)


def select_delivery(records, *, message_id=None, wire_id=None, request_id=None):
    if not any((message_id, wire_id, request_id)):
        raise LookupError("Supply the logical message ID or a uniquely bound request or wire ID.")
    matches = [rec for rec in records.values()
               if (not message_id or rec["message_id"] == message_id)
               and (not wire_id or rec["wire_id"] == wire_id.lower())
               and (not request_id or rec.get("request_id") == request_id)]
    if len(matches) != 1:
        raise LookupError("No unique delivery binding. Supply the full logical message ID.")
    return matches[0]


def processed_index():
    path = processed_ids_file()
    try:
        data = read_index(path, {"version":1, "by_receiver":{}})
        buckets = data.get("by_receiver")
        if not isinstance(buckets, dict):
            raise ValueError("invalid receiver table")
        for receiver, records in buckets.items():
            if receiver not in config.MEMBERS or not isinstance(records, dict):
                raise ValueError("invalid member")
            for mid, rec in records.items():
                if (not isinstance(rec,dict) or rec.get("message_id") != mid
                        or rec.get("receiver") != receiver or not isinstance(rec.get("processed_at"), str)):
                    raise ValueError("invalid processed entry")
        return data
    except (LookupError, ValueError) as exc:
        raise GuardRejectionError(f"Repair the processed index {path} before retrying: {exc}") from exc


def is_processed(receiver, message_id):
    return processed_index()["by_receiver"].get(receiver, {}).get(message_id)


def store_payload(text):
    data = (text.strip() + "\n").encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    directory = state_dir() / "payloads"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{digest}-{secrets.token_hex(8)}.md"
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    return path, digest.upper()


def binding_marker(message_id):
    return "[delivery-" + hashlib.sha256(message_id.encode()).hexdigest() + "]"


def mark_processed(receiver: str, message_id: str, meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """原子持久化已受理/已处理的 message_id（仅成功落地/处理后写入，绝不以 wire_id 去重）。"""
    p = processed_ids_file()
    with file_lock(processed_ids_lock()):
        data = processed_index()
        by_recv = data.setdefault("by_receiver", {})
        bucket = by_recv.setdefault(receiver, {})
        record = {
            "message_id": message_id,
            "receiver": receiver,
            "processed_at": now_iso(),
            **(meta or {}),
        }
        bucket[message_id] = record
        atomic_write_json(p, data)
        return record


def format_wire(
    sender: str,
    receiver: str,
    wire_id: str,
    body: str,
    trace_id: str | None = None,
    reply_addr: str | None = None,
) -> str:
    """方案 2 线路格式：[发送方→接收方] [msg-4hex] [trace:<trace_id>] [reply-addr:<addr>] 正文"""
    sender, receiver = config.display(sender), config.display(receiver)
    cleaned = body.strip()
    direction = re.match(r"^\[([^\[\]→]+)→([^\[\]→]+)\]\s*",cleaned)
    if direction:
        try:
            matches = (config.member(direction[1]),config.member(direction[2])) == (config.member(sender),config.member(receiver))
        except ValueError:
            matches = False
        if matches:
            cleaned = cleaned[direction.end():].strip()


    cleaned = re.sub(r"^\[msg-[0-9a-f]{4}\]\s*", "", cleaned, count=1, flags=re.I).strip()
    if trace_id:
        cleaned = re.sub(r"^\[trace:[^\[\]\s]+\]\s*", "", cleaned, count=1, flags=re.I).strip()
    if reply_addr:
        cleaned = re.sub(r"^\[reply-addr:[^\[\]\s]+\]\s*", "", cleaned, count=1, flags=re.I).strip()
    parts = [f"[{sender}→{receiver}]", f"[msg-{wire_id.lower()}]"]
    if trace_id:
        parts.append(f"[trace:{trace_id}]")
    if reply_addr:
        parts.append(f"[reply-addr:{reply_addr}]")
    return " ".join(parts) + f" {cleaned}"


def extract_wire_id(text: str) -> str | None:
    m = WIRE_MSG_RE.search(text[:120])
    return m.group(1).lower() if m else None


def extract_trace_id(text: str) -> str | None:
    m = TRACE_TAG_RE.search(text[:220])
    return m.group(1) if m else None


def extract_reply_addr(text: str) -> str | None:
    m = REPLY_ADDR_RE.search(text[:360])
    return m.group(1) if m else None


def normalize_wire_ref(ref: str | None) -> str | None:
    if not ref:
        return None
    s = ref.strip().lower()
    if s.startswith("msg-"):
        s = s[4:]
    if re.fullmatch(r"[0-9a-f]{4}", s):
        return s
    m = WIRE_MSG_RE.search(ref)
    return m.group(1).lower() if m else None


def expected_addr_kind(member: str) -> str:
    if member == "dsh":
        return "dsh"
    if member == "codex":
        return "codex"
    return "agy"


def extract_port(addr: str | None) -> int | None:
    if not addr or not isinstance(addr, str):
        return None
    s = addr.strip()
    if not s:
        return None
    try:
        parsed = urllib.parse.urlparse(s if "://" in s else f"http://{s}")
        return int(parsed.port) if parsed.port else None
    except ValueError:
        return None


def parse_reply_addr(addr: str | None) -> dict[str, Any] | None:
    if not addr or not isinstance(addr, str):
        return None
    raw = addr.strip()
    if raw.lower().startswith("[reply-addr:") and raw.endswith("]"):
        raw = raw[len("[reply-addr:"):-1].strip()
    m = ADDR_SPEC_RE.fullmatch(raw)
    if not m:
        return None
    kind = m.group(1).lower()
    port_raw = m.group(2)
    target_id = m.group(3).strip()
    port: int | None = None
    if port_raw is not None:
        pval = int(port_raw)
        if pval > 65535:
            return None
        port = pval if pval > 0 else None
    if kind in ("agy", "codex") and not UUID_RE.fullmatch(target_id):
        return None
    return {"kind": kind, "port": port, "target_id": target_id, "raw": raw}


def reply_routes_file() -> Path:
    return state_dir() / "reply_routes.json"


def reply_routes_lock() -> Path:
    return state_dir() / "reply_routes.lock"


def _same_member(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    return a == b or expected_addr_kind(a) == expected_addr_kind(b)


def _prune_dict(bucket: dict[str, Any], max_items: int) -> None:
    if len(bucket) > max_items:
        for old_k in list(bucket.keys())[:-max_items]:
            bucket.pop(old_k, None)


def _merge_wire_slot(bucket: dict[str, Any], key: str, entry: dict[str, Any]) -> None:
    """单槽位记录写入；若同键已指向不同来源窗口地址，则标记 ambiguous 防止短号静默覆盖串台。"""
    existing = bucket.get(key)
    if not isinstance(existing, dict):
        bucket[key] = entry
        return
    if existing.get("ambiguous") is True:
        cands = list(existing.get("candidates") or [])
        addr = entry.get("reply_addr")
        if addr and addr not in cands:
            cands.append(addr)
        existing["candidates"] = cands
        existing["recorded_at"] = entry.get("recorded_at")
        bucket[key] = existing
        return
    if existing.get("reply_addr") and existing.get("reply_addr") != entry.get("reply_addr"):
        cands = [a for a in (existing.get("reply_addr"), entry.get("reply_addr")) if a]
        bucket[key] = {
            "ambiguous": True,
            "candidates": list(dict.fromkeys(cands)),
            "sender": entry.get("sender"),
            "receiver": entry.get("receiver"),
            "wire_id": entry.get("wire_id"),
            "trace_id": entry.get("trace_id"),
            "recorded_at": entry.get("recorded_at"),
        }
        return
    bucket[key] = entry


def route_index():
    path = reply_routes_file()
    data = read_index(path, {"version":2,"by_wire":{},"by_trace":{}})
    if not any(key in data for key in ("by_message","by_wire","by_wire_trace","by_wire_scoped","by_trace")):
        raise LookupError(f"Missing routing tables in {path}. Restore the index.")
    for field in ("by_message","by_wire","by_wire_trace","by_wire_scoped","by_trace"):
        slots = data.get(field, {})
        if not isinstance(slots,dict):
            raise LookupError(f"Invalid routing table {field} in {path}. Restore the index.")
        for rec in slots.values():
            if not isinstance(rec,dict):
                raise LookupError(f"Invalid route entry in {path}. Restore the index.")
            if "ambiguous" in rec and type(rec["ambiguous"]) is not bool:
                raise LookupError(f"Invalid ambiguity flag in {path}. Restore the index.")
            if rec.get("ambiguous") is True:
                candidates = rec.get("candidates")
                if isinstance(candidates,list) and len(candidates) >= 2 and all(isinstance(v,str) and parse_reply_addr(v) for v in candidates):
                    continue
                raise LookupError(f"Invalid ambiguous route candidates in {path}. Restore the index.")
            addr = rec.get("reply_addr")
            parsed = parse_reply_addr(addr) if isinstance(addr,str) else None
            if not parsed or ("parsed" in rec and rec["parsed"] != parsed):
                raise LookupError(f"Invalid route address in {path}. Restore the index.")
    return data


def record_reply_route(
    *,
    wire_id: str | None,
    message_id: str,
    sender: str,
    receiver: str,
    reply_addr: str | None,
    trace_id: str | None = None,
) -> dict[str, Any] | None:
    """将发送方的窗口回邮地址原子写入共享路由表，按 message_id、成员对+短号(+trace) 与 trace_id 分槽索引。"""
    parsed = parse_reply_addr(reply_addr)
    if not parsed or parsed["kind"] != expected_addr_kind(sender):
        return None
    p = reply_routes_file()
    with file_lock(reply_routes_lock()):
        data = route_index()
        data["version"] = 2
        by_message = data.setdefault("by_message", {})
        by_wire_trace = data.setdefault("by_wire_trace", {})
        by_wire_scoped = data.setdefault("by_wire_scoped", {})
        by_wire = data.setdefault("by_wire", {})
        by_trace = data.setdefault("by_trace", {})
        wid = wire_id.lower() if wire_id else None
        s_kind = expected_addr_kind(sender)
        r_kind = expected_addr_kind(receiver)
        entry = {
            "reply_addr": parsed["raw"],
            "parsed": parsed,
            "sender": sender,
            "receiver": receiver,
            "message_id": message_id,
            "wire_id": wid,
            "trace_id": trace_id,
            "recorded_at": now_iso(),
        }
        if message_id:
            by_message[message_id] = entry
            _prune_dict(by_message, 800)
        if wid:
            _merge_wire_slot(by_wire_scoped, f"{wid}::{s_kind}::{r_kind}", entry)
            _prune_dict(by_wire_scoped, 800)
            if trace_id:
                _merge_wire_slot(by_wire_trace, f"{wid}::{s_kind}::{r_kind}::{trace_id}", entry)
                _prune_dict(by_wire_trace, 800)
            _merge_wire_slot(by_wire, wid, entry)
            _prune_dict(by_wire, 500)
        if trace_id:
            by_trace[f"{trace_id}::{sender}"] = entry
            _prune_dict(by_trace, 300)
        atomic_write_json(p, data)
        return entry


def record_trace_route(
    *,
    trace_id: str | None,
    member: str,
    reply_addr: str | None,
    message_id: str,
    wire_id: str | None = None,
    overwrite: bool = False,
) -> dict[str, Any] | None:
    """记录同 trace 下目标成员已确认的窗口地址，供同一任务的后续续聊保持在同一窗口。"""
    if not trace_id:
        return None
    parsed = parse_reply_addr(reply_addr)
    if not parsed or parsed["kind"] != expected_addr_kind(member):
        return None
    p = reply_routes_file()
    with file_lock(reply_routes_lock()):
        data = route_index()
        by_trace = data.setdefault("by_trace", {})
        key = f"{trace_id}::{member}"
        if not overwrite and key in by_trace:
            return by_trace[key]
        entry = {
            "reply_addr": parsed["raw"],
            "parsed": parsed,
            "sender": member,
            "receiver": None,
            "message_id": message_id,
            "wire_id": wire_id.lower() if wire_id else None,
            "trace_id": trace_id,
            "recorded_at": now_iso(),
        }
        by_trace[key] = entry
        if len(by_trace) > 300:
            for old_k in list(by_trace.keys())[:-300]:
                by_trace.pop(old_k, None)
        atomic_write_json(p, data)
        return entry


def published_dsh_url(expected=None):
    path = config.settings()["dsh_bridge_dir"] / "bridge.url"
    try:
        url = config.loopback(path.read_text(encoding="utf-8-sig").strip())
    except (OSError, ValueError) as exc:
        raise LookupError("Cannot verify the published DSH endpoint. Reopen the DSH plugin.") from exc
    if expected and expected != url:
        raise LookupError("The DSH endpoint has changed. The previous request cannot be attributed.")
    return url


def settle_dsh_reservation(record, response):
    from bridge import wire_reserve
    status = response.get("status")
    if status not in ("answered","no-assistant-text","pending"):
        return
    mid, wid = record["message_id"], record["wire_id"]
    if response.get("request_echo_seen") is True and record.get("expects_response") is False:
        wire_reserve.release(wid,message_id=mid,reason="one-way-delivered")
    else:
        phase = "answered" if status != "pending" else ("landed" if response.get("request_echo_seen") else "pending")
        wire_reserve.update(wid,message_id=mid,status=phase,request_id=record["request_id"])


def bound_dsh_answer(record, token, wait):
    expected = record.get("url")
    rid, sid, cursor = (record.get(k) for k in ("request_id", "session_id", "cursor"))
    if not all(isinstance(v, str) and v for v in (expected, rid, sid)) or type(cursor) is not int or cursor < 0:
        raise LookupError("This request lacks a verified endpoint, session or host cursor.")
    end = time.monotonic() + max(0, min(wait, 600))
    while True:
        url = published_dsh_url(expected)
        query = urllib.parse.urlencode({"requestId": rid})
        req = urllib.request.Request(url.removesuffix("/call") + "/answer?" + query,
                                     headers={"x-tri-bridge-token": token})
        with config.open_local(req, timeout=15) as response:
            data = json.load(response)
        if (not isinstance(data, dict) or data.get("requestId") != rid or data.get("sessionId") != sid
                or data.get("msg_id") != record["wire_id"] or data.get("cursorBefore") != cursor):
            raise LookupError("DSH could not confirm the original request, session and cursor.")
        if data.get("status") in ("answered","no-assistant-text") and data.get("request_echo_seen") is not True:
            raise LookupError("DSH could not confirm the original request echo.")
        if data.get("status") != "pending" or time.monotonic() >= end:
            return data
        time.sleep(min(2, max(0, end - time.monotonic())))


def probe_dsh_port_url(port: int | None, token: str = "", timeout: float = 3.0) -> str | None:
    """若回邮地址中的 DSH 端口仍在本机响应 /info，直接返回该端口的 /call URL；端口已轮换则返回 None。"""
    if not port or port <= 0 or os.environ.get("TRI_BRIDGE_FORCE_DSH_FAIL") == "1":
        return None
    # Only send credentials to the endpoint published by the configured plugin.
    published = config.settings()["dsh_bridge_dir"] / "bridge.url"
    if not published.is_file():
        return None
    url = config.loopback(published.read_text(encoding="utf-8-sig").strip())
    if urllib.parse.urlsplit(url).port != port:
        return None
    return url


def _validate_route_entry(
    rec: dict[str, Any],
    *,
    want_kind: str,
    target_member: str,
    caller_sender: str | None = None,
    trace_id: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    if rec.get("ambiguous") is True:
        cands = ", ".join(str(c) for c in (rec.get("candidates") or []))
        return None, f"短号在同作用域下曾指向多个不同窗口（{cands}），请改用逻辑全 message_id 或显式目标地址"
    parsed = parse_reply_addr(rec.get("reply_addr"))
    if not parsed or parsed["kind"] != want_kind:
        return None, f"地址类型不匹配（期望 {want_kind}，实际 {rec.get('reply_addr')}）"
    rec_sender = rec.get("sender")
    if rec_sender and not _same_member(str(rec_sender), target_member):
        return None, f"原发送方为 {rec_sender}，与本次目标 {target_member} 不符"
    rec_receiver = rec.get("receiver")
    if caller_sender and rec_receiver and not _same_member(str(rec_receiver), caller_sender):
        return None, f"原接收方为 {rec_receiver}，与当前发信方 {caller_sender} 不符"
    rec_trace = rec.get("trace_id")
    if trace_id and rec_trace and str(rec_trace) != str(trace_id):
        return None, f"记录 trace_id={rec_trace} 与本次 trace_id={trace_id} 不一致"
    return parsed, None


def lookup_reply_route(
    *,
    target_member: str,
    reply_to: str | None = None,
    trace_id: str | None = None,
    explicit_addr: str | None = None,
    caller_sender: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """按优先级解析回邮目标窗口并防短号串台：
    1) explicit --target-addr；
    2) --reply-to（优先逻辑全 message_id，再按 4hex+成员对+trace_id 严格核对；未命中或冲突 fail-closed 抛 LookupError）；
    3) --trace-id 同任务来信（无 --reply-to 时新任务首发允许返回 None 走默认窗口）。
    """
    want_kind = expected_addr_kind(target_member)
    if explicit_addr:
        parsed = parse_reply_addr(explicit_addr)
        if not parsed:
            raise ValueError(f"无效的目标回邮地址 --target-addr：{explicit_addr}")
        if parsed["kind"] != want_kind:
            raise ValueError(
                f"目标回邮地址类型不匹配：发往 {target_member} 需要 {want_kind}，收到 {parsed['kind']} ({explicit_addr})"
            )
        return parsed, "cli --target-addr"

    p = reply_routes_file()
    if not p.is_file():
        if reply_to:
            raise LookupError(
                f"reply_routes.json 尚无记录，无法定位 --reply-to {reply_to} 的回邮窗口；"
                "为防回信误投默认窗口，请核实来信地址后显式传 --target-addr / --to / --session-id / --thread"
            )
        return None, None
    data = route_index()

    trace_hint = ""
    if trace_id:
        tr_rec = (data.get("by_trace") or {}).get(f"{trace_id}::{target_member}")
        if isinstance(tr_rec, dict) and tr_rec.get("reply_addr"):
            trace_hint = f"（同 trace 候选地址：{tr_rec['reply_addr']}）"

    if reply_to:
        raw_ref = reply_to.strip()
        by_message = data.get("by_message") or {}
        if raw_ref in by_message and isinstance(by_message[raw_ref], dict):
            parsed, reason = _validate_route_entry(
                by_message[raw_ref],
                want_kind=want_kind,
                target_member=target_member,
                caller_sender=caller_sender,
                trace_id=trace_id,
            )
            if parsed:
                return parsed, f"reply-to {raw_ref}"
            raise LookupError(
                f"--reply-to {raw_ref} 命中逻辑消息但归属冲突（{reason}）；请核实来信地址并显式指定目标窗口{trace_hint}"
            )

        wid = normalize_wire_ref(raw_ref)
        if not wid:
            raise LookupError(
                f"未找到或无法识别 --reply-to {raw_ref} 的回邮路由；请核实来信地址并显式指定目标窗口{trace_hint}"
            )

        r_kind = expected_addr_kind(caller_sender) if caller_sender else None
        conflicts: list[str] = []
        if r_kind and trace_id:
            rec_wt = (data.get("by_wire_trace") or {}).get(f"{wid}::{want_kind}::{r_kind}::{trace_id}")
            if isinstance(rec_wt, dict):
                parsed, reason = _validate_route_entry(
                    rec_wt,
                    want_kind=want_kind,
                    target_member=target_member,
                    caller_sender=caller_sender,
                    trace_id=trace_id,
                )
                if parsed:
                    return parsed, f"reply-to msg-{wid} (trace {trace_id})"
                if reason:
                    raise LookupError(
                        f"--reply-to msg-{wid} 在同任务同成员对下存在歧义（{reason}）；"
                        f"拒绝回落默认窗口，请改用逻辑全 message_id 或核实后显式传 --target-addr / --to / --session-id / --thread{trace_hint}"
                    )

        if r_kind:
            rec_ws = (data.get("by_wire_scoped") or {}).get(f"{wid}::{want_kind}::{r_kind}")
            if isinstance(rec_ws, dict):
                parsed, reason = _validate_route_entry(
                    rec_ws,
                    want_kind=want_kind,
                    target_member=target_member,
                    caller_sender=caller_sender,
                    trace_id=trace_id,
                )
                if parsed:
                    return parsed, f"reply-to msg-{wid}"
                if reason:
                    conflicts.append(reason)

        rec_legacy = (data.get("by_wire") or {}).get(wid)
        if isinstance(rec_legacy, dict):
            parsed, reason = _validate_route_entry(
                rec_legacy,
                want_kind=want_kind,
                target_member=target_member,
                caller_sender=caller_sender,
                trace_id=trace_id,
            )
            if parsed:
                return parsed, f"reply-to msg-{wid}"
            if reason:
                conflicts.append(reason)

        if conflicts:
            raise LookupError(
                f"--reply-to msg-{wid} 回邮路由存在冲突/串台风险（{'；'.join(dict.fromkeys(conflicts))}）；"
                f"拒绝回落默认窗口，请核实来信地址后显式传 --target-addr / --to / --session-id / --thread{trace_hint}"
            )
        raise LookupError(
            f"reply_routes.json 中未找到 --reply-to msg-{wid} 的回邮记录；"
            f"为防回信误投默认窗口，请核实来信地址后显式传 --target-addr / --to / --session-id / --thread{trace_hint}"
        )

    if trace_id:
        by_trace = data.get("by_trace") or {}
        rec = by_trace.get(f"{trace_id}::{target_member}")
        if isinstance(rec, dict):
            parsed, reason = _validate_route_entry(
                rec,
                want_kind=want_kind,
                target_member=target_member,
                caller_sender=None,
                trace_id=trace_id,
            )
            if parsed:
                return parsed, f"trace {trace_id}"
            raise LookupError(
                f"--trace-id {trace_id} 下目标 {target_member} 的回邮记录无效（{reason}）；"
                "为防续聊误投默认窗口，请核实后显式指定目标地址"
            )
        trace_prefix = f"{trace_id}::"
        known_in_trace = any(isinstance(k, str) and k.startswith(trace_prefix) for k in by_trace.keys())
        if not known_in_trace:
            by_msg = data.get("by_message") or {}
            known_in_trace = any(
                isinstance(v, dict) and str(v.get("trace_id") or "") == str(trace_id)
                for v in by_msg.values()
            )
        if known_in_trace:
            raise LookupError(
                f"已知任务 --trace-id {trace_id} 在 reply_routes.json 中已有记录，但缺少目标 {target_member} 的绑定窗口；"
                "为防续聊或跨成员派发误投默认窗口，请核实后显式传 --target-addr / --to / --session-id / --thread 或关联 --reply-to"
            )

    return None, None


def _tcp_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.4):
            return True
    except (OSError, TypeError, ValueError):
        return False


def _detect_dsh_reply_addr_detail() -> tuple[str | None, str]:
    sid = os.environ.get("DSH_SESSION_ID", "").strip()
    published = config.settings()["dsh_bridge_dir"] / "bridge.url"
    if not sid or not published.is_file():
        return None, "sender-session-unknown"
    port = urllib.parse.urlsplit(config.loopback(published.read_text(encoding="utf-8-sig").strip())).port
    return f"dsh:{port}/{sid}", "explicit session environment"


def _detect_dsh_reply_addr() -> str | None:
    return _detect_dsh_reply_addr_detail()[0]


def _detect_codex_reply_addr_detail() -> tuple[str | None, str]:
    if os.environ.get("TRI_BRIDGE_DISABLE_AUTO_ADDR") == "1":
        return None, "disabled"
    env_tid = (os.environ.get("CODEX_THREAD_ID") or "").strip()
    if UUID_RE.fullmatch(env_tid):
        return f"codex/{env_tid}", "env"
    # 无法获得当前会话 CODEX_THREAD_ID 时，不以近期 rollout 文件冒充确定来源
    return None, "unverified"


def _detect_codex_reply_addr() -> str | None:
    return _detect_codex_reply_addr_detail()[0]


def _detect_agy_reply_addr_detail() -> tuple[str | None, str]:
    if os.environ.get("TRI_BRIDGE_DISABLE_AUTO_ADDR") == "1":
        return None, "disabled"
    cid = (os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "").strip()
    if not UUID_RE.fullmatch(cid):
        # 无法获得当前会话 ANTIGRAVITY_CONVERSATION_ID 时，不以近期 brain 目录冒充确定来源
        return None, "unverified"
    port = extract_port(os.environ.get("ANTIGRAVITY_LS_ADDRESS"))
    if not port:
        return None, "unverified"
    return f"agy:{port}/{cid}", "env"


def _detect_agy_reply_addr() -> str | None:
    return _detect_agy_reply_addr_detail()[0]


def detect_sender_reply_addr_detail(sender: str, explicit_addr: str | None = None) -> tuple[str | None, str]:
    """获取发送方当前窗口的确定回邮地址与来源标识（显式参数/环境变量/运行中唯一会话；无法确定时不猜近期记录）。"""
    want_kind = expected_addr_kind(sender)
    raw = (explicit_addr or os.environ.get("TRI_BRIDGE_FROM_ADDR") or "").strip()
    if raw:
        parsed = parse_reply_addr(raw)
        if not parsed:
            raise ValueError(f"无效的来源窗口地址 --from-addr：{raw}（格式应为 agy:<端口>/<UUID>、dsh:<端口>/<sessionId> 或 codex/<threadId>）")
        if parsed["kind"] != want_kind:
            raise ValueError(
                f"来源窗口地址类型不匹配：发送方 {sender} 应为 {want_kind}，收到 {parsed['kind']} ({raw})"
            )
        return parsed["raw"], "explicit"
    if want_kind == "dsh":
        return _detect_dsh_reply_addr_detail()
    if want_kind == "codex":
        return _detect_codex_reply_addr_detail()
    return _detect_agy_reply_addr_detail()


def detect_sender_reply_addr(sender: str, explicit_addr: str | None = None) -> str | None:
    return detect_sender_reply_addr_detail(sender, explicit_addr=explicit_addr)[0]


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest().upper()


def write_spool_event(
    *,
    message_id: str,
    wire_id: str | None,
    sender: str,
    receiver: str,
    status: str,
    channel: str,
    attempt: int = 0,
    trace_id: str | None = None,
    reply_to: str | None = None,
    audience: list[str] | None = None,
    visited: list[str] | None = None,
    hop: int = 1,
    ttl: int = DEFAULT_TTL,
    expects_response: bool = True,
    content_kind: str = "chat",
    body_preview: str | None = None,
    body_path: str | None = None,
    body_sha256: str | None = None,
    evidence: dict[str, Any] | None = None,
    event_id: str | None = None,
) -> tuple[dict[str, Any], Path]:
    """原子写入 spool/<event_id>.json（UTF-8 + flush + fsync + os.replace）。

    若 status == 'muted'，强制剥离 body_preview / body_path / body_sha256，防止未授权正文泄漏。
    """
    eid = event_id or new_event_id()
    if not re.fullmatch(r"evt-[a-zA-Z0-9_-]{6,80}", eid):
        raise ValueError("Invalid event_id")
    aud = list(dict.fromkeys(audience if audience else [sender, receiver]))
    vis = list(dict.fromkeys(visited if visited else [sender]))

    if status == "muted":
        safe_preview = None
        safe_path = None
        safe_sha = None
    else:
        safe_preview = (body_preview[:500] + "…") if (body_preview and len(body_preview) > 500) else body_preview
        safe_path = body_path
        safe_sha = body_sha256

    ev = dict(evidence or {})
    ev.setdefault("channel", channel)
    ev.setdefault("thread_id", None)
    ev.setdefault("session_id", None)
    ev.setdefault("conversation_id", None)
    ev.setdefault("request_id", None)
    ev.setdefault("landed_step", None)
    ev.setdefault("request_echo_seen", None)
    ev.setdefault("msg_id_echoed", None)
    ev.setdefault("reply_addr", None)
    ev.setdefault("route_source", None)
    ev.setdefault("exit_code", None)

    record: dict[str, Any] = {
        "event_id": eid,
        "time": now_iso(),
        "message_id": message_id,
        "attempt": attempt,
        "wire_id": wire_id,
        "trace_id": trace_id,
        "reply_to": reply_to,
        "sender": sender,
        "receiver": receiver,
        "audience": aud,
        "visited": vis,
        "hop": hop,
        "ttl": ttl,
        "expects_response": bool(expects_response),
        "content_kind": content_kind,
        "status": status,
        "body_preview": safe_preview,
        "body_path": safe_path,
        "body_sha256": safe_sha,
        "evidence": ev,
    }
    target = spool_dir() / f"{eid}.json"
    atomic_write_json(target, record)
    return record, target

@contextmanager
def dsh_trace_lock(trace_id):
    """A Windows kernel lock is released on process exit, even during a slow HTTP call."""
    if not trace_id:
        yield
        return
    import msvcrt
    path = state_dir() / ("trace_" + hashlib.sha256(trace_id.encode()).hexdigest()[:12] + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        stream.seek(0)
        deadline = time.monotonic() + 125
        while True:
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("等待同任务收件窗口绑定超时")
                time.sleep(0.05)
        try:
            yield
        finally:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


class DshTargetError(LookupError):
    def __init__(self, result):
        self.result = result
        super().__init__(result.get("reason", "dsh_auto_target_unresolved"))


def dsh_mode():
    path = state_dir() / "dsh_target.txt"
    return path.read_text(encoding="utf-8-sig").strip() if path.exists() else "auto"


def dsh_preview(url, token="", pin=None):
    if not url:
        published = config.settings()["dsh_bridge_dir"] / "bridge.url"
        if not published.is_file():
            raise DshTargetError({"status":"unresolved", "reason":"dsh_plugin_offline", "hint":f"Import and enable dsh-tri-bridge in DSH. Expected {published}"})
        url = published.read_text(encoding="utf-8-sig").strip()
    query = ("?" + urllib.parse.urlencode({"checkSessionId": pin, "capabilitiesOnly": 1})) if pin else ""
    request = urllib.request.Request(url.removesuffix("/call") + "/info" + query)
    if token:
        request.add_header("x-tri-bridge-token", token)
    with config.open_local(request, timeout=30) as response:
        return json.load(response)


def dsh_first_route(url, token):
    pin = dsh_mode()
    info = dsh_preview(url, token, None if pin == "auto" else pin)
    if pin != "auto":
        checked = info.get("checkedSession") or {}
        if not pin or checked.get("sessionId") != pin or checked.get("exists") is not True:
            raise DshTargetError({"status":"unresolved", "reason":"dsh_pinned_invalid"})
        return {"target_id":pin}, "dsh-pinned"
    target = info.get("autoTarget") or {}
    if "auto_target" not in info.get("capabilities", []):
        raise DshTargetError({"status":"unresolved","reason":"dsh_auto_target_unsupported"})
    if target.get("source") not in ("ui-focus","ui-focus-blank","last-human") or not target.get("sessionId"):
        raise DshTargetError({"status":"unresolved","reason":target.get("reason","dsh_auto_target_unresolved"),"autoTarget":target})
    return {"target_id":"auto"}, "dsh-auto"


def dsh_set_target(args):
    path = state_dir() / "dsh_target.txt"
    value = "auto" if args.auto else args.set
    if value is not None:
        if value != "auto":
            if not value.startswith("session-") or not re.fullmatch(r"session-[A-Za-z0-9-]+",value):
                raise ValueError("需要完整 sessionId")
            checked = dsh_preview(args.dsh_url, args.token, value).get("checkedSession") or {}
            if checked.get("sessionId") != value or checked.get("exists") is not True:
                raise LookupError("dsh_pinned_invalid")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix("." + secrets.token_hex(8) + ".tmp")
        tmp.write_text(value + "\n", encoding="utf-8")
        os.replace(tmp,path)
    print(json.dumps({"mode": dsh_mode()}, ensure_ascii=False))
    return 0
