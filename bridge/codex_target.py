"""Read-only selection of a desktop chat from the local Codex catalog and user items."""
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from uuid import UUID, uuid4


class Unresolved(LookupError):
    def __init__(self, reason, candidates=()):
        self.result = {"status": "unresolved", "reason": reason, "candidates": list(candidates)}
        super().__init__(reason)


def _db(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True))


def catalog(base):
    with _db(base / "state_5.sqlite") as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(threads)")}
        title = "title" if "title" in columns else "''"
        rows = db.execute(f"""
            SELECT id, rollout_path, cwd, updated_at_ms, updated_at, {title} FROM threads
            WHERE archived=0 AND originator='Codex Desktop'
              AND (agent_path IS NULL OR agent_path='/root')
              AND (thread_source IS NULL OR thread_source='user') AND source='vscode'
              AND agent_role IS NULL AND agent_nickname IS NULL
        """)
        return {tid: {"thread_id": tid, "path": path, "cwd": cwd, "title": title or "", "originator": "Codex Desktop",
                      "_last_event_ep": (ms / 1000 if ms else updated), "_last_user_ep": 0.0,
                      "_unknown_ep": 0.0, "is_desktop": True, "source": "vscode"}
                for tid, path, cwd, ms, updated, title in rows}


_QUEUE_RECEIPT = re.compile(r"Queued message ([0-9a-fA-F-]{36}) for thread ([0-9a-fA-F-]{36})\.?\Z")


def queue_receipt(text, thread_id):
    match = _QUEUE_RECEIPT.fullmatch(text.strip())
    if not match:
        return None
    if match[2].lower() != thread_id.lower():
        raise Unresolved("codex_queue_thread_mismatch")
    return match[1].lower()


def queued_ids(audit_path):
    ids = set()
    if audit_path.exists():
        with audit_path.open(encoding="utf-8-sig") as stream:
            for line in stream:
                if '"queued"' not in line:
                    continue
                receipt = json.loads(line).get("queued") or ""
                match = _QUEUE_RECEIPT.fullmatch(receipt.strip())
                if match:
                    ids.add(match[1].lower())
    return ids


def _observe(row, item, epoch, queued):
    content = item.get("content", [])
    texts = [part.get("text", "").strip() for part in content if isinstance(part, dict)]
    if texts and (texts[0].startswith("# AGENTS.md instructions for ") and "<INSTRUCTIONS>" in texts[0]
                  or texts[0].startswith("<environment_context>") and texts[0].endswith("</environment_context>")):
        return
    client = item.get("clientId") or item.get("client_id") or ""
    if client.lower() in queued:
        return
    try:
        version = UUID(client).version
    except ValueError:
        version = None
    if version == 7:
        return
    key = "_last_user_ep" if version == 4 else "_unknown_ep"
    row[key] = max(row[key], epoch)


def ranked(base, audit_path):
    rows = catalog(base)
    queued = queued_ids(audit_path)
    offsets = {}
    with _db(base / "thread_history_1.sqlite") as db:
        db.execute("BEGIN")
        for tid, ms, raw in db.execute(
                "SELECT thread_id,created_at_ms,item_json FROM thread_items WHERE item_type='userMessage'"):
            if tid in rows:
                _observe(rows[tid], json.loads(raw), ms / 1000, queued)
        offsets.update(db.execute("SELECT thread_id,next_rollout_byte_offset FROM thread_history_projection_state"))
    for row in rows.values():
        path = Path(row["path"])
        if not path.is_file():
            # An unprojected or inaccessible active thread must not yield to an older one.
            row["_unknown_ep"] = max(row["_unknown_ep"], row["_last_event_ep"])
            continue
        with path.open("rb") as f:
            offset = offsets.get(row["thread_id"], 0)
            size = os.fstat(f.fileno()).st_size
            if offset > size:
                raise Unresolved("codex_history_offset_invalid")
            f.seek(offset)
            pending = {}
            for line in f:
                if not line.endswith(b"\n"):
                    raise Unresolved("codex_history_write_in_progress")
                if not any(token in line for token in (b'UserMessage', b'"user"', b'"user_message"')):
                    continue
                event = json.loads(line)
                payload = event.get("payload") or {}
                kind = (event.get("type"), payload.get("type"))
                if kind == ("event_msg", "item_completed"):
                    item = payload.get("item") or {}
                    if item.get("type") != "UserMessage":
                        continue
                    key = tuple(part.get("text", "") for part in item.get("content", []))
                    pending.pop(key, None)
                elif kind == ("response_item", "message") and payload.get("role") == "user":
                    item = payload
                elif kind == ("event_msg", "user_message"):
                    item = {"content": [{"text": payload.get("message", "")}]}
                else:
                    continue
                ep = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00")).timestamp()
                if kind == ("event_msg", "item_completed"):
                    _observe(row, item, ep, queued)
                else:
                    key = tuple(part.get("text", "") for part in item.get("content", []))
                    pending[key] = item, ep
            for item, ep in pending.values():
                _observe(row, item, ep, queued)
    now = time.time()
    for row in rows.values():
        row["last_user_age_min"] = round((now-row["_last_user_ep"]) / 60, 1) if row["_last_user_ep"] else None
        row["last_event_age_min"] = round((now-row["_last_event_ep"]) / 60, 1)
    return sorted(rows.values(), key=lambda r: (-r["_last_user_ep"], r["thread_id"]))


def describe(rows):
    return [{"thread_id": r["thread_id"], "last_human_at": r["_last_user_ep"],
             "last_user_age_min": r["last_user_age_min"]} for r in rows if r["_last_user_ep"]][:3]


def mode(pin_file):
    return pin_file.read_text(encoding="utf-8-sig").strip() if pin_file.exists() else "auto"


def pinned(base, pin, max_age):
    row = catalog(base).get(pin)
    if row is None or not Path(row["path"]).is_file():
        raise Unresolved("codex_pinned_invalid")
    age = (time.time() - row["_last_event_ep"]) / 60
    row.update(last_event_age_min=round(age, 1), last_user_age_min=None)
    return row


def select(base, audit_path, pin_file, max_age, explain=False):
    try:
        pin = mode(pin_file)
        if pin != "auto":
            row = pinned(base, pin, max_age)
            hints = diagnostics(base, audit_path) if explain else {}
            return row, "codex-pinned", {"decision": ["codex_target.txt", "validated-pin"], **hints}
        rows = ranked(base, audit_path)
        return select_auto(rows, max_age)
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
        raise Unresolved("codex_evidence_unavailable") from exc


def select_auto(rows, max_age):
    top = describe(rows)
    if not top:
        raise Unresolved("codex_no_human_message")
    best = rows[0]
    stamp = best["_last_user_ep"]
    if any(r["thread_id"] != best["thread_id"] and r["_unknown_ep"] >= stamp for r in rows):
        raise Unresolved("codex_human_source_unknown", top)
    if not Path(best["path"]).is_file():
        raise Unresolved("codex_history_unavailable", top)
    if len(rows) > 1 and rows[1]["_last_user_ep"] == stamp:
        raise Unresolved("codex_human_time_ambiguous", top)
    if time.time() - stamp > max_age * 60:
        raise Unresolved("codex_last_human_expired", top)
    return best, "codex-auto:last-human", {"decision": ["auto", "eligible-desktop", "latest-human"],
                                          "candidates": top}


def diagnostics(base, audit_path):
    try:
        return {"candidates": describe(ranked(base, audit_path))}
    except (sqlite3.Error, OSError, ValueError, LookupError, TypeError, KeyError):
        return {"candidates": [], "candidate_status": "unavailable"}


def set_mode(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix("." + uuid4().hex + ".tmp")
    try:
        temp.write_text(value + "\n", encoding="utf-8")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)

_UUID_IN_TEXT = re.compile(
    r"(?<![0-9a-f])[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}(?![0-9a-f])", re.I
)


def extract_thread(text):
    ids = {m.group().lower() for m in _UUID_IN_TEXT.finditer(text)}
    if len(ids) != 1:
        raise Unresolved("链接中有多个不同的线程 UUID" if ids else "未找到完整的线程 UUID")
    return ids.pop()


def clipboard_text():
    import ctypes
    from ctypes import wintypes

    user = ctypes.WinDLL("user32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    user.GetClipboardData.argtypes = [wintypes.UINT]
    user.GetClipboardData.restype = wintypes.HANDLE
    kernel.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel.GlobalLock.restype = ctypes.c_void_p
    kernel.GlobalSize.argtypes = [wintypes.HGLOBAL]
    kernel.GlobalSize.restype = ctypes.c_size_t
    kernel.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    if not user.OpenClipboard(None):
        raise Unresolved("剪贴板被占用，请稍后重试")
    try:
        handle = user.GetClipboardData(13)  # CF_UNICODETEXT
        if not handle:
            raise Unresolved("剪贴板没有文本，请先复制聊天链接")
        size = kernel.GlobalSize(handle)
        address = kernel.GlobalLock(handle)
        if not address:
            raise Unresolved("无法读取剪贴板文本")
        try:
            return ctypes.wstring_at(address, size // ctypes.sizeof(ctypes.c_wchar)).split(chr(0), 1)[0]
        finally:
            kernel.GlobalUnlock(handle)
    finally:
        user.CloseClipboard()


def match_title(base, keyword):
    key = keyword.strip().casefold()
    if not key:
        raise Unresolved("请输入窗口标题关键词")
    matches = []
    now = time.time()
    for row in catalog(base).values():
        title = row["title"]
        found = key in title.casefold() if title else row["thread_id"].startswith(key)
        if found and Path(row["path"]).is_file():
            matches.append({"thread_id": row["thread_id"], "title": title,
                            "last_event_age_min": round((now - row["_last_event_ep"]) / 60, 1)})
    if len(matches) != 1:
        raise Unresolved("匹配到多个窗口" if matches else "没有匹配的窗口", matches)
    return matches[0]["thread_id"]


def list_threads(base, audit, pin, max_age, limit):
    if limit < 1:
        raise Unresolved("limit 必须是正整数")
    try:
        rows = ranked(base, audit)
    except (Unresolved, OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        # An incomplete history can prevent auto-selection, but valid manual targets still exist.
        now = time.time()
        rows = list(catalog(base).values())
        for row in rows:
            row["last_user_age_min"] = None
            row["last_event_age_min"] = round((now - row["_last_event_ep"]) / 60, 1)
    current = pin
    if pin == "auto":
        try:
            current = select_auto(rows, max_age)[0]["thread_id"]
        except Unresolved:
            current = None
    eligible = sorted((r for r in rows if Path(r["path"]).is_file()),
                      key=lambda r: (-r["_last_event_ep"], -r["_last_user_ep"], r["thread_id"]))
    fields = ("thread_id", "title", "cwd", "last_user_age_min", "last_event_age_min")
    return [dict({k: row[k] for k in fields}, index=i, is_current=row["thread_id"] == current)
            for i, row in enumerate(eligible[:limit], 1)]
