"""Local task checkpoints and readable diagnostic reports."""
from datetime import datetime
import json
import os
from pathlib import Path
import re
import tempfile
import uuid
from .browser_protocol import ENGINES, OBSERVATION_LIMIT, describe_browser_action, protect_text
from .android_protocol import STATE_LIMIT as ANDROID_STATE_LIMIT, describe_android_action


def now_text():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def atomic_text(path, text):
    path=Path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    temporary=None
    try:
        with tempfile.NamedTemporaryFile(mode="w",encoding="utf-8",dir=path.parent,
                                         prefix=path.name+".",suffix=".tmp",delete=False) as file:
            temporary=Path(file.name)
            file.write(text)
        os.replace(temporary,path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def save_json(path, value):
    atomic_text(path,json.dumps(value,ensure_ascii=False,indent=2)+"\n")


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def new_task(text, mode, targets, inventory_path, local_os, max_steps, command_timeout, *,
             browser_enabled=False, browser_engine="auto",
             android_enabled=False, android_project="", android_timeout=1200, android_offline=False):
    text=text.strip()
    if not text or len(text)>8000:
        raise ValueError("请输入任务，长度须为 1～8000 个字符。")
    if mode not in ("local","ssh"):
        raise ValueError("请选择执行模式。")
    if mode=="ssh" and not targets:
        raise ValueError("请选择至少一台远程服务器。")
    if not 1<=max_steps<=100 or not 5<=command_timeout<=600:
        raise ValueError("最大步数范围为 1～100，命令超时范围为 5～600 秒。")
    if (type(browser_enabled) is not bool or not isinstance(browser_engine,str) or browser_engine not in ENGINES):
        raise ValueError("浏览器任务配置无效。")
    if (type(android_enabled) is not bool or not isinstance(android_project,str) or
            len(android_project)>2048 or "\x00" in android_project or
            (android_enabled and not android_project.strip()) or
            type(android_timeout) is not int or not 60<=android_timeout<=7200 or type(android_offline) is not bool):
        raise ValueError("Android 任务配置无效。")
    return {
        "schema":1,"id":uuid.uuid4().hex,"created_at":now_text(),"updated_at":now_text(),
        "task":text,"mode":mode,"inventory_path":str(inventory_path or ""),
        "targets":[s.identity() for s in targets] if mode=="ssh" else [
            {"id":"local","name":"本机","os":local_os}],
        "local_os":local_os,"max_steps":max_steps,"command_timeout":command_timeout,
        "status":"ready","phase":"deciding","reason":"","pending":None,
        "connected":{},"steps":[],"seen_request_ids":[],"invalid_streak":0,
        "last_error":"","summary":"","report_only":False,
        "browser_enabled":browser_enabled,"browser_engine":browser_engine,"browser_state":"",
        "android_enabled":android_enabled,"android_project":android_project,
        "android_timeout":android_timeout,"android_offline":android_offline,"android_state":""
    }


def verify_targets(task, servers):
    """Use the same explicit hosts/accounts when a saved task is resumed."""
    if task["mode"]=="local":
        return {}
    result={}
    for identity in task["targets"]:
        server=servers.get(identity["id"])
        if server is None or server.identity()!=identity:
            raise ValueError(f"服务器 {identity['id']} 的配置与任务记录不一致，请选择原配置或新建任务。")
        result[server.id]=server
    return result


class TaskStore:
    def __init__(self, root):
        self.root=Path(root)
        self.root.mkdir(parents=True,exist_ok=True)

    def path(self, task_id):
        if not isinstance(task_id,str) or not re.fullmatch(r"[a-f0-9]{32}",task_id):
            raise ValueError("任务 ID 无效。")
        return self.root/(task_id+".json")

    def save(self, task):
        task["updated_at"]=now_text()
        save_json(self.path(task["id"]),task)

    def load(self, path):
        path=Path(path)
        if path.stat().st_size>20_000_000:
            raise ValueError("任务记录文件过大。")
        task=load_json(path)
        if not isinstance(task,dict) or task.get("schema")!=1:
            raise ValueError("任务记录格式无效。")
        self.path(task.get("id"))
        required={"task","mode","targets","local_os","status","phase","pending",
                  "steps","seen_request_ids","connected","invalid_streak","max_steps",
                  "command_timeout","summary","inventory_path","reason","last_error"}
        if required-task.keys():
            raise ValueError("任务记录缺少必要字段。")
        task.setdefault("report_only",False)
        task.setdefault("browser_enabled",False)
        task.setdefault("browser_engine","auto")
        task.setdefault("browser_state","")
        if (type(task["browser_enabled"]) is not bool or
                not isinstance(task["browser_engine"],str) or task["browser_engine"] not in ENGINES or
                not isinstance(task["browser_state"],str) or len(task["browser_state"])>OBSERVATION_LIMIT):
            raise ValueError("任务记录中的浏览器配置或观察内容无效。")
        for key,value in (("android_enabled",False),("android_project",""),("android_timeout",1200),
                          ("android_offline",False),("android_state","")):
            task.setdefault(key,value)
        if (type(task["android_enabled"]) is not bool or not isinstance(task["android_project"],str) or
                len(task["android_project"])>2048 or "\x00" in task["android_project"] or
                (task["android_enabled"] and not task["android_project"].strip()) or
                type(task["android_timeout"]) is not int or not 60<=task["android_timeout"]<=7200 or
                type(task["android_offline"]) is not bool or not isinstance(task["android_state"],str) or
                len(task["android_state"])>ANDROID_STATE_LIMIT):
            raise ValueError("任务记录中的 Android 配置无效。")
        if type(task["report_only"]) is not bool or (task["report_only"] and
                (task["pending"] is not None or task["phase"] in ("prepared","executing"))):
            raise ValueError("最终报告阶段的任务记录状态无效。")
        if (task["mode"] not in ("local","ssh") or
                task["phase"] not in ("deciding","waiting_model","prepared","executing","finished") or
                task["status"] not in ("ready","running","paused","finished") or
                not isinstance(task["task"],str) or not isinstance(task["targets"],list) or
                not task["targets"] or not isinstance(task["steps"],list) or
                not isinstance(task["connected"],dict) or not isinstance(task["seen_request_ids"],list) or
                task["local_os"] not in ("linux","windows") or
                type(task["max_steps"]) is not int or not 1<=task["max_steps"]<=100 or
                type(task["command_timeout"]) is not int or not 5<=task["command_timeout"]<=600 or
                type(task["invalid_streak"]) is not int or not 0<=task["invalid_streak"]<=3):
            raise ValueError("任务记录状态无效。")
        if not all(isinstance(item,dict) and isinstance(item.get("id"),str) for item in task["targets"]):
            raise ValueError("任务记录中的服务器无效。")
        ids=[item["id"] for item in task["targets"]]
        if len(ids)!=len(set(ids)) or (task["mode"]=="local" and ids!=["local"]) or (task["mode"]=="ssh" and "local" in ids):
            raise ValueError("任务目标不一致。")
        if task["phase"] in ("prepared","executing") and not isinstance(task["pending"],dict):
            raise ValueError("任务记录缺少待处理指令。")
        for step in task["steps"]:
            if not isinstance(step,dict) or not isinstance(step.get("action"),dict) or not isinstance(step.get("result"),dict):
                raise ValueError("任务记录中的执行结果无效。")
        if task["status"]=="running":
            task["status"]="paused"
            task["reason"]="上次客户端运行被中断，继续前将检查未完成操作。"
        return task

    def report(self, task):
        lines=[f"任务执行报告  {task['id']}",f"任务：{task['task']}",
               f"状态：{task['status']}",f"更新：{task['updated_at']}","",
               "任务总结",task.get("summary") or "任务尚未完成。","",
               "执行记录"]
        for number,step in enumerate(task["steps"],1):
            action,result=step["action"],step["result"]
            description=(describe_browser_action(action) if action.get("action")=="browser"
                         else describe_android_action(action) if action.get("action")=="android"
                         else action.get("command",""))
            lines.extend(["",f"[{number}] {action['action']}  {action.get('target','')}",
                          description,f"结果：{result.get('status')}  退出码：{result.get('exit_code')}",
                          result.get("note","")])
            if result.get("stdout"):
                lines.extend(["标准输出",result["stdout"]])
            if result.get("stderr"):
                lines.extend(["错误输出",result["stderr"]])
        if task.get("browser_state"):
            lines.extend(["","最近一次网页观察（历史证据；元素编号不能直接重用）",
                          protect_text(task["browser_state"])[:OBSERVATION_LIMIT]])
        if task.get("android_state"):
            lines.extend(["","最近 Android 工具观察（历史状态；APK 和设备编号需要重新检查）",
                          protect_text(task["android_state"])[:ANDROID_STATE_LIMIT]])
        path=self.root/(task["id"]+".report.txt")
        atomic_text(path,"\n".join(lines)+"\n")
        return path

