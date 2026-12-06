"""Real browser smoke test on a harmless loopback fixture, using a temp profile.

python tools/browser_smoke_test.py --engine edge
python tools/browser_smoke_test.py --serve --port 8766
"""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import sys
import tempfile
import threading
import uuid
from urllib.parse import urlsplit

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from ops_agent.browser import BrowserExecutor, OBSERVATION_LIMIT
from ops_agent.browser_protocol import ENGINES

FIXTURE=Path(__file__).with_name("browser_fixture.html")
CONTENT=b"AI Agent browser fixture download.\n"


class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def do_GET(self):
        path=urlsplit(self.path).path
        if path=="/download":
            body=CONTENT
            self.send_response(200)
            self.send_header("Content-Type","application/octet-stream")
            self.send_header("Content-Disposition",'attachment; filename="browser-test.txt"')
        elif path=="/":
            body=FIXTURE.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type","text/html; charset=utf-8")
        else:
            self.send_error(404)
            return
        self.send_header("Content-Length",str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def element(state,label):
    match=re.search(r"\[(e[a-f0-9]{12}-\d+)\][^\n]*"+re.escape(label),state)
    if not match:
        raise AssertionError(f"Missing visible element {label!r}:\n{state}")
    return match.group(1)


def test(url,engine,headless,executable,no_sandbox):
    # Auto-approval is LIMITED to this known loopback fixture in the smoke
    # test. The actual desktop client continues to require normal approval.
    approvals=[]
    def approve(kind,message):
        approvals.append(kind)
        if kind=="browser_origin" and f"站点:{url.rstrip('/')}" not in message.replace("：",":"):
            return "deny"
        return "approve"
    with tempfile.TemporaryDirectory(prefix="ai-agent-browser-test-") as tmp:
        root=Path(tmp)
        browser=BrowserExecutor(root,uuid.uuid4().hex,engine,approve=approve,
                               timeout=30,headless=headless,executable_path=executable,
                               test_no_sandbox=no_sandbox)
        counter=0
        def run(tool,args=None):
            nonlocal counter
            result=browser.execute({"turn_id":uuid.uuid4().hex[:12],"action":"browser",
                "target":"browser","tool":tool,"args":args or {}},
                auto_readonly=True,auto_all=True)
            if result["status"]!="ok":
                raise RuntimeError(f"{tool}: {result.get('browser_error')}: {result['note']}")
            state=result["browser_observation"]
            assert len(state)<=OBSERVATION_LIMIT
            for marker in ("PRIVATE_INPUT_SENTINEL","PRIVATE_PASSWORD_SENTINEL",
                    "PRIVATE_HIDDEN_SENTINEL","PRIVATE_CSS_HIDDEN_SENTINEL",
                    "PRIVATE_EDITABLE_SENTINEL"):
                assert marker not in state, f"Sensitive/hidden fixture text returned: {marker}"
            counter+=1
            print(f"PASS {counter:02d} {tool}")
            return state

        try:
            state=run("browser_open",{"url":url})
            assert "浏览器功能测试页" in state
            own=element(state,"测试内容")
            state=run("browser_input",{"element_id":own,"text":"实际浏览器输入测试"})
            stale=browser.execute({"turn_id":uuid.uuid4().hex[:12],"action":"browser",
                "target":"browser","tool":"browser_input","args":{"element_id":own,"text":"should fail"}},
                auto_all=True)
            assert stale.get("browser_error")=="browser_stale_element", stale
            print("PASS stale ID protection")
            state=run("browser_read")
            state=run("browser_select",{"element_id":element(state,"分类"),"label":"乙"})
            state=run("browser_click",{"element_id":element(state,"提交测试")})
            assert "FORM_SUBMITTED" in state
            state=run("browser_download",{"element_id":element(state,"下载测试文件")})
            file=root/"browser_downloads"/browser.task_id/"browser-test.txt"
            assert file.read_bytes()==CONTENT
            state=run("browser_read",{"scope":"page","query":"END_EVIDENCE_2026"})
            assert "END_EVIDENCE_2026" in state
            state=run("browser_scroll",{"direction":"bottom"})
            assert "END_EVIDENCE_2026" in state
            run("browser_open",{"url":url+"?page=second","new_tab":True})
            state=run("browser_tabs",{"operation":"list"})
            assert "标签页列表" in state
            assert approvals.count("browser_origin")==1
            assert approvals.count("browser_action")>=2 # submit and download
            run("browser_close")
            print("ALL REAL BROWSER CHECKS PASSED")
        finally:
            browser.close()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine",choices=ENGINES,default="auto")
    parser.add_argument("--serve",action="store_true",help="Only serve fixture for Agent UI task")
    parser.add_argument("--port",type=int,default=8766)
    parser.add_argument("--headless",action="store_true")
    parser.add_argument("--executable",help="Optional local browser executable for testing")
    parser.add_argument("--test-no-sandbox",action="store_true",help="Headless local fixture test only")
    args=parser.parse_args()
    server=ThreadingHTTPServer(("127.0.0.1",args.port if args.serve else 0),Handler)
    url=f"http://127.0.0.1:{server.server_port}/"
    print("Local test page: "+url,flush=True)
    if args.serve:
        print("Leave this window open. Stop with Ctrl+C.",flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0
    thread=threading.Thread(target=server.serve_forever,daemon=True)
    thread.start()
    try:
        test(url,args.engine,args.headless,args.executable,args.test_no_sandbox)
        return 0
    except Exception as exc:
        print("FAIL:",exc,file=sys.stderr)
        return 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


if __name__=="__main__":
    sys.exit(main())
