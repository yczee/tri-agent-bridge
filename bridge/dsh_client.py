"""DSH bridge client; use the reserved CLI for outbound delivery."""
from __future__ import annotations

from bridge import config
from bridge.event_spool import bound_dsh_answer, delivery_index, select_delivery
import argparse
import json
import re
import secrets
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_WAIT = 60
MAX_REPLY_WAIT = 60
WIRE_MSG_RE = re.compile(r"\[msg-([0-9a-f]{4})\]", re.IGNORECASE)
WIRE_DIRECTION_RE = re.compile(r"^\s*(\[[^\[\]→]+→[^\[\]→]+\])\s*(.*)$", re.DOTALL)


def resolve_url(explicit: str | None, url_file: Path) -> str:
    if explicit:
        return config.loopback(explicit)
    if url_file.is_file():
        value = url_file.read_text(encoding="utf-8").strip()
        if value:
            return config.loopback(value)
    raise SystemExit(
        f"找不到桥接地址：{url_file} 不存在或为空。"
        "确认 DSH 桌面程序正在运行且插件 dsh-tri-bridge 已启用。"
    )


def bridge_base(url: str) -> str:
    return url[:-5] if url.endswith("/call") else url.rstrip("/")


def info_url(url: str) -> str:
    return f"{bridge_base(url)}/info"


class UnresolvedTarget(RuntimeError):
    pass


def http_json(url: str, *, method: str = "GET", payload: dict | None = None,
              token: str = "", timeout: int = 15) -> dict:
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["content-type"] = "application/json; charset=utf-8"
    if token:
        headers["x-tri-bridge-token"] = token
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with config.open_local(request, timeout=timeout) as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        if method == "POST" and exc.code == 409:
            try:
                failure = json.loads(detail)
            except ValueError:
                failure = None
            if isinstance(failure, dict) and failure.get("status") == "unresolved":
                raise UnresolvedTarget(detail) from exc
        raise RuntimeError(f"桥接返回 HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"连不上桥接：{exc.reason}") from exc
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"桥接返回了非 JSON 内容：{body[:500]}") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="调用 DeepSeek Harness 的异步桥接")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--text", help="任务文字")
    source.add_argument("--text-file", type=Path, help="UTF-8 任务文件")
    source.add_argument("--stdin", action="store_true", help="从标准输入读取任务文字")
    parser.add_argument("--answer", metavar="REQUEST_ID", help="查询已有 requestId 的回答")
    parser.add_argument("--poll", action="store_true", help="配合 --answer 轮询直到终态")
    parser.add_argument("--reply", action="store_true", help="投递后等待回答，最长 60 秒")
    msg_group = parser.add_mutually_exclusive_group()
    msg_group.add_argument("--msg-id", help="指定四位十六进制消息号")
    msg_group.add_argument("--no-msg-id", action="store_true", help="禁止桥接器注入消息号")
    parser.add_argument("--pinned", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--session-id", help="覆盖配置中的目标会话")
    parser.add_argument("--wait", type=int, default=DEFAULT_WAIT, help=f"等待或轮询秒数，默认 {DEFAULT_WAIT}")
    parser.add_argument("--url", help="覆盖桥接地址")
    parser.add_argument("--url-file", type=Path, default=config.settings()["dsh_bridge_dir"] / "bridge.url")
    parser.add_argument("--check", action="store_true", help="只探测桥接能力")
    parser.add_argument("--token", help="桥接令牌")
    parser.add_argument("--output", type=Path, help="把回答另存为 UTF-8 文件")
    parser.add_argument("--debug", action="store_true", help="要求桥接返回诊断字段")
    parser.add_argument("--json", action="store_true", help="输出完整 JSON")
    return parser


def read_task(args: argparse.Namespace) -> str:
    if args.text_file is not None:
        text = args.text_file.read_text(encoding="utf-8-sig")
    elif args.stdin:
        text = sys.stdin.read()
    elif args.text is not None:
        text = args.text
    else:
        raise SystemExit("需要 --text、--text-file 或 --stdin 之一")
    if not text.strip():
        raise SystemExit("任务文字为空")
    return text


def normalize_wire_text(task: str, args: argparse.Namespace) -> tuple[str, bool]:
    """Keep direction first when a protocol direction prefix is present.

    The bridge's automatic injection is intentionally disabled for a
    direction-tagged message. Otherwise it would produce ``[msg-xxxx]
    [codex→dsh]`` and strict receivers would reject the message.
    """
    match = WIRE_DIRECTION_RE.match(task)
    if match is None:
        return task, not args.no_msg_id

    direction, body = match.groups()
    existing = WIRE_MSG_RE.search(body)
    if existing is not None:
        return task, False
    if args.no_msg_id:
        return task, False
    msg_id = args.msg_id or secrets.token_hex(2)
    if not re.fullmatch(r"[0-9a-f]{4}", msg_id, re.IGNORECASE):
        raise SystemExit("--msg-id 必须是四位十六进制字符")
    return f"{direction} [msg-{msg_id.lower()}] {body}".rstrip(), False


def check(url: str, token: str) -> int:
    try:
        body = http_json(info_url(url), token=token, timeout=15)
    except RuntimeError as exc:
        print(f"桥接不可用：{exc}", file=sys.stderr)
        return 2
    summary = {key: body.get(key) for key in (
        "ok", "version", "routePath", "configuredSessionId", "resolvedSessionId"
    )}
    summary.update({"url": url, "infoUrl": info_url(url)})
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if body.get("ok") else 1


def write_answer(output: Path | None, result: dict) -> None:
    answer = (result.get("answer") or "").strip()
    if output is not None and answer:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(answer + "\n", encoding="utf-8")


def print_result(result: dict, json_output: bool) -> None:
    if json_output:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    answer = (result.get("answer") or "").strip()
    if answer:
        print(answer)
        return
    status = result.get("status") or result.get("reason") or "unknown"
    details = f"status={status}"
    if result.get("requestId"):
        details += f" requestId={result['requestId']}"
    if result.get("msg_id"):
        details += f" msg_id={result['msg_id']}"
    print(details)


def send(args: argparse.Namespace, url: str, task: str) -> int:
    try:
        info = http_json(info_url(url)+"?capabilitiesOnly=1", token=args.token, timeout=15)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    version = int(info.get("version") or 1)
    task, inject_msg_id = normalize_wire_text(task, args)
    wait = max(1, min(MAX_REPLY_WAIT, args.wait))
    payload = {"text": task, "waitMs": wait * 1000}
    if args.pinned:
        payload["targetMode"] = "pinned"
    if args.session_id:
        payload["sessionId"] = args.session_id
    if args.msg_id and inject_msg_id:
        payload["msgId"] = args.msg_id
    if not inject_msg_id:
        payload["injectMsgId"] = False
    if args.debug:
        payload["debug"] = True

    v2 = version >= 2
    if v2:
        payload["awaitReply"] = bool(args.reply)
    try:
        result = http_json(
            url,
            method="POST",
            payload=payload,
            token=args.token,
            timeout=wait + 20 if args.reply or not v2 else 30,
        )
    except UnresolvedTarget as exc:
        print(str(exc))
        return 4
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    result.setdefault("bridgeVersion", version)
    result.setdefault("compatibilityFallback", not v2)
    print_result(result, args.json)
    write_answer(args.output, result)
    if result.get("status") in {"accepted", "answered"} or result.get("ok"):
        return 0
    return 1


def query_answer(args: argparse.Namespace) -> int:
    state = config.settings()["state_dir"]
    records = {}
    try:
        for name in ("outbound_state.json", "send_to_dsh_state.json"):
            for mid, record in delivery_index(state / name).items():
                if record.get("request_id") == args.answer:
                    records[(name, mid)] = record
        owner = select_delivery(records, request_id=args.answer)
        if args.url and config.loopback(args.url) != owner.get("url"):
            raise LookupError("The supplied endpoint does not own the request.")
        result = bound_dsh_answer(owner, args.token, min(args.wait, MAX_REPLY_WAIT) if args.poll else 0)
    except (LookupError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 4
    except (RuntimeError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print_result(result, args.json)
    write_answer(args.output, result)
    if result.get("status") in {"answered", "no-assistant-text"}:
        return 0
    if result.get("status") == "pending":
        return 3
    return 1


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.token is None:
        args.token = config.dsh_token()
    if args.answer and (args.text or args.text_file or args.stdin or args.reply):
        raise SystemExit("--answer 不能和发送参数或 --reply 同时使用")
    if args.poll and not args.answer:
        raise SystemExit("--poll 只能配合 --answer 使用")
    if args.answer:
        return query_answer(args)
    url = resolve_url(args.url, args.url_file)
    if args.check:
        return check(url, args.token)
    task = read_task(args)
    return send(args, url, task)
