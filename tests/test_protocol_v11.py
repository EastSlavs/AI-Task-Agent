"""Regression coverage for malformed Windows JSON and literal command blocks."""
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import tempfile
import threading
import unittest
from unittest.mock import patch

from ops_agent.core import AgentRunner
from ops_agent.execution import powershell_args
from ops_agent.inventory import Redactor
from ops_agent.protocol import parse_decision, DecisionError, build_prompt
from ops_agent.relay import RelayClient
from ops_agent.tasks import TaskStore, new_task
from test_agent import FakeRelay, FakeExecutor, FINISH


def legacy(raw_command, *, turn="t1", target="local", **fields):
    meta = {"turn_id":turn,"action":"execute","target":target,**fields}
    # Intentionally insert unescaped text, to simulate malformed model output.
    return json.dumps(meta,ensure_ascii=False)[:-1]+',"command":"'+raw_command+'"}'


def literal(body, *, turn="t1", target="local", **fields):
    meta = {"turn_id":turn,"action":"execute","target":target,**fields}
    return json.dumps(meta,ensure_ascii=False)+"\nBEGIN_COMMAND\n"+body+"\nEND_COMMAND"


LEGACY_COMMAND_FIXTURE = r"Test-Path C:\; Get-Command python, py -ErrorAction SilentlyContinue"
PYTHON_SCRIPT = r"""$path = 'C:\ExampleProject\calculator.py'
@'
import tkinter as tk
message = "hello\nworld"
example = r"C:\new\test"
def calculate(a, b):
    return a + b
'@ | Set-Content -LiteralPath $path -Encoding UTF8"""


class ProtocolV11Tests(unittest.TestCase):
    def parse(self, text, *, mode="local", os_type="windows", connected=None, targets=None, turn="t1"):
        notices=[]
        decision=parse_decision(text,turn,mode,targets or {"local"},connected or {},
                                local_os=os_type,repair_notices=notices)
        return decision,notices

    def test_legacy_json_invalid_escape_repaired_exactly(self):
        decision,notices=self.parse(legacy(LEGACY_COMMAND_FIXTURE))
        self.assertEqual(decision["command"],LEGACY_COMMAND_FIXTURE)
        self.assertEqual(len(notices),1)
        self.assertIn("确认",notices[0])

    def test_repair_only_when_explicit_confirmation_channel_is_supplied(self):
        with self.assertRaises(DecisionError):
            parse_decision(legacy(LEGACY_COMMAND_FIXTURE),"t1","local",{"local"},{},local_os="windows")

    def test_mixed_valid_and_invalid_drive_escapes_preserve_valid_pairs(self):
        decision,notices=self.parse(legacy(r"Test-Path 'C:\\existing\ExampleProject'"))
        self.assertEqual(decision["command"],r"Test-Path 'C:\existing\ExampleProject'")
        self.assertEqual(len(notices),1)

    def test_correct_legacy_json_stays_unchanged(self):
        command=r"Test-Path 'C:\new\test'"
        raw=json.dumps({"turn_id":"t1","action":"execute","target":"local","command":command})
        decision,notices=self.parse(raw)
        self.assertEqual(decision["command"],command)
        self.assertEqual(notices,[])

    def test_literal_command_preserves_paths_python_quotes_indent_and_newlines(self):
        decision,notices=self.parse(literal(PYTHON_SCRIPT,reason="写入 Python 源码"))
        self.assertEqual(decision["command"],PYTHON_SCRIPT)
        self.assertEqual(notices,[])
        encoded=base64.b64decode(powershell_args(decision["command"])[-1]).decode("utf-16-le")
        self.assertIn(PYTHON_SCRIPT,encoded)

    def test_text_fence_bom_and_crlf_preserved(self):
        marker=chr(96)*3
        command=PYTHON_SCRIPT.replace("\n","\r\n")+"\r\n"
        raw=literal(command).replace("\nBEGIN_COMMAND\n","\r\nBEGIN_COMMAND\r\n")
        raw=raw[:-len("\nEND_COMMAND")]+"\r\nEND_COMMAND"
        decision,notices=self.parse("\ufeff"+marker+"text\r\n"+raw+"\r\n"+marker)
        self.assertEqual(decision["command"],command)
        self.assertEqual(notices,[])

    def test_fenced_metadata_with_literal_markers_is_supported(self):
        marker=chr(96)*3
        meta=json.dumps({"turn_id":"t1","action":"execute","target":"local"})
        raw=marker+"json\n"+meta+"\n"+marker+"\nBEGIN_COMMAND\n"+LEGACY_COMMAND_FIXTURE+"\nEND_COMMAND"
        decision,notices=self.parse(raw)
        self.assertEqual(decision["command"],LEGACY_COMMAND_FIXTURE)
        self.assertEqual(notices,[])

    def test_ambiguous_legacy_path_escape_is_not_guessed(self):
        for raw_command in (r"Test-Path 'C:\new\test'",r"Test-Path 'C:\\project\test'",
                            r"Test-Path 'C:\new\ExampleProject'"):
            with self.subTest(raw_command=raw_command),self.assertRaisesRegex(DecisionError,"歧义转义"):
                self.parse(legacy(raw_command))

    def test_repair_never_changes_metadata_or_unterminated_quotes(self):
        for raw in (legacy(LEGACY_COMMAND_FIXTURE)[:-1]+r',"reason":"说明\q"}',
                    legacy('Test-Path "C:\\;'),
                    legacy(LEGACY_COMMAND_FIXTURE)[:-1]+",}",
                    legacy(LEGACY_COMMAND_FIXTURE)[:-1]+',"turn_id":"t1"}'):
            with self.subTest(raw=raw),self.assertRaises(DecisionError):
                self.parse(raw)

    def test_linux_legacy_command_not_repaired(self):
        with self.assertRaises(DecisionError):
            self.parse(legacy(LEGACY_COMMAND_FIXTURE),os_type="linux")
        decision,notices=self.parse(literal("printf '%s\\n' '正常'\nuname -s"),os_type="linux")
        self.assertEqual(decision["command"],"printf '%s\\n' '正常'\nuname -s")
        self.assertEqual(notices,[])

    def test_remote_windows_repair_requires_connected_target(self):
        raw=legacy(LEGACY_COMMAND_FIXTURE,target="remote")
        repaired,notices=self.parse(raw,mode="ssh",connected={"remote":{"os":"windows"}},targets={"remote"})
        self.assertEqual(repaired["command"],LEGACY_COMMAND_FIXTURE)
        self.assertTrue(notices)
        for connected in ({},{"remote":{"os":"linux"}}):
            with self.subTest(connected=connected),self.assertRaises(DecisionError):
                self.parse(raw,mode="ssh",connected=connected,targets={"remote"})

    def test_both_formats_reject_stale_id_or_unlisted_target(self):
        for raw in (legacy(LEGACY_COMMAND_FIXTURE,turn="old"),legacy(LEGACY_COMMAND_FIXTURE,target="other"),
                    literal("Get-Process",turn="old"),literal("Get-Process",target="other")):
            notices=[]
            with self.subTest(raw=raw),self.assertRaises(DecisionError):
                parse_decision(raw,"t1","local",{"local"},{},local_os="windows",repair_notices=notices)
            self.assertEqual(notices,[])

    def test_literal_block_rejects_extra_actions_and_incomplete_response(self):
        good=literal("Get-Process")
        for raw in (good+"\n"+good,
                    good+"\n附加解释",
                    "解释\n"+good,
                    good.replace("END_COMMAND",""),
                    good.replace("BEGIN_COMMAND",""),
                    literal("Get-Process\nEND_COMMAND\nGet-Service"),
                    literal("Get-Process",command="whoami"),
                    literal("Get-Process",action="connect"),
                    literal("\x00"),
                    literal("x"*32001)):
            with self.subTest(raw=raw[:150]),self.assertRaises(DecisionError):
                self.parse(raw)

    def test_raw_metadata_remains_strict_json(self):
        raw=literal("Get-Process").replace('"target": "local"', '"target": "local", "target": "local"')
        with self.assertRaisesRegex(DecisionError,"重复"):
            self.parse(raw)

    def test_new_prompt_demonstrates_raw_format_and_windows_path(self):
        task=new_task("在 C 盘创建计算器","local",[],None,"windows",20,60)
        task["last_error"]="JSON 第 1 行第 71 列：存在无效反斜杠转义。"
        prompt=build_prompt(task,"abc123",[{"id":"local","os":"windows","shell":"powershell"}])
        self.assertIn("本轮 turn_id 必须准确填写 abc123",prompt)
        self.assertIn("BEGIN_COMMAND\nGet-Process | Select-Object -First 5\nEND_COMMAND",prompt)
        self.assertIn("JSON 中不写 command 字段",prompt)
        self.assertIn(task["last_error"],prompt)

    def test_error_reports_position_and_reformat_instruction(self):
        with self.assertRaisesRegex(DecisionError,r"JSON 第 \d+ 行第 \d+ 列.*BEGIN_COMMAND"):
            self.parse(legacy(r"Test-Path 'C:\users'"))


class AgentV11Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store=TaskStore(Path(self.tmp.name)/"tasks")
        self.task=new_task("在 C 盘创建计算器","local",[],None,"windows",20,60)
        self.store.save(self.task)
        self.executor=FakeExecutor(self.store,self.task)
        self.events=[]
        self.approvals=[]

    def run_agent(self,relay,choice="approve"):
        def approve(kind,message):
            self.approvals.append((kind,message))
            return choice
        runner=AgentRunner(self.task,self.store,relay,self.executor,
                           [{"id":"local","os":"windows","shell":"powershell"}],
                           Redactor(["dummy-test-key"]),lambda k,d:self.events.append((k,d)),
                           approve,threading.Event())
        runner.run()

    def test_repaired_command_requires_approval_even_if_readonly(self):
        relay=FakeRelay([lambda turn,prompt:legacy(LEGACY_COMMAND_FIXTURE,turn=turn),FINISH])
        with patch("ops_agent.core.is_readonly",return_value=True):
            self.run_agent(relay,choice="deny")
        self.assertEqual(self.executor.calls,[])
        self.assertEqual(self.task["steps"][0]["result"]["status"],"denied")
        self.assertEqual(self.task["invalid_streak"],0)
        self.assertEqual(self.task["status"],"finished")
        self.assertIn("已修复",self.approvals[0][1])
        self.assertIn(LEGACY_COMMAND_FIXTURE,self.approvals[0][1])

    def test_precise_error_is_fed_to_model_then_raw_command_runs(self):
        relay=FakeRelay([lambda turn,prompt:legacy(r"Test-Path 'C:\new\test'",turn=turn),
                         lambda turn,prompt:literal(LEGACY_COMMAND_FIXTURE,turn=turn),FINISH])
        self.run_agent(relay)
        self.assertIn("歧义转义",relay.prompts[1])
        self.assertEqual(self.executor.calls,[("execute","local",LEGACY_COMMAND_FIXTURE,"windows")])
        self.assertEqual(self.task["invalid_streak"],0)
        self.assertEqual(self.task["status"],"finished")

    def test_actual_http_roundtrip_repaired_json_then_multiline_code_and_report(self):
        prompts=[]
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):
                pass
            def do_POST(self):
                payload=json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8"))
                prompt=payload["prompt"]
                prompts.append(prompt)
                turn=re.search(r"本轮 turn_id 必须准确填写 ([a-f0-9]+)",prompt).group(1)
                index=len(prompts)
                if index==1:
                    response=legacy(LEGACY_COMMAND_FIXTURE,turn=turn,reason="核对 C 盘与 Python")
                elif index==2:
                    response=literal(PYTHON_SCRIPT,turn=turn,reason="写入计算器源码")
                else:
                    response=json.dumps({"turn_id":turn,"action":"finish","summary":"模拟中转测试完成。"},ensure_ascii=False)
                body=json.dumps({"ok":True,"request_id":str(index),"reply":response},ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type","application/json; charset=utf-8")
                self.send_header("Content-Length",str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        self.addCleanup(server.server_close)
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)

        relay=RelayClient("http://127.0.0.1:"+str(server.server_port),"dummy-test-key",5)
        self.run_agent(relay)
        self.assertEqual(self.executor.calls,[("execute","local",LEGACY_COMMAND_FIXTURE,"windows"),
                                             ("execute","local",PYTHON_SCRIPT,"windows")])
        self.assertEqual(len(prompts),3)
        self.assertIn("CPU 99%",prompts[1])
        self.assertEqual(len(self.approvals),2)
        self.assertIn("已修复",self.approvals[0][1])
        self.assertEqual(self.task["status"],"finished")
        self.assertTrue(self.store.path(self.task["id"]).with_suffix(".report.txt").exists())
        self.assertEqual(self.task["steps"][1]["action"]["command"],PYTHON_SCRIPT)

