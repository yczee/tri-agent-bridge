"""Exercise the public management CLI and Windows launchers with an isolated profile."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ManagementTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="bridge setup ")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve() / "首次安装 用户's"
        self.repo = self.base / "下载 工具"
        self.repo.mkdir(parents=True)
        for name in ("bridge", "scripts", "plugins", "config", "sidecar"):
            shutil.copytree(ROOT / name, self.repo / name, ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("setup.cmd", "manage.cmd"):
            shutil.copy2(ROOT / name, self.repo / name)
        self.profile = self.base / "个人文件"
        self.cfg = self.profile / "配置" / "bridge.json"
        self.state = self.base / "消息 状态"
        self.dsh = self.base / "DSH 用户"
        self.prompt_dir = self.cfg.parent / "prompts"
        self.env = {k:v for k,v in os.environ.items() if not k.startswith(("TRI_", "ANTIGRAVITY_", "CODEX_", "DSH_", "PYTHON"))}
        self.env.update(USERPROFILE=str(self.profile), HOME=str(self.profile), LOCALAPPDATA=str(self.profile / "Local"),
                        APPDATA=str(self.profile / "Roaming"), TRI_BRIDGE_CONFIG=str(self.cfg), PYTHONUTF8="1",
                        TRI_BRIDGE_STATE_DIR=str(self.state), TRI_BRIDGE_DSH_DIR=str(self.dsh),
                        CODEX_HOME=str(self.profile / ".codex"), ANTIGRAVITY_APP_DATA_DIR=str(self.profile / ".gemini/antigravity"),
                        ANTIGRAVITY_AGENTAPI_EXE=str(self.profile / "missing.exe"))

    def run_cmd(self, args, *, code=0, env=None, stdin=None):
        result = subprocess.run(args, cwd=self.base, env=self.env if env is None else env, input=stdin,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90,
                                encoding="utf-8", errors="replace")
        self.assertEqual(result.returncode, code, result.stdout)
        return result.stdout

    def cli(self, *args, code=0):
        return json.loads(self.run_cmd([sys.executable, "-B", self.repo / "bridge/cli_manage.py", *args, "--json"], code=code))

    def policy_fixture(self):
        self.cfg.parent.mkdir(parents=True)
        self.cfg.write_text(json.dumps({"members":{"codex":"Code Desk"}}), encoding="utf8")
        self.state.mkdir()
        self.policy = self.state / "routing_policy.json"
        rows = {k:{"muted":False, "other":42} for k in ("antigravity","Code Desk","dsh")}
        self.policy.write_text(json.dumps({"version":1,"strict_wire_reserve":True,"custom":[1,2],
                                           "inbound":rows,"outbound":rows}), encoding="utf8")

    def test_policy_updates_and_doctor_are_isolated(self):
        self.policy_fixture()
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.cli, "mute","--member","Code Desk","--direction","inbound")
            second = pool.submit(self.cli, "mute","--member","dsh","--direction","outbound")
            first.result()
            second.result()
        raw = json.loads(self.policy.read_bytes())
        self.assertEqual(raw["custom"], [1,2])
        self.assertEqual(raw["inbound"]["Code Desk"], {"muted":True,"other":42})
        self.assertTrue(raw["outbound"]["dsh"]["muted"])
        self.assertFalse(self.cli("unmute","--member","codex")["members"]["codex"]["inbound"])
        for key in ("codex","dsh","agy"):
            self.cli("mute","--member",key)
        old = {"active":{"dead":{"status":"reserved","expires_at_epoch":1}}, "history":[]}
        reservation = self.state / "wire_reserve.json"
        reservation.write_text(json.dumps(old), encoding="utf8")
        before = {p:p.read_bytes() for p in self.state.iterdir()}
        detail = self.cli("doctor")
        self.assertTrue(detail["ok"])
        self.assertEqual(detail["active_reservations"],0)
        self.assertEqual({m["status"] for m in detail["members"].values()},{"muted"})
        self.assertEqual(before, {p:p.read_bytes() for p in self.state.iterdir()})
        self.policy.write_text("{invalid", encoding="utf8")
        self.assertFalse(self.cli("mute","--member","dsh",code=5)["ok"])
        self.assertEqual(self.policy.read_text(), "{invalid")
        diag = self.cli("doctor",code=5)
        self.assertTrue(diag["policy_error"])
        self.assertIsNone(diag["members"]["dsh"]["inbound"])

    def test_generated_command_parses_exact_paths_in_both_shells(self):
        self.policy_fixture()
        folder=self.base/"team O'Brien’s ‘files’"
        result=self.cli("prompts","--out-dir",self.prompt_dir,"--repo-dir",folder)
        self.assertEqual(len(result["files"]),3)
        prompt=(self.prompt_dir/"codex.md").read_text(encoding="utf8")
        cmd=next(line for line in prompt.splitlines() if line.startswith("& "))
        parser = """$e=$null;$t=$null
$ast=[System.Management.Automation.Language.Parser]::ParseInput($env:TEST_PROMPT,[ref]$t,[ref]$e)
if($e.Count -ne 0){exit 1}
$argsFound=$ast.EndBlock.Statements[0].PipelineElements[0].CommandElements
if ($argsFound.Count -ne 6 -or $argsFound[2].Value -cne $env:TEST_EXPECTED){exit 2}
"""
        for host in ("powershell","pwsh"):
            if not shutil.which(host):
                if os.environ.get("TRI_REQUIRE_BOTH_PS")=="1": self.fail("Missing "+host)
                continue
            self.run_cmd([host,"-NoProfile","-Command",parser],env={**self.env,"TEST_PROMPT":cmd,
                         "TEST_EXPECTED":str(folder/"bridge/cli_manage.py")})

    def test_prompts_module_and_existing_agent_file(self):
        self.policy_fixture()
        self.prompt_dir.mkdir()
        rules = self.prompt_dir / "AGENTS.md"
        rules.write_bytes(b"keep these instructions")
        output = self.run_cmd([sys.executable,"-B","-m","bridge.cli_manage","prompts","--out-dir",self.prompt_dir,
                               "--repo-dir",self.repo,"--python-exe",sys.executable,"--json"],
                              env={**self.env, "PYTHONPATH":str(self.repo)})
        files = [Path(p) for p in json.loads(output)["files"]]
        self.assertEqual({p.name for p in files},{"antigravity.md","codex.md","dsh.md"})
        for p in files:
            self.assertFalse(p.read_bytes().startswith(b"\xef\xbb\xbf"))
            contents = p.read_text(encoding="utf8")
            self.assertIn(str(self.repo).replace("'","''"),contents)
            self.assertIn(sys.executable,contents)
            self.assertIn("Code Desk",contents)
            self.assertIn("--reply-to",contents)
        self.assertEqual(rules.read_bytes(),b"keep these instructions")
        self.cli("prompts","--out-dir",self.prompt_dir)
        self.assertEqual(len(list(self.prompt_dir.iterdir())),4)

    @unittest.skipUnless(os.name == "nt", "Windows setup")
    def test_double_click_and_noninteractive_management(self):
        def cmd(name, *args, **kwargs):
            return self.run_cmd([os.environ["ComSpec"],"/d","/c","call",self.repo / (name+".cmd"),*args], **kwargs)

        opts = ("-NonInteractive","-AutoMuteMissing","-NoInstallAntigravityPlugin",
                "-StateDir",str(self.state),"-DshBridgeDir",str(self.dsh),"-CodexName","代码助手")
        cmd("setup", *opts, "-DryRun")
        self.assertFalse(self.cfg.exists())
        cmd("setup", *opts, "-SkipDoctor")
        self.assertTrue(self.prompt_dir.is_dir())
        self.assertTrue(self.cli("policy")["members"]["dsh"]["inbound"])
        cmd("manage","-Action","unmute","-Member","dsh","-Direction","inbound")
        current = self.cli("policy")["members"]["dsh"]
        self.assertFalse(current["inbound"])
        self.assertTrue(current["outbound"])
        for key in ("agy","代码助手","dsh"):
            cmd("manage","-Action","mute","-Member",key)
        self.assertIn("活跃消息号",cmd("manage","-Action","doctor"))
        self.assertIn(str(self.prompt_dir),cmd("manage","-Action","prompts","-NoOpen"))
        self.assertIn("仅剩最后一步", cmd("setup", *opts))
        self.assertFalse((self.profile/".gemini/config/plugins/tri-chat-panel/plugin.json").exists())
        self.assertIn("http://127.0.0.1:", cmd("manage","-Action","demo","-NoOpen",stdin="\n"))
        self.assertIn("仅剩最后一步", cmd("manage","-Action","setup","-NonInteractive"))
        # Exercise the shortcut dispatch without reading the actual Windows clipboard.
        receiver = self.repo / "bridge/send_from_antigravity.py"
        receiver.write_text("import sys\nprint(' '.join(sys.argv[1:]))\nsys.exit(4)\n", encoding="utf8")
        self.assertIn("codex-target --from-clipboard",cmd("manage","-Action","switch-codex",code=4))
        cmd("setup","-NonInteractive","-Uninstall")
        self.assertTrue(self.cfg.exists())

    @unittest.skipUnless(os.name == "nt", "Windows wizard")
    def test_enter_defaults_and_powershell_hosts(self):
        script = self.repo / "scripts/setup.ps1"
        for shell in ["powershell","pwsh"]:
            if not shutil.which(shell):
                if os.environ.get("TRI_REQUIRE_BOTH_PS") == "1":
                    self.fail(f"Required PowerShell host is missing: {shell}")
                continue
            with self.subTest(shell=shell):
                args = [shell,"-NoProfile","-ExecutionPolicy","Bypass","-File",script,"-SkipDoctor"]
                self.run_cmd(args, stdin="\n"*14)
                self.assertTrue(self.cli("policy")["members"]["dsh"]["outbound"])
                self.assertTrue((self.prompt_dir/"antigravity.md").is_file())
