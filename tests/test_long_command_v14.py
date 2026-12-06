"""Long local scripts and backwards compatible reply correlation."""
import base64
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
from pathlib import Path
import re
import shlex
import tempfile
import threading
import unittest
from unittest.mock import patch

from ops_agent.core import AgentRunner
from ops_agent.execution import (powershell_args,run_local_command,tool_result,
                                 local_system,_powershell_script)
from ops_agent.inventory import Redactor
from ops_agent.protocol import (parse_decision,build_prompt,DecisionError,
                                MAX_LOCAL_COMMAND_CHARS,MAX_SSH_COMMAND_CHARS,MAX_REPLY_CHARS)
from ops_agent.relay import RelayClient
from ops_agent.tasks import new_task,TaskStore
from test_agent import FakeRelay,FakeExecutor,FINISH,SERVER


def literal(body,turn="t1",target="local"):
    head=json.dumps({"turn_id":turn,"action":"execute","target":target},ensure_ascii=False)
    return head+"\nBEGIN_COMMAND\n"+body+"\nEND_COMMAND"


LONG_PS = "$path = 'C:/ExampleProject/test.txt'\r\n@'\r\n"+("中文 source line with quotes ' \" \\\\ and paths\r\n"*360)+"'@ | Set-Content -LiteralPath $path -Encoding UTF8"


class LongCommandTests(unittest.TestCase):
    def test_large_local_command_is_decoded_exactly(self):
        self.assertGreater(len(LONG_PS),8000)
        self.assertLess(len(LONG_PS),MAX_LOCAL_COMMAND_CHARS)
        data=parse_decision(literal(LONG_PS),"t1","local",{"local"},{},local_os="windows")
        self.assertEqual(data["command"],LONG_PS)

    def test_local_and_remote_limits_remain_explicit_and_bounded(self):
        for mode,target,limit in (("local","local",MAX_LOCAL_COMMAND_CHARS),
                                  ("ssh","remote",MAX_SSH_COMMAND_CHARS)):
            with self.subTest(mode=mode),self.assertRaisesRegex(DecisionError,str(limit)+" 字符限制"):
                parse_decision(literal("x"*(limit+1),target=target),"t1",mode,{target},
                               {target:{"os":"windows"}},local_os="windows")

    def test_remote_windows_non_bmp_payload_is_bounded(self):
        with self.assertRaisesRegex(DecisionError,"Unicode 编码"):
            parse_decision(literal("😀"*5000,target="remote"),"t1","ssh",{"remote"},{"remote":{"os":"windows"}},local_os="windows")

    def test_oversized_reply_reports_exact_length_and_split(self):
        with self.assertRaisesRegex(DecisionError,str(MAX_REPLY_CHARS)):
            parse_decision("x"*(MAX_REPLY_CHARS+1),"t1","local",{"local"},{},local_os="windows")

    def test_prompt_tells_model_how_to_split_long_project(self):
        task=new_task("重构计算器项目","local",[],None,"windows",20,60)
        prompt=build_prompt(task,"abc123",[{"id":"local","os":"windows"}])
        self.assertIn(str(MAX_LOCAL_COMMAND_CHARS)+" 字符",prompt)
        self.assertIn("按文件或独立操作拆成多个步骤",prompt)
        task=new_task("重构服务器项目","ssh",[SERVER],None,"windows",20,60)
        self.assertIn(str(MAX_SSH_COMMAND_CHARS)+" 字符",build_prompt(task,"abc123",[SERVER.public()]))

    def test_long_powershell_uses_small_loader_and_exact_utf8_file(self):
        paths=[]
        def fake_process(args,timeout):
            self.assertEqual(args[-2],"-EncodedCommand")
            self.assertLess(len(args[-1]),24000)
            loader=base64.b64decode(args[-1]).decode("utf-16-le")
            path=Path(re.search(r"ReadAllText\('((?:''|[^'])*)'",loader).group(1).replace("''","'"))
            paths.append(path)
            self.assertEqual(path.read_bytes().decode("utf-8"),_powershell_script(LONG_PS))
            self.assertIn("ScriptBlock",loader)
            self.assertNotIn("-ExecutionPolicy",args)
            return tool_result("ok",exit_code=0,stdout="LOCAL_FILE_OK")
        with patch("ops_agent.execution.run_process",side_effect=fake_process):
            result=run_local_command(LONG_PS,"windows",60)
        self.assertEqual(result["stdout"],"LOCAL_FILE_OK")
        self.assertFalse(paths[0].exists())

    def test_short_powershell_execution_unchanged(self):
        command="Get-Process"
        with patch("ops_agent.execution.run_process",return_value=tool_result("ok")) as process:
            run_local_command(command,"windows",10)
            process.assert_called_once_with(powershell_args(command),10)

    def test_large_local_bash_script_actually_runs_from_temp_file(self):
        if local_system().os!="linux":
            self.skipTest("Linux development host")
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/"out.txt"
            content="x"*26000
            command="cat > "+shlex.quote(str(path))+" <<'PAYLOAD_END'\n"+content+"\nPAYLOAD_END\n"
            result=run_local_command(command,"linux",10)
            self.assertEqual(result["status"],"ok",result)
            self.assertEqual(path.read_text(),content+"\n")


class HeaderAndAgentTests(unittest.TestCase):
    def test_http_header_keeps_original_ask_body_compatible(self):
        seen=[]
        class Server(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_POST(self):
                data=json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode())
                seen.append((data,self.headers.get("X-Expected-Turn-Id")))
                # Old servers only know the prompt JSON field.
                response=json.dumps({"ok":True,"request_id":str(len(seen)),"reply":"test"}).encode()
                self.send_response(200)
                self.send_header("Content-Length",str(len(response)))
                self.end_headers()
                self.wfile.write(response)
        http=ThreadingHTTPServer(("127.0.0.1",0),Server)
        self.addCleanup(http.server_close)
        threading.Thread(target=http.serve_forever,daemon=True).start()
        self.addCleanup(http.shutdown)
        client=RelayClient("http://127.0.0.1:"+str(http.server_port),"dummy-test",5)
        self.assertEqual(client.ask("hi",expected_turn_id="abcdef123456").text,"test")
        self.assertEqual(client.ask("old style").text,"test")
        self.assertEqual(seen,[({"prompt":"hi"},"abcdef123456"),({"prompt":"old style"},None)])

    def test_agent_accepts_large_command_on_first_response_and_finishes(self):
        with tempfile.TemporaryDirectory() as folder:
            store=TaskStore(Path(folder)/"tasks")
            task=new_task("拆分计算器模块","local",[],None,"windows",20,60)
            store.save(task)
            relay=FakeRelay([lambda turn,prompt:literal(LONG_PS,turn),FINISH])
            executor=FakeExecutor(store,task)
            logs=[]
            runner=AgentRunner(task,store,relay,executor,[{"id":"local","os":"windows"}],
                               Redactor(),lambda k,d:logs.append((k,d)),lambda *_:"approve",
                               threading.Event(),auto_all=True)
            runner.run()
            self.assertEqual(relay.requests,2)
            self.assertEqual(executor.calls,[("execute","local",LONG_PS,"windows")])
            self.assertEqual(task["invalid_streak"],0)
            self.assertEqual(task["status"],"finished")
            self.assertEqual(task["steps"][0]["action"]["command"],LONG_PS)
            self.assertTrue(any(k=="log" and "收到 AI 回复" in d["message"] for k,d in logs))


if __name__=="__main__":
    unittest.main()

