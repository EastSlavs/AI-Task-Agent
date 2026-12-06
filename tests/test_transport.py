import base64
from collections import deque
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import zipfile

from ops_agent.execution import (is_readonly,powershell_args,run_process,run_channel,
                                 ToolExecutor,SystemInfo,tool_result)
from ops_agent.inventory import load_inventory,resolve_targets,InventoryError,Server,Redactor
from ops_agent.protocol import parse_decision,DecisionError,build_prompt
from ops_agent.relay import RelayClient,RelayFailure
from ops_agent.tasks import new_task,verify_targets


class InventoryAndProtocolTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.file=self.root/"servers.txt"
        self.rows=[
            {"id":"node-a","name":"业务主机","ip":"192.0.2.10","user":"root","password":"password-example","os":"linux"},
            {"id":"node-b","host":"192.0.2.20","username":"ubuntu","key_file":"keys/id_ed25519","os":"auto"}
        ]
        self.file.write_text(json.dumps({"servers":self.rows},ensure_ascii=False),encoding="utf-8-sig")

    def test_import_password_and_relative_key(self):
        servers=load_inventory(self.file)
        self.assertEqual(servers["node-a"].password,"password-example")
        self.assertEqual(servers["node-b"].key_file,str(self.root/"keys/id_ed25519"))
        self.assertNotIn("password",servers["node-a"].public())
        self.assertNotIn("key_file",servers["node-b"].public())

    def test_automatic_ip_matching_and_explicit_multi_selection(self):
        servers=load_inventory(self.file)
        self.assertEqual([s.id for s in resolve_targets("排查192.0.2.10的CPU",[],servers)],["node-a"])
        self.assertEqual([s.id for s in resolve_targets("查服务器",["node-b","node-a"],servers)],["node-b","node-a"])
        self.assertEqual([s.id for s in resolve_targets("检查业务主机",[],servers)],["node-a"])

    def test_ambiguous_target_requires_selection(self):
        servers=load_inventory(self.file)
        with self.assertRaises(InventoryError):
            resolve_targets("帮我查服务器",[],servers)

    def test_duplicate_inventory_ids_rejected(self):
        self.file.write_text(json.dumps(self.rows+[self.rows[0]]),encoding="utf-8")
        with self.assertRaises(InventoryError):
            load_inventory(self.file)

    def test_resume_cannot_switch_account_or_host(self):
        servers=load_inventory(self.file)
        task=new_task("测试","ssh",[servers["node-a"]],self.file,"windows",20,60)
        self.assertEqual(set(verify_targets(task,servers)),{"node-a"})
        changed=Server("node-a","业务主机","192.0.2.99",22,"root","linux",password="x")
        with self.assertRaises(ValueError):
            verify_targets(task,{"node-a":changed})

    def test_parse_json_and_markdown_fence(self):
        data={"turn_id":"t1","action":"execute","target":"local","command":"Get-Process"}
        raw=json.dumps(data)
        self.assertEqual(parse_decision(raw,"t1","local",{"local"},{}),data)
        self.assertEqual(parse_decision("```json\n"+raw+"\n```","t1","local",{"local"},{}),data)

    def test_invalid_actions_never_escape_allowed_targets(self):
        invalid=[
            '{"turn_id":"old","action":"execute","target":"local","command":"uptime"}',
            '{"turn_id":"t1","action":"execute","target":"foreign","command":"uptime"}',
            '{"turn_id":"t1","action":"execute","target":"local","command":"uptime","shell":"cmd"}',
            '{"turn_id":"t1","action":"execute","action":"finish","summary":"x"}',
            '[{"turn_id":"t1","action":"finish","summary":"x"}]',
            '{"turn_id":"t1","action":"finish","summary":""}',
            'text {"turn_id":"t1","action":"finish","summary":"x"}'
        ]
        for text in invalid:
            with self.subTest(text=text),self.assertRaises(DecisionError):
                parse_decision(text,"t1","local",{"local"},{})

    def test_remote_requires_connection_first(self):
        raw=json.dumps({"turn_id":"t1","action":"execute","target":"node-a","command":"uptime"})
        with self.assertRaises(DecisionError):
            parse_decision(raw,"t1","ssh",{"node-a"},{})
        self.assertEqual(parse_decision(raw,"t1","ssh",{"node-a"},{"node-a":{"os":"linux"}})["target"],"node-a")

    def test_prompt_does_not_include_login_data(self):
        servers=load_inventory(self.file)
        task=new_task("检查CPU","ssh",[servers["node-a"]],self.file,"windows",20,60)
        prompt=build_prompt(task,"abc123",[servers["node-a"].public()])
        self.assertNotIn("password-example",prompt)
        self.assertNotIn('"username"',prompt)
        self.assertIn("abc123",prompt)

    def test_redaction(self):
        redactor=Redactor(["super-secret","key-file-path"])
        value=redactor.text("token super-secret key-file-path Bearer other-token")
        self.assertNotIn("super-secret",value)
        self.assertNotIn("key-file-path",value)
        self.assertNotIn("other-token",value)


class CommandTests(unittest.TestCase):
    def test_readonly_linux_diagnostics(self):
        for cmd in ("uptime","free -h","top -b -n 1","ps -eo pid,comm,%cpu --sort=-%cpu | head -20",
                    "journalctl -u nginx -n 50 --no-pager","systemctl status nginx --no-pager",
                    "tail -n 100 /var/log/nginx/error.log","ss -tulpen","ip addr show"):
            with self.subTest(cmd=cmd):
                self.assertTrue(is_readonly(cmd,"linux"))

    def test_linux_mutation_and_shell_escape_need_confirmation(self):
        for cmd in ("rm -rf /tmp/test","systemctl restart nginx","uptime; reboot",
                    "ps aux | head -20 > /tmp/output","echo $(whoami)","ss -K",
                    "hostname newname","journalctl --vacuum-time=1d","sar -o /tmp/stats 1 2",
                    "grep root ../../etc/shadow","cat /proc/1/environ","ssh other uptime"):
            with self.subTest(cmd=cmd):
                self.assertFalse(is_readonly(cmd,"linux"))

    def test_readonly_windows_diagnostics(self):
        for cmd in ("Get-Process | Sort-Object CPU -Descending | Select-Object -First 5 Name,Id,CPU",
                    "Get-CimInstance -ClassName Win32_OperatingSystem","Get-Service -Name nginx",
                    "Get-NetTCPConnection","ipconfig /all","Get-WinEvent -LogName System -MaxEvents 10"):
            with self.subTest(cmd=cmd):
                self.assertTrue(is_readonly(cmd,"windows"))

    def test_windows_mutation_remote_parameter_and_script_need_confirmation(self):
        for cmd in ("Remove-Item C:\\Temp\\example.txt","Restart-Service nginx","Get-Process | Stop-Process",
                    "Get-CimInstance -ClassName Win32_Process -ComputerName other",
                    "Get-WmiObject -Class Win32_Process -Comp other",
                    "Get-Process; Stop-Service nginx","Get-Process | Where-Object {$_.CPU -gt 5}",
                    "ipconfig /flushdns","Invoke-Expression 'whoami'"):
            with self.subTest(cmd=cmd):
                self.assertFalse(is_readonly(cmd,"windows"))

    def test_powershell_command_uses_utf16le_and_utf8_output(self):
        command='Get-Process | Select-Object -First 3'
        argv=powershell_args(command)
        self.assertEqual(argv[0],"powershell.exe")
        decoded=base64.b64decode(argv[-1]).decode("utf-16-le")
        self.assertIn(command,decoded)
        self.assertIn("OutputEncoding",decoded)

    def test_local_subprocess_captures_utf8_and_exit_code(self):
        result=run_process([sys.executable,"-c","import sys; print('中文结果'); print('stderr',file=sys.stderr); sys.exit(7)"],5)
        self.assertEqual(result["status"],"error")
        self.assertEqual(result["exit_code"],7)
        self.assertIn("中文结果",result["stdout"])
        self.assertIn("stderr",result["stderr"])

    def test_local_process_timeout_is_unknown(self):
        result=run_process([sys.executable,"-c","import time; time.sleep(10)"],.15)
        self.assertEqual(result["status"],"unknown")
        self.assertTrue(result["uncertain"])

    def test_large_output_is_bounded(self):
        result=run_process([sys.executable,"-c","print('BEGIN');print('x'*200000);print('END')"],5)
        self.assertTrue(result["truncated"])
        self.assertIn("BEGIN",result["stdout"])
        self.assertIn("END",result["stdout"])
        self.assertLess(len(result["stdout"]),100000)


class FakeChannel:
    def __init__(self, stdout=(b"hello",), stderr=(b"note",), code=0):
        self.out=deque(stdout)
        self.err=deque(stderr)
        self.code=code
        self.closed=False
        self.eof_received=True
        self.commands=[]
    def settimeout(self,value):
        pass
    def exec_command(self,command):
        self.commands.append(command)
    def shutdown_write(self):
        pass
    def recv_ready(self):
        return bool(self.out)
    def recv_stderr_ready(self):
        return bool(self.err)
    def recv(self,count):
        return self.out.popleft()
    def recv_stderr(self,count):
        return self.err.popleft()
    def exit_status_ready(self):
        return True
    def recv_exit_status(self):
        assert not self.out and not self.err
        return self.code
    def close(self):
        self.closed=True


def fake_client(channel):
    transport=SimpleNamespace(is_active=lambda:True,open_session=lambda timeout:channel)
    return SimpleNamespace(get_transport=lambda:transport)


class SshTests(unittest.TestCase):
    def test_channel_drains_both_streams_before_exit_status(self):
        channel=FakeChannel(stdout=(b"abc",b"def"),stderr=(b"1",b"2"),code=4)
        result=run_channel(fake_client(channel),"uptime",5)
        self.assertEqual(result["stdout"],"abcdef")
        self.assertEqual(result["stderr"],"12")
        self.assertEqual(result["exit_code"],4)
        self.assertEqual(channel.commands,["uptime"])
        self.assertTrue(channel.closed)

    def test_missing_exit_status_is_uncertain(self):
        result=run_channel(fake_client(FakeChannel(code=-1)),"uptime",5)
        self.assertTrue(result["uncertain"])

    def test_stalled_ssh_exec_acknowledgement_times_out(self):
        channel=FakeChannel()
        block=threading.Event()
        channel.exec_command=lambda command:block.wait(5)
        def close():
            channel.closed=True
            block.set()
        channel.close=close
        result=run_channel(fake_client(channel),"uptime",.1)
        self.assertTrue(result["uncertain"])
        self.assertTrue(channel.closed)

    def test_auto_detects_linux_or_windows(self):
        executor=ToolExecutor({},Path(tempfile.gettempdir())/"unused",lambda _:False)
        with patch("ops_agent.execution.run_channel",return_value=tool_result("ok",stdout="Linux\n")):
            self.assertEqual(executor._detect_system(None,"auto"),SystemInfo("linux","bash"))
        with patch("ops_agent.execution.run_channel",side_effect=[
                tool_result("error"),tool_result("ok",stdout="Win32NT\n")]):
            self.assertEqual(executor._detect_system(None,"auto"),SystemInfo("windows","powershell"))

    def test_remote_linux_and_windows_commands_are_wrapped_for_correct_shell(self):
        with tempfile.TemporaryDirectory() as folder:
            for os_type,expected in (("linux","bash"),("windows","powershell")):
                server=Server("s","Server","example",22,"root",os_type,password="secret")
                executor=ToolExecutor({"s":server},Path(folder)/"known",lambda _:False)
                channel=FakeChannel(stdout=(b"ok",),stderr=())
                client=fake_client(channel)
                executor.connections["s"]=(client,SystemInfo(os_type,expected))
                result=executor.execute("s","Get-Process" if os_type=="windows" else "uptime",os_type)
                self.assertEqual(result["status"],"ok")
                if os_type=="linux":
                    self.assertIn("bash --noprofile --norc -c",channel.commands[0])
                else:
                    self.assertTrue(channel.commands[0].startswith("powershell.exe "))
                    self.assertIn("-EncodedCommand",channel.commands[0])

    def test_password_and_key_configuration_are_used_by_ssh_client(self):
        calls=[]
        class Client:
            def load_system_host_keys(self):
                pass
            def load_host_keys(self,path):
                pass
            def set_missing_host_key_policy(self,policy):
                self.policy=policy
            def connect(self,**kwargs):
                calls.append(kwargs)
            def close(self):
                pass
        module=SimpleNamespace(SSHClient=Client,MissingHostKeyPolicy=object,SSHException=RuntimeError)
        with tempfile.TemporaryDirectory() as folder,patch.dict(sys.modules,{"paramiko":module}):
            key=Path(folder)/"test-key"
            key.write_text("dummy")
            password_server=Server("s1","One","192.0.2.10",22,"root","linux",password="pw")
            key_server=Server("s2","Two","192.0.2.20",2222,"ubuntu","linux",key_file=str(key),passphrase="phrase")
            executor=ToolExecutor({},Path(folder)/"known",lambda _:True)
            executor._open_client(password_server)
            executor._open_client(key_server)
        self.assertEqual(calls[0]["password"],"pw")
        self.assertEqual(calls[0]["hostname"],"192.0.2.10")
        self.assertEqual(calls[1]["key_filename"],str(key))
        self.assertEqual(calls[1]["passphrase"],"phrase")
        self.assertEqual(calls[1]["port"],2222)
        self.assertTrue(all(not c["look_for_keys"] and not c["allow_agent"] for c in calls))


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.seen=[]
        self.reply_mode="ok"
        owner=self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):
                pass
            def _send(self,status,value):
                data=json.dumps(value,ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type","application/json")
                self.send_header("Content-Length",str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            def do_GET(self):
                owner.seen.append((self.path,self.headers.get("Authorization")))
                self._send(200,{"status":"ok","version":"1.4.0","state":"idle"})
            def do_POST(self):
                raw=self.rfile.read(int(self.headers["Content-Length"]))
                owner.seen.append((self.path,self.headers.get("Authorization"),json.loads(raw.decode("utf-8"))))
                if owner.reply_mode=="error":
                    self._send(503,{"detail":{"code":"window_changed","message":"浏览器窗口切换"}})
                elif owner.reply_mode=="redirect":
                    self.send_response(302)
                    self.send_header("Location","/elsewhere")
                    self.end_headers()
                elif owner.reply_mode=="missing":
                    self._send(200,{"ok":True,"reply":"缺少请求ID"})
                else:
                    self._send(200,{"ok":True,"request_id":"test-1","reply":"中文回复","elapsed_seconds":1.2})
        self.server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.client=RelayClient(f"http://127.0.0.1:{self.server.server_port}/ask","test-key",5)

    def test_real_http_utf8_bearer_and_health(self):
        self.assertEqual(self.client.health()["version"],"1.4.0")
        reply=self.client.ask("MCP 是什么？")
        self.assertEqual(reply.text,"中文回复")
        self.assertEqual(self.seen[-1],("/ask","Bearer test-key",{"prompt":"MCP 是什么？"}))

    def test_server_error_is_not_a_successful_reply(self):
        self.assertEqual(self.client.ask("第一次").text,"中文回复")
        self.reply_mode="error"
        with self.assertRaises(RelayFailure) as caught:
            self.client.ask("第二次")
        self.assertEqual(caught.exception.code,"window_changed")
        self.assertEqual(caught.exception.status,503)

    def test_missing_request_id_is_rejected(self):
        self.reply_mode="missing"
        with self.assertRaises(RelayFailure):
            self.client.ask("测试")

    def test_redirect_is_not_followed_with_token(self):
        self.reply_mode="redirect"
        with self.assertRaises(RelayFailure):
            self.client.ask("测试")
        self.assertEqual(len(self.seen),1)


class LauncherTests(unittest.TestCase):
    def test_windows_launcher_contains_relocatable_python_entry(self):
        from tools.create_launcher import build_launcher
        with tempfile.TemporaryDirectory() as folder:
            path=build_launcher(folder)
            self.assertEqual(path.name,"AITaskAgent.exe")
            data=path.read_bytes()
            self.assertTrue(data.startswith(b"MZ"))
            self.assertIn(b"#!<launcher_dir>\\.venv\\Scripts\\pythonw.exe\n",data)
            self.assertTrue((Path(folder)/"LAUNCHER-LICENSE.txt").is_file())
            with zipfile.ZipFile(path) as archive:
                compile(archive.read("__main__.py"),"__main__.py","exec")

    def test_windows_launcher_without_vendored_license(self):
        from tools import create_launcher as launcher
        license_data=(launcher.ROOT/"LAUNCHER-LICENSE.txt").read_bytes()
        stub_data=(launcher.STUB/"w64.exe").read_bytes()
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)/"project"
            stub=Path(folder)/"distlib"
            root.mkdir()
            stub.mkdir()
            (stub/"w64.exe").write_bytes(stub_data)
            (root/"LAUNCHER-LICENSE.txt").write_bytes(license_data)
            self.assertFalse((stub/"LICENSE.txt").exists())
            with patch.object(launcher,"ROOT",root), patch.object(launcher,"STUB",stub):
                path=launcher.build_launcher(root)
                external=launcher.build_launcher(root/"output")
            self.assertTrue(path.read_bytes().startswith(b"MZ"))
            self.assertTrue(external.is_file())
            self.assertEqual((root/"LAUNCHER-LICENSE.txt").read_bytes(),license_data)
            self.assertEqual((external.parent/"LAUNCHER-LICENSE.txt").read_bytes(),license_data)

    def test_missing_project_launcher_license_fails_before_writing_exe(self):
        from tools import create_launcher as launcher
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            with patch.object(launcher,"ROOT",root):
                with self.assertRaises(FileNotFoundError):
                    launcher.build_launcher(root)
            self.assertFalse((root/"AITaskAgent.exe").exists())
