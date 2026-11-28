"""Cross-process four-hex wire reservations."""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import re
import secrets
import sys
import time
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bridge import config
if __name__ == "__main__":
    sys.argv[1:] = config.apply_cli_options(sys.argv[1:])

DEFAULT_UNLANDED_TIMEOUT_SECONDS = 600
LOCK_TIMEOUT_SECONDS = 15.0
STALE_LOCK_SECONDS = 30.0
HISTORY_LIMIT = 200

ACTIVE_STATUSES = frozenset({"reserved", "accepted", "landed", "pending"})
EXPIRABLE_UNLANDED_STATUSES = frozenset({"reserved", "accepted"})
TERMINAL_STATUSES = frozenset({"answered", "failed", "released", "expired"})
HEX4_RE = re.compile(r"^[0-9a-f]{4}$", re.I)


class ReserveError(RuntimeError):
    """Base error for wire_id reservation failures (maps to exit 6)."""


class ReservationConflictError(ReserveError):
    """Requested wire_id is already occupied by another active message."""


def state_dir() -> Path:
    return config.settings()["state_dir"]


def reserve_file() -> Path:
    return state_dir() / "wire_reserve.json"


def lock_file() -> Path:
    return state_dir() / "wire_reserve.lock"


def now_iso() -> str:
    return dt.datetime.now(config.settings()["timezone"]).isoformat(timespec="seconds")


def epoch_to_iso(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch, tz=config.settings()["timezone"]).isoformat(timespec="seconds")


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


@contextlib.contextmanager
def file_lock(path: Path, timeout: float = LOCK_TIMEOUT_SECONDS):
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    remove_on_close = getattr(os,"O_TEMPORARY",0)
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | remove_on_close, 0o600)
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise ReserveError(f"Lock is held: {path}")
            time.sleep(0.03)
        except OSError as exc:
            raise ReserveError(f"Cannot acquire lock: {path}") from exc
    try:
        os.write(fd, f"{os.getpid()}\n".encode())
        os.fsync(fd)
        yield
    finally:
        os.close(fd)
        if not remove_on_close:
            path.unlink(missing_ok=True)


def _load_unlocked(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"version": 1, "active": {}, "history": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("root is not object")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise ReserveError(f"保留表损坏无法读取（{path}）：{exc}") from exc
    data.setdefault("version", 1)
    if not isinstance(data.get("active"), dict):
        raise ReserveError("Malformed active reservations")
    data.setdefault("history", [])
    if not isinstance(data.get("history"), list):
        raise ReserveError("Malformed reservation history. Restore the index.")
    for wid, rec in data["active"].items():
        if (not HEX4_RE.fullmatch(wid) or not isinstance(rec,dict)
                or rec.get("status","reserved") not in ACTIVE_STATUSES
                or type(rec.get("expires_at_epoch",0)) not in (int,float)):
            raise ReserveError(f"Invalid reservation in {path}. Restore the index.")
    if any(not isinstance(rec,dict) for rec in data["history"]):
        raise ReserveError(f"Invalid reservation history in {path}. Restore the index.")
    return data


def _prune_expired_unlocked(data: dict[str, Any], now: float) -> list[dict[str, Any]]:
    """仅清理确认未落地且超过 expires_at 的条目；landed/pending 不因 TTL 强清。"""
    active: dict[str, dict[str, Any]] = data["active"]
    expired_records: list[dict[str, Any]] = []
    for wid in list(active.keys()):
        rec = active[wid]
        status = str(rec.get("status") or "reserved")
        exp = float(rec.get("expires_at_epoch") or 0.0)
        if status in EXPIRABLE_UNLANDED_STATUSES and exp > 0 and now >= exp:
            closed = dict(rec)
            closed["status"] = "expired"
            closed["released_at"] = epoch_to_iso(now)
            closed["release_reason"] = "unlanded-timeout"
            active.pop(wid, None)
            data["history"].append(closed)
            expired_records.append(closed)
    if len(data["history"]) > HISTORY_LIMIT:
        data["history"] = data["history"][-HISTORY_LIMIT:]
    return expired_records


def reserve(
    message_id: str,
    *,
    channel: str,
    entry: str,
    requested_wire_id: str | None = None,
    timeout_seconds: int = DEFAULT_UNLANDED_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    if not message_id or not message_id.strip():
        raise ReserveError("message_id 不能为空")
    if timeout_seconds < 1:
        raise ReserveError("timeout_seconds 必须大于 0")
    if requested_wire_id is not None:
        requested_wire_id = requested_wire_id.strip().lower()
        if not HEX4_RE.match(requested_wire_id):
            raise ReserveError(f"wire_id 必须是四位十六进制：{requested_wire_id}")

    rfile = reserve_file()
    with file_lock(lock_file()):
        data = _load_unlocked(rfile)
        now = time.time()
        _prune_expired_unlocked(data, now)
        active: dict[str, dict[str, Any]] = data["active"]

        # 同一 message_id 重试时允许复用既有 wire_id
        for existing_wid, existing_rec in active.items():
            if existing_rec.get("message_id") == message_id:
                if (existing_rec.get("channel"),existing_rec.get("entry")) != (channel,entry):
                    raise ReservationConflictError("The message ID is already bound to a different transport")
                if requested_wire_id and requested_wire_id != existing_wid:
                    raise ReservationConflictError(
                        f"message_id={message_id} 已持有活动 wire_id={existing_wid}，不能改为 {requested_wire_id}"
                    )
                existing_rec["updated_at"] = epoch_to_iso(now)
                existing_rec["expires_at_epoch"] = now + timeout_seconds
                existing_rec["expires_at"] = epoch_to_iso(now + timeout_seconds)
                atomic_write_json(rfile, data)
                return dict(existing_rec)

        chosen: str | None = None
        if requested_wire_id:
            if requested_wire_id in active:
                holder = active[requested_wire_id]
                raise ReservationConflictError(
                    f"wire_id={requested_wire_id} 正被活动消息占用"
                    f"（message_id={holder.get('message_id')}, status={holder.get('status')}, entry={holder.get('entry')}）"
                )
            chosen = requested_wire_id
        else:
            for _ in range(2048):
                cand = secrets.token_hex(2)
                if cand not in active:
                    chosen = cand
                    break
            if chosen is None:
                raise ReserveError("活动 wire_id 空间已耗尽，无法分配 4hex")

        rec = {
            "wire_id": chosen,
            "message_id": message_id,
            "request_id": None,
            "channel": channel,
            "entry": entry,
            "status": "reserved",
            "reserved_at": epoch_to_iso(now),
            "reserved_at_epoch": now,
            "expires_at": epoch_to_iso(now + timeout_seconds),
            "expires_at_epoch": now + timeout_seconds,
            "updated_at": epoch_to_iso(now),
        }
        active[chosen] = rec
        atomic_write_json(rfile, data)
        return dict(rec)


def update(
    wire_id: str,
    *,
    message_id: str | None = None,
    status: str | None = None,
    request_id: str | None = None,
    reason: str | None = None,
) -> dict[str, Any] | None:
    wid = wire_id.strip().lower()
    if not HEX4_RE.match(wid):
        raise ReserveError(f"wire_id 格式不对：{wire_id}")
    if not message_id:
        raise ReservationConflictError("A full message_id is required to change a reservation")
    if status and status not in ACTIVE_STATUSES and status not in TERMINAL_STATUSES:
        raise ReserveError(f"不支持的保留状态：{status}")

    rfile = reserve_file()
    with file_lock(lock_file()):
        data = _load_unlocked(rfile)
        now = time.time()
        _prune_expired_unlocked(data, now)
        active: dict[str, dict[str, Any]] = data["active"]
        rec = active.get(wid)
        if rec is None:
            return None
        if message_id and rec.get("message_id") != message_id:
            raise ReservationConflictError(
                f"wire_id={wid} 归属于 {rec.get('message_id')}，不能由 {message_id} 修改"
            )
        if request_id:
            rec["request_id"] = request_id
        if status:
            rec["status"] = status
        rec["updated_at"] = epoch_to_iso(now)

        if status in TERMINAL_STATUSES:
            closed = dict(rec)
            closed["released_at"] = epoch_to_iso(now)
            if reason:
                closed["release_reason"] = reason
            active.pop(wid, None)
            data["history"].append(closed)
            if len(data["history"]) > HISTORY_LIMIT:
                data["history"] = data["history"][-HISTORY_LIMIT:]
            atomic_write_json(rfile, data)
            return closed

        atomic_write_json(rfile, data)
        return dict(rec)


def release(wire_id: str, *, message_id: str | None = None, reason: str = "released") -> dict[str, Any] | None:
    terminal = reason if reason in TERMINAL_STATUSES else "released"
    return update(wire_id, message_id=message_id, status=terminal, reason=reason)


def verify_active(wire_id: str, message_id: str | None = None) -> dict[str, Any] | None:
    wid = wire_id.strip().lower()
    rfile = reserve_file()
    with file_lock(lock_file()):
        data = _load_unlocked(rfile)
        now = time.time()
        if _prune_expired_unlocked(data, now):
            atomic_write_json(rfile, data)
        rec = data["active"].get(wid)
        if rec is None:
            return None
        if message_id and rec.get("message_id") != message_id:
            return None
        return dict(rec)


def snapshot() -> dict[str, Any]:
    rfile = reserve_file()
    with file_lock(lock_file()):
        data = _load_unlocked(rfile)
        now = time.time()
        pruned = _prune_expired_unlocked(data, now)
        if pruned:
            atomic_write_json(rfile, data)
        return {
            "ok": True,
            "reserve_file": str(rfile),
            "active_count": len(data["active"]),
            "active": data["active"],
            "recent_history": data["history"][-10:],
            "pruned_now": len(pruned),
        }


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="全入口共享 4hex wire_id 保留器（A-严格）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("reserve")
    r.add_argument("--message-id", required=True)
    r.add_argument("--channel", required=True)
    r.add_argument("--entry", required=True)
    r.add_argument("--wire-id", help="可选指定 4hex；已被占用则报错")
    r.add_argument("--timeout-seconds", type=int, default=DEFAULT_UNLANDED_TIMEOUT_SECONDS)
    r.add_argument("--json", action="store_true")

    u = sub.add_parser("update")
    u.add_argument("--wire-id", required=True)
    u.add_argument("--message-id", required=True)
    u.add_argument("--status", choices=sorted(ACTIVE_STATUSES | TERMINAL_STATUSES))
    u.add_argument("--request-id")
    u.add_argument("--reason")
    u.add_argument("--json", action="store_true")

    rel = sub.add_parser("release")
    rel.add_argument("--wire-id", required=True)
    rel.add_argument("--message-id", required=True)
    rel.add_argument("--reason", default="released")
    rel.add_argument("--json", action="store_true")

    st = sub.add_parser("status")
    st.add_argument("--json", action="store_true")

    v = sub.add_parser("verify")
    v.add_argument("--wire-id", required=True)
    v.add_argument("--message-id")
    v.add_argument("--json", action="store_true")

    return ap


def main() -> int:
    args = _build_parser().parse_args()
    try:
        if args.cmd == "reserve":
            rec = reserve(
                args.message_id,
                channel=args.channel,
                entry=args.entry,
                requested_wire_id=args.wire_id,
                timeout_seconds=args.timeout_seconds,
            )
            print(json.dumps({"ok": True, **rec}, ensure_ascii=False, indent=2) if args.json else rec["wire_id"])
            return 0
        if args.cmd == "update":
            rec = update(
                args.wire_id,
                message_id=args.message_id,
                status=args.status,
                request_id=args.request_id,
                reason=args.reason,
            )
            if rec is None:
                print(json.dumps({"ok": False, "error": f"未找到活动 wire_id={args.wire_id}"}, ensure_ascii=False))
                return 4
            print(json.dumps({"ok": True, **rec}, ensure_ascii=False, indent=2) if args.json else rec["status"])
            return 0
        if args.cmd == "release":
            rec = release(args.wire_id, message_id=args.message_id, reason=args.reason)
            if rec is None:
                print(json.dumps({"ok": False, "error": f"未找到活动 wire_id={args.wire_id}"}, ensure_ascii=False))
                return 4
            print(json.dumps({"ok": True, **rec}, ensure_ascii=False, indent=2) if args.json else rec["status"])
            return 0
        if args.cmd == "verify":
            rec = verify_active(args.wire_id, message_id=args.message_id)
            out = {"ok": rec is not None, "record": rec}
            print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else ("ok" if rec else "missing"))
            return 0 if rec else 6
        snap = snapshot()
        print(json.dumps(snap, ensure_ascii=False, indent=2))
        return 0
    except ReserveError as exc:
        print(json.dumps({"ok": False, "status": "reserve_error", "error": str(exc)}, ensure_ascii=False))
        return 6


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
