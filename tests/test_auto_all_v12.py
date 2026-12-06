"""Full automation is a user's per-run permission, never a model instruction."""
import json
from pathlib import Path
import shlex
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ops_agent.app import DesktopApp, DEFAULT_SETTINGS
from ops_agent.core import AgentRunner
from ops_agent.execution import ToolExecutor, tool_result, local_system
from ops_agent.inventory import Redactor
from ops_agent.tasks import TaskStore,new_task
from test_agent import FakeRelay,FakeExecutor,SERVER,FINISH
from test_protocol_v11 import legacy,LEGACY_COMMAND_FIXTURE


def command(value,target="local",**extra):
    return {"action":"execute","target":target,"command":value,**extra}


class AutoAllTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.store=TaskStore(self.root/"tasks")
        self.approvals=[]
        self.events=[]
        self.pause_event=threading.Event()
        self.redactor=Redactor(["test-relay-secret-example",SERVER.password])

    def task(self,mode="local",targets=None,os_type="linux"):
        task=new_task("测试全自动执行授权",mode,targets or [],None,os_type,20,10)
        self.store.save(task)
        return task

    def run_agent(self,task,relay,*,auto_all=False,auto_readonly=True,
                  choice="approve",executor=None):
        executor=executor or FakeExecutor(self.store,task)
        targets=[{"id":"local","os":task["local_os"]}] if task["mode"]=="local" else [SERVER.public()]
        def approve(kind,message):
            self.approvals.append((kind,message))
            return choice(kind,message) if callable(choice) else choice
        runner=AgentRunner(task,self.store,relay,executor,targets,self.redactor,
                           lambda kind,event:self.events.append((kind,event)),
                           approve,self.pause_event,auto_readonly,auto_all=auto_all)
        runner.run()
        return executor

    def test_initial_all_mode_runs_non_readonly_commands_without_confirmation(self):
        task=self.task()
        actions=[command("mkdir -p /tmp/agent-test"),command("systemctl restart example")]
        relay=FakeRelay([*actions,FINISH])
        executor=self.run_agent(task,relay,auto_all=True,auto_readonly=False)
        self.assertEqual(len(executor.calls),2)
        self.assertEqual(self.approvals,[])
        self.assertEqual(task["status"],"finished")
        self.assertIn(("execution_permission",{"auto_all":True}),self.events)

    def test_popup_enables_current_and_subsequent_commands(self):
        task=self.task()
        actions=[command("mkdir -p /tmp/agent-test"),command("touch /tmp/agent-test/a"),
                 command("rm /tmp/agent-test/a")]
        executor=self.run_agent(task,FakeRelay([*actions,FINISH]),choice="approve_all")
        self.assertEqual(len(self.approvals),1)
        self.assertEqual(executor.calls,[("execute","local",part["command"],"linux") for part in actions])
        self.assertEqual(task["status"],"finished")
        self.assertIn(("execution_permission",{"auto_all":True}),self.events)

    def test_allow_one_command_does_not_change_following_permission(self):
        task=self.task()
        relay=FakeRelay([command("mkdir test"),command("touch test/a"),FINISH])
        self.run_agent(task,relay,choice="approve")
        self.assertEqual(len(self.approvals),2)
        self.assertFalse(any(kind=="execution_permission" for kind,_ in self.events))

    def test_all_mode_remains_local_to_current_run_and_not_persisted(self):
        first=self.task()
        self.run_agent(first,FakeRelay([command("touch a"),FINISH]),auto_all=True)
        self.assertNotIn("auto_all",self.store.load(self.store.path(first["id"])))
        self.assertNotIn("auto_all",DEFAULT_SETTINGS)
        second=self.task()
        self.run_agent(second,FakeRelay([command("touch b"),FINISH]),choice="deny")
        self.assertEqual(len(self.approvals),1)
        self.assertEqual(second["steps"][0]["result"]["status"],"denied")

    def test_remote_all_mode_still_needs_connect_and_selected_target(self):
        task=self.task("ssh",[SERVER])
        relay=FakeRelay([command("touch a",SERVER.id),
                         {"action":"connect","target":SERVER.id},
                         command("touch a",SERVER.id),FINISH])
        executor=self.run_agent(task,relay,auto_all=True)
        self.assertEqual(executor.calls,[("connect",SERVER.id),("execute",SERVER.id,"touch a","linux")])
        self.assertEqual(self.approvals,[])
        self.assertEqual(task["status"],"finished")

    def test_all_mode_rejects_wrong_target_stale_turn_and_permission_field(self):
        task=self.task()
        relay=FakeRelay([command("touch a",target="other"),command("touch a",turn_id="old"),
                         command("touch a",auto_all=True)])
        executor=self.run_agent(task,relay,auto_all=True)
        self.assertEqual(executor.calls,[])
        self.assertEqual(task["invalid_streak"],3)
        self.assertEqual(task["status"],"paused")

    def test_all_mode_keeps_sensitive_credentials_blocked(self):
        task=self.task()
        invalid=command("echo "+SERVER.password)
        executor=self.run_agent(task,FakeRelay([invalid,invalid,invalid]),auto_all=True)
        self.assertEqual(executor.calls,[])
        self.assertEqual(task["status"],"paused")

    def test_repaired_json_requires_confirmation_in_all_mode(self):
        task=self.task(os_type="windows")
        relay=FakeRelay([lambda turn,prompt:legacy(LEGACY_COMMAND_FIXTURE,turn=turn),FINISH])
        executor=self.run_agent(task,relay,auto_all=True,choice="deny")
        self.assertEqual(executor.calls,[])
        self.assertEqual(len(self.approvals),1)
        self.assertIn("已修复",self.approvals[0][1])

    def test_restored_pending_command_still_requires_specific_approval(self):
        task=self.task()
        task["phase"]="prepared"
        task["pending"]={"turn_id":"previous","action":"execute","target":"local","command":"touch a"}
        self.store.save(task)
        executor=self.run_agent(task,FakeRelay([FINISH]),auto_all=True,choice="deny")
        self.assertEqual(executor.calls,[])
        self.assertEqual(len(self.approvals),1)
        self.assertEqual(task["steps"][0]["result"]["status"],"denied")

    def test_unknown_prior_command_is_not_automatically_replayed(self):
        task=self.task()
        task["phase"]="executing"
        task["pending"]={"turn_id":"previous","action":"execute","target":"local","command":"touch a"}
        self.store.save(task)
        relay=FakeRelay([command("touch a"),FINISH])
        executor=self.run_agent(task,relay,auto_all=True,
                                choice=lambda kind,msg:"approve" if kind=="recover" else "deny")
        self.assertEqual(executor.calls,[])
        self.assertEqual([k for k,_ in self.approvals],["recover","command"])
        self.assertEqual(task["steps"][0]["result"]["status"],"unknown")
        self.assertEqual(task["steps"][1]["result"]["status"],"denied")

    def test_unknown_exec_result_pauses_even_with_all_mode(self):
        task=self.task()
        executor=FakeExecutor(self.store,task)
        executor.result=tool_result("unknown",uncertain=True,note="mock timeout")
        relay=FakeRelay([command("touch a"),command("touch b"),FINISH])
        self.run_agent(task,relay,auto_all=True,executor=executor)
        self.assertEqual(len(executor.calls),1)
        self.assertEqual(relay.requests,1)
        self.assertEqual(task["status"],"paused")

    def test_pause_before_execution_blocks_all_mode(self):
        task=self.task()
        def pending(turn,prompt):
            self.pause_event.set()
            return command("touch a")
        executor=self.run_agent(task,FakeRelay([pending]),auto_all=True)
        self.assertEqual(executor.calls,[])
        self.assertEqual(task["status"],"paused")

    def test_max_steps_still_stops_all_mode(self):
        task=self.task()
        task["max_steps"]=1
        executor=self.run_agent(task,FakeRelay([command("touch a"),command("touch b"),FINISH]),
                                auto_all=True)
        self.assertEqual(len(executor.calls),1)
        self.assertEqual(task["status"],"paused")

    def test_actual_local_mutation_in_temporary_directory_without_confirmation(self):
        if local_system().os!="linux":
            self.skipTest("Linux test environment")
        task=self.task()
        path=self.root/"mini"/"hello.txt"
        commands=[command("mkdir -p "+shlex.quote(str(path.parent))),
                  command("printf '%s' 'automatic test' > "+shlex.quote(str(path)))]
        real=ToolExecutor({},self.root/"known_hosts",lambda _:False,timeout=5)
        self.run_agent(task,FakeRelay([*commands,FINISH]),auto_all=True,executor=real)
        self.assertEqual(path.read_text(),"automatic test")
        self.assertEqual(self.approvals,[])
        self.assertEqual(task["status"],"finished")


class Flag:
    def __init__(self,value):
        self.value=value
    def get(self):
        return self.value
    def set(self,value):
        self.value=value


class UiAuthorizationTests(unittest.TestCase):
    def app(self,enabled):
        app=DesktopApp.__new__(DesktopApp)
        app.auto_all=Flag(enabled)
        app.root=object()
        return app

    def test_unchecked_does_not_show_global_warning(self):
        with patch("ops_agent.app.messagebox.askyesno") as confirm:
            self.assertTrue(self.app(False)._authorize_auto_all({"mode":"local","local_os":"windows"}))
            confirm.assert_not_called()

    def test_checked_prompts_once_for_actual_target_and_disabling_on_cancel(self):
        app=self.app(True)
        task={"mode":"ssh","local_os":"windows","targets":[SERVER.identity()]}
        with patch("ops_agent.app.messagebox.askyesno",return_value=False) as confirm:
            self.assertFalse(app._authorize_auto_all(task))
            self.assertFalse(app.auto_all.get())
            self.assertIn(SERVER.host,confirm.call_args.args[1])
            self.assertEqual(confirm.call_args.kwargs["default"],"no")

    def test_checked_permission_can_be_explicitly_granted(self):
        app=self.app(True)
        with patch("ops_agent.app.messagebox.askyesno",return_value=True) as confirm:
            self.assertTrue(app._authorize_auto_all({"mode":"local","local_os":"windows"}))
            self.assertTrue(app.auto_all.get())
            confirm.assert_called_once()


if __name__=="__main__":
    unittest.main()

