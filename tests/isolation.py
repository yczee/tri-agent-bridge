"""Sandbox desktop paths before importing bridge modules during discovery."""
import atexit
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

root = Path(__file__).resolve().parent
_temp = tempfile.TemporaryDirectory(prefix="isolated-", dir=root)
home = Path(_temp.name)
conf = home/"tri-bridge.json"
conf.write_text(json.dumps({"members":{"antigravity":"Antigravity","codex":"Codex","dsh":"DSH"}}),encoding="utf8")
_env = patch.dict(os.environ,{
    "USERPROFILE":str(home), "HOME":str(home), "LOCALAPPDATA":str(home/"local"),
    "TRI_BRIDGE_CONFIG":str(conf),"TRI_BRIDGE_STATE_DIR":str(home/"state"),
    "TRI_BRIDGE_DSH_DIR":str(home/"dsh"),"CODEX_HOME":str(home/"codex"),
    "ANTIGRAVITY_APP_DATA_DIR":str(home/"agy"),"ANTIGRAVITY_AGENTAPI_EXE":str(home/"nonexistent.exe"),
    "ANTIGRAVITY_LS_ADDRESS":"","ANTIGRAVITY_CSRF_TOKEN":"","TRI_BRIDGE_TOKEN":"",
    "CODEX_THREAD_ID":"","DSH_SESSION_ID":"","ANTIGRAVITY_CONVERSATION_ID":"",
    "TRI_BRIDGE_FROM_ADDR":"","PYTHONDONTWRITEBYTECODE":"1",
})
_env.start()
atexit.register(_temp.cleanup)
atexit.register(_env.stop)
