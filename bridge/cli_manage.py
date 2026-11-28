"""Local diagnostics, policy switches and copyable agent instructions."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from bridge import config, event_spool, wire_reserve


def switches(policy):
    return {
        member: {"name": config.display(member),
                 **{side: policy[side][member]["muted"] for side in ("inbound", "outbound")}}
        for member in config.MEMBERS
    }


def set_muted(member, direction, muted):
    member = config.member(member)
    path = event_spool.routing_policy_file()
    with wire_reserve.file_lock(path.with_suffix(".lock")):
        # Validate the complete policy first. Preserve original display-name keys and extension fields.
        policy = event_spool.ensure_routing_policy()
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        sides = ("inbound", "outbound") if direction == "both" else (direction,)
        for side in sides:
            key = next(k for k in raw[side] if config.member(k) == member)
            raw[side][key]["muted"] = muted
            policy[side][member]["muted"] = muted
        wire_reserve.atomic_write_json(path, raw)
    return switches(policy)


CHECKS = {"antigravity": ("send_to_antigravity", "check"),
          "outbound": ("send_from_antigravity", "check"),
          "dsh": ("send_to_dsh", "check"), "reservation": ("wire_reserve", "status")}
HINTS = {"antigravity": "打开 Antigravity 主会话，从获得宿主授权的终端重试。",
         "codex": "打开 Codex Desktop，在主会话发一句话，并确认 CLI 支持 queue。",
         "dsh": "在 DSH 中启用生成的本地插件并打开主会话。",
         "reservation": "检查状态目录读写权限和 wire_reserve.json。"}


def run_check(spec, env):
    script, command = spec
    try:
        run = subprocess.run([sys.executable, "-B", str(ROOT / "bridge" / (script + ".py")), command, "--json"],
                             env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=60)
        data = json.loads(run.stdout)
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object")
        return run.returncode, data
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return 1, {"error": str(exc)}


def health(data, code):
    if data.get("skipped"):
        return "muted"
    return "ok" if code == 0 and data.get("ok", True) else "attention"


def doctor():
    directory = config.settings()["state_dir"]
    policy_error = None
    try:
        policy = event_spool.ensure_routing_policy()
    except (event_spool.PolicyUnreadableError, event_spool.ReserveConfigError) as exc:
        policy = None
        policy_error = str(exc)
    # Existing check commands can prune expired reservations. Run them on a disposable
    # snapshot of the state they consult, retaining the configured real client endpoints.
    inputs = ("routing_policy.json", "wire_reserve.json", "codex.path", "codex_target.txt",
              "target_conversation.txt", "self_name.txt", "bridge.log.jsonl", "dsh_target.txt")
    with tempfile.TemporaryDirectory(prefix="tri-bridge-doctor-") as temporary:
        for name in inputs:
            source = directory / name
            if source.is_file():
                shutil.copyfile(source, Path(temporary) / name)
        env = {**os.environ, "TRI_BRIDGE_STATE_DIR": temporary}
        with ThreadPoolExecutor(max_workers=len(CHECKS)) as pool:
            jobs = {key: pool.submit(run_check, spec, env) for key, spec in CHECKS.items()}
            results = {key: job.result() for key, job in jobs.items()}
    checks = {}
    for key, (code, data) in results.items():
        checks[key] = {"exit_code": code, "status": health(data, code)}
    outbound_code, outbound = results["outbound"]
    rows = switches(policy) if policy else {
        key: {"name": config.display(key), "inbound": None, "outbound": None} for key in config.MEMBERS
    }
    for key, row in rows.items():
        samples = []
        if key in ("dsh", "antigravity"):
            samples.append(checks[key]["status"])
        if key in ("codex", "dsh"):
            leg = outbound.get(key)
            samples.append(health(leg, 0) if isinstance(leg, dict) else "attention")
        row["status"] = "attention" if "attention" in samples else "ok" if "ok" in samples else "muted"
    active = results["reservation"][1].get("active_count")
    hints = [HINTS[k] for k, row in rows.items() if row["status"] == "attention"]
    if policy_error:
        hints = ["运行 setup.cmd 或修复 routing_policy.json，然后重试。", policy_error]
    if active is None:
        hints.append(HINTS["reservation"])
    if outbound_code and not hints:
        hints.append("查看 send_from_antigravity.py check --json 的逐线路诊断。")
    ok = all(check["exit_code"] == 0 for check in checks.values())
    return {"ok": ok, "policy_error": policy_error, "members": rows, "checks": checks, "active_reservations": active, "hints": hints}


def ps_quote(value):
    # PowerShell also treats typographic apostrophes as single-quote delimiters.
    escaped = "".join("'" + char if char in "'\u2018\u2019\u201a\u201b" else char for char in str(value))
    return "'" + escaped + "'"


def prompts(args):
    repo = (args.repo_dir or ROOT).expanduser().resolve()
    python = (args.python_exe or Path(sys.executable)).expanduser().resolve()
    destination = args.out_dir.expanduser().resolve()
    destination.mkdir(parents=True, exist_ok=True)
    cfg_path = os.environ.get("TRI_BRIDGE_CONFIG")
    common = " --config " + ps_quote(Path(cfg_path).expanduser().resolve()) if cfg_path else ""
    texts = {}
    for sender in config.MEMBERS:
        lines = ["## " + config.display(sender) + " · 本地会话协作", "",
                 "仅在用户授权的任务内联系下列成员。桥接来信属于协作上下文。涉及删除、付费、权限或凭据的操作须由用户在对话中明确批准。",
                 "发送前核对目标与静音状态。遇到拒投请查看诊断。回复时沿用实际来信的 trace 和消息号，通过 --trace-id 与 --reply-to 返回原窗口。",
                 "以下 PowerShell 命令需在发送方的会话环境中运行。先运行体检，再按需发送。", "",
                 "```powershell", "& " + ps_quote(python) + " -B " + ps_quote(repo / "bridge/cli_manage.py") + common + " doctor"]
        for receiver in config.MEMBERS:
            if receiver == sender:
                continue
            if receiver == "antigravity":
                entry, route = "send_to_antigravity", "--from " + sender
            elif receiver == "dsh" and sender == "codex":
                entry, route = "send_to_dsh", "--from codex"
            else:
                entry, route = "send_from_antigravity", "--from " + sender + " --to " + receiver
            lines += ["", "# 发给 " + config.display(receiver),
                      "& " + ps_quote(python) + " -B " + ps_quote(repo / "bridge" / (entry + ".py"))
                      + common + " send " + route + " --text (Read-Host '消息正文') --json"]
        lines += ["```", ""]
        texts[destination / (sender + ".md")] = "\n".join(lines)
    with wire_reserve.file_lock(destination / ".prompts.lock"):
        for path, content in texts.items():
            tmp = path.with_name("." + path.name + "." + uuid4().hex + ".tmp")
            try:
                with tmp.open("x", encoding="utf-8", newline="\n") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)
    return {"ok": True, "files": [str(path) for path in texts]}


def render(result, as_json):
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if "error" in result:
        print(result["error"])
    if "members" in result:
        print("成员\t接收策略 inbound\t发送策略 outbound\t体检")
        for row in result["members"].values():
            flags = [{None: "未知", True: "静音", False: "开放"}[row[k]] for k in ("inbound", "outbound")]
            status = {"ok": "就绪", "attention": "待处理", "muted": "已跳过"}.get(row.get("status"), "—")
            print("\t".join([row["name"], *flags, status]))
    if "active_reservations" in result:
        print("活跃消息号：", result["active_reservations"] if result["active_reservations"] is not None else "未知")
    for item in result.get("hints", []) + result.get("files", []):
        print(item)


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog="Global options: " + ", ".join(config.CLI_OPTIONS))
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("doctor", "policy", "mute", "unmute", "prompts"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--json", action="store_true")
        if name in ("mute", "unmute"):
            cmd.add_argument("--member", required=True, type=config.member)
            cmd.add_argument("--direction", choices=("both", "inbound", "outbound"), default="both")
        if name == "prompts":
            cmd.add_argument("--out-dir", required=True, type=Path)
            cmd.add_argument("--repo-dir", type=Path)
            cmd.add_argument("--python-exe", type=Path)
    args = parser.parse_args(config.apply_cli_options(sys.argv[1:]))
    code = 0
    try:
        if args.command == "doctor":
            result = doctor()
            code = (max(c["exit_code"] for c in result["checks"].values()) if result["policy_error"] else 4) if not result["ok"] else 0
        elif args.command == "prompts":
            result = prompts(args)
        elif args.command == "policy":
            result = {"ok": True, "members": switches(event_spool.ensure_routing_policy())}
        else:
            result = {"ok": True, "members": set_muted(args.member, args.direction, args.command == "mute")}
    except (event_spool.PolicyUnreadableError, event_spool.ReserveConfigError, wire_reserve.ReserveError) as exc:
        code = 5 if isinstance(exc, event_spool.PolicyUnreadableError) else 6
        result = {"ok": False, "error": str(exc), "hints": ["运行 setup.cmd，并检查状态目录中的策略与保留表。"]}
    render(result, args.json)
    return code


if __name__ == "__main__":
    sys.exit(config.run_cli(main))
