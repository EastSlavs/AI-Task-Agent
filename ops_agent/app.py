"""Native desktop interface for the agent runner."""
import importlib.util
import os
from pathlib import Path
import platform
import queue
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog,font,messagebox,ttk
from datetime import datetime

from . import APP_NAME,__version__
from .core import AgentRunner
from .execution import ToolExecutor,local_system
from .inventory import load_inventory,resolve_targets,Redactor
from .relay import DEFAULT_URL,API_MODES,make_model_client
from .tasks import TaskStore,load_json,save_json,new_task,verify_targets
from .browser import BrowserExecutor, BrowserProblem
from .browser_protocol import ENGINES, describe_browser_action
from .android import AndroidExecutor, project_root
from .android_toolchain import AndroidOptions
from .android_protocol import describe_android_action


BG="#edf2f5"
WHITE="#ffffff"
INK="#172d3d"
MUTED="#617483"
BORDER="#dbe4ea"
ACCENT="#136c64"
HEADER="#173548"
CONSOLE="#132b3b"
CONSOLE_TEXT="#e1ecf0"


def application_folder():
    if getattr(sys,"frozen",False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


DEFAULT_SETTINGS={
    # Old settings.json files keep their service URL/key. Default new/updated
    # clients to the standard API; legacy /ask stays selectable.
    "relay_url":DEFAULT_URL,"api_key":"","api_mode":"openai","model_id":"","api_use_proxy":False,
    "mode":"local","inventory_path":"",
    "relay_timeout":390,"command_timeout":60,"max_steps":20,
    "auto_readonly":True,"last_task_id":"","browser_engine":"auto",
    "android_project":"","android_sdk":"","android_jdk":"","android_gradle":"",
    "android_gradle_home":"","android_timeout":1200,"android_offline":False
}


class DesktopApp:
    def __init__(self, root, data_dir=None):
        self.root=root
        self.data_dir=Path(data_dir or application_folder()/"data")
        self.data_dir.mkdir(parents=True,exist_ok=True)
        self.settings_file=self.data_dir/"settings.json"
        self.store=TaskStore(self.data_dir/"tasks")
        self.settings=DEFAULT_SETTINGS.copy()
        self.settings_error=""
        if self.settings_file.exists():
            try:
                saved=load_json(self.settings_file)
                if not isinstance(saved,dict):
                    raise ValueError()
                self.settings.update({k:v for k,v in saved.items() if k in self.settings})
            except (OSError,ValueError):
                self.settings_error="本地设置文件无法读取，已加载默认值。"
        self.servers={}
        self.inventory_path=None
        self.task=None
        self.worker=None
        self.running=False
        self.closing=False
        self.testing=False
        self.manual_browser_running=False
        self.manual_browser_stop=threading.Event()
        self.manual_browser_worker=None
        self.android_checking=False
        self.android_check_stop=threading.Event()
        self.events=queue.Queue()
        self.pause_event=threading.Event()
        self.controls=[]
        self._fonts()
        self._style()
        root.title(f"{APP_NAME} · AI 智能体  V{__version__}")
        root.geometry("1240x860")
        root.minsize(1000,700)
        root.configure(bg=BG)
        self.url=tk.StringVar(value=str(self.settings["relay_url"]))
        self.key=tk.StringVar(value=str(self.settings["api_key"]))
        api_mode=self.settings["api_mode"]
        self.api_mode=tk.StringVar(value=API_MODES.get(api_mode,API_MODES["openai"])
                                   if isinstance(api_mode,str) else API_MODES["openai"])
        self.model_name=tk.StringVar(value=str(self.settings["model_id"] or ""))
        self.api_proxy=tk.BooleanVar(value=bool(self.settings["api_use_proxy"]))
        self.mode=tk.StringVar(value=self.settings["mode"] if self.settings["mode"] in ("local","ssh") else "local")
        self.auto=tk.BooleanVar(value=bool(self.settings["auto_readonly"]))
        # Full automation is deliberately not loaded from or saved to disk.
        self.auto_all=tk.BooleanVar(value=False)
        # Browser capability is a local per-task choice, not AI-authorized.
        self.browser_enabled=tk.BooleanVar(value=False)
        engine=self.settings["browser_engine"]
        self.browser_engine=tk.StringVar(value=ENGINES.get(engine,ENGINES["auto"]) if isinstance(engine,str) else ENGINES["auto"])
        self.browser_status=tk.StringVar(value="未运行 · 独立浏览器资料")
        self.android_enabled=tk.BooleanVar(value=False)
        self.android_project=tk.StringVar(value=str(self.settings["android_project"] or ""))
        self.android_sdk=tk.StringVar(value=str(self.settings["android_sdk"] or ""))
        self.android_jdk=tk.StringVar(value=str(self.settings["android_jdk"] or ""))
        self.android_gradle=tk.StringVar(value=str(self.settings["android_gradle"] or ""))
        self.android_gradle_home=tk.StringVar(value=str(self.settings["android_gradle_home"] or ""))
        self.android_timeout=tk.StringVar(value=str(self.settings["android_timeout"]))
        self.android_offline=tk.BooleanVar(value=bool(self.settings["android_offline"]))
        self.android_status=tk.StringVar(value="未启用 · 本机 Android 项目")
        self.permission_status=tk.StringVar()
        self.auto.trace_add("write",self._permission_changed)
        self.auto_all.trace_add("write",self._permission_changed)
        self._permission_changed()
        self.relay_timeout=tk.StringVar(value=str(self.settings["relay_timeout"]))
        self.command_timeout=tk.StringVar(value=str(self.settings["command_timeout"]))
        self.max_steps=tk.StringVar(value=str(self.settings["max_steps"]))
        self.inventory_label=tk.StringVar(value="尚未导入服务器配置")
        self.connection_label=tk.StringVar(value="模型 API · 未检测")
        self.status=tk.StringVar(value="待命")
        self.steps=tk.StringVar(value="0 / "+self.max_steps.get())
        self.invalids=tk.StringVar(value="0 / 3")
        self.detail=tk.StringVar(value="输入任务后开始执行")
        self._build()
        self.api_mode.trace_add("write",self._api_changed)
        self.url.trace_add("write",self._api_changed)
        self.key.trace_add("write",self._api_changed)
        self.api_proxy.trace_add("write",self._api_changed)
        self.model_name.trace_add("write",lambda *_: self.connection_label.set("模型 API · 未检测"))
        self.mode.trace_add("write",lambda *_: self._mode_changed())
        if self.settings["inventory_path"]:
            try:
                self._load_inventory(self.settings["inventory_path"])
            except (OSError,ValueError) as exc:
                self._log(f"上一次服务器配置无法加载：{exc}","warning")
        if self.settings.get("last_task_id"):
            try:
                path=self.store.path(self.settings["last_task_id"])
                if path.exists():
                    previous=self.store.load(path)
                    self._show_task(previous)
            except (OSError,ValueError,KeyError) as exc:
                self._log(f"无法读取上次任务：{exc}","warning")
        if self.settings_error:
            self._log(self.settings_error,"warning")
        self._mode_changed()
        self._buttons()
        root.protocol("WM_DELETE_WINDOW",self._close)
        root.after(80,self._poll)

    def _fonts(self):
        family="Microsoft YaHei UI" if platform.system()=="Windows" else "Noto Sans CJK SC"
        self.font=(family,10)
        self.small=(family,9)
        self.bold=(family,10,"bold")
        self.heading=(family,13,"bold")
        self.title_font=(family,19,"bold")
        self.mono=("Consolas" if platform.system()=="Windows" else "DejaVu Sans Mono",10)
        for name in ("TkDefaultFont","TkTextFont","TkMenuFont","TkHeadingFont"):
            try:
                font.nametofont(name).configure(family=family,size=10)
            except tk.TclError:
                pass

    def _style(self):
        style=ttk.Style(self.root)
        style.theme_use("clam")
        style.configure("TFrame",background=WHITE)
        style.configure("TLabel",background=WHITE,foreground=INK,font=self.font)
        style.configure("TButton",font=self.bold,padding=(12,5),background="#eef3f6",foreground=INK,
                        borderwidth=1,bordercolor=BORDER)
        style.map("TButton",background=[("active","#e0eaee"),("disabled","#edf0f2")],
                  foreground=[("disabled","#8d9aa3")])
        style.configure("Accent.TButton",background=ACCENT,foreground=WHITE,bordercolor=ACCENT)
        style.map("Accent.TButton",background=[("active","#0b5952"),("disabled","#b8c9c8")],
                  foreground=[("disabled",WHITE)])
        style.configure("TEntry",padding=(7,4),fieldbackground=WHITE,bordercolor=BORDER,foreground=INK,font=self.font)
        style.configure("TCheckbutton",background=WHITE,foreground=INK,font=self.small)
        style.configure("TRadiobutton",background=WHITE,foreground=INK,font=self.bold)
        style.configure("Treeview",background=WHITE,fieldbackground=WHITE,foreground=INK,rowheight=29,
                        bordercolor=BORDER,font=self.small)
        style.configure("Treeview.Heading",background="#eef3f6",foreground=MUTED,font=self.small,
                        padding=(4,6))
        style.map("Treeview",background=[("selected","#d6eeeb")],foreground=[("selected",INK)])
        style.configure("TNotebook",background=WHITE,borderwidth=0)
        style.configure("TNotebook.Tab",font=self.bold,padding=(16,8),background="#eaf0f3",foreground=MUTED)
        style.map("TNotebook.Tab",background=[("selected",WHITE)],foreground=[("selected",ACCENT)])
        style.configure("TSeparator",background=BORDER)

    def _label(self,parent,text,*,font_value=None,color=INK,**kwargs):
        return tk.Label(parent,text=text,bg=WHITE,fg=color,font=font_value or self.font,
                        anchor="w",**kwargs)

    def _entry(self,parent,variable,**kwargs):
        entry=ttk.Entry(parent,textvariable=variable,**kwargs)
        self.controls.append(entry)
        return entry

    def _button(self,parent,text,command,*,accent=False,controlled=False,**kwargs):
        button=ttk.Button(parent,text=text,command=command,style="Accent.TButton" if accent else "TButton",**kwargs)
        if controlled:
            self.controls.append(button)
        return button

    def _build(self):
        header=tk.Frame(self.root,bg=HEADER,padx=22,pady=13)
        header.pack(fill="x")
        title_box=tk.Frame(header,bg=HEADER)
        title_box.pack(side="left")
        tk.Label(title_box,text=APP_NAME,bg=HEADER,fg=WHITE,font=self.title_font).pack(side="left")
        tk.Label(title_box,text="  V"+__version__,bg=HEADER,fg="#9fc6c4",font=self.bold).pack(side="left",padx=(5,0),pady=(7,0))
        self.health_badge=tk.Label(header,textvariable=self.connection_label,bg="#264b5c",fg="#e7f5f4",
                                  font=self.bold,padx=12,pady=8)
        self.health_badge.pack(side="right")
        tk.Label(header,textvariable=self.permission_status,bg=HEADER,fg="#d7e7e9",
                 font=self.small,padx=8).pack(side="right",padx=(0,12))
        body=tk.Frame(self.root,bg=BG,padx=15,pady=15)
        body.pack(fill="both",expand=True)
        body.grid_columnconfigure(0,minsize=338)
        body.grid_columnconfigure(1,weight=1)
        body.grid_rowconfigure(0,weight=1)
        sidebar_shell=tk.Frame(body,bg=WHITE,highlightbackground=BORDER,highlightthickness=1)
        sidebar_shell.grid(row=0,column=0,sticky="nsew",padx=(0,12))
        sidebar_canvas=tk.Canvas(sidebar_shell,bg=WHITE,width=320,highlightthickness=0)
        sidebar_scroll=ttk.Scrollbar(sidebar_shell,orient="vertical",command=sidebar_canvas.yview)
        sidebar_canvas.configure(yscrollcommand=sidebar_scroll.set)
        sidebar_scroll.pack(side="right",fill="y")
        sidebar_canvas.pack(side="left",fill="both",expand=True)
        sidebar=tk.Frame(sidebar_canvas,bg=WHITE,padx=12,pady=14)
        window=sidebar_canvas.create_window((0,0),window=sidebar,anchor="nw")
        sidebar.bind("<Configure>",lambda event: sidebar_canvas.configure(scrollregion=sidebar_canvas.bbox("all")))
        sidebar_canvas.bind("<Configure>",lambda event: sidebar_canvas.itemconfigure(window,width=event.width))
        sidebar.grid_columnconfigure(0,weight=1)
        self._build_sidebar(sidebar)
        def scroll_sidebar(event):
            widget=event.widget
            if widget is not sidebar_canvas and not str(widget).startswith(str(sidebar)+"."):
                return
            if isinstance(widget,ttk.Treeview):
                return
            direction=-1 if event.delta>0 else 1
            sidebar_canvas.yview_scroll(direction*3,"units")
            return "break"
        self.root.bind_all("<MouseWheel>",scroll_sidebar,add="+")
        workspace=tk.Frame(body,bg=BG)
        workspace.grid(row=0,column=1,sticky="nsew")
        workspace.grid_columnconfigure(0,weight=1)
        workspace.grid_rowconfigure(2,weight=1)
        self._build_workspace(workspace)
        statusbar=tk.Frame(self.root,bg="#e0e8ed",padx=16,pady=7)
        statusbar.pack(fill="x")
        tk.Label(statusbar,textvariable=self.detail,bg="#e0e8ed",fg=MUTED,font=self.small,anchor="w").pack(side="left",fill="x",expand=True)
        tk.Label(statusbar,text="串行执行 · 本地任务记录",bg="#e0e8ed",fg=MUTED,
                 font=self.small).pack(side="right")

    def _build_sidebar(self,parent):
        service=tk.Frame(parent,bg=WHITE)
        service.grid(row=0,column=0,sticky="ew")
        service.grid_columnconfigure(0,weight=1)
        self._label(service,"模型服务",font_value=self.heading).grid(row=0,column=0,sticky="ew",pady=(0,8))
        self._label(service,"接口类型",color=MUTED,font_value=self.small).grid(row=1,column=0,sticky="ew")
        api_choice=ttk.Combobox(service,textvariable=self.api_mode,
                                values=tuple(API_MODES.values()),state="readonly")
        api_choice.grid(row=2,column=0,sticky="ew",pady=(3,7))
        self.controls.append(api_choice)
        self._label(service,"API 地址 / Base URL",color=MUTED,font_value=self.small).grid(row=3,column=0,sticky="ew")
        self._entry(service,self.url).grid(row=4,column=0,sticky="ew",pady=(3,7))
        self._label(service,"API 密钥",color=MUTED,font_value=self.small).grid(row=5,column=0,sticky="ew")
        key_row=tk.Frame(service,bg=WHITE)
        key_row.grid(row=6,column=0,sticky="ew",pady=(3,7))
        self.key_entry=self._entry(key_row,self.key,show="*")
        self.key_entry.pack(side="left",fill="x",expand=True)
        self._button(key_row,"显示",self._toggle_key,controlled=True).pack(side="right",padx=(5,0))
        self._label(service,"模型名称（可手动输入）",color=MUTED,font_value=self.small).grid(row=7,column=0,sticky="ew")
        self.model_combo=ttk.Combobox(service,textvariable=self.model_name,values=(),state="normal")
        self.model_combo.grid(row=8,column=0,sticky="ew",pady=(3,5))
        self.controls.append(self.model_combo)
        self.api_proxy_check=ttk.Checkbutton(service,text="外部 API 使用系统代理",variable=self.api_proxy)
        self.api_proxy_check.grid(row=9,column=0,sticky="w",pady=(0,5))
        self.controls.append(self.api_proxy_check)
        test_row=tk.Frame(service,bg=WHITE)
        test_row.grid(row=10,column=0,sticky="ew")
        self.test_btn=self._button(test_row,"测试连接",self._test_connection)
        self.test_btn.pack(side="left")
        tk.Label(test_row,text="HTTP 超时(s)",bg=WHITE,fg=MUTED,font=self.small).pack(side="left",padx=(10,5))
        self._entry(test_row,self.relay_timeout,width=6).pack(side="right")
        self.api_hint=self._label(service,"",color=MUTED,font_value=self.small,wraplength=298,justify="left")
        self.api_hint.grid(row=11,column=0,sticky="ew",pady=(5,0))
        ttk.Separator(parent).grid(row=6,column=0,sticky="ew",pady=9)
        self._label(parent,"执行目标",font_value=self.heading).grid(row=7,column=0,sticky="ew",pady=(0,6))
        modes=tk.Frame(parent,bg=WHITE)
        modes.grid(row=8,column=0,sticky="ew")
        for value,label in (("local","本地 PowerShell" if platform.system()=="Windows" else "本地命令"),("ssh","远程 SSH")):
            radio=ttk.Radiobutton(modes,text=label,variable=self.mode,value=value)
            radio.pack(side="left",padx=(0,12))
            self.controls.append(radio)
        row=tk.Frame(parent,bg=WHITE)
        row.grid(row=9,column=0,sticky="ew",pady=(8,4))
        self._button(row,"导入配置文件",self._import_inventory,controlled=True).pack(side="left")
        self._button(row,"示例",self._open_example).pack(side="right")
        tk.Label(parent,textvariable=self.inventory_label,bg=WHITE,fg=MUTED,font=self.small,anchor="w",
                 wraplength=298,justify="left").grid(row=10,column=0,sticky="ew",pady=(0,4))
        tree_frame=tk.Frame(parent,bg=WHITE)
        tree_frame.grid(row=11,column=0,sticky="nsew")
        parent.grid_rowconfigure(11,weight=1)
        self.host_tree=ttk.Treeview(tree_frame,columns=("name","host","os"),show="headings",
                                   height=4,selectmode="extended")
        for name,label,width in (("name","名称",96),("host","地址",130),("os","系统",58)):
            self.host_tree.heading(name,text=label)
            self.host_tree.column(name,width=width,minwidth=42,anchor="w")
        vs=ttk.Scrollbar(tree_frame,orient="vertical",command=self.host_tree.yview)
        self.host_tree.configure(yscrollcommand=vs.set)
        vs.pack(side="right",fill="y")
        self.host_tree.pack(side="left",fill="both",expand=True)
        self.controls.append(self.host_tree)
        self.host_hint=self._label(parent,"远程模式可多选；未选择时按任务中的地址匹配。",font_value=self.small,
                                  color=MUTED,wraplength=298,justify="left")
        self.host_hint.grid(row=12,column=0,sticky="ew",pady=(5,0))
        ttk.Separator(parent).grid(row=13,column=0,sticky="ew",pady=9)
        self._label(parent,"浏览器工具",font_value=self.heading).grid(row=14,column=0,sticky="ew",pady=(0,6))
        browser_check=ttk.Checkbutton(parent,text="本次任务允许操作浏览器",variable=self.browser_enabled)
        browser_check.grid(row=15,column=0,sticky="w")
        self.controls.append(browser_check)
        browser_choice=ttk.Combobox(parent,textvariable=self.browser_engine,
                                    values=tuple(ENGINES.values()),state="readonly")
        browser_choice.grid(row=16,column=0,sticky="ew",pady=(5,5))
        self.controls.append(browser_choice)
        browser_buttons=tk.Frame(parent,bg=WHITE)
        browser_buttons.grid(row=17,column=0,sticky="ew")
        self.browser_manual_btn=self._button(browser_buttons,"专用浏览器登录",self._toggle_manual_browser)
        self.browser_manual_btn.pack(side="left")
        self._button(browser_buttons,"下载目录",self._open_browser_downloads).pack(side="right")
        tk.Label(parent,textvariable=self.browser_status,bg=WHITE,fg=MUTED,font=self.small,
                 anchor="w",wraplength=298,justify="left").grid(row=18,column=0,sticky="ew",pady=(4,2))
        self._label(parent,"首次启用请运行 install_browser.bat；网页文字限量回传，新站点与提交需确认。",
                    color=MUTED,font_value=self.small,wraplength=298,justify="left").grid(row=19,column=0,sticky="ew")
        ttk.Separator(parent).grid(row=20,column=0,sticky="ew",pady=9)
        self._label(parent,"Android 开发",font_value=self.heading).grid(row=21,column=0,sticky="ew",pady=(0,5))
        android_check=ttk.Checkbutton(parent,text="本次任务启用 Android 开发",variable=self.android_enabled)
        android_check.grid(row=22,column=0,sticky="w")
        self.controls.append(android_check)
        self._label(parent,"本机项目目录（空目录或已有项目）",color=MUTED,font_value=self.small).grid(row=23,column=0,sticky="ew",pady=(4,0))
        android_path=tk.Frame(parent,bg=WHITE)
        android_path.grid(row=24,column=0,sticky="ew",pady=(3,4))
        self._entry(android_path,self.android_project,width=20).pack(side="left",fill="x",expand=True)
        self._button(android_path,"选择",self._choose_android_project,controlled=True).pack(side="right",padx=(5,0))
        android_buttons=tk.Frame(parent,bg=WHITE)
        android_buttons.grid(row=25,column=0,sticky="ew")
        self.android_env_btn=self._button(android_buttons,"环境检查",self._check_android_env,controlled=True)
        self.android_env_btn.pack(side="left")
        self._button(android_buttons,"环境配置",self._configure_android,controlled=True).pack(side="right")
        tk.Label(parent,textvariable=self.android_status,bg=WHITE,fg=MUTED,font=self.small,
                 anchor="w",wraplength=298,justify="left").grid(row=26,column=0,sticky="ew",pady=(5,3))
        android_paths=tk.Frame(parent,bg=WHITE)
        android_paths.grid(row=27,column=0,sticky="ew")
        self._button(android_paths,"项目目录",self._open_android_project).pack(side="left")
        self._button(android_paths,"APK 目录",self._open_android_apks).pack(side="left",padx=(5,0))
        self._button(android_paths,"构建日志",self._open_android_logs).pack(side="right")
        self._label(parent,"新项目自带 Gradle Wrapper；缺 SDK/JDK 时运行 android_setup.bat。建议最大步数 60～100。",
                    color=MUTED,font_value=self.small,wraplength=298,justify="left").grid(row=28,column=0,sticky="ew",pady=(4,2))
        ttk.Separator(parent).grid(row=29,column=0,sticky="ew",pady=9)
        self._label(parent,"执行设置",font_value=self.heading).grid(row=30,column=0,sticky="ew",pady=(0,7))
        options=tk.Frame(parent,bg=WHITE)
        options.grid(row=31,column=0,sticky="ew")
        options.grid_columnconfigure((0,1),weight=1)
        self._label(options,"命令超时(s)",color=MUTED,font_value=self.small).grid(row=0,column=0,sticky="w")
        self._label(options,"最大步骤数",color=MUTED,font_value=self.small).grid(row=0,column=1,sticky="w",padx=(10,0))
        self._entry(options,self.command_timeout,width=8).grid(row=1,column=0,sticky="ew",pady=3)
        self._entry(options,self.max_steps,width=8).grid(row=1,column=1,sticky="ew",padx=(10,0),pady=3)
        check=ttk.Checkbutton(parent,text="常见只读命令自动执行",variable=self.auto)
        check.grid(row=32,column=0,sticky="w",pady=(7,0))
        self.controls.append(check)
        all_check=ttk.Checkbutton(parent,text="允许所有命令自动执行",variable=self.auto_all)
        all_check.grid(row=33,column=0,sticky="w",pady=(5,0))
        self.controls.append(all_check)
        self._label(parent,"全自动优先，仅本次执行有效；暂停后恢复确认。",color=MUTED,
                    font_value=self.small,wraplength=298,justify="left").grid(row=34,column=0,sticky="ew",pady=(4,7))
        ttk.Separator(parent).grid(row=35,column=0,sticky="ew",pady=(4,10))
        buttons=tk.Frame(parent,bg=WHITE)
        buttons.grid(row=36,column=0,sticky="ew")
        self._button(buttons,"打开数据目录",lambda:self._open_path(self.data_dir)).pack(side="left")

    def _build_workspace(self,parent):
        task_card=tk.Frame(parent,bg=WHITE,highlightbackground=BORDER,highlightthickness=1,padx=15,pady=13)
        task_card.grid(row=0,column=0,sticky="ew")
        self._label(task_card,"任务描述",font_value=self.heading).pack(fill="x",pady=(0,7))
        self.task_text=tk.Text(task_card,height=4,wrap="word",font=self.font,bg="#f7fafb",fg=INK,
                              insertbackground=INK,padx=10,pady=8,relief="flat",highlightthickness=1,
                              highlightbackground=BORDER,highlightcolor=ACCENT,undo=True)
        self.task_text.pack(fill="x")
        self._label(task_card,"例如：开发 Android App 并构建 APK、测试网页、编写 Python 程序或排查服务器故障。",
                    color=MUTED,font_value=self.small,wraplength=740,justify="left").pack(fill="x",pady=(5,9))
        controls=tk.Frame(task_card,bg=WHITE)
        controls.pack(fill="x")
        self.start_btn=self._button(controls,"开始任务",self._start,accent=True)
        self.start_btn.pack(side="left")
        self.pause_btn=self._button(controls,"暂停",self._pause_task)
        self.pause_btn.pack(side="left",padx=(8,0))
        self.resume_btn=self._button(controls,"继续任务",self._resume)
        self.resume_btn.pack(side="left",padx=(8,0))
        self._button(controls,"查看报告",self._show_report).pack(side="right")
        summary=tk.Frame(parent,bg=BG)
        summary.grid(row=1,column=0,sticky="ew",pady=11)
        for i, (label,variable) in enumerate((("当前状态",self.status),("已执行步骤",self.steps),("连续异常回复",self.invalids))):
            summary.grid_columnconfigure(i,weight=1,uniform="stats")
            tile=tk.Frame(summary,bg=WHITE,highlightbackground=BORDER,highlightthickness=1,padx=12,pady=10)
            tile.grid(row=0,column=i,sticky="ew",padx=(0 if i==0 else 5,0 if i==2 else 5))
            self._label(tile,label,color=MUTED,font_value=self.small).pack(fill="x")
            tk.Label(tile,textvariable=variable,bg=WHITE,fg=ACCENT if i==0 else INK,
                     font=(self.font[0],16,"bold"),anchor="w").pack(fill="x",pady=(4,0))
        log_card=tk.Frame(parent,bg=WHITE,highlightbackground=BORDER,highlightthickness=1,padx=12,pady=10)
        log_card.grid(row=2,column=0,sticky="nsew")
        log_header=tk.Frame(log_card,bg=WHITE)
        log_header.pack(fill="x",pady=(0,7))
        self._label(log_header,"任务记录",font_value=self.heading).pack(side="left")
        self._button(log_header,"清空显示",self._clear_log).pack(side="right")
        self.load_btn=self._button(log_header,"打开任务记录",self._load_task)
        self.load_btn.pack(side="right",padx=(0,7))
        self.tabs=ttk.Notebook(log_card)
        self.tabs.pack(fill="both",expand=True)
        self.log_tab=tk.Frame(self.tabs,bg=WHITE)
        self.report_tab=tk.Frame(self.tabs,bg=WHITE)
        self.tabs.add(self.log_tab,text="实时执行日志")
        self.tabs.add(self.report_tab,text="任务报告")
        self.log_text=self._text_area(self.log_tab,bg=CONSOLE,fg=CONSOLE_TEXT,mono=True)
        for tag,color in (("time","#91acb9"),("info","#d9ebf0"),("command","#8ce0cb"),
                          ("success","#a6e5b2"),("warning","#ffcf8c"),("output","#e1ecf0")):
            self.log_text.tag_configure(tag,foreground=color)
        report_actions=tk.Frame(self.report_tab,bg=WHITE)
        report_actions.pack(side="bottom",fill="x",pady=(7,0))
        self._button(report_actions,"复制报告",self._copy_report).pack(side="left")
        self.export_btn=self._button(report_actions,"打开报告文件",self._export_report)
        self.export_btn.pack(side="left",padx=8)
        self.report_text=self._text_area(self.report_tab,bg="#f7fafb",fg=INK)
        self._set_text(self.report_text,"任务完成后，执行结果、总结和建议会显示在这里。")
        self._log("等待任务。请选择模型接口，填写 API 地址、密钥和模型名称。")

    def _text_area(self,parent,bg,fg,mono=False):
        container=tk.Frame(parent,bg=WHITE)
        container.pack(fill="both",expand=True)
        text=tk.Text(container,wrap="word",font=self.mono if mono else self.font,bg=bg,fg=fg,
                     insertbackground=fg,padx=12,pady=10,relief="flat",state="disabled")
        sb=ttk.Scrollbar(container,orient="vertical",command=text.yview)
        text.configure(yscrollcommand=sb.set)
        sb.pack(side="right",fill="y")
        text.pack(side="left",fill="both",expand=True)
        return text

    def _set_text(self,widget,text):
        widget.configure(state="normal")
        widget.delete("1.0","end")
        widget.insert("end",text)
        widget.configure(state="disabled")

    def _log(self,message,level="info"):
        text=self.log_text
        text.configure(state="normal")
        text.insert("end",datetime.now().strftime("[%H:%M:%S] "),"time")
        text.insert("end",str(message).rstrip()+"\n",level)
        if int(text.index("end-1c").split(".")[0])>12000:
            text.delete("1.0","2000.0")
        text.see("end")
        text.configure(state="disabled")

    def _clear_log(self):
        self._set_text(self.log_text,"")

    def _toggle_key(self):
        self.key_entry.configure(show="" if self.key_entry.cget("show") else "*")

    def _mode_changed(self):
        self.host_hint.configure(fg=MUTED if self.mode.get()=="ssh" else "#9aa7af")
        if not self.running and not self.manual_browser_running and not self.android_checking:
            self.host_tree.state(["!disabled"] if self.mode.get()=="ssh" else ["disabled"])

    def _permission_changed(self,*_):
        self.permission_status.set("执行权限："+
            ("全自动（本次）" if self.auto_all.get() else
             "常见只读自动" if self.auto.get() else "逐条确认"))

    def _api_mode_id(self):
        for mode,label in API_MODES.items():
            if self.api_mode.get()==label:
                return mode
        raise ValueError("请选择有效的模型接口类型。")

    def _model_controls(self):
        enabled=self.api_mode.get()==API_MODES["openai"]
        busy=self.running or self.testing or self.manual_browser_running or self.android_checking
        for control in (self.model_combo,self.api_proxy_check):
            control.state(["!disabled"] if enabled and not busy else ["disabled"])
        self.api_hint.configure(text=(
            "填写所选模型服务的 Base URL。测试连接获取模型列表，单一模型可自动选择。"
            if enabled else "使用原有 /ask 接口，不需要填写模型名称。"))

    def _api_changed(self,*_):
        self.connection_label.set("模型 API · 未检测")
        self.model_combo.configure(values=())
        self._model_controls()

    def _read_settings(self):
        url=self.url.get().strip()
        key=self.key.get().strip()
        try:
            relay_timeout=int(self.relay_timeout.get())
            command_timeout=int(self.command_timeout.get())
            max_steps=int(self.max_steps.get())
        except ValueError as exc:
            raise ValueError("超时时间和最大步数须为整数。") from exc
        if not 10<=relay_timeout<=2400 or not 5<=command_timeout<=600 or not 1<=max_steps<=100:
            raise ValueError("HTTP 超时 10～2400 秒，命令超时 5～600 秒，最大步数 1～100。")
        api_mode=self._api_mode_id()
        relay=make_model_client(api_mode,url,key,relay_timeout,
                                model=self.model_name.get(),use_proxy=self.api_proxy.get())
        self.settings.update({"relay_url":relay.base,"api_key":key,"mode":self.mode.get(),
                              "api_mode":api_mode,"model_id":self.model_name.get().strip(),
                              "api_use_proxy":self.api_proxy.get(),
                              "inventory_path":str(self.inventory_path or ""),
                              "relay_timeout":relay_timeout,"command_timeout":command_timeout,
                              "max_steps":max_steps,"auto_readonly":self.auto.get(),
                              "browser_engine":self._browser_engine_id()})
        self._remember_android_settings(strict=self.android_enabled.get())
        return relay

    def _save_settings(self):
        save_json(self.settings_file,self.settings)

    def _test_connection(self):
        if self.testing or self.running or self.manual_browser_running or self.android_checking:
            return
        try:
            relay=self._read_settings()
            self._save_settings()
        except (ValueError,OSError) as exc:
            messagebox.showerror("设置有误",str(exc),parent=self.root)
            return
        self.testing=True
        self._buttons()
        self.connection_label.set("模型 API · 检测中")
        redactor=Redactor((relay.key,))
        def test():
            try:
                self.events.put(("health",{"ok":True,"data":relay.health()}))
            except Exception as exc:
                self.events.put(("health",{"ok":False,"message":redactor.text(exc)}))
        threading.Thread(target=test,daemon=True).start()

    def _load_inventory(self,path):
        servers=load_inventory(path)
        self.servers=servers
        self.inventory_path=Path(path).resolve()
        self.settings["inventory_path"]=str(self.inventory_path)
        self.inventory_label.set(f"{self.inventory_path.name} · {len(servers)} 台")
        for row in self.host_tree.get_children():
            self.host_tree.delete(row)
        for server in servers.values():
            self.host_tree.insert("","end",iid=server.id,values=(server.name,
                server.host if server.port==22 else f"{server.host}:{server.port}",server.os))
        if len(servers)==1:
            self.host_tree.selection_set(tuple(servers))
        self._log(f"已加载 {len(servers)} 台服务器配置。")

    def _import_inventory(self):
        path=filedialog.askopenfilename(parent=self.root,title="选择服务器登录信息文件",
              filetypes=[("JSON 或文本配置",("*.json","*.txt")),("所有文件","*.*")])
        if not path:
            return
        try:
            self._load_inventory(path)
            self.mode.set("ssh")
            self._save_settings()
        except (OSError,ValueError) as exc:
            messagebox.showerror("配置导入失败",str(exc),parent=self.root)

    def _open_example(self):
        path=application_folder()/"servers.example.json"
        if path.exists():
            self._open_path(path)
        else:
            messagebox.showinfo("配置格式",'{"servers":[{"id":"linux-demo","host":"192.0.2.10","username":"ops","os":"linux","password":"REPLACE_LOCALLY"}]}',parent=self.root)

    def _browser_engine_id(self):
        value=self.browser_engine.get()
        for key,label in ENGINES.items():
            if value==label:
                return key
        raise ValueError("请选择有效的浏览器类型。")

    def _requirements_ready(self,mode,browser_enabled=False):
        if mode=="ssh" and importlib.util.find_spec("paramiko") is None:
            raise ValueError("远程 SSH 需要 Paramiko，请先在项目目录运行 install.bat。")
        if browser_enabled and importlib.util.find_spec("playwright") is None:
            raise ValueError("网页操作需要 Playwright，请先在项目目录运行 install_browser.bat（只安装新依赖）。")

    def _android_options(self,task=None):
        try:
            timeout=int(task["android_timeout"] if task is not None else self.android_timeout.get())
        except (ValueError,TypeError) as exc:
            raise ValueError("Android 构建超时须为整数。") from exc
        return AndroidOptions(self.android_sdk.get().strip(),self.android_jdk.get().strip(),
                              self.android_gradle.get().strip(),self.android_gradle_home.get().strip(),
                              timeout,bool(task["android_offline"] if task is not None else self.android_offline.get()))

    def _remember_android_settings(self,strict=False):
        try:
            options=self._android_options()
        except ValueError:
            if strict:raise
            return
        self.settings.update({"android_project":self.android_project.get().strip(),
            "android_sdk":options.sdk,"android_jdk":options.jdk,"android_gradle":options.gradle,
            "android_gradle_home":options.gradle_home,"android_timeout":options.timeout,
            "android_offline":options.offline})

    def _choose_android_project(self):
        path=filedialog.askdirectory(parent=self.root,title="选择 Android 项目目录",
            initialdir=self.android_project.get() if Path(self.android_project.get()).is_dir() else None)
        if path:self.android_project.set(path)

    def _open_android_project(self):
        try:
            p=project_root(self.android_project.get(),self.data_dir)
            if not p.is_dir():raise ValueError("项目目录尚未创建，开始任务后由 AI 创建。")
            self._open_path(p)
        except (ValueError,OSError) as exc:
            messagebox.showinfo("Android 项目",str(exc),parent=self.root)

    def _open_android_apks(self):
        try:
            root=project_root(self.android_project.get(),self.data_dir)
            if self.task and self.task.get("android_project")==str(root):
                for step in reversed(self.task.get("steps",[])):
                    evidence=step.get("result",{}).get("android_evidence")
                    if not isinstance(evidence,dict) or evidence.get("kind") not in ("build","artifacts"):continue
                    artifacts=evidence.get("artifacts",[])
                    for item in (artifacts if isinstance(artifacts,list) else []):
                        if not isinstance(item,dict) or not isinstance(item.get("path"),str):continue
                        p=Path(item["path"]).resolve()
                        if p.is_file() and p.is_relative_to(root):
                            self._open_path(p.parent)
                            return
                    break
            folder=root/"app/build/outputs/apk"
            if folder.is_dir() and folder.resolve().is_relative_to(root):
                self._open_path(folder)
                return
            messagebox.showinfo("APK 目录","尚未找到 APK，请先完成实际构建。",parent=self.root)
        except (ValueError,OSError) as exc:
            messagebox.showinfo("APK 目录",str(exc),parent=self.root)

    def _open_android_logs(self):
        folder=self.data_dir/"android_logs"
        try:
            folder.mkdir(parents=True,exist_ok=True)
            self._open_path(folder)
        except OSError as exc:
            messagebox.showerror("无法打开日志",str(exc),parent=self.root)

    def _configure_android(self):
        if self.running or self.manual_browser_running or self.android_checking:return
        dialog=tk.Toplevel(self.root)
        dialog.title("Android 本机开发环境")
        dialog.configure(bg=WHITE,padx=18,pady=16)
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.columnconfigure(0,weight=1)
        fields=(("Android SDK 目录（留空自动查找）",self.android_sdk),
                ("JDK 根目录（留空自动查找，推荐 17/21）",self.android_jdk),
                ("备用 Gradle 发行目录（可空，优先项目 Wrapper）",self.android_gradle),
                ("Gradle 缓存目录（可空，支持复用已有缓存）",self.android_gradle_home))
        variables=[tk.StringVar(value=var.get()) for _,var in fields]
        for row,((label,_),var) in enumerate(zip(fields,variables)):
            self._label(dialog,label,font_value=self.small).grid(row=row*2,column=0,columnspan=2,sticky="ew",pady=(6,2))
            ttk.Entry(dialog,textvariable=var,width=55).grid(row=row*2+1,column=0,sticky="ew")
            def choose(v=var):
                path=filedialog.askdirectory(parent=dialog,title="选择工具目录")
                if path:v.set(path)
            self._button(dialog,"选择",choose).grid(row=row*2+1,column=1,padx=(6,0))
        timeout=tk.StringVar(value=self.android_timeout.get())
        offline=tk.BooleanVar(value=self.android_offline.get())
        self._label(dialog,"构建超时（秒，默认 1200）",font_value=self.small).grid(row=8,column=0,sticky="w",pady=(12,3))
        ttk.Entry(dialog,textvariable=timeout,width=12).grid(row=9,column=0,sticky="w")
        ttk.Checkbutton(dialog,text="Gradle 离线构建（需要已下载依赖）",variable=offline).grid(row=10,column=0,columnspan=2,sticky="w",pady=8)
        self._label(dialog,"仅使用本机开发环境，不修改系统环境变量。首次构建可能下载 Gradle 与依赖。缺少环境时先运行 android_setup.bat。",
                    color=MUTED,font_value=self.small,wraplength=510,justify="left").grid(row=11,column=0,columnspan=2,sticky="ew",pady=5)
        buttons=tk.Frame(dialog,bg=WHITE)
        buttons.grid(row=12,column=0,columnspan=2,sticky="ew",pady=(10,0))
        def save():
            try:
                o=AndroidOptions(*(v.get().strip() for v in variables),int(timeout.get()),bool(offline.get()))
                for name,value in zip(("sdk","jdk","gradle","gradle_home"),(o.sdk,o.jdk,o.gradle,o.gradle_home)):
                    getattr(self,"android_"+name).set(value)
                self.android_timeout.set(str(o.timeout))
                self.android_offline.set(o.offline)
                self._remember_android_settings(strict=True)
                self._save_settings()
                self.android_status.set("环境配置已保存，请检查环境")
                dialog.destroy()
            except (ValueError,OSError) as exc:
                messagebox.showerror("配置无效",str(exc),parent=dialog)
        self._button(buttons,"保存",save,accent=True).pack(side="left")
        self._button(buttons,"取消",dialog.destroy).pack(side="right")
        dialog.wait_window()

    def _check_android_env(self):
        if self.running or self.manual_browser_running or self.android_checking:return
        try:
            value=self.android_project.get().strip() or str(self.data_dir.parent/"AndroidEnvironmentCheck")
            root=project_root(value,self.data_dir)
            options=self._android_options()
            self._remember_android_settings(strict=True)
            self._save_settings()
        except (OSError,ValueError) as exc:
            messagebox.showerror("Android 环境配置",str(exc),parent=self.root)
            return
        self.android_checking=True
        self.android_check_stop=threading.Event()
        self.android_status.set("正在检查 SDK / JDK ...")
        self._buttons()
        redactor=Redactor.for_servers(self.key.get(),self.servers.values())
        def run():
            try:
                executor=AndroidExecutor(root,self.data_dir,"check",options,
                    redactor=redactor,pause_event=self.android_check_stop)
                result=executor.execute({"turn_id":"check","action":"android","target":"android",
                                         "tool":"android_env","args":{}})
                ok=bool(result.get("android_evidence",{}).get("template_ready"))
                info=result.get("android_observation",result["note"])
                executor.close()
            except Exception as exc:
                ok=False;info=redactor.text(str(exc))
            self.events.put(("android_health",{"ok":ok,"message":info}))
        threading.Thread(target=run,daemon=True).start()

    def _open_browser_downloads(self):
        path=self.data_dir/"browser_downloads"
        try:
            path.mkdir(parents=True,exist_ok=True)
            self._open_path(path)
        except OSError as exc:
            messagebox.showerror("无法打开下载目录",str(exc),parent=self.root)

    def _toggle_manual_browser(self):
        if self.running or self.android_checking:
            return
        if self.manual_browser_running:
            self.manual_browser_stop.set()
            self.browser_status.set("正在关闭登录窗口并保存独立资料。")
            return
        try:
            self._requirements_ready("local",True)
            engine=self._browser_engine_id()
        except ValueError as exc:
            messagebox.showerror("无法启动专用浏览器",str(exc),parent=self.root)
            return
        self.manual_browser_running=True
        self.manual_browser_stop=threading.Event()
        self.browser_status.set("正在启动专用登录窗口…")
        self.browser_manual_btn.configure(text="完成登录 / 关闭")
        self._buttons()
        stop=self.manual_browser_stop
        def run():
            result={"ok":True,"message":"专用登录窗口已关闭，可以开始任务。"}
            try:
                browser=BrowserExecutor(self.data_dir,"manual",engine,pause_event=stop)
                browser.manual_login(stop,lambda name:self.events.put(("browser_manual_ready",{"engine":name})))
            except BrowserProblem as exc:
                result={"ok":False,"message":str(exc)}
            except Exception as exc:
                result={"ok":False,"message":f"专用浏览器运行异常（{type(exc).__name__}）。请检查安装。"}
            finally:
                self.events.put(("browser_manual_done",result))
        self.manual_browser_worker=threading.Thread(target=run,daemon=True)
        self.manual_browser_worker.start()

    def _authorize_auto_all(self,task):
        """A checked option requests authorization for this exact task only."""
        if not self.auto_all.get():
            return True
        targets="本机 PowerShell" if task["mode"]=="local" and task["local_os"]=="windows" else (
            "本机" if task["mode"]=="local" else "、".join(
                f"{item.get('name',item['id'])} ({item.get('host','')})" for item in task["targets"]))
        confirmed=messagebox.askyesno(
            "开启全自动执行",
            f"执行目标：{targets}\n\n"
            "本次任务中，通过校验的普通命令将不再逐条询问，"
            "包括创建、修改、删除文件、安装软件和重启服务。\n"
            "请确认任务和目标服务器可信。首次 SSH 主机校验、"
            "修复过的指令及上次执行状态不明的操作仍需确认。\n"
            "网页新站点、提交、可能改变网页数据的按钮及下载仍保留确认。\n"
            +("Android 项目："+task["android_project"]+"\n首次 Gradle 构建、手机安装和启动仍需确认。\n" if task.get("android_enabled") else "")
            +"\n"
            "只授权本次执行，暂停、结束或重启后自动关闭。确定开启？",
            icon="warning",default="no",parent=self.root)
        if not confirmed:
            self.auto_all.set(False)
        return confirmed

    def _start(self):
        if self.running or self.testing or self.manual_browser_running or self.android_checking:
            return
        try:
            relay=self._read_settings()
            mode=self.mode.get()
            enabled=self.browser_enabled.get()
            self._requirements_ready(mode,enabled)
            android_enabled=bool(self.android_enabled.get())
            android_project=str(project_root(self.android_project.get().strip(),self.data_dir)) if android_enabled else ""
            task_input=self.task_text.get("1.0","end-1c").strip()
            targets=resolve_targets(task_input,self.host_tree.selection(),self.servers) if mode=="ssh" else []
            redactor=Redactor.for_servers(relay.key,self.servers.values())
            task=new_task(redactor.text(task_input),mode,targets,self.inventory_path,
                          local_system().os,self.settings["max_steps"],self.settings["command_timeout"],
                          browser_enabled=bool(enabled),browser_engine=self.settings["browser_engine"],
                          android_enabled=android_enabled,android_project=android_project,
                          android_timeout=self.settings["android_timeout"] if android_enabled else 1200,
                          android_offline=self.settings["android_offline"] if android_enabled else False)
            if not self._authorize_auto_all(task):
                return
            self.task=task
            self.store.save(task)
            self.settings["last_task_id"]=task["id"]
            self._save_settings()
            self._clear_log()
            self._set_text(self.report_text,"任务正在进行。")
            self.tabs.select(self.log_tab)
            self._log(f"任务开始 · {'远程 SSH' if mode=='ssh' else '本地命令'}")
            self._log(task["task"])
            self._launch(task,relay,{s.id:s for s in targets},redactor)
        except (ValueError,OSError,RuntimeError) as exc:
            messagebox.showerror("无法开始任务",str(exc),parent=self.root)

    def _make_approval(self,kind,message):
        if self.pause_event.is_set():
            return "pause"
        request={"kind":kind,"message":message,"done":threading.Event(),"choice":"pause"}
        self.events.put(("approval",request))
        while not request["done"].wait(.1):
            if self.pause_event.is_set():
                request["done"].set()
                return "pause"
        return request["choice"]

    def _launch(self,task,relay,selected,redactor):
        self.pause_event=threading.Event()
        public_targets=[s.public() for s in selected.values()] if task["mode"]=="ssh" else [
            {"id":"local","name":"本机","os":task["local_os"],"shell":local_system().shell}]
        executor=ToolExecutor(selected,self.data_dir/"known_hosts",
                              lambda text:self._make_approval("host",text)=="approve",
                              task["command_timeout"])
        browser=(BrowserExecutor(self.data_dir,task["id"],task["browser_engine"],
                                 approve=self._make_approval,redactor=redactor,
                                 pause_event=self.pause_event,timeout=task["command_timeout"])
                 if task.get("browser_enabled") and not task.get("report_only") else None)
        android=(AndroidExecutor(task["android_project"],self.data_dir,task["id"],self._android_options(task),
                                  approve=self._make_approval,redactor=redactor,pause_event=self.pause_event,
                                  emit=lambda kind,data:self.events.put((kind,data)))
                 if task.get("android_enabled") and not task.get("report_only") else None)
        self._log(redactor.text("模型接口："+API_MODES[relay.mode]+
                  (" · "+(relay.model_id or "自动获取唯一模型") if relay.mode=="openai" else "")))
        runner=AgentRunner(task,self.store,relay,executor,public_targets,redactor,
                           lambda kind,data:self.events.put((kind,data)),self._make_approval,
                           self.pause_event,self.auto.get(),auto_all=self.auto_all.get(),browser=browser,android=android)
        self.running=True
        self.browser_status.set("任务已启用网页操作" if browser is not None else "本次任务未启用网页操作")
        self.android_status.set("任务已启用 Android 开发" if android is not None else "本次任务未启用 Android 开发")
        self.worker=threading.Thread(target=runner.run,daemon=True)
        self._buttons()
        self.worker.start()

    def _pause_task(self):
        if self.running:
            self.pause_event.set()
            self.detail.set("正在暂停，当前操作结束并保存后生效。")
            self.pause_btn.state(["disabled"])
            self._log("收到暂停请求，等待当前操作安全结束。","warning")

    def _resume(self):
        if self.running or self.testing or self.manual_browser_running or self.android_checking or self.task is None:
            return
        try:
            task=self.store.load(self.store.path(self.task["id"]))
            if task["phase"]=="finished":
                raise ValueError("任务已完成。请新建任务。")
            self.mode.set(task["mode"])
            self._set_task_input(task["task"])
            relay=self._read_settings()
            if not task.get("report_only"):
                task["browser_enabled"]=bool(self.browser_enabled.get())
                task["browser_engine"]=self.settings["browser_engine"]
                task["android_enabled"]=bool(self.android_enabled.get())
                if task["android_enabled"]:
                    chosen=str(project_root(self.android_project.get().strip(),self.data_dir))
                    if task.get("android_project") and chosen!=str(project_root(task["android_project"],self.data_dir)):
                        raise ValueError("不能在继续任务时更换 Android 项目目录，请新建任务。")
                    task["android_project"]=chosen
                    task["android_timeout"]=self.settings["android_timeout"]
                    task["android_offline"]=self.settings["android_offline"]
            self._requirements_ready(task["mode"],task["browser_enabled"] and not task.get("report_only"))
            if task["mode"]=="local" and local_system().os!=task["local_os"]:
                raise ValueError("当前本地系统与任务记录不一致。")
            selected=verify_targets(task,self.servers)
            if selected:
                self.host_tree.selection_set(tuple(selected))
            if task["steps"] and task["steps"][-1]["result"].get("uncertain") and task["phase"]!="executing":
                if not messagebox.askyesno("核对上次操作",
                    "上次操作的执行状态未知。请先检查目标系统、网页或 Android 项目/手机状态。确认已经核对并继续？",parent=self.root):
                    return
            task["max_steps"]=self.settings["max_steps"]
            task["command_timeout"]=self.settings["command_timeout"]
            if len(task["steps"])>=task["max_steps"] and not task.get("report_only"):
                raise ValueError("已达到当前最大步数，请先增大最大步骤数。")
            if task.get("report_only"):
                self.auto_all.set(False)
            elif not self._authorize_auto_all(task):
                return
            task["invalid_streak"]=0
            self.task=task
            self.store.save(task)
            self._save_settings()
            self._log("从已保存的任务进度继续。","success")
            self._launch(task,relay,selected,Redactor.for_servers(relay.key,self.servers.values()))
        except (ValueError,OSError,RuntimeError,KeyError) as exc:
            messagebox.showerror("无法继续任务",str(exc),parent=self.root)

    def _show_task(self,task):
        self.task=task
        self.auto_all.set(False)
        self.browser_enabled.set(bool(task.get("browser_enabled",False)))
        self.browser_engine.set(ENGINES.get(task.get("browser_engine","auto"),ENGINES["auto"]))
        self.android_enabled.set(bool(task.get("android_enabled",False)))
        if task.get("android_project"):
            self.android_project.set(task["android_project"])
            self.android_timeout.set(str(task["android_timeout"]))
            self.android_offline.set(bool(task["android_offline"]))
        self.mode.set(task["mode"])
        self._set_task_input(task["task"])
        self.max_steps.set(str(task["max_steps"]))
        self.command_timeout.set(str(task["command_timeout"]))
        if task["mode"]=="ssh":
            try:
                verify_targets(task,self.servers)
            except ValueError:
                if task.get("inventory_path") and Path(task["inventory_path"]).is_file():
                    try:
                        self._load_inventory(task["inventory_path"])
                    except (OSError,ValueError):
                        pass
            ids=tuple(item["id"] for item in task["targets"] if item["id"] in self.servers)
            self.host_tree.selection_set(ids)
        self._clear_log()
        self._log("已加载任务记录。")
        self._log(task["task"])
        for number,step in enumerate(task["steps"],1):
            action,result=step["action"],step["result"]
            self._log(f"第 {number} 步 · {action.get('action')} · {action.get('target','')}","command")
            if action.get("command"):
                self._log(action["command"],"command")
            elif action.get("action")=="browser":
                self._log(describe_browser_action(action),"command")
            elif action.get("action")=="android":
                self._log(describe_android_action(action),"command")
            self._log(f"结果：{result.get('status')}，退出码 {result.get('exit_code')}","info")
            for key in ("note","stdout","stderr"):
                if result.get(key):
                    self._log(result[key],"output")
        self._set_text(self.report_text,task.get("summary") or "任务尚未完成。")
        if task.get("browser_state"):
            self._log("最近网页观察（历史编号已失效）","info")
            self._log(task["browser_state"],"output")
        if task.get("android_state"):
            self._log("最近 Android 观察（历史记录）","info")
            self._log(task["android_state"],"output")
        self._update_state({**task,"steps":len(task["steps"])})
        self._buttons()

    def _set_task_input(self,text):
        self.task_text.configure(state="normal")
        self.task_text.delete("1.0","end")
        self.task_text.insert("1.0",text)

    def _load_task(self):
        if self.running or self.manual_browser_running or self.android_checking:
            return
        path=filedialog.askopenfilename(parent=self.root,title="打开任务记录",
                    initialdir=self.store.root,filetypes=[("任务 JSON","*.json")])
        if not path:
            return
        try:
            task=self.store.load(path)
            self.store.save(task)
            self._show_task(task)
            self.settings["last_task_id"]=task["id"]
            self._save_settings()
        except (OSError,ValueError,KeyError) as exc:
            messagebox.showerror("任务记录无法打开",str(exc),parent=self.root)

    def _update_state(self,data):
        status_names={"ready":"待命","running":"执行中","paused":"已暂停","finished":"已完成"}
        phase_names={"deciding":"准备下一步","waiting_model":"等待 AI","prepared":"等待执行",
                     "executing":"正在执行","finished":"完成"}
        state=data["status"]
        visible_phase=("等待最终报告" if data.get("report_only") and data["phase"]=="waiting_model"
                       else phase_names.get(data["phase"],"执行中"))
        self.status.set(visible_phase if state=="running" else status_names.get(state,state))
        self.steps.set(f"{data['steps']} / {data['max_steps']}")
        self.invalids.set(f"{data['invalid_streak']} / {2 if data.get('report_only') else 3}")
        self.detail.set(data.get("reason") or phase_names.get(data["phase"],"待命"))

    def _buttons(self):
        busy=self.running or self.testing or self.manual_browser_running or self.android_checking
        for control in self.controls:
            control.state(["disabled"] if busy else ["!disabled"])
        self.task_text.configure(state="disabled" if self.running else "normal")
        self.start_btn.state(["disabled"] if busy else ["!disabled"])
        self.pause_btn.state(["!disabled"] if self.running else ["disabled"])
        self.resume_btn.state(["!disabled"] if not busy and self.task and
                              self.task["phase"]!="finished" else ["disabled"])
        self.load_btn.state(["disabled"] if busy else ["!disabled"])
        self.test_btn.state(["disabled"] if busy or self.testing else ["!disabled"])
        self.browser_manual_btn.state(["disabled"] if self.running or self.testing or self.android_checking else ["!disabled"])
        self.export_btn.state(["!disabled"] if self.task is not None and not self.running else ["disabled"])
        self._model_controls()
        if not busy:
            self._mode_changed()

    def _approval_dialog(self,request):
        if request["done"].is_set():
            return
        kind=request["kind"]
        title={"command":"确认执行命令","host":"确认 SSH 主机密钥","recover":"核对上次执行状态",
               "browser_origin":"授权网页站点","browser_action":"确认网页操作",
               "browser_manual":"等待人工网页操作","android_write":"确认 Android 工具",
               "android_build":"授权 Android 项目构建","android_device":"确认手机操作"}[kind]
        dialog=tk.Toplevel(self.root)
        dialog.title(title)
        self.root.update_idletasks()
        x=max(0,self.root.winfo_rootx()+(self.root.winfo_width()-700)//2)
        y=max(0,self.root.winfo_rooty()+(self.root.winfo_height()-440)//2)
        dialog.geometry(f"700x440+{x}+{y}")
        dialog.minsize(640 if kind=="command" else 520,350)
        dialog.configure(bg=WHITE,padx=16,pady=16)
        dialog.transient(self.root)
        dialog.grab_set()
        self._label(dialog,title,font_value=self.heading).pack(fill="x",pady=(0,10))
        actions=tk.Frame(dialog,bg=WHITE)
        actions.pack(side="bottom",fill="x",pady=(10,0))
        if kind=="command":
            warning=("当前已开启全自动；本条命令仍需保护性确认。" if self.auto_all.get() else
                     "开启全自动后，本次后续通过校验的命令（包括写入、删除和重启）不再逐条确认。暂停或结束后自动关闭。")
            self._label(dialog,warning,color="#9a5e18",font_value=self.small,
                        wraplength=600,justify="left").pack(side="bottom",fill="x",pady=(8,0))
        text=self._text_area(dialog,"#f4f8fa",INK,mono=kind=="command")
        self._set_text(text,request["message"])
        def finish(choice):
            if self.pause_event.is_set() or request["done"].is_set():
                choice="pause"
            request["choice"]=choice
            if choice=="pause":
                self.pause_event.set()
            request["done"].set()
            dialog.destroy()
        primary=("允许执行" if kind in ("command","browser_action","android_write","android_build","android_device") else
                 "人工操作已完成" if kind=="browser_manual" else "确认并继续")
        self._button(actions,primary,lambda:finish("approve"),accent=True).pack(side="left")
        if kind=="command" and not self.auto_all.get():
            self._button(actions,"允许并开启全自动",lambda:finish("approve_all")).pack(side="left",padx=(8,0))
        if kind!="recover":
            self._button(actions,"拒绝",lambda:finish("deny")).pack(side="left",padx=8)
        self._button(actions,"暂停任务",lambda:finish("pause")).pack(side="right")
        dialog.protocol("WM_DELETE_WINDOW",lambda:finish("pause"))
        dialog.wait_window()

    def _poll(self):
        try:
            for _ in range(120):
                try:
                    kind,data=self.events.get_nowait()
                except queue.Empty:
                    break
                if kind=="log":
                    self._log(data["message"],data["level"])
                elif kind=="state":
                    self._update_state(data)
                elif kind=="approval":
                    self._approval_dialog(data)
                elif kind=="execution_permission":
                    self.auto_all.set(bool(data["auto_all"]))
                elif kind=="report":
                    self._set_text(self.report_text,data["text"])
                    self.tabs.select(self.report_tab)
                elif kind=="health":
                    self.testing=False
                    if data["ok"]:
                        info=data["data"]
                        state=info.get("state","unknown")
                        if info.get("protocol")=="openai":
                            choices=info["model_ids"]
                            self.model_combo.configure(values=choices)
                            selected=info.get("model_id","")
                            if info.get("local_relay") and len(choices)==1:
                                selected=choices[0]
                            if selected and (not self.model_name.get().strip() or info.get("local_relay") and len(choices)==1):
                                self.model_name.set(selected)
                                self.settings["model_id"]=selected
                                try:
                                    self._save_settings()
                                except OSError:
                                    self._log("模型已选中，但本地设置保存失败。","warning")
                            if state=="paused":
                                self.connection_label.set("模型 API · 中转暂停")
                            elif self.model_name.get().strip():
                                self.connection_label.set("模型 API · 列表可达")
                            else:
                                self.connection_label.set("模型 API · 请选择模型")
                            self._log(f"OpenAI 兼容接口可达，发现 {len(choices)} 个模型；测试连接未发起生成请求。","success")
                            if info.get("version"):
                                self._log(f"中转站 V{info['version']} · {info.get('platform','')} · {state}")
                            if self.model_name.get().strip() and self.model_name.get().strip() not in choices:
                                self._log("填写的模型未列在 /models 中，请核对模型名。","warning")
                            elif not self.model_name.get().strip():
                                self._log("请在模型名称下拉栏选择模型，或直接输入该服务的模型标识。")
                        else:
                            self.connection_label.set("旧版中转 · "+("已暂停" if state=="paused" else "可用 V"+str(info.get("version","?"))))
                            self._log(f"中转服务连接成功，状态 {state}，版本 {info.get('version','?')}。","success")
                        if info.get("pause_reason"):
                            self._log(info["pause_reason"],"warning")
                    else:
                        self.connection_label.set("模型 API · 连接失败")
                        self._log(data["message"],"warning")
                    self._buttons()
                elif kind=="android_health":
                    self.android_checking=False
                    self.android_status.set("基本开发环境已找到" if data["ok"] else "环境缺项，请查看日志")
                    self._log(data["message"],"success" if data["ok"] else "warning")
                    self._buttons()
                    if self.closing:
                        self._destroy()
                        return
                elif kind=="browser_manual_ready":
                    self.browser_status.set("请在专用窗口手动登录，完成后点击关闭。")
                    self._log("专用浏览器已打开（"+ENGINES.get(data["engine"],data["engine"])+
                              "），此时不会向 AI 回传网页内容。","success")
                elif kind=="browser_manual_done":
                    self.manual_browser_running=False
                    self.manual_browser_worker=None
                    self.browser_manual_btn.configure(text="专用浏览器登录")
                    self.browser_status.set("未运行 · 独立登录资料保留")
                    self._log(data["message"],"success" if data["ok"] else "warning")
                    self._buttons()
                    if self.closing:
                        self._destroy()
                        return
                elif kind=="done":
                    self.running=False
                    self.worker=None
                    self.auto_all.set(False)
                    self.android_status.set("未运行 · Android 项目及构建成果保留")
                    self.browser_status.set("未运行 · 独立登录资料保留")
                    self._buttons()
                    if self.closing:
                        self._destroy()
                        return
        finally:
            try:
                if self.root.winfo_exists():
                    self.root.after(80,self._poll)
            except tk.TclError:
                pass

    def _show_report(self):
        self.tabs.select(self.report_tab)

    def _copy_report(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.report_text.get("1.0","end-1c"))

    def _export_report(self):
        if self.task is None or self.running:
            return
        try:
            self._open_path(self.store.report(self.task))
        except OSError as exc:
            messagebox.showerror("无法保存报告",str(exc),parent=self.root)

    def _open_path(self,path):
        try:
            if os.name=="nt":
                os.startfile(str(path))
            else:
                subprocess.Popen(["xdg-open",str(path)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        except OSError as exc:
            messagebox.showerror("无法打开",str(exc),parent=self.root)

    def _close(self):
        if self.running:
            self.closing=True
            self._pause_task()
        elif self.android_checking:
            self.closing=True
            self.android_check_stop.set()
        elif self.manual_browser_running:
            self.closing=True
            self.manual_browser_stop.set()
            self.browser_status.set("正在关闭专用浏览器。")
        else:
            self._destroy()

    def _destroy(self):
        try:
            self.settings.update({"relay_url":self.url.get(),"api_key":self.key.get(),
                                  "api_mode":self._api_mode_id(),"model_id":self.model_name.get().strip(),
                                  "api_use_proxy":self.api_proxy.get(),"mode":self.mode.get(),"auto_readonly":self.auto.get(),
                                  "browser_engine":self._browser_engine_id()})
            for field,variable in (("relay_timeout",self.relay_timeout),
                                   ("command_timeout",self.command_timeout),("max_steps",self.max_steps)):
                try:
                    self.settings[field]=int(variable.get())
                except ValueError:
                    pass
            self._remember_android_settings()
            self._save_settings()
        except (OSError,ValueError):
            pass
        self.root.destroy()



