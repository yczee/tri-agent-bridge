"""Local fixtures only; even a failed assertion cannot invoke a real agentapi."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
import isolation
from bridge import config, event_spool as spool, antigravity_target as t, send_to_antigravity as bridge

MS = 1_000_000
T = 1_800_000_000 * t.SECOND + 123_456_700


def iso(ns):
    sec, frac = divmod(ns, t.SECOND)
    return datetime.fromtimestamp(sec, timezone.utc).strftime("%Y-%m-%d %H:%M:%S") + f".{frac:09}+00:00"


class Tests(unittest.TestCase):
    def setUp(self):
        config.settings.cache_clear()
        self.addCleanup(config.settings.cache_clear)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.base = Path(self.stack.enter_context(tempfile.TemporaryDirectory(dir=ROOT/"tests")))
        self.state = self.base/"bridge"
        self.state.mkdir()
        self.stack.enter_context(patch.dict(os.environ, {
            "ANTIGRAVITY_APP_DATA_DIR": str(self.base), "TRI_BRIDGE_STATE_DIR": str(self.state),
            "TRI_BRIDGE_AGY_VIEW_MAX_AGE_MINUTES":"0","TRI_BRIDGE_FORCE_SEND_FAIL":"0",
            "TRI_BRIDGE_FORCE_AGENTAPI_FAIL":"0"}))
        (self.state/"routing_policy.json").write_text(json.dumps(spool.default_routing_policy()))
        (self.base/"annotations").mkdir()
        self.db = self.base/"conversation_summaries.db"
        self.sql("CREATE TABLE conversation_summaries(conversation_id,parent_conversation_id,nesting_depth,killed,last_user_input_time,last_modified_time,title,status)")
        self.sql("CREATE TABLE conversations_fts(conversation_id, archived INTEGER)")
        self.a,self.b,self.c = (self.new() for _ in range(3))
        self.now = T + 3*t.SECOND
        self.sleeps = []
        self.results = []
        self.stack.enter_context(patch.object(bridge,"emit",side_effect=lambda r,_:self.results.append(r)))
        self.fake_ep={"source":"test","address":"http://127.0.0.1:58999","token":"fixture","version":"test"}
        self.endpoints=self.stack.enter_context(patch.object(bridge,"candidate_endpoints",return_value=[self.fake_ep]))
        self.api=self.stack.enter_context(patch.object(bridge,"run_agentapi",return_value={"metadata":{
            "nestingDepth":0,"parentConversationId":""}}))
        self.stack.enter_context(patch.object(bridge,"find_landing",return_value={"step_index":10}))

    def sql(self,query,*args):
        con=sqlite3.connect(self.db)
        try:
            con.execute(query,args)
            con.commit()
        finally:
            con.close()

    def new(self):
        cid=str(uuid4())
        self.sql("INSERT INTO conversation_summaries VALUES(?,?,0,0,NULL,NULL,'','')",cid,"")
        return cid

    def view(self,cid,ns=T,extra=""):
        sec,nanos=divmod(ns,t.SECOND)
        (self.base/"annotations"/(cid+".pbtxt")).write_text(
            f'title:"window" last_user_view_time:{{seconds:{sec} nanos:{nanos}}} {extra}',encoding="utf-8")

    def human(self,cid,ns):
        self.sql("UPDATE conversation_summaries SET last_user_input_time=? WHERE conversation_id=?",iso(ns),cid)

    def event(self,cid,delta=0,board=0,index=0,**fields):
        ns=T+delta
        meta={"rootConversationId":cid,"nestingDepth":0,"parentConversationId":"",**fields}
        path=self.base/"sidecar_data"/t.BOARDS[board]/f"{ns:020d}_{index}.json"
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(json.dumps({"timestampMs":str(ns//MS),"payload":{"conversationMetadata":{"metadata":meta}}}))

    def transcript(self,cid,ns,body,kind="USER_INPUT",source="USER_EXPLICIT",full=False):
        path=self.base/"brain"/cid/".system_generated/logs"/("transcript_full.jsonl" if full else "transcript.jsonl")
        path.parent.mkdir(parents=True,exist_ok=True)
        with path.open("a",encoding="utf-8") as f:
            f.write(json.dumps({"created_at":iso(ns//t.SECOND*t.SECOND).split(".")[0]+"Z",
                                "type":kind,"source":source,"content":body})+"\n")
        os.utime(path,ns=(ns+t.SECOND,ns+t.SECOND))

    def select(self,delay=None):
        return t.select(self.base,now_ns=lambda:self.now,sleep_fn=delay or self.sleeps.append)

    def tie(self):
        self.view(self.a);self.view(self.b)

    def command(self,*argv):
        import contextlib, io
        with patch.object(sys,"argv",["send_to_antigravity",*argv]), contextlib.redirect_stdout(io.StringIO()):
            return bridge.main()

    def args(self,trace="case",*options):
        parsed=[]
        with patch.object(bridge,"cmd_send",side_effect=lambda a:parsed.append(a) or 0):
            self.command("send","--from","codex","--text","fixture",
                         "--from-addr","codex/"+self.c,"--trace-id",trace,"--ttl","2","--json",*options)
        return parsed[0]

    def test_single_board_and_agreement(self):
        self.tie();self.human(self.a,T-200*MS)
        self.event(self.b,200*MS,board=1)
        self.assertEqual(self.select()[0],self.b)
        self.event(self.b,202*MS)
        cid,d=self.select()
        self.assertEqual((cid,d["tie_breaker"],d["target_source"]),(self.b,"board_event","agy-auto:ui-view"))

    def test_conflict_and_truncation(self):
        self.tie();self.event(self.a,100*MS);self.event(self.b,120*MS,board=1)
        with self.assertRaisesRegex(t.Unresolved,"board_event_conflict"):self.select()
        self.event(self.c,200*MS,index=1); self.event(self.c,210*MS,index=2)
        with patch.object(t,"MAX_SCAN",2),self.assertRaisesRegex(t.Unresolved,"board_events_truncated"):
            self.select()

    def test_tie_cannot_be_broken_by_mtime_or_old_human(self):
        self.tie()
        for delta in (-200*MS,0):
            self.human(self.a,T+delta)
            with self.assertRaisesRegex(t.Unresolved,"ambiguous_view_tie"):self.select()
        self.human(self.c,T+200*MS)
        self.assertEqual(self.select()[0],self.c)
        self.human(self.a,T+200*MS)
        with self.assertRaisesRegex(t.Unresolved,"ambiguous_human_tie"):self.select()

    def test_delayed_board_and_precise_lower_bound(self):
        self.tie();self.now=T+MS
        self.event(self.a,-10*MS)
        def arrive(seconds):
            self.sleeps.append(seconds)
            if len(self.sleeps)==2:self.event(self.b,400*MS)
        self.assertEqual(self.select(arrive)[0],self.b)
        self.assertLessEqual(sum(self.sleeps),.9)

    def test_torn_annotation_pair_and_same_millisecond(self):
        self.view(self.a);self.now=T+MS
        def finish(seconds):
            self.sleeps.append(seconds);self.view(self.b);self.event(self.b)
        self.assertEqual(self.select(finish)[0],self.b)
        self.assertTrue(self.sleeps)

    def test_changing_batch_rejected_within_budget(self):
        self.tie();self.now=T+100*MS
        def change(seconds):
            self.sleeps.append(seconds)
            for cid in (self.a,self.b):self.view(cid,T+len(self.sleeps)*MS)
        with self.assertRaisesRegex(t.Unresolved,"view_unstable"):self.select(change)
        self.assertLessEqual(sum(self.sleeps),.9)

    def test_event_upper_bound_and_subagent_event(self):
        self.tie();self.event(self.a,2001*MS);self.event(self.b,100*MS,nestingDepth=1)
        with self.assertRaisesRegex(t.Unresolved,"ambiguous_view_tie"):self.select()

    def test_human_precision_and_new_thread(self):
        exact=T+716*MS
        self.human(self.c,exact);self.view(self.b)
        self.transcript(self.c,exact,"hello")
        cid,d=self.select()
        self.assertEqual((cid,d["max_human_ns"]),(self.c,exact))
        self.assertEqual(t.timestamp_ns("2026-11-26 05:57:47.7162937+00:00")%t.SECOND,716293700)

    def test_transcript_next_second_ambiguity(self):
        self.human(self.a,T)
        self.transcript(self.a,T+t.SECOND,"hello")
        self.view(self.b,T+t.SECOND+200*MS)
        with self.assertRaisesRegex(t.Unresolved,"ambiguous_human_vs_view_second"):self.select()
        self.view(self.b,T+850*MS)
        self.assertEqual(self.select()[0],self.a)

    def test_pasted_bridge_text_and_system(self):
        self.transcript(self.a,T,"<USER_REQUEST>[codex→antigravity] [msg-1111] 原文</USER_REQUEST>",full=True)
        self.transcript(self.b,T+3*t.SECOND,"[codex→antigravity]","SYSTEM_MESSAGE","SYSTEM")
        self.assertEqual(self.select()[0],self.a)

    def test_eligibility_and_orphan(self):
        self.view(self.c,T-2*t.SECOND)
        exclusions={}
        for kind in ("archive_annotation","archive_db","subagent","parent","killed","orphan"):
            cid=self.new();self.view(cid,extra="archived: true" if kind=="archive_annotation" else "")
            if kind=="archive_db":self.sql("INSERT INTO conversations_fts VALUES(?,1)",cid)
            if kind=="killed":self.sql("UPDATE conversation_summaries SET killed=1 WHERE conversation_id=?",cid)
            if kind=="parent":self.sql("UPDATE conversation_summaries SET parent_conversation_id=? WHERE conversation_id=?",self.a,cid)
            if kind=="subagent":self.sql("UPDATE conversation_summaries SET nesting_depth=1 WHERE conversation_id=?",cid)
            if kind=="orphan":self.sql("DELETE FROM conversation_summaries WHERE conversation_id=?",cid)
            exclusions[cid]={"archive_db":"archived","archive_annotation":"archived","parent":"subagent"}.get(kind,kind)
        cid,d=self.select()
        self.assertEqual(cid,self.c)
        self.assertEqual({r["cid"]:r["reason"] for r in d["excluded"]},exclusions)

    def test_empty_and_corrupt_annotation(self):
        with self.assertRaisesRegex(t.Unresolved,"no_active_conversation"):self.select()
        self.view(self.b)
        p=self.base/"annotations"/(self.a+".pbtxt");p.write_text("last_user_view_time:{")
        os.utime(p,ns=(T+1,T+1))
        with self.assertRaisesRegex(t.Unresolved,"annotation_unreadable"):self.select()

    def test_busy_recovers_and_exhaustion(self):
        self.view(self.a)
        held=sqlite3.connect(self.db)
        try:
            held.execute("BEGIN EXCLUSIVE")
            def release(seconds):
                self.sleeps.append(seconds)
                if len(self.sleeps)==3:held.rollback()
            self.assertEqual(self.select(release)[0],self.a)
            self.assertEqual(self.sleeps,[.1]*3)
            held.execute("BEGIN EXCLUSIVE");self.sleeps.clear()
            with self.assertRaisesRegex(t.Unresolved,"summaries_db_unreadable"):self.select()
            self.assertEqual(self.sleeps,[.1]*3)
        finally:held.close()

    def test_corruption_not_retried(self):
        self.db.write_bytes(b"broken"*400)
        with self.assertRaisesRegex(t.Unresolved,"summaries_db_unreadable"):self.select()
        self.assertEqual(self.sleeps,[])

    def test_missing_db_row_requires_positive_endpoint_evidence(self):
        self.sql("DELETE FROM conversation_summaries WHERE conversation_id=?",self.a)
        (self.base/"brain"/self.a).mkdir(parents=True)
        self.view(self.a)
        for response in ({},{"metadata":{"parentConversationId":self.c,"nestingDepth":1}},
                         {"metadata":{"parentConversationId":"","nestingDepth":0}}):
            self.api.return_value=response
            self.assertEqual(self.command("check"),0 if response.get("metadata",{}).get("nestingDepth")==0 else 4)

    def test_show_and_check(self):
        self.view(self.a)
        self.assertEqual(self.command("target","--show","--explain"),0)
        result=self.results[-1]
        self.assertEqual(result["view_state"],"unique_view")
        self.assertFalse({"text","content","title"} & result["candidates"][0].keys())
        self.assertEqual(self.command("check"),0)
        self.assertEqual(self.results[-1]["target_source"],"agy-auto:ui-view")
        with patch.dict(os.environ,TRI_BRIDGE_AGY_VIEW_MAX_AGE_MINUTES="1"):
            self.now=T+61*t.SECOND
            with self.assertRaisesRegex(t.Unresolved,"view_expired"):self.select()

    def test_accepted_and_interrupted_sends_reconcile_original_inbox(self):
        self.view(self.a)
        for phase in ("accepted","interrupted"):
            args=self.args(phase)
            args.message_id=phase
            args.confirm_seconds=0
            with patch.object(bridge,"find_landing",return_value=None):
                if phase=="interrupted":
                    def stop_after_submit(endpoint, command, **kw):
                        if command[0]=="send-message":
                            raise KeyboardInterrupt
                        return {"metadata":{"nestingDepth":0,"parentConversationId":""}}
                    with patch.object(bridge,"run_agentapi",side_effect=stop_after_submit):
                        with self.assertRaises(KeyboardInterrupt): bridge.cmd_send(args)
                else:
                    self.assertEqual(bridge.cmd_send(args),2)
                with patch.object(bridge,"run_agentapi",side_effect=AssertionError("duplicate submission")):
                    self.assertEqual(bridge.cmd_send(args),2)
            with patch.object(bridge,"run_agentapi",side_effect=AssertionError("duplicate submission")):
                self.assertEqual(bridge.cmd_send(args),0)
            self.assertTrue(self.results[-1]["reconciled"])

    def test_anchored_answers_and_one_way_release(self):
        self.view(self.a)
        records=[]
        def api(endpoint, command, **kw):
            if command[0]=="send-message":
                records.append({"step_index":len(records)+1,"type":"SYSTEM_MESSAGE","content":"[Message] "+command[-1]})
            return {"metadata":{"nestingDepth":0,"parentConversationId":""}}
        self.api.side_effect=api
        with patch.object(bridge,"iter_records",side_effect=lambda path:iter(records)),patch.object(
                bridge,"find_landing",self.original_landing):
            args=self.args("one-way")
            args.msg_id="eeee";args.message_id="one-way";args.no_response=True
            self.assertEqual(bridge.cmd_send(args),0)
            self.assertEqual(bridge.wire_reserve.snapshot()["active_count"],0)
            records.append({"step_index":2,"type":"PLANNER_RESPONSE","status":"DONE","content":"[Antigravity→Codex] msg-eeee old"})
            args=self.args("new-turn")
            args.msg_id="eeee";args.message_id="new-turn"
            self.assertEqual(bridge.cmd_send(args),0)
            self.assertEqual(self.command("answer","--msg-id","eeee"),4)
            self.assertEqual(self.command("answer","--msg-id","new-turn"),3)
            records.append({"step_index":4,"type":"PLANNER_RESPONSE","status":"DONE","content":"[Antigravity→Codex] msg-eeee current"})
            for _ in range(2):
                self.assertEqual(self.command("answer","--msg-id","new-turn"),0)
                self.assertIn("current",self.results[-1]["answer"])
            events=[json.loads(p.read_bytes()) for p in (self.state/"spool").glob("*.json")]
            self.assertEqual(sum(e["status"]=="answered" for e in events),1)

    def test_landing_needs_original_header_and_unique_step(self):
        marker = spool.binding_marker("this-delivery")
        header = "[Codex→Antigravity]"
        body = f"[Message] 12:30 {header} [msg-abcd] hello {marker}"
        other = f"[Message] [DSH→Antigravity] [msg-dcba] quoted {body}"
        rows = [{"type":"SYSTEM_MESSAGE", "content":other, "step_index":3}]
        with patch.object(bridge, "iter_records", side_effect=lambda path: iter(rows)):
            def locate():
                return self.original_landing(self.a, "abcd", 2, marker, header)
            self.assertIsNone(locate())
            rows.append({"type":"SYSTEM_MESSAGE", "content":body, "step_index":4})
            self.assertEqual(locate()["step_index"], 4)
            rows.append({**rows[-1], "step_index":5})
            with self.assertRaisesRegex(LookupError, "Multiple"):
                locate()

    original_landing = staticmethod(bridge.find_landing)

    def test_preflight_rejection_no_reservation(self):
        self.view(self.a);self.view(self.b,T-2*t.SECOND)
        # Use the actual force-failure seam; its early return precedes any host discovery.
        with patch.dict(os.environ,TRI_BRIDGE_FORCE_AGENTAPI_FAIL="1"),patch.object(
                bridge,"candidate_endpoints",self.original_endpoints),patch.object(
                bridge.wire_reserve,"reserve",side_effect=AssertionError):
            self.assertEqual(bridge.cmd_send(self.args()),4)
        ev=json.loads(next((self.state/"spool").glob("*.json")).read_bytes())
        self.assertEqual((ev["wire_id"],ev["status"],ev["ttl"]),(None,"rejected",2))
        self.assertFalse(spool.reply_routes_file().exists());self.api.assert_not_called()

    def test_delivery_failure_releases_reservation(self):
        self.view(self.a)
        with patch.dict(os.environ,TRI_BRIDGE_FORCE_SEND_FAIL="1"):
            self.assertEqual(bridge.cmd_send(self.args()),1)
        ev=json.loads(next((self.state/"spool").glob("*.json")).read_bytes())
        self.assertEqual((ev["status"],ev["ttl"]),("failed",2));self.assertTrue(ev["evidence"]["error"])
        self.assertIsNotNone(ev["wire_id"]);self.assertEqual(bridge.wire_reserve.snapshot()["active_count"],0)
        self.assertFalse(spool.reply_routes_file().exists())
        self.assertFalse((self.state/"processed_ids.json").exists())

    def test_single_resolve_and_no_runner_up(self):
        self.human(self.b,T-3*t.SECOND);self.view(self.a)
        self.api.side_effect=RuntimeError("unavailable")
        with patch.object(t,"select",wraps=t.select) as select,patch.object(bridge,"pick_endpoint",wraps=bridge.pick_endpoint) as ep:
            self.assertEqual(bridge.cmd_send(self.args()),4)
            self.assertEqual((select.call_count,ep.call_count),(1,1))
            self.assertEqual(ep.call_args.args[0],self.a)

    def test_route_priority_and_forced_auto_conflict(self):
        self.view(self.a);self.assertEqual(self.command("target","--set",self.b),0)
        self.assertEqual(bridge.cmd_send(self.args("pinned")),0)
        self.assertEqual(self.results[-1]["conversation_id"],self.b)
        with patch.object(t,"select",side_effect=AssertionError):
            self.assertEqual(bridge.cmd_send(self.args("pinned","--to","auto")),4)
            self.assertEqual(bridge.cmd_send(self.args("fresh","--to","latest","--reply-to","msg-1234")),4)
            self.assertEqual(bridge.cmd_send(self.args("pinned","--target-addr","agy:58999/"+self.c)),0)
            self.assertEqual(self.results[-1]["conversation_id"],self.c)
            self.assertEqual(bridge.cmd_send(self.args("pinned","--to",self.a,"--target-addr","agy:58999/"+self.c)),0)
            self.assertEqual(self.results[-1]["conversation_id"],self.a)

    def test_same_trace_concurrent_first_sends(self):
        self.view(self.b)
        first,release=threading.Event(),threading.Event()
        destinations=[]
        def api(ep,cmd,**kwargs):
            if cmd[0]=="send-message":
                destinations.append(cmd[1])
                if len(destinations)==1:
                    first.set()
                    if not release.wait(6):raise RuntimeError("test timeout")
            return {}
        self.api.side_effect=api
        one,two=self.args(),self.args()
        with ThreadPoolExecutor(2) as pool:
            a=pool.submit(bridge.cmd_send,one)
            self.assertTrue(first.wait(5))
            self.view(self.a);b=pool.submit(bridge.cmd_send,two)
            release.set()
            self.assertEqual((a.result(),b.result()),(0,0))
        self.assertEqual(destinations,[self.b,self.b])
        self.assertIn("trace",self.results[-1]["route_source"])

    def test_target_frozen_before_reservation(self):
        self.view(self.a)
        reserve = bridge.wire_reserve.reserve
        def switch(*args, **kwargs):
            self.view(self.b, T + t.SECOND)
            return reserve(*args, **kwargs)
        with patch.object(bridge.wire_reserve, "reserve", side_effect=switch):
            self.assertEqual(bridge.cmd_send(self.args("frozen")), 0)
        self.assertEqual(self.results[-1]["conversation_id"], self.a)
        self.assertIn(self.a, spool.reply_routes_file().read_text(encoding="utf-8"))
        self.assertNotIn(self.b, spool.reply_routes_file().read_text(encoding="utf-8"))

    def test_check_leaves_expired_reservation_bytes_untouched(self):
        self.view(self.a)
        path = bridge.wire_reserve.reserve_file()
        path.write_text(json.dumps({"active":{"ffff":{"status":"reserved","expires_at_epoch":1}}}))
        before = path.read_bytes()
        self.assertEqual(self.command("check"), 0)
        self.assertEqual(self.results[-1]["wire_reserve_active"], 0)
        self.assertEqual(path.read_bytes(), before)

    def test_coarse_transcript_cannot_override_conflicting_boards(self):
        self.tie()
        self.event(self.a, 5*MS)
        self.event(self.b, 10*MS, board=1)
        self.transcript(self.c, T+2*t.SECOND, "hello")
        with self.assertRaisesRegex(t.Unresolved, "board_event_conflict"):
            self.select()

    def test_nanosecond_difference_is_unique_and_latest_other_event_vetoes(self):
        self.view(self.a, T-1)
        self.view(self.b)
        self.assertEqual(self.select()[0],self.b)
        self.view(self.a)
        self.event(self.a, MS)
        self.event(self.c, 3*MS, board=1)
        with self.assertRaisesRegex(t.Unresolved,"ambiguous_view_tie"):
            self.select()

    def test_locked_retries_and_recovers(self):
        self.view(self.a)
        connect = sqlite3.connect
        calls = []
        def locked(*args, **kwargs):
            calls.append(1)
            if len(calls) < 4:
                exc = sqlite3.OperationalError("locked")
                exc.sqlite_errorcode = getattr(sqlite3, "SQLITE_LOCKED", 6)
                raise exc
            return connect(*args, **kwargs)
        with patch.object(t.sqlite3,"connect",side_effect=locked):
            self.assertEqual(self.select()[0], self.a)
        self.assertEqual(self.sleeps,[.1]*3)

    def test_quick_switch_reloads_latest_pair(self):
        self.tie()
        self.now = T + 1500*MS
        self.human(self.a,T-200*MS)
        def click(seconds):
            self.sleeps.append(seconds)
            if len(self.sleeps) == 1:
                for cid in (self.b,self.c):
                    self.view(cid,T+1046*MS)
                self.event(self.c,1100*MS)
        cid, details = self.select(click)
        self.assertEqual((cid,details["tie_breaker"]),(self.c,"board_event"))

    def test_conflict_writes_rejected_event_before_reserve(self):
        self.tie()
        for n,cid in enumerate((self.a,self.b)):
            self.event(cid,100*MS,board=n)
        with patch.object(bridge.wire_reserve,"reserve",side_effect=AssertionError):
            self.assertEqual(bridge.cmd_send(self.args()),4)
        event=json.loads(next((self.state/"spool").glob("*.json")).read_bytes())
        self.assertEqual((event["status"],event["wire_id"],event["evidence"]["reason"]),
                         ("rejected",None,"board_event_conflict"))

    original_endpoints=staticmethod(bridge.candidate_endpoints)


if __name__=="__main__":
    unittest.main(verbosity=2)
