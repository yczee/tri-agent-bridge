"""Select a local Antigravity conversation from read-only desktop evidence."""
import calendar
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import time


SECOND = 1_000_000_000
MAX_SCAN = 200
BOARDS = ("swarm/swarm_board/events", "tri-chat-panel/board/events")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
STAMP = re.compile(r"(.+[ T]\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)")
# The annotation store uses protobuf text scalar fields and nested messages.
TOKEN = re.compile(r'\s+|#[^\n]*|"(?:\\.|[^"\\])*"|[A-Za-z_]\w*|[-+]?\d+|[:{}<>;,]')


class Unresolved(LookupError):
    def __init__(self, reason, **details):
        super().__init__(reason)
        self.details = {"status": "unresolved", "reason": reason, **details}


@dataclass
class Candidate:
    cid: str
    view_ns: int | None = None
    pbtxt_mtime_ns: int | None = None
    human_ns: int | None = None
    excluded_reason: str | None = None
    human_second: bool = False
    requires_root_check: bool = False


def timestamp_ns(text):
    match = STAMP.fullmatch(str(text))
    if not match:
        return None
    dt = datetime.fromisoformat(match[1] + match[3].replace("Z", "+00:00"))
    value = calendar.timegm(dt.utctimetuple()) * SECOND + int((match[2] or "").ljust(9, "0"))
    return value if value > 0 else None


def annotation(text):
    tokens = TOKEN.findall(text)
    if "".join(tokens) != text:
        raise ValueError("invalid annotation token")
    tokens = [t for t in tokens if not t.isspace() and not t.startswith("#")]
    position = 0

    def fields(end=None):
        nonlocal position
        result = {}
        while position < len(tokens) and tokens[position] != end:
            key = tokens[position]
            if not key.isidentifier():
                raise ValueError("invalid field")
            position += 1
            colon = tokens[position:position + 1] == [":"]
            position += int(colon)
            if position >= len(tokens):
                raise ValueError("missing value")
            value = tokens[position]
            position += 1
            if value in ("{", "<"):
                value = fields("}" if value == "{" else ">")
            elif not colon or value in ("}", ">", ":", ",", ";"):
                raise ValueError("invalid scalar")
            if key in result and key in {"last_user_view_time", "seconds", "nanos", "archived"}:
                raise ValueError("duplicate field")
            result[key] = value
            if tokens[position:position + 1] in ([","], [";"]):
                position += 1
        if end is not None:
            if position >= len(tokens):
                raise ValueError("unterminated message")
            position += 1
        return result

    if not tokens:
        raise ValueError("empty annotation")
    data = fields()
    archived = str(data.get("archived", "false")).lower()
    if archived not in ("true", "false"):
        raise ValueError("invalid archive flag")
    stamp = data.get("last_user_view_time")
    if stamp is None:
        return archived == "true", None
    if not isinstance(stamp, dict) or "seconds" not in stamp:
        raise ValueError("missing seconds")
    sec, ns = int(stamp["seconds"]), int(stamp.get("nanos", 0))
    if sec < 0 or not 0 <= ns < SECOND:
        raise ValueError("invalid view timestamp")
    return archived == "true", sec * SECOND + ns


def summaries(path, sleep_fn):
    if not path.exists():
        return {}, set()
    for attempt in range(4):
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
                db.execute("BEGIN")
                rows = db.execute("SELECT conversation_id,parent_conversation_id,nesting_depth,killed,"
                                  "last_user_input_time FROM conversation_summaries")
                catalog = {r[0]: r[1:] for r in rows}
                archived = set()
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='conversations_fts'").fetchone():
                    archived.update(r[0] for r in db.execute(
                        "SELECT DISTINCT conversation_id FROM conversations_fts WHERE CAST(archived AS INTEGER) != 0"))
                return catalog, archived
        except sqlite3.Error as exc:
            code = getattr(exc, "sqlite_errorcode", 0) or 0
            busy = (code & 255) in (getattr(sqlite3, "SQLITE_BUSY", 5), getattr(sqlite3, "SQLITE_LOCKED", 6))
            if not code and isinstance(exc, sqlite3.OperationalError):
                busy = any(word in str(exc).lower() for word in ("locked", "busy"))
            if busy and attempt < 3:
                sleep_fn(.1)
                continue
            raise Unresolved("summaries_db_unreadable") from exc


def newest_lines(stream):
    """Walk an append-only transcript from its tail, including split UTF-8 lines."""
    offset = stream.seek(0, os.SEEK_END)
    tail = b""
    while offset:
        size = min(offset, 65536)
        offset -= size
        stream.seek(offset)
        segments = (stream.read(size) + tail).split(b"\n")
        tail = segments[0]
        yield from reversed(segments[1:])
    if tail:
        yield tail


def last_human(log_dir, db_stamp):
    for name in ("transcript.jsonl", "transcript_full.jsonl"):
        log = log_dir / name
        if not log.is_file() or (db_stamp is not None and log.stat().st_mtime_ns <= db_stamp):
            continue
        with log.open("rb") as stream:
            for line in newest_lines(stream):
                if b'"USER_EXPLICIT"' not in line or b'"USER_INPUT"' not in line:
                    continue
                rec = json.loads(line)
                if rec.get("type") != "USER_INPUT" or rec.get("source") != "USER_EXPLICIT":
                    continue
                body = rec.get("content")
                if not isinstance(body, str):
                    continue
                body = body.strip()
                if body.startswith("<USER_REQUEST>"):
                    body = body[len("<USER_REQUEST>"):].partition("</USER_REQUEST>")[0].strip()
                ns = timestamp_ns(rec.get("created_at")) if body else None
                if ns is not None:
                    lower = ns // SECOND * SECOND
                    if db_stamp is None or lower > db_stamp:
                        return lower, True
                    return db_stamp, False
    return db_stamp, False


def snapshot(base, sleep_fn):
    rows, archived = summaries(base / "conversation_summaries.db", sleep_fn)
    annotations = {f.stem: f for f in (base / "annotations").glob("*.pbtxt")}
    brain = base / "brain"
    ids = set(rows) | set(annotations)
    if brain.is_dir():
        ids.update(p.name for p in brain.iterdir() if p.is_dir())
    candidates = []
    unreadable = []
    for cid in sorted(i for i in ids if UUID.fullmatch(i)):
        c = Candidate(cid)
        candidates.append(c)
        parent, depth, killed, human = rows.get(cid, (None, 0, 0, None))
        if cid in archived:
            c.excluded_reason = "archived"
        elif parent or depth:
            c.excluded_reason = "subagent"
        elif killed:
            c.excluded_reason = "killed"
        elif cid not in rows and not (brain/cid).is_dir() and not (base/"conversations"/(cid+".db")).is_file():
            c.excluded_reason = "orphan"
        if c.excluded_reason:
            continue
        if cid in annotations:
            f = annotations[cid]
            try:
                c.pbtxt_mtime_ns = f.stat().st_mtime_ns
                is_archived, c.view_ns = annotation(f.read_text(encoding="utf-8-sig"))
            except (ValueError, TypeError, OSError):
                c.excluded_reason = "annotation_unreadable"
                unreadable.append(c)
                continue
            if is_archived:
                c.excluded_reason = "archived"
                continue
        c.requires_root_check = cid not in rows
        c.human_ns, c.human_second = last_human(brain/cid/".system_generated"/"logs", timestamp_ns(human))
    latest = max((c.view_ns for c in candidates if c.view_ns is not None and not c.excluded_reason), default=0)
    if any(c.pbtxt_mtime_ns is None or c.pbtxt_mtime_ns >= latest for c in unreadable):
        raise Unresolved("annotation_unreadable", candidates=[asdict(c) for c in unreadable[:5]])
    return candidates


def board_evidence(base, view_ns, tied, eligible):
    lower, upper = view_ns // 1_000_000 * 1_000_000, view_ns + 2 * SECOND
    scanned = invalid = 0
    truncated = False
    events = []
    for name in BOARDS:
        folder = base / "sidecar_data" / name
        paths = sorted(folder.glob("*.json"), key=lambda p: p.name, reverse=True)
        oldest = None
        for path in paths[:MAX_SCAN]:
            scanned += 1
            try:
                rec = json.loads(path.read_bytes())
                ns = int(rec["timestampMs"]) * 1_000_000
                oldest = ns if oldest is None else min(oldest, ns)
                meta = rec["payload"]["conversationMetadata"]["metadata"]
                cid = meta["rootConversationId"]
                if meta["parentConversationId"] == "" and meta["nestingDepth"] == 0 and cid in eligible:
                    events.append((ns, cid))
            except (KeyError, TypeError, ValueError, OSError):
                invalid += 1
        if len(paths) > MAX_SCAN and (oldest is None or oldest >= lower):
            truncated = True
    detail = {"board_events_scanned": scanned, "board_events_invalid": invalid,
              "board_events_truncated": truncated}
    hits = [(ns, cid) for ns, cid in events if lower <= ns <= upper and cid in tied]
    targets = {cid for _, cid in hits}
    if truncated:
        return None, "board_events_truncated", detail
    if len(targets) > 1:
        return None, "board_event_conflict", detail
    if hits:
        ns, cid = max(hits)
        if not any(t >= ns and other != cid for t, other in events):
            return cid, "board_event", detail
    return None, "ambiguous_view_tie", detail


def select(base, *, now_ns=time.time_ns, sleep_fn=time.sleep):
    try:
        return _select(base, now_ns, sleep_fn)
    except (ValueError, OSError) as exc:
        raise Unresolved("target_evidence_unreadable") from exc


def _select(base, now_ns, sleep_fn):
    previous = None
    for attempt in range(3):
        rows = snapshot(base, sleep_fn)
        eligible = {c.cid: c for c in rows if not c.excluded_reason}
        view = max((c.view_ns for c in eligible.values() if c.view_ns is not None), default=None)
        human = max((c.human_ns for c in eligible.values() if c.human_ns is not None), default=None)
        tied = {c.cid for c in eligible.values() if view is not None and c.view_ns == view}
        winner = None
        reason = "no_active_conversation"
        board = {"board_events_scanned": 0, "board_events_truncated": False}
        if len(tied) == 1:
            winner, reason = next(iter(tied)), "unique_view_time"
        elif tied:
            winner, reason, board = board_evidence(base, view, tied, eligible)
        signature = view, tied
        recent = view is not None and 0 <= now_ns() - view <= 2 * SECOND
        if (recent or previous is not None) and attempt < 2 and (signature != previous or not winner or len(tied) > 1):
            previous = signature
            sleep_fn(.35)
            continue
        state = "no_view" if view is None else "unique_view" if winner else "ambiguous_view"
        detail = {"mode": "auto", "target_mode": "auto", "view_state": state, "tie_breaker": reason,
                  "max_view_ns": view, "max_human_ns": human, **board,
                  "candidates": [asdict(c) for c in sorted(rows, key=lambda c: max(c.view_ns or 0, c.human_ns or 0),
                                                          reverse=True)[:5]],
                  "excluded": [{"cid": c.cid, "reason": c.excluded_reason} for c in rows if c.excluded_reason]}
        if attempt == 2 and signature != previous:
            raise Unresolved("view_unstable", **detail)
        coarse = [c for c in eligible.values() if c.human_second]
        if view is not None and (human is None or human <= view):
            if any(c.human_ns <= view < c.human_ns + SECOND for c in coarse):
                raise Unresolved("ambiguous_human_vs_view_second", **detail)
        if human is not None and (view is None or human > view):
            humans = [c.cid for c in eligible.values() if c.human_ns == human]
            if len(humans) != 1 or any(c.cid != humans[0] and c.human_ns + SECOND > human for c in coarse):
                raise Unresolved("ambiguous_human_tie", **detail)
            if tied and not winner and eligible[humans[0]].human_second:
                raise Unresolved(reason, **detail)
            winner, source = humans[0], "agy-auto:last-human"
        elif winner:
            max_age = int(os.environ.get("TRI_BRIDGE_AGY_VIEW_MAX_AGE_MINUTES", "0"))
            if max_age < 0 or (max_age and now_ns() - view > max_age * 60 * SECOND):
                raise Unresolved("view_expired", **detail)
            source = "agy-auto:ui-view"
        else:
            raise Unresolved(reason, **detail)
        stamp = eligible[winner].human_ns
        detail.update(requires_root_check=eligible[winner].requires_root_check, target_source=source, target_last_user_at=(
            datetime.fromtimestamp(stamp // SECOND, tz=timezone.utc).isoformat()
            if stamp is not None else None))
        return winner, detail
