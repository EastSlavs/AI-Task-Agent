"""Finish reports are data; they never become new shell actions."""
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
from pathlib import Path
import re
import tempfile
import threading
import unittest

from ops_agent.core import AgentRunner
from ops_agent.execution import tool_result
from ops_agent.inventory import Redactor
from ops_agent.protocol import parse_decision,build_prompt,DecisionError,FinishFormatError
from ops_agent.relay import RelayClient
from ops_agent.tasks import TaskStore,new_task
from test_agent import FakeRelay,FakeExecutor,FINISH


# Representative verbatim path syntax for a synthetic completion report.
LEGACY_REPORT_FIXTURE = r"""已完成 ExampleProject 示例代码与验证。证据：1. 项目目录 C:\ExampleProject，独立环境 C:\ExampleProject\.venv；2. 示例脚本 C:\ExampleProject\main.py；3. 测试输出 ALL_TESTS_PASSED；4. 从项目目录运行 .venv\Scripts\python.exe main.py。"""


def legacy_report(text,turn="t1",**extra):
    # Deliberately do not json-escape the report body: the real failure.
    return json.dumps({"turn_id":turn,"action":"finish",**extra},ensure_ascii=False)[:-1]+',"summary":"'+text+'"}'


def literal_report(body,turn="t1",**extra):
    return json.dumps({"turn_id":turn,"action":"finish",**extra},ensure_ascii=False)+"\nBEGIN_SUMMARY\n"+body+"\nEND_SUMMARY"


def incomplete_report(turn):
    return json.dumps({"turn_id":turn,"action":"finish"})+"\nBEGIN_SUMMARY\n尚缺结束标记"


class FinishProtocolTests(unittest.TestCase):
    def decode(self,raw,turn="t1",os_type="windows"):
        notices=[]
        value=parse_decision(raw,turn,"local",{"local"},{},local_os=os_type,repair_notices=notices)
        return value,notices

    def test_reported_finish_json_recovers_every_path_without_command_repair(self):
        result,notices=self.decode(legacy_report(LEGACY_REPORT_FIXTURE))
        self.assertEqual(result,{"turn_id":"t1","action":"finish","summary":LEGACY_REPORT_FIXTURE})
        self.assertEqual(len(notices),1)
        self.assertIn("不再请求",notices[0])
        # Non-executable report recovery also works without command approval.
        self.assertEqual(parse_decision(legacy_report(LEGACY_REPORT_FIXTURE),"t1","local",{"local"},{}),
                         result)

    def test_literal_summary_preserves_all_text_formatting(self):
        body=r"""报告文件 C:\new\test\report.txt
启动：".venv\Scripts\python.exe" calculator.py
文本中可包含 BEGIN_COMMAND 一词。
BEGIN_COMMAND
echo example
END_COMMAND"""
        result,notices=self.decode(literal_report(body))
        self.assertEqual(result["summary"],body)
        self.assertEqual(notices,[])

    def test_literal_summary_supports_fence_and_crlf(self):
        marker=chr(96)*3
        body="第一行\r\n"+r"C:\ExampleProject\start.bat"+"\r\n"
        raw=literal_report(body).replace("\nBEGIN_SUMMARY\n","\r\nBEGIN_SUMMARY\r\n")
        raw=raw[:-len("\nEND_SUMMARY")]+"\r\nEND_SUMMARY"
        result,notices=self.decode(marker+"text\r\n"+raw+"\r\n"+marker)
        self.assertEqual(result["summary"],body)
        self.assertEqual(notices,[])

    def test_valid_old_json_report_is_not_modified(self):
        text='目录 '+r'C:\new\test'+'\n启动 "'+r'C:\new\test\start.bat'+'"\t完成'
        raw=json.dumps({"turn_id":"t1","action":"finish","summary":text},ensure_ascii=False)
        result,notices=self.decode(raw)
        self.assertEqual(result["summary"],text)
        self.assertEqual(notices,[])

    def test_legacy_valid_json_with_unescaped_path_control_sequences_is_preserved(self):
        text=r"保存目录 C:\new\test；配置 C:\bin\run"
        result,notices=self.decode(legacy_report(text))
        self.assertEqual(result["summary"],text)
        self.assertTrue(notices)

    def test_legacy_report_with_literal_newline_and_invalid_unicode_escape(self):
        text="报告：\n"+r"C:\users\name；"+ "\t下一行"
        result,notices=self.decode(legacy_report(text))
        self.assertEqual(result["summary"],text)
        self.assertTrue(notices)

    def test_summary_recovery_is_not_conditioned_on_local_os(self):
        result,notices=self.decode(legacy_report(LEGACY_REPORT_FIXTURE),os_type="linux")
        self.assertEqual(result["summary"],LEGACY_REPORT_FIXTURE)
        self.assertTrue(notices)

    def test_stale_finish_never_triggers_current_turn_completion_or_latch(self):
        for raw in (legacy_report(LEGACY_REPORT_FIXTURE,turn="old"),
                    incomplete_report("old"),literal_report("done",turn="old")):
            with self.subTest(raw=raw[:60]),self.assertRaises(DecisionError) as caught:
                self.decode(raw)
            self.assertNotIsInstance(caught.exception,FinishFormatError)

    def test_report_repair_never_accepts_extra_actions_or_duplicate_fields(self):
        for raw in (legacy_report(LEGACY_REPORT_FIXTURE,command="whoami"),
                    legacy_report(LEGACY_REPORT_FIXTURE)[:-1]+',"turn_id":"t1"}',
                    literal_report("abc",target="local"),
                    literal_report("abc")+"\n"+literal_report("another"),
                    literal_report("abc")+"\nextra",
                    legacy_report(LEGACY_REPORT_FIXTURE,action="execute",command="whoami",target="local")):
            with self.subTest(raw=raw[:100]),self.assertRaises(DecisionError):
                self.decode(raw)

    def test_incomplete_current_finish_requests_report_only_recovery(self):
        for raw in (incomplete_report("t1"),
                    '{"turn_id":"t1","action":"finish","summary":"没有结束',
                    '{"turn_id":"t1","action":"finish","summary":null}',
                    '{"turn_id":"t1","action":"finish"}\n缺少原文标记'):
            with self.subTest(raw=raw),self.assertRaises(FinishFormatError):
                self.decode(raw)

    def test_finish_rejects_nul_surrogate_and_empty_summary(self):
        for body in ("", " \t ", "\x00", "\ud800"):
            with self.subTest(body=repr(body)),self.assertRaises(FinishFormatError):
                self.decode(literal_report(body))

    def test_normal_and_report_only_prompt_examples(self):
        task=new_task("写计算器","local",[],None,"windows",20,60)
        public=[{"id":"local","os":"windows","shell":"powershell"}]
        normal=build_prompt(task,"abc123",public)
        self.assertIn('{"turn_id": "abc123", "action": "finish"}\nBEGIN_SUMMARY\n',normal)
        self.assertIn("BEGIN_COMMAND",normal)
        task["report_only"]=True
        report=build_prompt(task,"def456",public)
        self.assertNotIn("BEGIN_COMMAND",report)
        self.assertIn("不得返回 execute、connect",report)
        self.assertIn('{"turn_id": "def456", "action": "finish"}\nBEGIN_SUMMARY\n',report)


class FinishAgentTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.store=TaskStore(self.root/"tasks")
        self.task=new_task("创建 ExampleProject","local",[],None,"windows",20,60)
        for i in range(8):
            self.task["steps"].append({
                "time":"test","action":{"action":"execute","target":"local","command":f"test step {i}"},
                "result":tool_result("ok",stdout="ALL_TESTS_PASSED",exit_code=0)})
        self.store.save(self.task)
        self.events=[]
        self.approvals=[]
        self.pause=threading.Event()

    def run_agent(self,relay,task=None):
        task=task or self.task
        executor=FakeExecutor(self.store,task)
        def approve(kind,message):
            self.approvals.append((kind,message))
            return "approve"
        runner=AgentRunner(task,self.store,relay,executor,
                           [{"id":"local","os":"windows","shell":"powershell"}],
                           Redactor(["dummy-secret"]),lambda k,d:self.events.append((k,d)),
                           approve,self.pause,auto_all=True)
        runner.run()
        return executor

    def test_eight_completed_steps_finish_after_exactly_one_request(self):
        relay=FakeRelay([lambda turn,prompt:legacy_report(LEGACY_REPORT_FIXTURE,turn)])
        executor=self.run_agent(relay)
        self.assertEqual(relay.requests,1)
        self.assertEqual(executor.calls,[])
        self.assertEqual(len(self.task["steps"]),8)
        self.assertEqual(self.task["status"],"finished")
        self.assertEqual(self.task["invalid_streak"],0)
        self.assertEqual(self.task["summary"],LEGACY_REPORT_FIXTURE)
        self.assertIn(LEGACY_REPORT_FIXTURE,self.store.path(self.task["id"]).with_suffix(".report.txt").read_text())
        self.assertTrue(any(k=="log" and "修复结束报告" in d["message"] for k,d in self.events))

    def test_report_only_retry_once_then_saves_report_without_new_execution(self):
        relay=FakeRelay([lambda turn,prompt:incomplete_report(turn),
                         lambda turn,prompt:literal_report(LEGACY_REPORT_FIXTURE,turn)])
        executor=self.run_agent(relay)
        self.assertEqual(relay.requests,2)
        self.assertEqual(executor.calls,[])
        self.assertIn("只根据已保存的执行结果",relay.prompts[1])
        self.assertIn("ALL_TESTS_PASSED",relay.prompts[1])
        self.assertEqual(self.task["status"],"finished")

    def test_unrepairable_finish_followed_by_command_pauses_not_executes(self):
        relay=FakeRelay([lambda turn,prompt:incomplete_report(turn),
                         {"action":"execute","target":"local","command":"mkdir C:/Unexpected"}])
        executor=self.run_agent(relay)
        self.assertEqual(executor.calls,[])
        self.assertEqual(relay.requests,2)
        self.assertEqual(self.task["status"],"paused")
        self.assertTrue(self.task["report_only"])
        self.assertEqual(len(self.task["steps"]),8)
        self.assertIn("只请求最终报告",self.task["reason"])
        saved=self.store.load(self.store.path(self.task["id"]))
        self.assertTrue(saved["report_only"])
        saved["invalid_streak"]=0
        next_relay=FakeRelay([lambda turn,prompt:literal_report(LEGACY_REPORT_FIXTURE,turn)])
        self.assertEqual(self.run_agent(next_relay,saved).calls,[])
        self.assertIn("不得返回 execute、connect",next_relay.prompts[0])
        self.assertEqual(saved["status"],"finished")
        self.assertEqual(len(saved["steps"]),8)

    def test_pause_during_valid_finish_saves_report(self):
        def reply(turn,prompt):
            self.pause.set()
            return legacy_report(LEGACY_REPORT_FIXTURE,turn)
        executor=self.run_agent(FakeRelay([reply]))
        self.assertEqual(executor.calls,[])
        self.assertEqual(self.task["status"],"finished")
        self.assertEqual(self.task["summary"],LEGACY_REPORT_FIXTURE)

    def test_pause_during_broken_finish_persists_report_only_without_retry(self):
        def reply(turn,prompt):
            self.pause.set();return incomplete_report(turn)
        relay=FakeRelay([reply])
        executor=self.run_agent(relay)
        self.assertEqual(relay.requests,1)
        self.assertEqual(executor.calls,[])
        self.assertEqual(self.task["status"],"paused")
        self.assertTrue(self.store.load(self.store.path(self.task["id"]))["report_only"])

    def test_report_only_may_complete_at_existing_command_limit(self):
        self.task["report_only"]=True
        self.task["max_steps"]=len(self.task["steps"])
        relay=FakeRelay([FINISH])
        self.assertEqual(self.run_agent(relay).calls,[])
        self.assertEqual(self.task["status"],"finished")

    def test_old_checkpoint_loads_with_report_only_disabled(self):
        self.task.pop("report_only")
        self.store.save(self.task)
        restored=self.store.load(self.store.path(self.task["id"]))
        self.assertFalse(restored["report_only"])

    def test_real_http_returns_legacy_bad_finish_without_reasking(self):
        received=[]
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):
                pass
            def do_POST(self):
                request=json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode())
                received.append(request["prompt"])
                turn=re.search(r"本轮 turn_id 必须准确填写 ([a-f0-9]+)",request["prompt"]).group(1)
                reply=legacy_report(LEGACY_REPORT_FIXTURE,turn)
                body=json.dumps({"ok":True,"request_id":"finish-http","reply":reply},ensure_ascii=False).encode()
                self.send_response(200)
                self.send_header("Content-Type","application/json; charset=utf-8")
                self.send_header("Content-Length",str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.shutdown)
        relay=RelayClient("http://127.0.0.1:"+str(server.server_port),"dummy-secret",5)
        self.assertEqual(self.run_agent(relay).calls,[])
        self.assertEqual(len(received),1)
        self.assertEqual(self.task["summary"],LEGACY_REPORT_FIXTURE)
        self.assertEqual(self.task["status"],"finished")


if __name__=="__main__":
    unittest.main()

