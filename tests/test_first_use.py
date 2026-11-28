"""Exercise a downloaded tree, from an unrelated working directory, in disposable desktop profiles."""
import json
import os
from pathlib import Path
import shutil
from queue import Empty, Queue
from threading import Thread
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import isolation
from bridge import config, event_spool, send_from_antigravity
from scripts import check_sanitize

ROOT = Path(__file__).resolve().parents[1]

@unittest.skipUnless(os.name == "nt" or os.environ.get("TRI_REQUIRE_BOTH_PS") == "1", "Windows installer and shortcut")
class FirstUseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="bridge UX ")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve() / "测试 用户"
        self.repo = self.base / "下载 工具"
        self.cwd = self.base / "other directory"
        self.cwd.mkdir(parents=True)
        self.repo.mkdir()
        for name in ("bridge","config","plugins","scripts","sidecar"):
            shutil.copytree(ROOT/name,self.repo/name,ignore=shutil.ignore_patterns("__pycache__"))
        self.home = self.base/"新用户"
        self.env = {k:v for k,v in os.environ.items() if not k.startswith(("TRI_","CODEX_","ANTIGRAVITY_","DSH_","PYTHON"))}
        self.env.update(USERPROFILE=str(self.home),HOME=str(self.home),LOCALAPPDATA=str(self.home/"Local"),
                        APPDATA=str(self.home/"Roaming"),PYTHONUTF8="1",PYTHONDONTWRITEBYTECODE="1")
        self.state=self.base/"状态 data"
        self.dsh=self.base/"DSH's 插件"

    def execute(self,args,code=0,env=None):
        proc=subprocess.run(args,env=self.env if env is None else env,cwd=self.cwd,stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT,timeout=35)
        out=proc.stdout.decode("utf8",errors="replace")
        self.assertNotIn("Traceback (most recent call last)",out)
        self.assertEqual(proc.returncode,code,out)
        return out

    def cli(self,module,*args,code=0,package=False):
        entry=["-m","bridge."+module] if package else [self.repo/"bridge"/(module+".py")]
        return self.execute([sys.executable,"-B",*entry,*args],code=code)

    def install(self,shell,*args,code=0):
        return self.execute([shell,"-NoProfile","-ExecutionPolicy","Bypass","-File",self.repo/"scripts/install.ps1",*args],code)

    def test_install_outside_repo_and_staged_clients(self):
        for shell in ("powershell","pwsh"):
            if not shutil.which(shell):
                if os.environ.get("TRI_REQUIRE_BOTH_PS") == "1":
                    self.fail(f"Required PowerShell host is missing: {shell}")
                continue
            with self.subTest(shell=shell):
                home=self.home/shell
                self.env.update(USERPROFILE=str(home),HOME=str(home))
                state=self.state/shell
                dsh=self.dsh/shell
                flags=("-StateDir",state,"-DshBridgeDir",dsh,"-AntigravityName","天空","-CodexName","代码助手",
                       "-DshName","深海","-InstallAntigravityPlugin")
                self.install(shell,"-DryRun",*flags)
                self.assertFalse(state.exists())
                self.install(shell,*flags)
                cfg=home/".tri-agent-bridge/tri-bridge.json"
                data=json.loads(cfg.read_bytes())
                self.assertEqual(data["members"]["codex"],"代码助手")
                data["dsh"]["route_path"]="/team/local";data["dsh"]["wait_ms"]=12500
                cfg.write_text(json.dumps(data,ensure_ascii=False),encoding="utf8")
                old_settings=json.loads((dsh/"bridge.config.json").read_bytes())
                self.install(shell,*flags)
                current=json.loads((dsh/"bridge.config.json").read_bytes())
                self.assertEqual(current["token"],old_settings["token"]);self.assertEqual(current["waitMs"],12500)
                panel=home/".gemini/config/plugins/tri-chat-panel/sidecars/board/sidecar.json"
                manifest=json.loads(panel.read_bytes())
                english = json.loads((dsh/"dsh-tri-bridge/locale/en.json").read_bytes())
                self.assertIn("DSH, Antigravity, and Codex Desktop Tri-Agent Bridge",json.dumps(english))
                self.assertIn("DSH、Antigravity、Codex Desktop三代理桥", [v["title"] for v in manifest["ui_config"]["views"]])
                self.assertEqual(manifest["args"],[str(self.repo/"sidecar/main.mjs"),"--host-config",str(cfg)])
                node=shutil.which("node")
                preview=json.loads(self.execute([node,*manifest["args"],"--once"]))
                self.assertEqual(Path(preview["state_dir"]),state)
                self.assertTrue(json.loads(self.execute([node,*manifest["args"],"--once"],env={
                    **self.env,"TRI_BRIDGE_STATE_DIR":str(self.base/"override")}))["state_dir"].endswith("override"))
                host=subprocess.Popen([node,ROOT/"tests/dsh_fixture.mjs",dsh,dsh/"dsh-tri-bridge"],env=self.env,cwd=self.cwd,
                                      stdout=subprocess.PIPE,stderr=subprocess.PIPE,encoding="utf8")
                try:
                    ready = Queue()
                    Thread(target=lambda: ready.put(host.stdout.readline().strip()), daemon=True).start()
                    try:
                        url = ready.get(timeout=10)
                    except Empty:
                        self.fail("The staged DSH plugin did not publish a URL within 10 seconds")
                    self.assertTrue(url.endswith("/team/local/call"), f"Unexpected host startup result: {url!r}")
                    self.assertEqual((dsh/"bridge.url").read_text().strip(),url)
                    for module,args in [("send_to_dsh",[]),("send_from_antigravity",["--to","深海"])]:
                        sent=json.loads(self.cli(module,"send",*args,"--text","hello","--json"))
                        self.assertEqual(sent["session_id"],"session-fixture")
                        reply=json.loads(self.cli(module,"answer","--message-id",sent["message_id"],"--json"))
                        self.assertTrue(reply["request_echo_seen"]);self.assertTrue(reply["msg_id_echoed"])
                finally:
                    host.terminate();host.wait(timeout=5);host.stdout.close();host.stderr.close()
                # A locally changed manifest must block the entire reinstall, including config updates.
                old_panel = panel.read_bytes()
                original_config = cfg.read_bytes()
                panel.write_bytes(old_panel + b" ")
                self.install(shell, "-CodexName", "Other", "-InstallAntigravityPlugin", code=1)
                self.assertEqual(cfg.read_bytes(), original_config)
                panel.write_bytes(old_panel)
                self.install(shell,"-Uninstall");self.install(shell,"-Uninstall")
                self.assertFalse(panel.exists());self.assertTrue((state/"routing_policy.json").exists())

    def test_plugin_transaction_recovers_and_preserves_local_edits(self):
        shell="powershell"
        flags=("-StateDir",self.state,"-DshBridgeDir",self.dsh,"-InstallAntigravityPlugin")
        installer=self.repo/"scripts/install.ps1"
        target=self.dsh/"dsh-tri-bridge/index.js"
        target.parent.mkdir(parents=True)
        target.write_text("local first install",encoding="utf8")
        self.install(shell,*flags,code=1)
        self.assertEqual(target.read_text(),"local first install")
        identical = (self.repo/"plugins/dsh-bridge/index.js").read_bytes()
        target.write_bytes(identical)
        self.install(shell,*flags,code=1)
        self.assertEqual(target.read_bytes(), identical)
        target.unlink()
        self.install(shell,*flags)
        original=installer.read_bytes()
        needle=b"SaveText $targets[$item.key] $item.content"
        self.assertEqual(original.count(needle),1)
        src=self.repo/"plugins/dsh-bridge/index.js"
        src.write_bytes(src.read_bytes()+b"\n// fixture upgrade\n")
        staged=src.read_bytes()
        installer.write_bytes(original.replace(needle,needle+b"\n        throw 'interrupted fixture'"))
        self.install(shell,*flags,code=1)
        journal=self.home/".tri-agent-bridge/plugin-upgrade.json"
        self.assertTrue(journal.exists())
        self.assertEqual(target.read_bytes(),staged)
        installer.write_bytes(original)
        target.write_bytes(b"locally edited during recovery")
        self.install(shell,*flags,code=1)
        self.assertEqual(target.read_bytes(),b"locally edited during recovery")
        self.assertTrue(journal.exists())
        target.write_bytes(staged)
        self.install(shell,*flags)
        self.assertFalse(journal.exists())
        self.install(shell,*flags)

    def test_outside_directory_entrypoints_and_cold_start(self):
        for module in ("send_from_antigravity","send_to_antigravity","send_to_dsh"):
            self.assertIn("check",self.cli(module,"--help"))
            with patch.dict(self.env,PYTHONPATH=str(self.repo)):
                self.assertIn("check",self.cli(module,"--help",package=True))
            diag=json.loads(self.cli(module,"check",code=5))
            self.assertIn("scripts/install.ps1",diag["error"])
        self.assertIn("active",self.cli("wire_reserve","status","--json"))
        self.env["TRI_BRIDGE_CONFIG"]=str(self.base/"missing.json")
        for module in ("send_from_antigravity","send_to_antigravity","send_to_dsh"):
            self.assertIn("TRI_BRIDGE_CONFIG",self.cli(module,"check",code=1))
        del self.env["TRI_BRIDGE_CONFIG"]
        self.install("powershell","-StateDir",self.state,"-DshBridgeDir",self.dsh)
        for module,args in [("send_to_antigravity",["target","--show","--explain"]),
                            ("send_to_dsh",["send","--text","test"])]:
            self.assertIn("hint",json.loads(self.cli(module,*args,code=4)))

    def test_shortcut_selects_system_python_and_keeps_child_exit(self):
        # An entrypoint recorder in the disposable checkout avoids reading the user's actual clipboard.
        entry=self.repo/"bridge/send_from_antigravity.py"
        entry.write_text("import json,sys\nprint(json.dumps([sys.executable,*sys.argv[1:]]))\nsys.exit(4)\n")
        command=[os.environ["ComSpec"],"/d","/c","call",str(self.repo/"scripts/switch-codex-window.cmd")]
        python=Path(sys.executable)
        app_python=self.home/"Local/Programs/Python/Python311"
        app_python.mkdir(parents=True)
        for file in [python,*python.parent.glob("python*.dll")]:
            shutil.copy2(file,app_python/file.name)
        version=str(sys.version_info.major)+str(sys.version_info.minor)
        (app_python/("python"+version+"._pth")).write_text(str(python.parent/"Lib")+"\n"+str(python.parent/"DLLs")+"\n",encoding="utf8")
        venv=self.base/".venv"
        (venv/"Scripts").mkdir(parents=True)
        (venv/"pyvenv.cfg").write_text("home = "+str(python.parent))
        shutil.copy2(python,venv/"Scripts/python.exe")
        launcher=shutil.which("py.exe")
        paths=[("PATH",[python.parent],python),("per-user",[venv/"Scripts"],app_python/"python.exe")]
        if launcher:paths.insert(0,("py -3",[Path(launcher).parent],None))
        for mode,dirs,expected in paths:
            with self.subTest(mode=mode):
                result=self.execute(command,code=4,env={**self.env,"PATH":os.pathsep.join(map(str,dirs))})
                # The PowerShell host may write localized output. The recorder's JSON is ASCII.
                exe,*flags=json.loads(result.strip().splitlines()[-1])
                self.assertEqual(flags,["codex-target","--from-clipboard"])
                if expected:self.assertEqual(Path(exe),expected)
        self.assertIn("Python 3.10",self.execute(command,code=1,env={**self.env,"PATH":str(venv/"Scripts"),"LOCALAPPDATA":str(self.base/"empty")}))

    def test_muted_optional_client_and_external_scan(self):
        with patch.dict(os.environ,TRI_BRIDGE_STATE_DIR=str(self.state)):
            config.settings.cache_clear()
            self.addCleanup(config.settings.cache_clear)
            policy=event_spool.default_routing_policy()
            for direction in ("inbound","outbound"):policy[direction]["dsh"]["muted"]=True
            self.state.mkdir();(self.state/"routing_policy.json").write_text(json.dumps(policy))
            from types import SimpleNamespace
            with patch.object(send_from_antigravity,"dsh_check",side_effect=AssertionError("muted DSH probed")), \
                 patch.object(send_from_antigravity,"codex_check",return_value={"ok":True}), \
                 patch.object(send_from_antigravity,"emit") as output:
                self.assertEqual(send_from_antigravity.cmd_check(SimpleNamespace(dsh_url=None,token=None,codex=None,thread=None,explain=False)),0)
                self.assertTrue(output.call_args.args[0]["dsh"]["skipped"])
        self.env["TRI_BRIDGE_STATE_DIR"]=str(self.state)
        self.assertTrue(json.loads(self.cli("send_to_dsh","check"))["skipped"])
        self.cli("send_to_dsh","send","--text","test",code=5)
        rules=self.base/"outside.txt";rules.write_text("fixture-"+ "scanner-term")
        scan=self.repo/"scripts/check_sanitize.py"
        with scan.open("a",encoding="utf8") as f:f.write("\n# fixture-scanner-term\n")
        self.assertTrue(any(path.name=="check_sanitize.py" for path,_,_ in check_sanitize.scan(self.repo,extra_rules_file=rules)))

    def test_documented_options_and_local_links(self):
        import re
        guide = (ROOT / "docs/SETUP_GUIDE.md").read_text(encoding="utf8")
        sections = re.findall(
            r"^### `bridge/((?:send_\w+|cli_manage))\.py`[^\n]*\n(.*?)(?=^#{2,3} |\Z)",
            guide,
            flags=re.M | re.S,
        )
        self.assertEqual({m for m, _ in sections}, {"send_from_antigravity","send_to_antigravity","send_to_dsh","cli_manage"})
        for module, section in sections:
            expected = dict(re.findall(r"^- `([a-z-]+)`：([^\n]+)", section, re.M))
            help_text = self.cli(module, "--help")
            self.assertEqual(set(expected), set(re.search(r"\{([a-z,-]+)\}", help_text).group(1).split(",")))
            for subcommand, options in expected.items():
                with self.subTest(module=module, subcommand=subcommand):
                    actual = set(re.findall(r"--[a-z][a-z-]*", self.cli(module, subcommand, "--help")))
                    self.assertEqual(actual - {"--help"}, set(re.findall(r"--[a-z][a-z-]*", options)))
        for doc in [ROOT/"README.md", ROOT/"README.en.md", *(ROOT/"docs").glob("*.md")]:
            for reference in re.findall(r"\[[^\]]+\]\(([^()\s]+)\)", doc.read_text(encoding="utf8")):
                if "://" in reference:
                    continue
                name, _, anchor = reference.partition("#")
                target = (doc.parent / name) if name else doc
                self.assertTrue(target.is_file(), f"{doc.name}: {reference}")
                if anchor:
                    self.assertIn('id="' + anchor + '"', target.read_text(encoding="utf8"), reference)
