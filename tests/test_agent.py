import json
from pathlib import Path
import re
import tempfile
import threading
import unittest
import uuid

from ops_agent.core import AgentRunner
from ops_agent.execution import SystemInfo,ToolExecutor,tool_result,local_system
from ops_agent.inventory import Server,Redactor
from ops_agent.relay import ModelReply,RelayFailure
from ops_agent.tasks import TaskStore,new_task


class FakeRelay:
    def __init__(self, decisions):
        self.decisions=list(decisions)
        self.prompts=[]
        self.requests=0
        self.prefix=uuid.uuid4().hex[:8]

    def ask(self,prompt,*,expected_turn_id=None):
        self.prompts.append(prompt)
        self.requests+=1
        turn=re.search(r"本轮 turn_id 必须准确填写 ([a-f0-9]+)",prompt).group(1)
        if expected_turn_id is not None:
            assert expected_turn_id==turn
        item=self.decisions.pop(0)
        if isinstance(item,Exception):
            raise item
        if callable(item):
            item=item(turn,prompt)
        if isinstance(item,ModelReply):
            return item
        if isinstance(item,dict):
            text=json.dumps({"turn_id":turn,**item},ensure_ascii=False)
        else:
            text=item
        return ModelReply(f"{self.prefix}-{self.requests}",text)


class FakeExecutor:
    def __init__(self,store,task):
        self.store,self.task=store,task
        self.calls=[]
        self.closed=False
        self.result=tool_result("ok",stdout="CPU 99%\n",exit_code=0)
        self.connection_result=tool_result("ok",system=SystemInfo("linux","bash"))

    def _check_checkpoint(self):
        on_disk=json.loads(self.store.path(self.task["id"]).read_text(encoding="utf-8"))
        assert on_disk["phase"]=="executing"
        assert on_disk["pending"] is not None

    def connect(self,target):
        self._check_checkpoint()
        self.calls.append(("connect",target))
        return self.connection_result

    def execute(self,target,command,os_type):
        self._check_checkpoint()
        self.calls.append(("execute",target,command,os_type))
        return self.result

    def close(self):
        self.closed=True


FINISH={"action":"finish","summary":"根据已采集结果完成分析。"}
LOCAL={"action":"execute","target":"local","command":"uptime","reason":"查看 Load"}
SERVER=Server("node-a","Linux Node A","192.0.2.10",22,"root","linux",
              password="example-secret-password")
SERVER2=Server("node-b","Linux Node B","192.0.2.20",22,"ubuntu","linux",
               password="another-secret")


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store=TaskStore(Path(self.tmp.name)/"tasks")
        self.events=[]
        self.approvals=[]
        self.pause_event=threading.Event()
        self.redactor=Redactor.for_servers("test-relay-secret-key",[SERVER,SERVER2])

    def task(self,mode="local",targets=None):
        result=new_task("排查 CPU 100%",mode,targets or [],"servers.json",
                        "linux",20,10)
        self.store.save(result)
        return result

    def run_agent(self,task,relay,executor=None,approve=None,auto=True):
        executor=executor or FakeExecutor(self.store,task)
        targets=[{"id":"local","name":"本机","os":"linux"}] if task["mode"]=="local" else [
            s.public() for s in (SERVER,SERVER2) if any(x["id"]==s.id for x in task["targets"])]
        def capture(kind,message):
            self.approvals.append((kind,message))
            return approve(kind,message) if approve else "approve"
        runner=AgentRunner(task,self.store,relay,executor,targets,self.redactor,
                           lambda kind,data:self.events.append((kind,data)),capture,
                           self.pause_event,auto)
        runner.run()
        return executor

    def test_local_loop_returns_real_command_result_and_report(self):
        task=self.task()
        task["local_os"]=local_system().os
        if task["local_os"]!="linux":
            self.skipTest("Linux local test")
        real=ToolExecutor({},Path(self.tmp.name)/"known_hosts",lambda _:False,timeout=10)
        relay=FakeRelay([{"action":"execute","target":"local","command":"uname -s"},FINISH])
        self.run_agent(task,relay,real)
        self.assertEqual(task["status"],"finished")
        self.assertIn("Linux",task["steps"][0]["result"]["stdout"])
        self.assertIn("Linux",relay.prompts[1])
        self.assertTrue(self.store.path(task["id"]).with_suffix(".report.txt").exists())
        self.assertEqual(self.approvals,[])

    def test_ssh_connection_then_execution_and_secret_redaction(self):
        task=self.task("ssh",[SERVER])
        relay=FakeRelay([{"action":"connect","target":"node-a"},
                         {"action":"execute","target":"node-a","command":"ps aux | head -20"},FINISH])
        executor=FakeExecutor(self.store,task)
        executor.result=tool_result("ok",stdout="CPU 99%, "+SERVER.password,exit_code=0)
        self.run_agent(task,relay,executor)
        self.assertEqual(executor.calls,[("connect","node-a"),("execute","node-a","ps aux | head -20","linux")])
        self.assertEqual(task["connected"],{"node-a":{"os":"linux","shell":"bash"}})
        self.assertEqual(task["status"],"finished")
        for prompt in relay.prompts:
            self.assertNotIn(SERVER.password,prompt)
            self.assertNotIn("test-relay-secret-key",prompt)
        self.assertNotIn(SERVER.password,self.store.path(task["id"]).read_text(encoding="utf-8"))
        self.assertIn("CPU 99%",relay.prompts[-1])

    def test_multiple_targets_are_independent_connections(self):
        task=self.task("ssh",[SERVER,SERVER2])
        relay=FakeRelay([{"action":"connect","target":"node-a"},
                         {"action":"connect","target":"node-b"},
                         {"action":"execute","target":"node-b","command":"uptime"},
                         {"action":"execute","target":"node-a","command":"free -h"},FINISH])
        executor=self.run_agent(task,relay)
        self.assertEqual(task["status"],"finished")
        self.assertEqual(executor.calls,[("connect","node-a"),("connect","node-b"),
                                        ("execute","node-b","uptime","linux"),
                                        ("execute","node-a","free -h","linux")])

    def test_three_invalid_replies_pause_without_execution(self):
        task=self.task()
        relay=FakeRelay(["我是一个语言模型，无法回答。","not json","{\"action\":\"finish\"}"])
        executor=self.run_agent(task,relay)
        self.assertEqual(task["status"],"paused")
        self.assertEqual(task["invalid_streak"],3)
        self.assertEqual(executor.calls,[])
        self.assertEqual(relay.requests,3)

    def test_wrong_target_and_stale_nonce_are_rejected_before_valid_action(self):
        task=self.task()
        relay=FakeRelay([{"action":"execute","target":"other","command":"uptime"},
                         {"turn_id":"old-turn","action":"execute","target":"local","command":"uptime"},
                         LOCAL,FINISH])
        executor=self.run_agent(task,relay)
        self.assertEqual(executor.calls,[("execute","local","uptime","linux")])
        self.assertEqual(task["invalid_streak"],0)
        self.assertEqual(task["status"],"finished")

    def test_duplicate_http_request_id_is_never_executed(self):
        task=self.task()
        def duplicate(turn,prompt):
            return ModelReply(relay.prefix+"-1",json.dumps({"turn_id":turn,"action":"execute","target":"local","command":"free -h"}))
        relay=FakeRelay([LOCAL,duplicate,FINISH])
        executor=self.run_agent(task,relay)
        self.assertEqual(executor.calls,[("execute","local","uptime","linux")])
        self.assertEqual(task["status"],"finished")

    def test_relay_window_error_pauses_without_reusing_previous_response(self):
        task=self.task()
        first=FakeRelay([LOCAL,RelayFailure("window_changed","浏览器切换",503)])
        executor=self.run_agent(task,first)
        self.assertEqual(executor.calls,[("execute","local","uptime","linux")])
        self.assertEqual(task["status"],"paused")
        saved=self.store.load(self.store.path(task["id"]))
        second=FakeRelay([FINISH])
        resumed=self.run_agent(saved,second)
        self.assertEqual(resumed.calls,[])
        self.assertIn("CPU 99%",second.prompts[0])
        self.assertEqual(saved["status"],"finished")

    def test_server_refusal_pause_is_respected(self):
        task=self.task()
        relay=FakeRelay([RelayFailure("refusal_paused","中转已保护性暂停",409)])
        executor=self.run_agent(task,relay)
        self.assertEqual(task["status"],"paused")
        self.assertEqual(relay.requests,1)
        self.assertEqual(executor.calls,[])

    def test_dangerous_command_requires_confirmation(self):
        task=self.task()
        action={"action":"execute","target":"local","command":"systemctl restart nginx"}
        relay=FakeRelay([action,FINISH])
        executor=self.run_agent(task,relay,approve=lambda *_:"deny")
        self.assertEqual(executor.calls,[])
        self.assertEqual(task["steps"][0]["result"]["status"],"denied")
        self.assertIn(action["command"],self.approvals[0][1])
        self.assertEqual(task["status"],"finished")

    def test_prepared_command_is_saved_and_resumed_once(self):
        task=self.task()
        relay=FakeRelay([LOCAL])
        before=self.run_agent(task,relay,approve=lambda *_:"pause",auto=False)
        self.assertEqual(before.calls,[])
        self.assertEqual(task["phase"],"prepared")
        saved=self.store.load(self.store.path(task["id"]))
        after=self.run_agent(saved,FakeRelay([FINISH]))
        self.assertEqual(after.calls,[("execute","local","uptime","linux")])
        self.assertEqual(saved["status"],"finished")

    def test_interrupted_command_is_not_replayed(self):
        task=self.task()
        task["phase"]="executing"
        task["status"]="running"
        task["pending"]={"turn_id":"old","action":"execute","target":"local","command":"uptime"}
        self.store.save(task)
        saved=self.store.load(self.store.path(task["id"]))
        relay=FakeRelay([FINISH])
        executor=self.run_agent(saved,relay)
        self.assertEqual(executor.calls,[])
        self.assertEqual(saved["steps"][0]["result"]["status"],"unknown")
        self.assertEqual(self.approvals[0][0],"recover")
        self.assertIn("unknown",relay.prompts[0])
        self.assertEqual(saved["status"],"finished")

    def test_repeating_uncertain_command_needs_fresh_approval(self):
        task=self.task()
        task["phase"]="executing"
        task["pending"]={"turn_id":"old","action":"execute","target":"local","command":"uptime"}
        self.store.save(task)
        executor=self.run_agent(task,FakeRelay([LOCAL,FINISH]),
                                approve=lambda kind,msg:"approve" if kind=="recover" else "deny")
        self.assertEqual(executor.calls,[])
        self.assertEqual([item[0] for item in self.approvals],["recover","command"])
        self.assertEqual(task["steps"][-1]["result"]["status"],"denied")

    def test_unknown_execution_pauses_before_next_model_call(self):
        task=self.task()
        relay=FakeRelay([LOCAL,FINISH])
        executor=FakeExecutor(self.store,task)
        executor.result=tool_result("unknown",note="timeout",uncertain=True)
        self.run_agent(task,relay,executor)
        self.assertEqual(task["status"],"paused")
        self.assertEqual(relay.requests,1)
        self.assertEqual(len(executor.calls),1)

    def test_ssh_auth_failure_pauses_instead_of_repeated_login(self):
        task=self.task("ssh",[SERVER])
        relay=FakeRelay([{"action":"connect","target":"node-a"}])
        executor=FakeExecutor(self.store,task)
        executor.connection_result=tool_result("error",note="Authentication failed")
        self.run_agent(task,relay,executor)
        self.assertEqual(task["status"],"paused")
        self.assertEqual(executor.calls,[("connect","node-a")])
        self.assertEqual(relay.requests,1)

    def test_pause_during_reply_prevents_command_submission(self):
        task=self.task()
        def reply(turn,prompt):
            self.pause_event.set()
            return LOCAL
        executor=self.run_agent(task,FakeRelay([reply]))
        self.assertEqual(task["status"],"paused")
        self.assertEqual(executor.calls,[])

    def test_max_steps_pauses(self):
        task=self.task()
        task["max_steps"]=1
        executor=self.run_agent(task,FakeRelay([LOCAL,FINISH]))
        self.assertEqual(task["status"],"paused")
        self.assertEqual(len(executor.calls),1)

    def test_sensitive_literal_in_ai_command_is_blocked(self):
        task=self.task()
        invalid={"action":"execute","target":"local","command":"echo "+SERVER.password}
        executor=self.run_agent(task,FakeRelay([invalid,invalid,invalid]))
        self.assertEqual(executor.calls,[])
        self.assertEqual(task["invalid_streak"],3)

