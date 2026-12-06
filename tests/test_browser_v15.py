"""V1.5 protocol, real executor control flow, checkpoints and HTTP tests.

The page/context double implements the asynchronous Playwright boundary.
It does not claim to verify a real browser; run tools/browser_smoke_test.py
on a machine with a Chromium-based browser for that additional check.
"""
import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import tempfile
import threading
from types import SimpleNamespace
import unittest
import uuid

from ops_agent.browser import (BrowserExecutor, format_observation, protective_click,
                               safe_download_name, MAX_DOWNLOAD_BYTES)
from ops_agent.browser_protocol import (TOOLS, validate_browser_action, BrowserValidationError,
    origin_of, public_url, browser_action_for_record, OBSERVATION_LIMIT, protect_text)
from ops_agent.browser_dom import ELEMENT_META_JS, PAGE_SCROLL_JS
from ops_agent.core import AgentRunner
from ops_agent.execution import tool_result
from ops_agent.inventory import Redactor
from ops_agent.protocol import parse_decision, build_prompt, DecisionError
from ops_agent.relay import OpenAIClient, RelayClient
from ops_agent.tasks import new_task, TaskStore
from test_agent import FakeRelay, FakeExecutor, FINISH

TURN="abcdef123456"
REF="e0123456789ab-1"
URL="https://local.test/"
OTHER="https://elsewhere.test/"
TARGETS=[{"id":"local","name":"本机","os":"linux","shell":"bash"}]


def action(tool,args=None,**extra):
    return {"turn_id":TURN,"action":"browser","target":"browser","tool":tool,
            "args":args if args is not None else {},**extra}


def metadata(label,tag="button",**extra):
    return {"tag":tag,"type":"","role":"link" if tag=="a" else "button",
            "label":label,"rendered":True,"in_view":True,"actionable":True,
            "editable":False,"sensitive":False,"disabled":False,"readonly":False,
            "href":"","form_action":"","has_form":False,"submit":False,
            "download":False,"target":"","inline_action":False,"checked":None,
            "options":[],"multiple":False,"href_too_long":False,
            "form_action_too_long":False,"scrollable":False,**extra}


class Handle:
    def __init__(self,value):
        self.value=value

    async def json_value(self):
        return self.value

    async def get_properties(self):
        if isinstance(self.value,list):
            return {str(i): (v if isinstance(v,Handle) else Handle(v))
                    for i,v in enumerate(self.value)}
        return {k:(v if isinstance(v,Handle) else Handle(v)) for k,v in self.value.items()}

    def as_element(self):
        return None

    async def dispose(self):
        pass


class Element(Handle):
    def __init__(self,page,meta):
        super().__init__(meta)
        self.page=page
        self.meta=meta
        self.attached=True
        self.fail_click=False

    def as_element(self):
        return self

    async def evaluate(self,js,args=None):
        if js==ELEMENT_META_JS:
            return dict(self.meta) if self.attached else None
        self.page.calls.append(("element_scroll",args))

    async def evaluate_handle(self,js,opts):
        return self.page.bundle(opts,[self])

    async def click(self,**kwargs):
        self.page.calls.append(("click",self.meta["label"]))
        if self.fail_click:
            raise TimeoutError("not safe to replay")
        if self.meta["download"]:
            self.page.emit("download",self.page.download)
        if self.meta["href"] and not self.meta["download"]:
            self.page.url=self.meta["href"]
        self.page.text="AFTER_CLICK "+self.meta["label"]

    async def fill(self,text,**kwargs):
        self.page.calls.append(("fill",self.meta["label"],text))
        self.page.filled=text
        self.page.text="INPUT_RECEIVED"

    async def select_option(self,label,**kwargs):
        self.page.calls.append(("select",self.meta["label"],label))
        self.meta["options"]=[{**item,"selected":item["label"]==label}
                              for item in self.meta["options"]]
        return [label]


class Download:
    def __init__(self,path):
        self.file=path
        self.suggested_filename="..\\report.txt"
        self.cancelled=False

    async def path(self):
        return str(self.file)

    async def cancel(self):
        self.cancelled=True


class ExpectDownload:
    def __init__(self,page):
        self.page=page

    async def __aenter__(self):
        return self

    async def __aexit__(self,*args):
        return False

    @property
    def value(self):
        async def value():
            return self.page.download
        return value()


class Page:
    def __init__(self,context):
        self.context=context
        self.url="about:blank"
        self.closed=False
        self.frames=[object()]
        self.events={}
        self.calls=[]
        self.text="BEFORE_FIRST_ACTION\n"+"页面内容 " * 20
        self.filled=None
        self.redirect=None
        self.read_count=0
        self.scroll_y=0
        self.download=Download(context.download_file)
        self.elements=[
            Element(self,metadata("普通搜索",tag="input",type="text",role="textbox",editable=True)),
            Element(self,metadata("密码",tag="input",type="password",role="textbox",
                                  editable=True,sensitive=True)),
            Element(self,metadata("提交表单",submit=True,has_form=True,
                                  form_action=URL+"submit")),
            Element(self,metadata("继续阅读",tag="a",href=URL+"next")),
            Element(self,metadata("分类",tag="select",role="combobox",
                                  options=[{"label":"甲","selected":True},{"label":"乙","selected":False}])),
            Element(self,metadata("获取文件",tag="a",href=URL+"report",download=True)),
            Element(self,metadata("文章",tag="main",role="region",actionable=False,scrollable=True)),
        ]

    def on(self,event,callback):
        self.events.setdefault(event,[]).append(callback)

    def emit(self,event,*args):
        for callback in self.events.get(event,[]):
            callback(*args)

    def is_closed(self):
        return self.closed

    async def close(self):
        self.closed=True

    async def bring_to_front(self):
        self.calls.append(("front",))

    async def goto(self,url,**kwargs):
        self.url=self.redirect or url
        self.calls.append(("goto",url))
        return SimpleNamespace(status=200)

    async def go_back(self,**kwargs):
        self.url=URL
        self.calls.append(("back",))

    async def reload(self,**kwargs):
        self.calls.append(("reload",))

    async def title(self):
        return "本地测试页面"

    def bundle(self,opts,items=None):
        self.read_count+=1
        items=self.elements if items is None else items
        items=[el for el in items if el.attached and el.meta["rendered"] and
               (opts["scope"]!="visible" or el.meta["in_view"]) and
               (not opts["query"] or opts["query"].lower() in el.meta["label"].lower())]
        count=len(items)
        offset=opts["element_offset"]
        limit=opts["max_elements"]
        items=items[offset:offset+limit]
        content=self.text if not opts["query"] else "\n".join(
            line for line in self.text.splitlines() if opts["query"].lower() in line.lower())
        start=opts["offset"]
        text=content[start:start+opts["text_budget"]]
        return Handle({"items":[dict(el.meta) for el in items],
            "nodes":items,"text":text,"next_offset":start+len(text),
            "more_text":start+len(text)<len(content),"more_elements":offset+len(items)<count,
            "scan_limited":False,"scroll_y":self.scroll_y,
            "viewport_height":850,"document_height":3000})

    async def evaluate_handle(self,js,opts):
        return self.bundle(opts)

    async def evaluate(self,js,args):
        assert js==PAGE_SCROLL_JS
        self.calls.append(("scroll",args))
        self.scroll_y=100 if args["direction"]=="down" else 0

    def expect_download(self,**kwargs):
        return ExpectDownload(self)


class Context:
    def __init__(self,folder):
        self.pages=[]
        self.events={}
        self.closed=False
        self.download_file=folder/"test-download.bin"
        self.download_file.write_bytes(b"test file")
        self.pages.append(Page(self))

    def on(self,event,callback):
        self.events[event]=callback

    def set_default_timeout(self,timeout):
        pass

    def set_default_navigation_timeout(self,timeout):
        pass

    async def new_page(self):
        page=Page(self)
        self.pages.append(page)
        if "page" in self.events:
            self.events["page"](page)
        return page

    async def close(self):
        self.closed=True
        for page in self.pages:
            await page.close()
        if "close" in self.events:
            self.events["close"]()


def find_id(state,label):
    result=re.search(r"\[(e[a-f0-9]{12}-\d+)\][^\n]*"+re.escape(label),state)
    if not result:
        raise AssertionError(f"Missing element {label!r}: {state}")
    return result.group(1)


class ProtocolTests(unittest.TestCase):
    def test_disabled_browser_is_rejected(self):
        with self.assertRaises(DecisionError):
            parse_decision(json.dumps(action("browser_open",{"url":URL})),
                           TURN,"local",{"local"},{})

    def test_enabled_browser_strict_parsing(self):
        result=parse_decision(json.dumps(action("browser_read")),
                              TURN,"ssh",{"node-a"},{},browser_enabled=True)
        self.assertEqual(result["args"]["scope"],"visible")
        self.assertEqual(result["args"]["max_chars"],4200)
        self.assertEqual(result["target"],"browser")

    def test_disallow_unsafe_urls_and_embedded_credentials(self):
        for url in ("file:///C:/secret","javascript:alert(1)","chrome://settings",
                    "http://user:pass@local.test/","https://local.test/?access_token=abc",
                    "https://local.test/?%61pi_key=abc","https://local.test/\n",
                    "http://local.test:99999","https://local.test\\elsewhere.test"):
            with self.subTest(url=url),self.assertRaises(BrowserValidationError):
                validate_browser_action(action("browser_open",{"url":url}))

    def test_origin_canonical_ports_and_masked_url(self):
        self.assertEqual(origin_of("https://LOCAL.test:443/x"),"https://local.test")
        self.assertEqual(origin_of("http://127.0.0.1:1234/"),"http://127.0.0.1:1234")
        url=public_url(URL+"path?query=secret#fragment")
        self.assertNotIn("secret",url)
        self.assertNotIn("fragment",url)
        self.assertEqual(public_url(url),url)

    def test_disallow_arbitrary_scripts_and_selectors(self):
        for d in (action("evaluate",{"script":"return document.cookie"}),
                  action("browser_click",{"element_id":REF,"selector":"body"}),
                  action("browser_click",{"element_id":"button:nth-child(1)"}),
                  action("browser_input",{"element_id":REF,"text":"x","press":"Enter"}),
                  action("browser_open",{"url":URL},auto_all=True),
                  action("browser_read",{"max_chars":5001}),
                  action("browser_read",{"offset":True}),
                  action("browser_wait",{"seconds":float("nan")}),
                  action("browser_scroll",{"direction":"down","pixels":10000}),
                  action("browser_tabs",{"operation":"list","tab_id":"t01234567-1"}),
                  action("browser_read",{"scope":"element"}),
                  action("browser_input",{"element_id":REF,"text":"x"*4001})):
            with self.subTest(tool=d["tool"]),self.assertRaises(BrowserValidationError):
                validate_browser_action(d)

    def test_all_defined_tools(self):
        args=[{"url":URL},{},{"element_id":REF},{"element_id":REF,"text":"测试"},
              {"element_id":REF,"label":"乙"},{"direction":"down"},{"operation":"list"},
              {"element_id":REF},{},{},{"seconds":.2},{},{}]
        self.assertEqual(len(TOOLS),len(args))
        for tool,arg in zip(TOOLS,args):
            with self.subTest(tool=tool):
                self.assertIsInstance(validate_browser_action(action(tool,arg)),dict)

    def test_redaction_and_record_idempotence(self):
        d=action("browser_input",{"element_id":REF,"text":"个人内容"})
        masked=browser_action_for_record(d)
        self.assertNotIn("个人内容",str(masked))
        self.assertEqual(masked,browser_action_for_record(masked))
        self.assertNotIn("some-secret-token",protect_text("Bearer some-secret-token"))
        self.assertNotIn("secretvalue",protect_text("password: secretvalue"))

    def test_observation_bounded_and_continuation(self):
        entries=[(f"e0123456789ab-{n}",metadata("长标签"*100,href=URL+"?key=secret"))
                 for n in range(1,46)]
        for limit in (1000,2000,4200,5000):
            with self.subTest(limit=limit):
                state,selected=format_observation(title="long title"*100,url=URL+"?token=secret",
                    tab_id="t01234567-1",tabs="其它标签"*100,
                    raw={"text":"长正文"*3000,"more_text":True,"next_offset":100,
                         "more_elements":True,"frame_count":2},entries=entries,
                    args={"max_chars":limit,"element_offset":0},change="测试状态")
                self.assertLessEqual(len(state),limit)
                self.assertTrue(selected)
                self.assertNotIn("secret",state)
                self.assertIn("offset=100",state)
                self.assertIn("element_offset=",state)
                self.assertEqual(set(selected),set(re.findall(r"\[(e[a-f0-9]{12}-\d+)\]",state)))

    def test_filename_and_submit_protection(self):
        self.assertEqual(safe_download_name("../report.txt"),"report.txt")
        self.assertEqual(safe_download_name("..\\CON.txt"),"_CON.txt")
        self.assertEqual(safe_download_name("foo:bar.exe"),"foo_bar.exe")
        self.assertTrue(protective_click(metadata("保存",tag="a",href=URL)))
        self.assertTrue(protective_click(metadata("普通按钮")))
        self.assertFalse(protective_click(metadata("阅读",tag="a",href=URL)))


class BrowserTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name)
        self.approvals=[]
        self.on_approval=lambda kind,message:"approve"
        self.context=Context(self.root)
        self.profile=None
        self.paused=threading.Event()

        async def make_context(profile,engine):
            self.profile=profile
            return self.context
        self.browser=BrowserExecutor(self.root,uuid.uuid4().hex,"edge",
            approve=self.approve,redactor=Redactor(["configured-credential"]),
            pause_event=self.paused,context_factory=make_context)
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.browser.close)

    def approve(self,kind,message):
        self.approvals.append((kind,message))
        return self.on_approval(kind,message)

    @property
    def page(self):
        return self.browser.active or self.context.pages[0]

    def do(self,tool,args=None,*,ok=True,auto_all=True,auto_readonly=True):
        result=self.browser.execute(action(tool,args),auto_readonly=auto_readonly,auto_all=auto_all)
        if ok:
            self.assertEqual(result["status"],"ok",result)
        self.assertLessEqual(len(result.get("browser_observation","")),OBSERVATION_LIMIT)
        return result

    def open(self,**kwargs):
        return self.do("browser_open",{"url":URL},**kwargs)["browser_observation"]

    def test_open_profile_and_origin_once(self):
        state=self.open()
        self.assertIn("BEFORE_FIRST_ACTION",state)
        self.assertEqual(self.profile,self.root/"browser_profiles"/"edge")
        self.assertEqual([kind for kind,_ in self.approvals],["browser_origin"])
        self.do("browser_read")
        self.assertEqual(len(self.approvals),1)

    def test_origin_denied_before_read_or_navigation(self):
        self.on_approval=lambda kind,msg:"deny"
        result=self.open_result()
        self.assertEqual(result["status"],"denied")
        self.assertEqual(self.page.read_count,0)
        self.assertNotIn("BEFORE_FIRST_ACTION",result["browser_observation"])
        self.assertEqual(self.page.url,"about:blank")

    def open_result(self):
        return self.do("browser_open",{"url":URL},ok=False)

    def test_redirect_requires_site_approval_before_read(self):
        self.page.redirect=OTHER
        self.on_approval=lambda kind,msg:"deny" if "站点：https://elsewhere.test" in msg else "approve"
        result=self.open_result()
        self.assertEqual(result["status"],"denied")
        self.assertTrue(result["browser_pause"])
        self.assertEqual(self.page.read_count,0)
        self.assertEqual(len(self.approvals),2)

    def test_navigation_during_read_approval_blocks_read(self):
        self.open()
        before=self.page.read_count
        def approve(kind,message):
            if kind=="browser_action":
                self.page.url=OTHER
            return "approve"
        self.on_approval=approve
        r=self.do("browser_read",ok=False,auto_readonly=False,auto_all=False)
        self.assertEqual(r["browser_error"],"browser_page_changed")
        self.assertEqual(self.page.read_count,before)

    def test_old_element_id_not_usable_after_new_observation(self):
        id1=find_id(self.open(),"普通搜索")
        id2=find_id(self.do("browser_read")["browser_observation"],"普通搜索")
        self.assertNotEqual(id1,id2)
        r=self.do("browser_input",{"element_id":id1,"text":"hi"},ok=False)
        self.assertEqual(r["browser_error"],"browser_stale_element")
        self.assertIsNone(self.page.filled)

    def test_detached_or_changed_element_rejected(self):
        ref=find_id(self.open(),"普通搜索")
        self.page.elements[0].meta["label"]="changed"
        result=self.do("browser_input",{"element_id":ref,"text":"hi"},ok=False)
        self.assertEqual(result["browser_error"],"browser_stale_element")

    def test_recheck_after_approval(self):
        ref=find_id(self.open(),"提交表单")
        def approve(kind,msg):
            self.page.elements[2].attached=False
            return "approve"
        self.on_approval=approve
        r=self.do("browser_click",{"element_id":ref},ok=False)
        self.assertEqual(r["browser_error"],"browser_stale_element")
        self.assertFalse(any(call[0]=="click" for call in self.page.calls))

    def test_input_not_submit_and_new_state(self):
        ref=find_id(self.open(),"普通搜索")
        r=self.do("browser_input",{"element_id":ref,"text":"中文测试"})
        self.assertEqual(self.page.filled,"中文测试")
        self.assertIn("INPUT_RECEIVED",r["browser_observation"])
        self.assertNotIn("BEFORE_FIRST_ACTION",r["browser_observation"])
        self.assertNotIn("中文测试",r["note"])
        self.assertEqual([kind for kind,_ in self.approvals],["browser_origin"])

    def test_input_review_in_default_mode(self):
        ref=find_id(self.open(),"普通搜索")
        self.on_approval=lambda *_:"deny"
        r=self.do("browser_input",{"element_id":ref,"text":"内容"},ok=False,auto_all=False)
        self.assertEqual(r["status"],"denied")
        self.assertIsNone(self.page.filled)
        self.assertEqual(self.approvals[-1][0],"browser_action")

    def test_sensitive_field_and_known_secret_not_filled(self):
        state=self.open()
        ref=find_id(state,"密码")
        r=self.do("browser_input",{"element_id":ref,"text":"any"},ok=False)
        self.assertEqual(r["browser_error"],"browser_sensitive_field")
        ref=find_id(self.do("browser_read")["browser_observation"],"普通搜索")
        r=self.do("browser_input",{"element_id":ref,"text":"configured-credential"},ok=False)
        self.assertEqual(r["browser_error"],"browser_sensitive_text")
        self.assertIsNone(self.page.filled)

    def test_submit_always_reviewed_even_auto_all(self):
        ref=find_id(self.open(),"提交表单")
        self.on_approval=lambda *_:"deny"
        r=self.do("browser_click",{"element_id":ref},ok=False)
        self.assertEqual(r["status"],"denied")
        self.assertFalse(any(call[0]=="click" for call in self.page.calls))
        self.assertEqual(self.approvals[-1][0],"browser_action")

    def test_approved_submit_observed(self):
        ref=find_id(self.open(),"提交表单")
        r=self.do("browser_click",{"element_id":ref})
        self.assertIn("AFTER_CLICK",r["browser_observation"])
        self.assertEqual(self.approvals[-1][0],"browser_action")

    def test_cross_site_link_denied_before_click(self):
        self.page.elements[3].meta["href"]=OTHER+"next?private=param"
        ref=find_id(self.open(),"继续阅读")
        self.on_approval=lambda *_:"deny"
        r=self.do("browser_click",{"element_id":ref},ok=False)
        self.assertEqual(r["status"],"denied")
        self.assertEqual(self.page.url,URL)
        self.assertFalse(any(call[0]=="click" for call in self.page.calls))
        self.assertNotIn("private=param",self.approvals[-1][1])

    def test_click_timeout_marked_unknown(self):
        self.page.elements[2].fail_click=True
        ref=find_id(self.open(),"提交表单")
        r=self.do("browser_click",{"element_id":ref},ok=False)
        self.assertEqual(r["status"],"unknown")
        self.assertTrue(r["uncertain"])
        self.assertIn("不要直接重放",r["note"])

    def test_select_and_scroll_and_region_read(self):
        state=self.open()
        ref=find_id(state,"分类")
        state=self.do("browser_select",{"element_id":ref,"label":"乙"})["browser_observation"]
        self.assertIn("乙（当前）",state)
        ref=find_id(state,"文章")
        state=self.do("browser_read",{"scope":"element","element_id":ref})["browser_observation"]
        self.assertIn("读取范围：element",state)
        self.do("browser_scroll",{"direction":"down","pixels":400})
        self.assertEqual(self.page.scroll_y,100)

    def test_readonly_region_is_not_a_click_target(self):
        ref=find_id(self.open(),"文章")
        r=self.do("browser_click",{"element_id":ref},ok=False)
        self.assertEqual(r["browser_error"],"browser_not_actionable")

    def test_text_pagination_and_search(self):
        self.open()
        self.page.text="first\n"*1800+"needle 尾部文字"
        s=self.do("browser_read",{"max_chars":1000})["browser_observation"]
        self.assertLessEqual(len(s),1000)
        self.assertIn("更多文字",s)
        offset=int(re.search(r"offset=(\d+)",s).group(1))
        self.assertGreater(offset,0)
        s=self.do("browser_read",{"scope":"page","query":"needle","max_chars":1000})["browser_observation"]
        self.assertIn("needle 尾部文字",s)

    def test_tab_list_switch_and_close(self):
        self.open()
        first=self.browser.tabs[self.page]
        self.do("browser_open",{"url":URL+"second","new_tab":True})
        second=self.browser.tabs[self.page]
        self.assertNotEqual(first,second)
        state=self.do("browser_tabs",{"operation":"list"})["browser_observation"]
        self.assertIn(first,state)
        self.assertIn(second,state)
        self.do("browser_tabs",{"operation":"switch","tab_id":first})
        self.assertEqual(self.page.url,URL)
        self.do("browser_tabs",{"operation":"close","tab_id":second})
        self.assertTrue(self.context.pages[1].closed)
        self.assertEqual(self.approvals[-1][0],"browser_action")

    def test_download_explicit_and_no_overwrite(self):
        state=self.open()
        ref=find_id(state,"获取文件")
        r=self.do("browser_click",{"element_id":ref},ok=False)
        self.assertEqual(r["browser_error"],"browser_use_download")
        ref=find_id(self.do("browser_read")["browser_observation"],"获取文件")
        r=self.do("browser_download",{"element_id":ref})
        target=self.root/"browser_downloads"/self.browser.task_id
        self.assertEqual((target/"report.txt").read_bytes(),b"test file")
        (target/"report.txt").write_bytes(b"previous content")
        ref=find_id(r["browser_observation"],"获取文件")
        self.do("browser_download",{"element_id":ref})
        self.assertEqual((target/"report.txt").read_bytes(),b"previous content")
        self.assertEqual((target/"report-1.txt").read_bytes(),b"test file")
        self.assertEqual(self.approvals[-1][0],"browser_action")

    def test_download_too_large_not_saved(self):
        self.open()
        with self.context.download_file.open("wb") as f:
            f.truncate(MAX_DOWNLOAD_BYTES+1)
        ref=find_id(self.do("browser_read")["browser_observation"],"获取文件")
        r=self.do("browser_download",{"element_id":ref},ok=False)
        self.assertEqual(r["browser_error"],"browser_download_too_large")
        self.assertTrue(self.page.download.cancelled)
        self.assertFalse((self.root/"browser_downloads"/self.browser.task_id).exists())

    def test_manual_operation_requires_confirmation(self):
        self.open()
        r=self.do("browser_manual",{"message":"用户登录"})
        self.assertIn("用户确认人工操作",r["note"])
        self.assertEqual(self.approvals[-1][0],"browser_manual")
        self.assertFalse(self.browser.manual_mode)

    def test_pause_before_action(self):
        ref=find_id(self.open(),"普通搜索")
        self.paused.set()
        r=self.do("browser_input",{"element_id":ref,"text":"no"},ok=False)
        self.assertTrue(r["browser_pause"])
        self.assertIsNone(self.page.filled)

    def test_close_disposes_context_and_handles(self):
        self.open()
        self.do("browser_close")
        self.assertTrue(self.context.closed)
        self.assertEqual(self.browser.refs,{})
        self.assertEqual(self.browser.origins,set())

    def test_manual_login_keeps_private_profile_and_never_reads(self):
        stop=threading.Event()
        seen=[]
        self.browser.manual_login(stop,lambda engine:(seen.append(engine),stop.set()))
        self.assertEqual(seen,["edge"])
        self.assertEqual(self.context.pages[0].read_count,0)
        self.assertTrue(self.context.closed)


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.store=TaskStore(self.root/"tasks")
        self.task=new_task("本地浏览器测试与命令","local",[],"","linux",20,10,
                           browser_enabled=True,browser_engine="edge")
        self.store.save(self.task)
        self.pause=threading.Event()
        self.redactor=Redactor(["relay-test-key"])
        self.events=[]
        self.approvals=[]
        self.context=Context(self.root)

    def runner(self,relay,browser=None,task=None):
        task=task if task is not None else self.task
        exe=FakeExecutor(self.store,task)
        def approve(kind,message):
            self.approvals.append((kind,message))
            return "approve"
        runner=AgentRunner(task,self.store,relay,exe,TARGETS,self.redactor,
            lambda kind,data:self.events.append((kind,data)),approve,self.pause,
            True,auto_all=True,browser=browser)
        runner.run()
        return exe

    def browser(self):
        async def factory(*_):
            return self.context
        def approve(kind,msg):
            self.approvals.append((kind,msg))
            return "approve"
        return BrowserExecutor(self.root,self.task["id"],"edge",approve=approve,
                               redactor=self.redactor,pause_event=self.pause,context_factory=factory)

    def test_actual_http_agent_browser_local_finish(self):
        self._run_http_browser(False)

    def test_openai_http_browser_loop(self):
        self._run_http_browser(True)

    def _run_http_browser(self,standard):
        prompts=[]
        requests=[]
        errors=[]
        task=self.task
        test=self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):
                pass

            def do_POST(self):
                try:
                    body=json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8"))
                    assert self.headers["Authorization"]=="Bearer relay-test-key"
                    if standard:
                        assert self.path=="/v1/chat/completions" and body["model"]=="test-model"
                        assert body["stream"] is False
                        prompt=body["messages"][0]["content"]
                    else:
                        assert self.path=="/ask" and set(body)=={"prompt"}
                        prompt=body["prompt"]
                    turn=re.search(r"本轮 turn_id 必须准确填写 ([a-f0-9]+)",prompt).group(1)
                    assert self.headers["X-Expected-Turn-Id"]==turn
                    ctx=json.loads(prompt.split("任务与工具执行数据（JSON）：\n",1)[1])
                    index=len(prompts)
                    prompts.append(ctx)
                    requests.append(turn)
                    if index==0:
                        decision=action("browser_open",{"url":URL})
                    elif index==1:
                        decision=action("browser_input",{"element_id":find_id(ctx["browser_state"],"普通搜索"),
                                                         "text":"不得保存的表单值"})
                    elif index==2:
                        decision={"action":"execute","target":"local","command":"uptime"}
                    else:
                        decision=FINISH
                    reply=json.dumps({**decision,"turn_id":turn},ensure_ascii=False)
                    result=({"id":"chatcmpl-"+str(index+1),"object":"chat.completion",
                             "choices":[{"index":0,"message":{"role":"assistant","content":reply},"finish_reason":"stop"}]}
                             if standard else {"ok":True,"request_id":str(index+1),"reply":reply})
                    payload=json.dumps(result,ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type","application/json; charset=utf-8")
                    self.send_header("Content-Length",str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except Exception as exc:
                    errors.append(exc)
                    self.send_error(500)
        server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        try:
            url=f"http://127.0.0.1:{server.server_port}"
            relay=OpenAIClient(url,"relay-test-key",10,model="test-model") if standard else RelayClient(url,"relay-test-key",10)
            exe=self.runner(relay,self.browser())
        finally:
            server.shutdown()
            server.server_close()
            thread.join(3)
        self.assertFalse(errors,errors)
        self.assertEqual(task["status"],"finished",task["reason"])
        self.assertEqual([step["action"]["action"] for step in task["steps"]],["browser","browser","execute"])
        self.assertEqual(len(prompts),4)
        self.assertEqual(len(set(requests)),4)
        self.assertEqual(exe.calls,[("execute","local","uptime","linux")])
        self.assertIn("BEFORE_FIRST_ACTION",prompts[1]["browser_state"])
        self.assertIn("INPUT_RECEIVED",prompts[2]["browser_state"])
        self.assertNotIn("BEFORE_FIRST_ACTION",json.dumps(prompts[2],ensure_ascii=False))
        self.assertNotIn("不得保存的表单值",self.store.path(task["id"]).read_text(encoding="utf-8"))
        self.assertIn("INPUT_RECEIVED",self.store.report(task).read_text(encoding="utf-8"))
        self.assertTrue(self.context.closed)

    def test_old_task_format_is_compatible(self):
        old=dict(self.task)
        for key in ("browser_enabled","browser_engine","browser_state"):
            old.pop(key)
        self.store.save(old)
        result=self.store.load(self.store.path(old["id"]))
        self.assertFalse(result["browser_enabled"])
        self.assertEqual(result["browser_state"],"")

    def test_prepared_browser_checkpoint_not_replayed(self):
        self.task["phase"]="prepared"
        self.task["pending"]=browser_action_for_record(action("browser_input",{
            "element_id":REF,"text":"not stored"}))
        self.store.save(self.task)
        relay=FakeRelay([FINISH])
        self.runner(relay,self.browser())
        self.assertEqual(self.task["status"],"finished")
        self.assertEqual(self.task["steps"][0]["result"]["status"],"denied")
        self.assertIsNone(self.context.pages[0].filled)
        self.assertIn("未重放",self.task["steps"][0]["result"]["note"])

    def test_executing_browser_checkpoint_requires_recover(self):
        self.task["phase"]="executing"
        self.task["pending"]=action("browser_click",{"element_id":REF})
        self.store.save(self.task)
        self.runner(FakeRelay([FINISH]),self.browser())
        self.assertEqual(self.approvals[0][0],"recover")
        self.assertEqual(self.task["steps"][0]["result"]["status"],"unknown")
        self.assertTrue(self.task["steps"][0]["result"]["uncertain"])
        self.assertFalse(any(call[0]=="click" for call in self.context.pages[0].calls))

    def test_unknown_click_pauses_before_next_http_request(self):
        self.context.pages[0].elements[2].fail_click=True
        def click(turn,prompt):
            ctx=json.loads(prompt.split("任务与工具执行数据（JSON）：\n",1)[1])
            return {**action("browser_click",{"element_id":find_id(ctx["browser_state"],"提交表单")}),
                    "turn_id":turn}
        relay=FakeRelay([{**action("browser_open",{"url":URL}),"turn_id":None},click,FINISH])
        # The first callback uses the actual turn supplied by the agent.
        relay.decisions[0]=lambda turn,prompt:{**action("browser_open",{"url":URL}),"turn_id":turn}
        self.runner(relay,self.browser())
        self.assertEqual(self.task["status"],"paused")
        self.assertEqual(relay.requests,2)
        self.assertTrue(self.task["steps"][-1]["result"]["uncertain"])

    def test_final_report_cannot_issue_browser_command(self):
        self.task["report_only"]=True
        relay=FakeRelay([lambda turn,prompt:{**action("browser_open",{"url":URL}),"turn_id":turn},FINISH])
        self.runner(relay,self.browser())
        self.assertEqual(self.task["status"],"finished")
        self.assertEqual(self.task["steps"],[])
        self.assertFalse(self.context.pages[0].calls)
        self.assertNotIn("允许的 tool/args",relay.prompts[0])

    def test_prompt_only_latest_observation_and_masked_args(self):
        self.task["browser_state"]="LATEST_OBSERVATION"
        self.task["steps"].append({"action":action("browser_input",{"element_id":REF,"text":"private input"}),
                                   "result":tool_result("ok",stdout="OLD_FULL_PAGE")})
        prompt=build_prompt(self.task,TURN,TARGETS,self.redactor,browser_enabled=True)
        self.assertIn("LATEST_OBSERVATION",prompt)
        self.assertNotIn("OLD_FULL_PAGE",prompt)
        self.assertNotIn("private input",prompt)
        self.assertIn("browser_read",prompt)

    def test_disabled_flag_no_tool_execution(self):
        self.task["browser_enabled"]=False
        relay=FakeRelay([lambda turn,prompt:{**action("browser_open",{"url":URL}),"turn_id":turn},FINISH])
        self.runner(relay,self.browser())
        self.assertEqual(self.task["steps"],[])
        self.assertEqual(self.task["status"],"finished")
        self.assertFalse(self.context.pages[0].calls)


if __name__=="__main__":
    unittest.main()
