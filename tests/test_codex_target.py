import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

root = Path(__file__).resolve().parents[1]
import isolation
from bridge import config, event_spool as spool, codex_target as target, send_from_antigravity as bridge


class RoutingTests(unittest.TestCase):
    def setUp(self):
        config.settings.cache_clear()
        self.addCleanup(config.settings.cache_clear)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.base = Path(self.stack.enter_context(TemporaryDirectory(dir=root/"tests")))
        self.stack.enter_context(patch.dict(os.environ, TRI_BRIDGE_STATE_DIR=str(self.base)))
        self.stack.enter_context(patch.dict(os.environ,CODEX_HOME=str(self.base)))
        (self.base/"routing_policy.json").write_text(json.dumps(spool.default_routing_policy()))
        (self.base/"sessions").mkdir()
        self.now = int(time.time()*1000)
        self.state = sqlite3.connect(self.base/"state_5.sqlite")
        self.hist = sqlite3.connect(self.base/"thread_history_1.sqlite")
        self.stack.callback(self.hist.close)
        self.stack.callback(self.state.close)
        self.state.execute("create table threads(id,rollout_path,cwd,updated_at_ms,updated_at,source,originator,archived,agent_path,agent_role,agent_nickname,thread_source)")
        self.hist.execute("create table thread_items(thread_id, created_at_ms, item_type, item_json)")
        self.hist.execute("create table thread_history_projection_state(thread_id,next_rollout_byte_offset)")
        self.a, self.b = self.thread(), self.thread()
        self.output = []
        self.stack.enter_context(patch.object(bridge, "emit", side_effect=lambda value, _: self.output.append(value)))

    def thread(self, archived=0, source="vscode", origin="Codex Desktop", age=0):
        tid = str(uuid4())
        path = self.base/"sessions"/f"rollout-2026-11-26-{tid}.jsonl"
        path.write_text(json.dumps({"payload":{"id":tid,"originator":origin}})+"\n")
        self.state.execute("insert into threads values(?,?,?,?,?,?,?,?,?,?,?,?)",
                           (tid,str(path),"test",self.now-age,0,source,origin,archived,None,None,None,"user"))
        self.state.commit()
        return tid

    def message(self, tid, delta=0, client="v4", text="hello", tail=False):
        cid = str(uuid4()) if client=="v4" else client
        d = {"type":"userMessage","content":[{"type":"text","text":text}], "clientId":cid}
        if tail:
            stamp = datetime.fromtimestamp((self.now+delta)/1000, timezone.utc).isoformat()
            item = {"type":"UserMessage", "client_id":cid, "content":d["content"]}
            with next((self.base/"sessions").glob(f"*{tid}.jsonl")).open("a",encoding="utf-8") as f:
                f.write(json.dumps({"timestamp":stamp,"type":"event_msg","payload":{"type":"item_completed","item":item}})+"\n")
        else:
            self.hist.execute("insert into thread_items values(?,?,?,?)",(tid,self.now+delta,"userMessage",json.dumps(d)))
            self.hist.commit()

    def run_cli(self, argv):
        with patch.object(sys,"argv",["bridge",*argv]):
            return bridge.main()

    def send(self, trace="case", **options):
        args = ["send","--from","antigravity","--to","codex","--text","test","--trace-id",trace,
                "--from-addr","agy:58588/00000000-0000-4000-8000-000000000001","--explain"]
        for k,v in options.items(): args.extend(["--"+k.replace("_","-"),v])
        return self.run_cli(args)

    def test_evidence(self):
        self.message(self.a,-5000,text="[antigravity→codex] [msg-beef] 真人粘贴")
        self.message(self.b,-1000,client="00000000-0000-7000-8000-000000000002")
        queued = str(uuid4())
        bridge.audit_file().write_text(json.dumps({"queued":f"Queued message {queued} for thread {self.b}."}))
        self.message(self.b,-900,client=queued)
        self.message(self.b,-800,text="<environment_context></environment_context>")
        self.message(self.b,-700,text="# AGENTS.md instructions for E:\n<INSTRUCTIONS>...</INSTRUCTIONS>")
        for tid in (self.thread(archived=1),self.thread(source="subagent"),self.thread(origin="cli")):
            self.message(tid)
        self.assertEqual(bridge.codex_decision(None)[0]["thread_id"],self.a)
        self.message(self.b,-100,tail=True)
        self.assertEqual(bridge.codex_decision(None)[0]["thread_id"],self.b)

    def test_unknown_ties_expiry(self):
        self.message(self.a,-20000000)
        with self.assertRaisesRegex(target.Unresolved,"expired"):bridge.codex_decision(None)
        self.message(self.a,-1000)
        self.message(self.b,-1000)
        with self.assertRaisesRegex(target.Unresolved,"ambiguous"):bridge.codex_decision(None)
        self.message(self.b,-100,client=None)
        self.message(self.a,-500)
        with self.assertRaisesRegex(target.Unresolved,"unknown"):bridge.codex_decision(None)

    def test_unprojected_legacy_message(self):
        self.message(self.a,-900)
        raw={"timestamp":datetime.now(timezone.utc).isoformat(),"type":"response_item",
             "payload":{"type":"message","role":"user","content":[{"type":"input_text","text":"hello"}]}}
        with next((self.base/"sessions").glob(f"*{self.b}.jsonl")).open("a",encoding="utf-8") as f:
            f.write(json.dumps(raw)+"\n")
        with self.assertRaisesRegex(target.Unresolved,"unknown"):bridge.codex_decision(None)
        self.message(self.b,0,tail=True)
        self.assertEqual(bridge.codex_decision(None)[0]["thread_id"],self.b)

    def test_pin_commands(self):
        pin=bridge.codex_target_file()
        pin.write_text(self.a,encoding="utf-8-sig")
        self.assertEqual(bridge.codex_decision(None)[0]["thread_id"],self.a)
        self.assertEqual(self.run_cli(["codex-target","--set",self.b]),0)
        for tid in (str(uuid4()),self.thread(archived=1),self.thread(source="subagent")):
            self.assertEqual(self.run_cli(["codex-target","--set",tid]),4)
            self.assertEqual(target.mode(pin),self.b)
        self.assertEqual(self.run_cli(["codex-target","--auto"]),0)
        self.assertEqual(self.run_cli(["codex-target","--show"]),0)
        self.assertEqual(self.output[-1]["mode"],"auto")

    def test_clipboard_target_and_two_client_delivery(self):
        policy = spool.default_routing_policy()
        for direction in ("inbound", "outbound"):
            policy[direction]["dsh"]["muted"] = True
        (self.base / "routing_policy.json").write_text(json.dumps(policy), encoding="utf8")
        with patch.object(target, "clipboard_text", return_value="codex://threads/" + self.b):
            self.assertEqual(self.run_cli(["codex-target", "--from-clipboard"]), 0)
        self.assertEqual(target.mode(bridge.codex_target_file()), self.b)
        with patch.object(target, "clipboard_text", return_value="unrelated clipboard text"):
            self.assertEqual(self.run_cli(["codex-target", "--from-clipboard"]), 4)
        self.assertEqual(target.mode(bridge.codex_target_file()), self.b)
        with patch.object(bridge, "find_codex", return_value=Path("codex.exe")), patch.object(
                bridge.subprocess, "run", return_value=argparse.Namespace(returncode=0, stdout="queued", stderr="")) as queue, patch.object(
                bridge, "codex_msg_landed", return_value=True):
            self.assertEqual(self.send("two-client"), 0)
        command = queue.call_args.args[0]
        self.assertEqual(command[command.index("--thread") + 1], self.b)
        self.assertEqual(self.run_cli(["codex-target", "--auto"]), 0)
        self.assertEqual(target.mode(bridge.codex_target_file()), "auto")

    def test_reject_before_reserve(self):
        for pin in ("auto",str(uuid4())):
            target.set_mode(bridge.codex_target_file(),pin)
            with patch.object(bridge.wire_reserve,"reserve",side_effect=AssertionError):
                self.assertEqual(self.send(),4)
            result=self.output[-1]
            self.assertIn("decision",result["explain"])
            event=json.loads((spool.spool_dir()/(result["event_id"]+".json")).read_bytes())
            self.assertEqual((event["status"],event["wire_id"]),("rejected",None))
        self.assertFalse(spool.reply_routes_file().exists())

    def test_explicit_pin_remains_valid_after_idle_period(self):
        tid = self.thread(age=20000000)
        self.assertEqual(target.pinned(self.base,tid,180)["thread_id"],tid)

    def test_diagnostics_top_three(self):
        for i in range(5):
            self.message(self.thread(),-10000+i)
        with patch.object(bridge,"find_codex",return_value=Path("codex.exe")),patch.object(
                bridge.subprocess,"run",return_value=argparse.Namespace(stdout="fixture",returncode=0)):
            result=bridge.codex_check(explain=True)
        self.assertEqual(len(result["explain"]["candidates"]),3)

    def test_health_check_requires_cli_queue_command(self):
        with patch.object(bridge, "find_codex", return_value=Path("codex.exe")), patch.object(
                bridge.subprocess, "run", side_effect=[argparse.Namespace(returncode=0), argparse.Namespace(returncode=2)]) as run:
            with self.assertRaisesRegex(RuntimeError, "queue support"):
                bridge.codex_check()
            self.assertEqual(run.call_args.args[0][1:], ["queue", "--help"])

    def test_accepted_and_interrupted_queue_reconcile_without_resubmission(self):
        for mid in ("waiting","interrupted"):
            options={"thread":self.a,"message_id":mid,"confirm_seconds":"0"}
            wires=[]
            def queue(cmd,**kw):
                wires.append(cmd[-1])
                if mid=="interrupted": raise KeyboardInterrupt
                return argparse.Namespace(returncode=0,stdout="queued",stderr="")
            with patch.object(bridge,"find_codex",return_value=Path("codex.exe")),patch.object(bridge.subprocess,"run",side_effect=queue):
                if mid=="waiting":
                    self.assertEqual(self.send(**options),2)
                else:
                    with self.assertRaises(KeyboardInterrupt): self.send(**options)
                self.assertEqual(self.send(**options),2)
                path=next((self.base/"sessions").glob("*"+self.a+".jsonl"))
                with path.open("a",encoding="utf8") as stream:
                    stream.write(json.dumps({"payload":{"role":"user","content":[{"text":wires[0]}]}})+"\n")
                self.assertEqual(self.send(**options),0)
                self.assertEqual(len(wires),1)
            self.assertTrue(self.output[-1]["reconciled"])

    def test_explicit_and_reply_routes_reject_ineligible_threads(self):
        for tid in (self.thread(archived=1),self.thread(origin="other")):
            with patch.object(bridge,"find_codex",side_effect=AssertionError("invalid target")):
                self.assertEqual(self.send(thread=tid),4)
                spool.record_reply_route(message_id="origin-"+tid,wire_id=None,sender="codex",receiver="antigravity",
                                         trace_id="case",reply_addr="codex/"+tid)
                self.assertEqual(self.send(reply_to="origin-"+tid),4)

    def test_codex_anchor_and_next_input_bound_the_reply(self):
        path=next((self.base/"sessions").glob("*"+self.a+".jsonl"))
        def append(role,body):
            with path.open("a",encoding="utf8") as stream:
                stream.write(json.dumps({"payload":{"role":role,"content":[{"text":body}]}})+"\n")
        old="[Antigravity→Codex] [msg-abcd] "+spool.binding_marker("old")
        append("user",old);append("assistant","[Codex→Antigravity] msg-abcd old")
        stat=path.stat()
        rec={"session_file":str(path),"offset":stat.st_size,"file_id":[stat.st_dev,stat.st_ino],
             "message_id":"new","wire_id":"abcd","sender":"antigravity"}
        append("user",old)
        self.assertEqual(bridge.codex_turn(rec),(False,None,False))
        append("user",old.replace(spool.binding_marker("old"),spool.binding_marker("new")))
        append("assistant","[Codex→Antigravity] msg-abcd current")
        append("user","next question");append("assistant","[Codex→Antigravity] msg-abcd later")
        self.assertEqual(bridge.codex_turn(rec),(True,"[Codex→Antigravity] msg-abcd current",True))

    def test_priority_routes_ignore_invalid_pin(self):
        target.set_mode(bridge.codex_target_file(),str(uuid4()))
        addr="codex/"+self.b
        spool.record_reply_route(wire_id="fed1",message_id="mid-origin",sender="codex",receiver="antigravity",
                                 reply_addr=addr,trace_id="priority")
        spool.record_trace_route(trace_id="priority",member="codex",reply_addr=addr,
                                 wire_id="fed1",message_id="mid-origin")
        queued=[]
        def queue(cmd,**kwargs):
            queued.append(cmd[cmd.index("--thread")+1])
            return argparse.Namespace(returncode=0,stdout="queued",stderr="")
        with patch.object(bridge,"find_codex",return_value=Path("codex.exe")),patch.object(
                bridge.subprocess,"run",side_effect=queue),patch.object(bridge,"codex_msg_landed",return_value=True):
            self.assertEqual(self.send("priority"),0)
            self.assertEqual(self.send("priority",reply_to="mid-origin"),0)
            self.assertEqual(self.send("priority",target_addr=addr,reply_to="missing"),0)
            self.assertEqual(self.send("priority",thread=self.a,target_addr=addr,reply_to="missing"),0)
        self.assertEqual(queued,[self.b,self.b,self.b,self.a])

    def test_missing_catalog(self):
        self.state.close()
        (self.base/"state_5.sqlite").unlink()
        self.assertEqual(self.send(),4)
        self.assertEqual(self.output[-1]["reason"],"codex_evidence_unavailable")

    def test_concurrent_first_sends(self):
        self.message(self.b)
        first=Event()
        release=Event()
        calls=[]
        def queue(cmd,**kwargs):
            calls.append(cmd[cmd.index("--thread")+1])
            if len(calls)==1:
                first.set()
                if not release.wait(8):raise AssertionError("test rendezvous timeout")
            return argparse.Namespace(returncode=0,stdout="queued",stderr="")
        def run(args):
            with ExitStack() as resources:
                return bridge.send_with_resources(args,resources)
        # Parse once per caller before starting workers; sys.argv is process-wide.
        args=[]
        with patch.object(bridge,"cmd_send",side_effect=lambda a: args.append(a) or 0):
            self.send();self.send()
        with patch.object(bridge,"find_codex",return_value=Path("codex.exe")),patch.object(
                bridge.subprocess,"run",side_effect=queue),patch.object(bridge,"codex_msg_landed",return_value=True):
            with ThreadPoolExecutor(2) as pool:
                one=pool.submit(run,args[0])
                self.assertTrue(first.wait(5))
                target.set_mode(bridge.codex_target_file(),str(uuid4()))
                two=pool.submit(run,args[1])
                release.set()
                self.assertEqual((one.result(),two.result()),(0,0))
        self.assertEqual(calls,[self.b,self.b])
        self.assertIn("trace",self.output[-1]["route_source"])


if __name__=="__main__":
    unittest.main(verbosity=2)
