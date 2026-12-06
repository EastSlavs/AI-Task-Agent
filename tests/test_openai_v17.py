"""The standard model transport retains the original agent tool protocol."""
import json
import os
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import tempfile
import threading
import unittest
from unittest.mock import patch
import re

from ops_agent.app import DesktopApp, DEFAULT_SETTINGS
from ops_agent.browser_protocol import ENGINES
from ops_agent.core import AgentRunner
from ops_agent.execution import ToolExecutor, local_system
from ops_agent.inventory import Redactor
from ops_agent.relay import (API_MODES, OpenAIClient, RelayClient, RelayFailure, make_model_client,
                             normalise_openai_url, normalise_url)
from ops_agent.tasks import TaskStore, new_task


def completion(content="中文回复", finish="stop", **extra):
    return {"id": "chatcmpl-test", "object": "chat.completion", "model": "test-model",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content, **extra},
                         "finish_reason": finish}]}


class TestServer:
    def __init__(self, testcase):
        self.seen = []
        self.models = ["test-model"]
        self.model_status = 200
        self.owner = "external"
        self.generate = lambda body: (200, completion())
        self.error = None
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send(self, status, value):
                data = json.dumps(value, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                owner.seen.append((self.path, self.headers.get("Authorization"), None, None))
                if self.path.endswith("/models"):
                    if owner.model_status != 200:
                        self.send(owner.model_status, {"error": {"code": "no_models", "message": "not supported"}})
                    else:
                        self.send(200, {"object": "list", "data": [
                            {"id": name, "object": "model", "owned_by": owner.owner} for name in owner.models]})
                elif self.path == "/health":
                    self.send(200, {"status": "ok", "state": "paused", "version": "1.8.0", "platform": "Gemini",
                                    "pause_reason": "protective pause"})
                else:
                    self.send(404, {"error": {"message": "not found"}})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8"))
                owner.seen.append((self.path, self.headers.get("Authorization"), body,
                                   self.headers.get("X-Expected-Turn-Id")))
                if owner.error == "redirect":
                    self.send_response(307)
                    self.send_header("Location", "/another")
                    self.end_headers()
                    return
                try:
                    status, result = owner.generate(body)
                    self.send(status, result)
                except Exception as exc:
                    owner.error = exc
                    self.send(500, {"error": {"code": "test_failed", "message": type(exc).__name__}})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
        self.thread.start()
        testcase.addCleanup(self.server.server_close)
        testcase.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}"


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.s = TestServer(self)
        self.client = OpenAIClient(self.s.url, "test-api-secret", 5, model="test-model")

    def test_base_url_paths_and_legacy_switch(self):
        for url, expected in (
                ("https://api.openai.com/", "https://api.openai.com/v1"),
                ("https://api.deepseek.com", "https://api.deepseek.com"),
                ("https://api.deepseek.com/chat/completions", "https://api.deepseek.com"),
                ("https://api.deepseek.com/v1/", "https://api.deepseek.com/v1"),
                ("https://gateway.example", "https://gateway.example"),
                ("http://127.0.0.1:1234/chat/completions", "http://127.0.0.1:1234"),
                ("https://generativelanguage.googleapis.com/v1beta/openai/", "https://generativelanguage.googleapis.com/v1beta/openai"),
                ("http://10.20.30.40:8765/ask", "http://10.20.30.40:8765/v1"),
                ("http://127.0.0.1:1234/v1/models", "http://127.0.0.1:1234/v1"),
                ("https://proxy.example/api/v1/chat/completions", "https://proxy.example/api/v1"),
                ("http://127.0.0.1:8765/prefix/ask", "http://127.0.0.1:8765/prefix/v1")):
            with self.subTest(url=url):
                self.assertEqual(normalise_openai_url(url), expected)
        self.assertEqual(normalise_url(self.s.url+"/v1"), self.s.url)
        self.assertEqual(normalise_url(self.s.url+"/ask"), self.s.url)

    def test_external_https_key_and_safe_address_validation(self):
        for url in ("http://api.example.com/v1", "https://user:pw@api.example/v1",
                    "https://api.example/v1?api_key=secret", "https://api.example:99999/v1",
                    "https://api.example/v1#fragment", "file:///tmp/x"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                OpenAIClient(url, "key")
        with self.assertRaises(ValueError):
            OpenAIClient("https://api.example/v1")
        with self.assertRaises(ValueError):
            OpenAIClient(self.s.url, "bad\r\nkey")
        self.assertIsInstance(make_model_client("openai", self.s.url, ""), OpenAIClient)
        self.assertIsInstance(make_model_client("legacy", self.s.url, "key"), RelayClient)

    def test_direct_chat_utf8_and_bearer_no_legacy_routes(self):
        turn = "abcdef123456"
        prompt = "中文\nBEGIN_COMMAND\n" + r"Test-Path 'C:\项目'" + "\nEND_COMMAND"
        result = self.client.ask(prompt, expected_turn_id=turn)
        self.assertEqual(result.text, "中文回复")
        self.assertEqual(result.request_id, "chatcmpl-test")
        path, key, body, got_turn = self.s.seen[-1]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(key, "Bearer test-api-secret")
        self.assertEqual(body, {"model": "test-model", "messages": [{"role": "user", "content": prompt}],
                                "stream": False})
        self.assertEqual(got_turn, turn)
        self.assertEqual(len(self.s.seen), 1)

    def test_discovery_does_not_charge_or_query_legacy_health_on_third_party(self):
        info = self.client.health()
        self.assertEqual(info["model_ids"], ["test-model"])
        self.assertEqual(info["protocol"], "openai")
        self.assertEqual(self.s.seen[0][0], "/v1/models")
        self.assertEqual(len(self.s.seen), 1)

    def test_our_relay_status_is_optional(self):
        self.s.owner = "local-relay"
        info = self.client.health()
        self.assertEqual(info["version"], "1.8.0")
        self.assertEqual(info["state"], "paused")
        self.assertEqual([x[0] for x in self.s.seen], ["/v1/models", "/health"])

    def test_sole_model_auto_selects_and_multiple_models_require_user_choice(self):
        auto = OpenAIClient(self.s.url, "secret", 5)
        self.assertEqual(auto.ask("x").text, "中文回复")
        self.assertEqual(auto.model_id, "test-model")
        self.assertEqual(len(self.s.seen), 2)
        self.s.models = ["one", "two"]
        multi = OpenAIClient(self.s.url, "secret", 5)
        with self.assertRaises(RelayFailure) as caught:
            multi.ask("x")
        self.assertEqual(caught.exception.code, "model_required")
        self.assertEqual(self.s.seen[-1][0], "/v1/models")

    def test_no_models_endpoint_still_allows_explicit_model(self):
        self.s.model_status = 404
        with self.assertRaises(RelayFailure):
            self.client.health()
        self.assertEqual(self.client.ask("x").text, "中文回复")

    def test_local_no_auth_and_no_proxy_leak(self):
        with patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:1", "https_proxy": "http://127.0.0.1:1",
                                     "no_proxy": "", "NO_PROXY": ""}):
            client = OpenAIClient(self.s.url, "", 5, model="test-model", use_proxy=True)
            self.assertEqual(client.ask("x").text, "中文回复")
        self.assertIsNone(self.s.seen[-1][1])

    def test_http_errors_are_standard_redacted_and_not_retried(self):
        self.s.generate = lambda b: (429, {"error": {"type": "rate_limit_error", "code": "rate_limit",
                                                     "message": "blocked test-api-secret"}})
        with self.assertRaises(RelayFailure) as caught:
            self.client.ask("x")
        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(caught.exception.code, "rate_limit")
        self.assertNotIn("test-api-secret", str(caught.exception))
        self.assertEqual(len(self.s.seen), 1)

    def test_no_redirect_to_other_endpoint(self):
        self.s.error = "redirect"
        with self.assertRaises(RelayFailure):
            self.client.ask("x")
        self.assertEqual(len(self.s.seen), 1)

    def test_partial_refused_or_unsolicited_tool_calls_are_never_executed(self):
        for result, code in (
                (completion(finish="length"), "incomplete_reply"),
                (completion(finish="content_filter"), "model_refusal"),
                (completion(None, refusal="无法处理"), "model_refusal"),
                (completion(None, finish="tool_calls", tool_calls=[{}]), "invalid_http_reply"),
                (completion("", finish=None), "invalid_http_reply"),
                ({"choices": [{"message": {"role": "assistant", "content": "x"}}]}, "invalid_http_reply"),
                (completion(""), "invalid_http_reply")):
            self.s.generate = lambda b: (200, result)
            before = len(self.s.seen)
            with self.subTest(code=code), self.assertRaises(RelayFailure) as caught:
                self.client.ask("x")
            self.assertEqual(caught.exception.code, code)
            self.assertEqual(len(self.s.seen), before+1)


class SettingsTests(unittest.TestCase):
    class Var:
        def __init__(self, value): self.value = value
        def get(self): return self.value

    def test_old_settings_keep_existing_key_address_and_selectable_legacy(self):
        app = DesktopApp.__new__(DesktopApp)
        app.settings = dict(DEFAULT_SETTINGS)
        values = {"url": "http://10.20.30.40:8765", "key": "saved-key",
                  "api_mode": API_MODES["openai"], "model_name": "", "api_proxy": False,
                  "relay_timeout": "390", "command_timeout": "60", "max_steps": "20",
                  "mode": "local", "auto": True, "browser_engine": ENGINES["auto"], "android_enabled": False}
        for field, value in values.items():
            setattr(app, field, self.Var(value))
        app.inventory_path = None
        app._remember_android_settings = lambda strict=False: None
        client = app._read_settings()
        self.assertIsInstance(client, OpenAIClient)
        self.assertEqual(client.base, "http://10.20.30.40:8765/v1")
        self.assertEqual(app.settings["api_key"], "saved-key")
        app.url.value = client.base
        app.api_mode.value = API_MODES["legacy"]
        client = app._read_settings()
        self.assertIsInstance(client, RelayClient)
        self.assertEqual(client.base, values["url"])


class AgentLoopTests(unittest.TestCase):
    def test_standard_api_runs_the_existing_agent_loop_with_real_local_command(self):
        if local_system().os != "linux":
            self.skipTest("Runs a benign local Linux diagnostic in the test environment.")
        server = TestServer(self)
        calls = []
        def answer(body):
            prompt = body["messages"][0]["content"]
            turn = re.search(r"本轮 turn_id 必须准确填写 ([a-f0-9]{12})", prompt).group(1)
            calls.append(prompt)
            if len(calls) == 1:
                text = json.dumps({"turn_id": turn, "action": "execute", "target": "local"}) + \
                    "\nBEGIN_COMMAND\nuname -s\nEND_COMMAND"
            else:
                assert "Linux" in prompt
                text = json.dumps({"turn_id": turn, "action": "finish"}) + \
                    "\nBEGIN_SUMMARY\n本机系统检查已完成。\nEND_SUMMARY"
            result = completion(text)
            result["id"] = "chatcmpl-step-" + str(len(calls))
            return 200, result
        server.generate = answer
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = TaskStore(root/"tasks")
            task = new_task("读取本机系统名称", "local", [], "", "linux", 5, 10)
            relay = OpenAIClient(server.url, "test-api-secret", 5, model="test-model")
            target = [{"id": "local", "name": "本机", "os": "linux", "shell": "bash"}]
            runner = AgentRunner(task, store, relay, ToolExecutor({}, root/"known_hosts", lambda _: False),
                target, Redactor(["test-api-secret"]), lambda *args: None, lambda *args: "approve",
                threading.Event(), auto_readonly=True)
            runner.run()
            self.assertEqual(task["status"], "finished", task.get("reason"))
            self.assertEqual(len(task["steps"]), 1)
            self.assertIn("Linux", task["steps"][0]["result"]["stdout"])
            self.assertNotIn("test-api-secret", "\n".join(calls))
            self.assertEqual(len(calls), 2)
            self.assertTrue(store.path(task["id"]).with_suffix(".report.txt").exists())


if __name__ == "__main__":
    unittest.main()
