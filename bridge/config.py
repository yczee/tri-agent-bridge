"""Shared configuration and trust boundary for local transports."""
import argparse
from datetime import timedelta, timezone
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import sys
from urllib import request
from urllib.parse import urlsplit


MEMBERS = {"antigravity": "Antigravity", "codex": "Codex", "dsh": "DSH"}
ENV = {
    "state_dir": "TRI_BRIDGE_STATE_DIR", "dsh_bridge_dir": "TRI_BRIDGE_DSH_DIR",
    "codex_home": "CODEX_HOME", "antigravity_app_data": "ANTIGRAVITY_APP_DATA_DIR",
    "antigravity_agentapi_exe": "ANTIGRAVITY_AGENTAPI_EXE",
    "timezone_offset_hours": "TRI_BRIDGE_TZ_OFFSET",
}
CLI_OPTIONS = {"--config": "TRI_BRIDGE_CONFIG", **{"--"+k.replace("_","-"):v for k,v in ENV.items()}}


def apply_cli_options(argv):
    """Remove config flags before loading adapters, including for direct script invocations."""
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    for flag, key in CLI_OPTIONS.items():
        parser.add_argument(flag, dest=key)
    opts, rest = parser.parse_known_args(argv)
    for key, value in vars(opts).items():
        if value is not None:
            os.environ[key] = value
    settings.cache_clear()
    return rest


@lru_cache(maxsize=1)
def settings():
    home = Path.home()
    path = Path(os.environ.get("TRI_BRIDGE_CONFIG", home/".tri-agent-bridge"/"tri-bridge.json")).expanduser()
    if path.exists() or "TRI_BRIDGE_CONFIG" in os.environ:
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"Check TRI_BRIDGE_CONFIG / {path}. Run scripts/install.ps1 or repair the UTF-8 JSON file: {exc}") from exc
        if not isinstance(data,dict):
            raise ValueError("Configuration must be an object")
    else:
        data = {}
    defaults = {
        "state_dir": home/".tri-agent-bridge"/"state", "dsh_bridge_dir": home/".tri-agent-bridge"/"dsh",
        "codex_home": home/".codex", "antigravity_app_data": home/".gemini"/"antigravity",
        "antigravity_agentapi_exe": Path(os.environ.get("LOCALAPPDATA",home/"AppData"/"Local"))/
            "Programs"/"antigravity"/"resources"/"bin"/"language_server.exe", "timezone_offset_hours":8,
    }
    vals={k:os.environ.get(ENV[k], data.get(k) or default) for k,default in defaults.items()}
    vals["timezone_offset_hours"]=float(os.environ.get(ENV["timezone_offset_hours"],data.get("timezone_offset_hours",8)))
    vals["timezone"]=timezone(timedelta(hours=vals["timezone_offset_hours"]))
    for key in defaults.keys()-{"timezone_offset_hours"}:
        vals[key] = (path.resolve().parent / Path(vals[key]).expanduser()).resolve()
    if not isinstance(data.get("members", {}), dict) or not isinstance(data.get("dsh", {}), dict):
        raise ValueError("Expected JSON objects for members and dsh in tri-bridge.json")
    members={**MEMBERS,**data.get("members",{})}
    aliases={key:key for key in MEMBERS}
    aliases["agy"]="antigravity"
    if members.keys()!=MEMBERS.keys():
        raise ValueError("Unknown member key")
    for key,name in members.items():
        if not isinstance(name,str) or not name.strip() or name!=name.strip() or re.search(r"[\x00-\x1f\[\]→,:]",name):
            raise ValueError("Invalid member display name")
        if aliases.setdefault(name.casefold(),key)!=key:
            raise ValueError("Ambiguous member display name")
    vals.update(members=members, aliases=aliases, dsh=data.get("dsh",{}))
    route=vals["dsh"].get("route_path","/tri-bridge")
    if not isinstance(route, str) or not re.fullmatch(r"/(?:[a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]+",route):
        raise ValueError("Invalid route_path")
    vals["route_path"]=route
    return vals


def member(name):
    try:
        return settings()["aliases"][name.strip().casefold()]
    except (AttributeError,KeyError) as exc:
        raise ValueError(f"Unknown member: {name!r}") from exc


def display(name):
    return settings()["members"][member(name)]


def loopback(url):
    p=urlsplit(url)
    if (p.scheme not in ("http","https") or p.hostname not in {"127.0.0.1","::1","localhost"}
            or p.username is not None or p.password is not None or p.fragment or not p.port):
        raise ValueError("Expected a local HTTP endpoint with an explicit port")
    return url


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self,*args):
        raise ValueError("Local bridge redirects are disabled")


def open_local(req,timeout):
    loopback(req.full_url if isinstance(req,request.Request) else req)
    return request.build_opener(request.ProxyHandler({}),_NoRedirect()).open(req,timeout=timeout)


def dsh_token():
    if 'TRI_BRIDGE_TOKEN' in os.environ:
        return os.environ['TRI_BRIDGE_TOKEN']
    file = settings()['dsh_bridge_dir'] / 'bridge.config.json'
    if not file.exists():
        return ''
    try:
        data = json.loads(file.read_text(encoding='utf-8-sig'))
        if not isinstance(data, dict) or not isinstance(data.get('token'), str):
            raise ValueError("Expected a token string")
        return data['token']
    except (OSError, ValueError) as exc:
        raise ValueError(f"Check DSH settings in {file}. {exc}") from exc

def run_cli(main):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        return main()
    except (OSError, TypeError, ValueError, OverflowError) as exc:
        print(json.dumps({"status":"error", "error":str(exc), "hint":
            "Check the supplied path and JSON settings. Run scripts/install.ps1 -DryRun to see the installation paths."}, ensure_ascii=False))
        return 1
