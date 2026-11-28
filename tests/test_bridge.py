import concurrent.futures
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.request import Request
from uuid import uuid4

import isolation
from bridge import config, event_spool as spool, wire_reserve as reserve
from scripts import check_arch, check_sanitize

ROOT = Path(__file__).resolve().parents[1]

class BridgeTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.temp = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=isolation.home)))
        self.config = self.temp/"profile.json"
        self.config.write_text(json.dumps({"members":{"codex":"Desk","antigravity":"Board","dsh":"Harness"},
                                         "state_dir": str(self.temp/"configured")}),encoding="utf8")
        self.state = self.temp/"state"
        stack.enter_context(patch.dict(os.environ,TRI_BRIDGE_CONFIG=str(self.config),
            TRI_BRIDGE_STATE_DIR=str(self.state),TRI_BRIDGE_DSH_DIR=str(self.temp),TRI_BRIDGE_TOKEN=str(uuid4())))
        config.settings.cache_clear()
        stack.callback(config.settings.cache_clear)

    def cli(self, module, *args, expect=0, direct=False):
        entry = ["bridge/"+module+".py"] if direct else ["-m","bridge."+module]
        p = subprocess.run([sys.executable,"-B",*entry,*args],cwd=ROOT,capture_output=True,encoding="utf8",timeout=25)
        self.assertEqual(p.returncode,expect,p.stdout+p.stderr)
        return p.stdout

    def policy(self):
        result = spool.default_routing_policy()
        reserve.atomic_write_json(spool.routing_policy_file(),result)
        return result

    def test_config_aliases_precedence_wire_header(self):
        self.assertEqual(config.settings()["state_dir"],self.state)
        self.assertEqual(config.member("AGY"),"antigravity")
        self.assertEqual(config.member("desk"),"codex")
        self.assertEqual(spool.format_wire("Desk","Harness","d00d","[codex→DSH] [msg-aaff] text"),
                         "[Desk→Harness] [msg-d00d] text")
        dest = self.temp/"cli"
        self.cli("send_from_antigravity","--state-dir",str(dest),"codex-target","--auto")
        self.assertTrue((dest/"codex_target.txt").is_file())
        for url in ["https://example.invalid:443","http://user@127.0.0.1:55/test"]:
            with self.assertRaises(ValueError):
                config.loopback(url)

    def test_guard_negative_controls(self):
        self.assertTrue(check_arch.check_module(Path("config.py"),"def f():\n from . import event_spool"))
        self.assertTrue(check_arch.check_module(Path("config.py"),"from tempfile import NamedTemporaryFile as t"))
        self.assertTrue(check_arch.check_module(Path("event_spool.py"),"p=Path('events.jsonl')\np.write_text('x')"))
        self.assertFalse(check_arch.check_module(Path("event_spool.py"),"p=Path('events.jsonl')\np.read_text()"))
        self.assertTrue(check_arch.check_sidecar("app.api('/action', handler, 'POST');"))
        probe=self.temp/"probe"
        probe.mkdir()
        (probe/"fixture.txt").write_text("token='"+("z"*34)+"'",encoding="utf8")
        self.assertEqual(len(check_sanitize.scan(probe)),1)

    def test_direct_and_module_entrypoints(self):
        for entry in ["send_from_antigravity","send_to_antigravity","send_to_dsh"]:
            for direct in [False,True]:
                result=self.cli(entry,"--help",direct=direct)
                self.assertIn("check",result)
                self.assertIn("--explain",self.cli(entry,"check","--help",direct=direct))

    def test_parallel_reservation_and_collision(self):
        def book(i):
            return reserve.reserve(str(i),channel="test",entry="fixture")["wire_id"]
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            ids=list(pool.map(book,range(16)))
        self.assertEqual(len(set(ids)),16)
        with self.assertRaises(reserve.ReservationConflictError):
            reserve.reserve("another",entry="test",channel="fixture",requested_wire_id=ids[0])
        self.assertNotIn(".tmp",[p.suffix for p in self.state.iterdir()])

    def test_expiry_without_reclaiming_landed(self):
        with patch("bridge.wire_reserve.time.time",return_value=1000):
            a=reserve.reserve("one",entry="a",channel="b",requested_wire_id="aaaa")
            reserve.reserve("two",entry="a",channel="b",requested_wire_id="bbbb")
            reserve.update("bbbb",message_id="two",status="landed")
        self.assertEqual(a["expires_at_epoch"],1600)
        with patch("bridge.wire_reserve.time.time",return_value=1601):
            self.assertEqual(reserve.reserve("three",entry="a",channel="b",requested_wire_id="aaaa")["wire_id"],"aaaa")
            self.assertIsNotNone(reserve.verify_active("bbbb","two"))

    def test_fail_closed_without_transport(self):
        calls=[("send_to_dsh",[]),("send_to_antigravity",["--from","Harness"]),
               ("send_from_antigravity",["--to","Desk"])]
        for module,flags in calls:
            self.cli(module,"send",*flags,"--text","payload",expect=5)
        policy=self.policy()
        policy["inbound"]["Desk"]=policy["inbound"].pop("codex")
        policy["inbound"]["Desk"]["muted"]=True
        reserve.atomic_write_json(spool.routing_policy_file(),policy)
        self.cli("send_to_dsh","send","--text","hidden",expect=5)
        wire_events=[json.loads(p.read_bytes()) for p in spool.spool_dir().glob("*.json")]
        self.assertTrue(any(e["status"]=="muted" and e["body_preview"] is None for e in wire_events))
        policy=self.policy()
        policy["outbound"]["dsh"]["muted"]=True
        reserve.atomic_write_json(spool.routing_policy_file(),policy)
        self.cli("send_from_antigravity","send","--to","Harness","--text","hidden",expect=5)
        self.policy()
        for flag,val in [("--ttl","0"),("--visited","Desk,Harness"),("--attempt","4")]:
            self.cli("send_to_dsh","send","--text","loop",flag,val,expect=7)
        self.cli("send_to_dsh","send","--text","reject","--no-reserve",expect=6)
        self.cli("send_to_dsh","send","--text","reply","--reply-to","missing",expect=4)
        self.assertFalse((self.state/"events.jsonl").exists())

    def test_long_payloads_survive_wire_reuse(self):
        from bridge import send_to_antigravity as agy, send_from_antigravity as outgoing
        import hashlib
        for prepare in (lambda body:agy.prepare_body("codex",body,"abcd","work"),
                        lambda body:outgoing.prepare_wire("antigravity","codex",body,"abcd","work",10)):
            first="first "*1300
            second="second "*1300
            _, a = prepare(first)
            _, b = prepare(second)
            self.assertNotEqual(a["payload_path"],b["payload_path"])
            for body,meta in ((first,a),(second,b)):
                data=Path(meta["payload_path"]).read_bytes()
                self.assertEqual(data,(body.strip()+"\n").encode("utf8"))
                self.assertEqual(hashlib.sha256(data).hexdigest().upper(),meta["payload_sha256"])

    def test_corrupt_indexes_preserved_before_transport(self):
        from bridge import send_to_dsh as wrapper, send_from_antigravity as outgoing
        self.policy()
        for path, cli in ((wrapper.wrapper_state_file(),"send_to_dsh"),(outgoing.outbound_state_file(),"send_from_antigravity")):
            for bad in (b"[]",b"{",b'{"some-id":null}'):
                path.write_bytes(bad)
                args=["--to","dsh"] if cli=="send_from_antigravity" else []
                self.cli(cli,"send",*args,"--text","sample","--json",expect=4)
                self.assertEqual(path.read_bytes(),bad)
        p=spool.processed_ids_file()
        p.write_text(json.dumps({"by_receiver":{"codex":{"sample":None}}}))
        before=p.read_bytes()
        with self.assertRaises(spool.GuardRejectionError): spool.is_processed("dsh","other")
        with self.assertRaises(spool.GuardRejectionError): spool.mark_processed("codex","sample")
        self.assertEqual(p.read_bytes(),before)

        routes = spool.reply_routes_file()
        bad = b'{"by_wire":{"abcd":{"ambiguous":true,"candidates":[3]}}}'
        routes.write_bytes(bad)
        with self.assertRaisesRegex(LookupError, "Restore"):
            spool.route_index()
        self.assertEqual(routes.read_bytes(), bad)

    def test_reserved_number_requires_its_owner(self):
        reserve.reserve("original",channel="mock",entry="unit",requested_wire_id="abcd")
        for mid in (None,"unrelated"):
            with self.assertRaises(reserve.ReservationConflictError):
                reserve.update("abcd",message_id=mid,status="answered")
        self.assertEqual(reserve.verify_active("abcd")["message_id"],"original")

    def test_retired_dsh_endpoint_is_never_contacted(self):
        from bridge import send_to_dsh as wrapper, send_from_antigravity as outgoing
        from argparse import Namespace
        old="http://127.0.0.1:41234/team/call"
        (self.temp/"bridge.url").write_text("http://127.0.0.1:41235/team/call")
        rec={"message_id":"original","wire_id":"abcd","target":"dsh","sender":"codex","session_id":"fixture",
             "request_id":"local-request","url":old,"cursor":5}
        spool.save_delivery(wrapper.wrapper_state_file(),rec)
        args=Namespace(token="",message_id="original",msg_id=None,request_id=None,url=None,poll=False,wait=0)
        with patch.object(config,"open_local",side_effect=AssertionError("transport called")) as transport:
            with self.assertRaises(LookupError): wrapper.cmd_answer(args)
            with self.assertRaises(LookupError): outgoing.answer_dsh(rec,0,"",None,True)
            from bridge import dsh_client
            self.assertEqual(dsh_client.main(["--answer","local-request","--token","sample"]),4)
            transport.assert_not_called()
        self.cli("send_to_dsh","answer","--message-id","original","--json",expect=4)
        spool.save_delivery(outgoing.outbound_state_file(),rec)
        self.cli("send_from_antigravity","answer","--message-id","original","--json",expect=4)
        with self.assertRaisesRegex(LookupError,"unique"):
            spool.select_delivery({"a":rec,"b":{**rec,"message_id":"other"}},wire_id="abcd")
        self.assertEqual(spool.select_delivery({"a":rec},request_id="local-request"),rec)

    def test_relative_settings_use_selected_configuration_directory(self):
        conf=self.temp/"cfg"/"team.json"
        conf.parent.mkdir()
        conf.write_text(json.dumps({"state_dir":"state","dsh_bridge_dir":"dsh"}))
        env={k:v for k,v in os.environ.items() if k not in ("TRI_BRIDGE_STATE_DIR","TRI_BRIDGE_DSH_DIR")}
        env["PYTHONPATH"]=str(ROOT)
        for cwd in (self.temp,conf.parent):
            run=subprocess.run([sys.executable,"-B","-m","bridge.wire_reserve","--config",str(conf),"status","--json"],
                               env=env,cwd=cwd,capture_output=True,check=True)
            self.assertEqual(Path(json.loads(run.stdout)["reserve_file"]).parent,conf.parent/"state")

    def test_scoped_reply_conflict(self):
        for i in (1,2):
            spool.record_reply_route(wire_id="1234",message_id="m"+str(i),sender="dsh",receiver="codex",
                reply_addr="dsh:10/session-"+str(i),trace_id="batch")
        args=dict(target_member="dsh",caller_sender="codex",trace_id="batch")
        with self.assertRaises(LookupError):
            spool.lookup_reply_route(reply_to="msg-1234",**args)
        route,_=spool.lookup_reply_route(reply_to="m1",**args)
        self.assertEqual(route["target_id"],"session-1")

    def test_reservation_disabled_and_audience(self):
        policy=self.policy()
        policy["strict_wire_reserve"]=False
        reserve.atomic_write_json(spool.routing_policy_file(),policy)
        self.cli("send_to_dsh","send","--text","quiet",expect=6)
        self.policy()
        self.cli("send_to_dsh","send","--text","private","--audience","Desk",expect=5)

    def test_windows_installers_in_synthetic_home(self):
        for shell in ("powershell","pwsh"):
            if not shutil.which(shell):
                continue
            with self.subTest(shell=shell):
                home=self.temp/shell
                conf=home/"cfg"/"tri-bridge.json"
                state, dsh=home/"state",home/"dsh"
                env=dict(os.environ,USERPROFILE=str(home),HOME=str(home),TRI_BRIDGE_CONFIG=str(conf),
                    TRI_BRIDGE_STATE_DIR=str(state),TRI_BRIDGE_DSH_DIR=str(dsh))
                def run(*args):
                    cp=subprocess.run([shell,"-NoProfile","-ExecutionPolicy","Bypass","-File","scripts/install.ps1",*args],
                        env=env,cwd=ROOT,capture_output=True,timeout=25)
                    self.assertEqual(cp.returncode,0,cp.stderr.decode(errors="replace"))
                run("-DryRun")
                for path in (conf,state,dsh,home/".gemini"):
                    self.assertFalse(path.exists(),path)
                run("-InstallAntigravityPlugin","-CodexName","Desk")
                first=conf.read_bytes()
                run("-InstallAntigravityPlugin","-CodexName","Desk")
                self.assertEqual(first,conf.read_bytes())
                run("-CodexName","New desk")
                self.assertEqual(json.loads(conf.read_bytes())["members"]["codex"],"New desk")
                for path in [conf,state/"routing_policy.json",dsh/"dsh-tri-bridge"/"cordis.patch.yml"]:
                    self.assertFalse(path.read_bytes().startswith(bytes.fromhex("efbbbf")))
                panel=home/".gemini/config/plugins/tri-chat-panel"
                keep=panel/"other.txt"
                keep.write_text("owner data")
                run("-Uninstall")
                self.assertTrue(keep.exists())
                self.assertFalse((panel/"plugin.json").exists())
                self.assertTrue(conf.exists())
                run("-Uninstall")

    def test_plugin_and_cli_http(self):
        self.policy()
        proc=subprocess.Popen(["node","tests/dsh_fixture.mjs",str(self.temp)],cwd=ROOT,
                              stdout=subprocess.PIPE,stderr=subprocess.PIPE,encoding="utf8")
        self.addCleanup(proc.stderr.close)
        self.addCleanup(proc.stdout.close)
        def stop():
            proc.terminate()
            proc.wait(timeout=5)
        self.addCleanup(stop)
        url=proc.stdout.readline().strip()
        self.assertTrue(url.startswith("http://127.0.0.1:"),url)
        session="session-fixture"
        base=url.removesuffix("/call")
        auth={"x-tri-bridge-token":os.environ["TRI_BRIDGE_TOKEN"]}
        with self.assertRaises(Exception) as denied:
            config.open_local(Request(base+"/info"),timeout=3)
        self.assertEqual(denied.exception.code,401)
        focus={"windowId":"window","seq":1,"sessionId":session,"reason":"init","focused":True,"isSubagent":False}
        req=Request(base+"/ui-focus",data=json.dumps(focus).encode(),headers={**auth,"Content-Type":"application/json"},method="POST")
        with config.open_local(req,timeout=3) as reply:
            self.assertTrue(json.load(reply)["ok"])
        self.cli("send_to_dsh","check","--url",url,"--explain","--json")
        def send(text,*extra,expect=0):
            return json.loads(self.cli("send_to_dsh","send","--url",url,"--text",text,"--json",*extra,expect=expect))
        self.assertEqual(send("one","--target-addr","dsh:1/session-missing",expect=4)["status"],"unresolved")
        accepted=send("one","--target-addr","dsh:1/"+session,"--message-id","first")
        self.assertEqual(accepted["session_id"],session)
        self.assertIsNone(accepted.get("request_echo_seen"))
        send("one","--message-id","first",expect=7)
        for mid,echo in [("first",True),("second",False)]:
            if mid=="second":
                send("no echo","--message-id",mid)
            answer=json.loads(self.cli("send_to_dsh","answer","--message-id",mid,"--url",url,"--json"))
            self.assertTrue(answer["request_echo_seen"])
            self.assertIs(answer["msg_id_echoed"],echo)
        outgoing=json.loads(self.cli("send_from_antigravity","send","--to","Harness","--text","another","--dsh-url",url,"--json"))
        self.assertEqual(outgoing["session_id"],session)
