"""The agent decision/execution loop, with a durable checkpoint before each action."""
import json
import uuid

from .execution import is_readonly, tool_result
from .protocol import build_prompt, parse_decision, shorten, DecisionError, FinishFormatError
from .relay import RelayFailure
from .tasks import now_text
from .browser_protocol import (browser_action_for_record,describe_browser_action,
                               protect_text,OBSERVATION_LIMIT)
from .android_protocol import (record_action as android_action_for_record,describe_android_action,
                               STATE_LIMIT as ANDROID_STATE_LIMIT)
from .android import verification_report


class AgentRunner:
    def __init__(self, task, store, relay, executor, public_targets, redactor,
                 emit, approve, pause_event, auto_readonly=True, auto_all=False,
                 browser=None, android=None):
        self.task,self.store,self.relay,self.executor=task,store,relay,executor
        self.public_targets,self.redactor=public_targets,redactor
        self.emit,self.approve,self.pause_event=emit,approve,pause_event
        self.auto_readonly=auto_readonly
        # This permission belongs only to the currently authorised run.
        # Never obtain it from an AI reply or a saved task/settings file.
        self.auto_all=bool(auto_all)
        self.browser=browser
        self.browser_allowed=browser is not None and task.get("browser_enabled") is True
        self.android=android
        self.android_allowed=android is not None and task.get("android_enabled") is True
        self.allowed={item["id"] for item in public_targets}
        self._repair_notice=""

    def _enable_auto_all(self):
        self.auto_all=True
        self._log("已开启本次任务全自动模式：已校验的普通命令不再逐条确认。保护性确认仍然有效。","warning")
        self.emit("execution_permission",{"auto_all":True})

    def _log(self, message, level="info"):
        self.emit("log",{"level":level,"message":self.redactor.text(message)})

    def _publish(self):
        task=self.task
        self.emit("state",{key:task[key] for key in
                          ("id","status","phase","reason","max_steps","invalid_streak")}
                  | {"steps":len(task["steps"]),"report_only":bool(task.get("report_only",False))})

    def _save(self):
        self.store.save(self.task)
        self._publish()

    def _pause(self, reason):
        task=self.task
        if task["phase"]=="waiting_model":
            task["phase"]="deciding"
        task["status"]="paused"
        task["reason"]=self.redactor.text(reason)
        self._save()
        self._log("任务暂停 · "+task["reason"],"warning")

    def _record(self, action, result):
        task=self.task
        clean=dict(result)
        observation=clean.pop("browser_observation",None)
        android_observation=clean.pop("android_observation",None)
        for field in ("stdout","stderr","note"):
            clean[field]=self.redactor.text(clean.get(field, ""))
        clean["stdout"]=shorten(clean.get("stdout"),20000)
        clean["stderr"]=shorten(clean.get("stderr"),12000)
        recorded_action=dict(action)
        if action["action"]=="browser":
            recorded_action=browser_action_for_record(action,self.redactor)
            # Browser history contains only compact summaries. Persist the
            # newest bounded observation in one separate task field.
            clean["stdout"]=shorten(protect_text(clean["stdout"]),500)
            clean["stderr"]=shorten(protect_text(clean["stderr"]),500)
            clean["note"]=shorten(protect_text(clean["note"]),1000)
            if isinstance(observation,str):
                task["browser_state"]=self.redactor.text(protect_text(observation))[:OBSERVATION_LIMIT]
        if action["action"]=="android":
            recorded_action=android_action_for_record(action,self.redactor)
            clean["stdout"]=shorten(protect_text(clean["stdout"]),1800)
            clean["stderr"]=shorten(protect_text(clean["stderr"]),1000)
            clean["note"]=shorten(protect_text(clean["note"]),1500)
            if isinstance(android_observation,str):
                task["android_state"]=self.redactor.text(protect_text(android_observation))[:ANDROID_STATE_LIMIT]
            if isinstance(clean.get("android_evidence"),dict):
                clean["android_evidence"]=self.redactor.data(clean["android_evidence"])
        if "reason" in recorded_action:
            recorded_action["reason"]=self.redactor.text(recorded_action["reason"])
        record={"time":now_text(),"action":recorded_action,"result":clean}
        task["steps"].append(record)
        if action["action"]=="connect" and clean["status"]=="ok" and isinstance(clean.get("system"),dict):
            task["connected"][action["target"]]=clean["system"]
        task["pending"]=None
        task["phase"]="deciding"
        self._save()
        self._log(f"结果：{clean['status']}  退出码：{clean.get('exit_code')}  "
                  f"耗时：{clean.get('duration_seconds',0):g}s",
                  "success" if clean["status"]=="ok" else "warning")
        for key in ("note","stdout","stderr"):
            if clean.get(key):
                self._log(clean[key],"output" if key!="stderr" else "warning")
        if action["action"]=="browser" and isinstance(observation,str):
            self._log(task["browser_state"],"output")
        if action["action"]=="android" and isinstance(android_observation,str):
            self._log(task["android_state"],"output")
        return clean

    def _invalid(self, reason, raw):
        task=self.task
        task["invalid_streak"]+=1
        task["last_error"]=self.redactor.text(reason)
        task["phase"]="deciding"
        self._save()
        report_only=bool(task.get("report_only"))
        limit=2 if report_only else 3
        label="结束报告校验失败" if report_only else "AI 指令校验失败"
        if "BEGIN_FILE" in raw or "android_write_file" in raw:
            self._log("Android 源码回复正文已省略（避免记录未校验的源码）。","output")
        elif "browser_" in raw and '"tool"' in raw:
            self._log("网页指令正文已省略（避免记录未校验的输入文字）。","output")
        else:
            self._log(shorten(raw,1800),"output")
        # Keep the actual reason visible at the bottom of the log, after
        # a long response excerpt, rather than scrolling it out of view.
        self._log(f"{label} {task['invalid_streak']}/{limit} · {task['last_error']}","warning")
        if task["invalid_streak"]>=limit:
            self._pause("结束报告格式仍不正确，已停止自动补问。执行记录已保留，继续任务时只请求最终报告。"
                        if report_only else "连续三次 AI 回复不符合指令协议，请检查模型服务后手动继续。")
            return True
        return False

    def _next_decision(self):
        task=self.task
        self._repair_notice=""
        turn=uuid.uuid4().hex[:12]
        task["phase"]="waiting_model"
        self._save()
        self._log("等待最终报告 · 不再执行新命令" if task.get("report_only") else
                  f"第 {len(task['steps'])+1} 步 · 等待 AI 分析")
        prompt=build_prompt(task,turn,self.public_targets,self.redactor,browser_enabled=self.browser_allowed,android_enabled=self.android_allowed)
        previous_model=getattr(self.relay,"model_id","")
        reply=self.relay.ask(prompt,expected_turn_id=turn)
        current_model=getattr(self.relay,"model_id","")
        if current_model and not previous_model:
            self._log("已选择模型："+current_model)
        self._log(f"收到 AI 回复 · {len(reply.text)} 字符"+(
            f" · {reply.elapsed_seconds:g}s" if isinstance(reply.elapsed_seconds,(int,float)) else ""))
        try:
            if reply.request_id in task["seen_request_ids"]:
                raise DecisionError("HTTP 请求 ID 重复，拒绝使用旧响应。")
            task["seen_request_ids"].append(reply.request_id)
            repair_notices=[]
            decision=parse_decision(reply.text,turn,task["mode"],self.allowed,task["connected"],
                                    local_os=task["local_os"],repair_notices=repair_notices,
                                    browser_enabled=self.browser_allowed,android_enabled=self.android_allowed)
            if task.get("report_only") and decision["action"]!="finish":
                raise FinishFormatError("已进入收尾阶段，只允许 finish，不接受新的执行或连接指令。")
            if decision["action"]=="execute" and self.redactor.text(decision["command"])!=decision["command"]:
                raise DecisionError("指令包含本地凭据或明确的敏感令牌，请改用本地已配置工具。")
            if decision["action"]=="browser" and self.redactor.data(decision["args"])!=decision["args"]:
                raise DecisionError("网页指令包含本地凭据或明确的敏感令牌；登录及敏感字段请人工处理。")
            if decision["action"]=="android" and self.redactor.data(decision["args"])!=decision["args"]:
                raise DecisionError("Android 工具指令包含本地已配置凭据，请由用户在本机管理。")
        except DecisionError as exc:
            if isinstance(exc,FinishFormatError) and not task.get("report_only"):
                task["report_only"]=True
                task["invalid_streak"]=0
                self._log("已确认本轮是结束指令，仅补全报告，不再执行命令。","warning")
            if self.pause_event.is_set():
                task["last_error"]=self.redactor.text(str(exc))
                self._pause("已收到暂停请求；本轮未执行命令。")
                return None
            if self._invalid(str(exc),reply.text):
                return None
            return {}
        if self.pause_event.is_set() and decision["action"]!="finish":
            self._pause("已收到暂停请求，本轮未执行命令。")
            return None
        task["invalid_streak"]=0
        task["last_error"]=""
        if repair_notices:
            self._repair_notice="\n".join(repair_notices)
            self._log(self._repair_notice,"warning")
        return decision

    def _finish(self, decision):
        task=self.task
        task["summary"]=self.redactor.text(decision["summary"])
        actual=verification_report(task,root=self.android.root if self.android_allowed else None)
        if actual:
            task["summary"]+="\n\n"+self.redactor.text(actual)
        task["pending"]=None
        task["report_only"]=False
        task["phase"]="finished"
        task["status"]="finished"
        task["reason"]="任务完成"
        self._save()
        try:
            path=self.store.report(task)
        except OSError as exc:
            path=""
            self._log(f"报告文件暂时无法写入：{exc}","warning")
        self._log("任务完成，已保存报告。","success")
        self.emit("report",{"text":task["summary"],"path":str(path)})

    def _resolve_interrupted_action(self):
        task=self.task
        if task["phase"]!="executing":
            return True
        action=task["pending"]
        description=(describe_browser_action(action,self.redactor) if action.get("action")=="browser"
                     else describe_android_action(action,self.redactor) if action.get("action")=="android"
                     else action.get("command",action.get("action","")))
        message=("上一次客户端在操作过程中中断，操作可能已经执行。\n\n"
                 f"目标：{action.get('target','')}\n"
                 f"操作：{description}\n\n"
                 "请确认已检查目标系统或网页状态。继续将把此操作记录为结果未知，不会自动重放。")
        if self.approve("recover",self.redactor.text(message))!="approve":
            self._pause("等待核对上一次执行状态。")
            return False
        result=tool_result("unknown",uncertain=True,
                     note="上一次客户端意外中断，操作是否完成未知；请根据当前状态重新分析。")
        if action.get("action")=="browser":
            result["browser_observation"]="上次网页操作状态未知；旧元素编号失效，请重新打开并检查页面，不自动重放。"
        if action.get("action")=="android":
            result["android_observation"]="上次 Android 操作状态未知；请重新检查项目、APK 和设备，不自动重放。"
            kinds={"android_build":"build","android_test":"test","android_lint":"lint","android_install":"install","android_launch":"launch"}
            if action.get("tool") in kinds:
                result["android_evidence"]={"kind":kinds[action["tool"]],"success":False}
        self._record(action,result)
        return True

    def run(self):
        task=self.task
        try:
            if task["phase"]=="finished":
                self._publish()
                return
            if task.get("report_only") and task.get("pending") is not None:
                self._pause("最终报告阶段发现不一致的待执行指令，已阻止执行；请检查任务记录。")
                return
            task["status"]="running"
            task["reason"]=""
            if self.browser_allowed and not task.get("report_only"):
                task["browser_state"]=("专用浏览器当前尚未打开；上次会话的元素编号不能使用。"
                                       "请 browser_open 打开用户指定的网页，重新观察后操作。")
            elif task.get("browser_state") and not task.get("report_only"):
                task["browser_state"]="本次任务未启用网页操作；历史元素编号已全部失效。"
            if self.android_allowed and not task.get("report_only"):
                task["android_state"]="本次 Android 会话已开始；请先检查环境和项目，旧 APK/设备编号需重新核验。"
            elif task.get("android_state") and not task.get("report_only"):
                task["android_state"]="本次任务未启用 Android 工具，历史编号已失效。"
            if self.auto_all:
                self._enable_auto_all()
            if task["phase"]=="waiting_model":
                task["phase"]="deciding"
            self._save()
            if not self._resolve_interrupted_action():
                return
            restored_action=task["pending"] is not None
            if restored_action and task["pending"].get("action")=="browser":
                # A browser checkpoint contains deliberately redacted args.
                # Never replay a click/fill/navigation from an ended context.
                previous=task["pending"]
                result=tool_result("denied",note="上次未执行的网页指令已失效，未重放；请重新打开页面并选择新元素。")
                result["browser_observation"]="浏览器会话已结束，旧元素编号全部失效。"
                self._record(previous,result)
                restored_action=False
            if restored_action and task["pending"].get("action")=="android":
                previous=task["pending"]
                result=tool_result("denied",note="上次未执行的 Android 指令已失效；未重放，请重新读取文件和设备状态。")
                result["android_observation"]="旧 Android 指令未执行。请使用新指令重新检查当前项目。"
                self._record(previous,result)
                restored_action=False
            while task.get("report_only") or len(task["steps"])<task["max_steps"]:
                if self.pause_event.is_set():
                    self._pause("已暂停，任务进度已保存。")
                    return
                decision=task["pending"]
                if decision is None:
                    decision=self._next_decision()
                    if decision is None:
                        return
                    if not decision:
                        continue
                    if decision["action"]=="finish":
                        self._finish(decision)
                        return
                    # Save the exact instruction before approval or execution.
                    if "reason" in decision:
                        decision["reason"]=self.redactor.text(decision["reason"])
                    task["pending"]=(browser_action_for_record(decision,self.redactor)
                                     if decision["action"]=="browser" else
                                     android_action_for_record(decision,self.redactor)
                                     if decision["action"]=="android" else decision)
                    task["phase"]="prepared"
                    self._save()
                else:
                    # A restored local checkpoint is checked again before
                    # executing its pending instruction.
                    parse_decision(json.dumps(decision,ensure_ascii=False),
                                   decision.get("turn_id"),task["mode"],self.allowed,task["connected"],
                                   local_os=task["local_os"],browser_enabled=self.browser_allowed,android_enabled=self.android_allowed)
                    if decision["action"]=="execute" and self.redactor.text(decision["command"])!=decision["command"]:
                        self._pause("待执行指令含有本地敏感凭据，请重新建立任务。")
                        return
                target=decision["target"]
                action=decision["action"]
                self._log(f"AI 指令 · {action} · {target}","command")
                if decision.get("reason"):
                    self._log(decision["reason"])
                if action=="browser":
                    self._log(describe_browser_action(decision,self.redactor),"command")
                if action=="android":
                    self._log(describe_android_action(decision,self.redactor),"command")
                if action=="execute":
                    command=decision["command"]
                    os_type=task["local_os"] if target=="local" else task["connected"][target]["os"]
                    self._log(command,"command")
                    earlier_unknown=any(step["result"].get("uncertain") and
                        step["action"].get("target")==target and step["action"].get("command")==command
                        for step in task["steps"])
                    force_review=restored_action or earlier_unknown or bool(self._repair_notice)
                    needs_approval=(force_review or
                                    (not self.auto_all and
                                     (not self.auto_readonly or not is_readonly(command,os_type))))
                    if needs_approval:
                        notice="上一次相同命令的执行结果未知，请核对后确认。\n\n" if earlier_unknown else ""
                        if self._repair_notice:
                            notice+=self._repair_notice+"\n\n"
                        choice=self.approve("command",self.redactor.text(
                            notice+f"目标：{target}\n系统：{os_type}\n\n{command}\n\n"
                            f"理由：{decision.get('reason','AI 请求执行该命令。')}"))
                        if choice=="approve_all":
                            # Only the explicit local confirmation dialog can
                            # return this choice. Validation is unchanged.
                            self._enable_auto_all()
                            choice="approve"
                        if choice=="pause":
                            self._pause("等待用户确认命令。")
                            return
                        if choice!="approve":
                            self._record(decision,tool_result("denied",note="用户未允许该命令。"))
                            restored_action=False
                            continue
                if self.pause_event.is_set():
                    self._pause("已暂停，待执行指令已保存。")
                    return
                task["phase"]="executing"
                self._save()
                if action=="connect":
                    result=self.executor.connect(target)
                elif action=="browser":
                    if not self.browser_allowed:
                        result=tool_result("denied",note="本次任务未获网页操作授权。")
                    else:
                        result=self.browser.execute(decision,auto_readonly=self.auto_readonly,
                                                    auto_all=self.auto_all,force_review=restored_action)
                elif action=="android":
                    if not self.android_allowed:
                        result=tool_result("denied",note="本次任务未获 Android 开发授权。")
                    else:
                        result=self.android.execute(decision,auto_readonly=self.auto_readonly,auto_all=self.auto_all)
                else:
                    result=self.executor.execute(target,decision["command"],os_type)
                clean=self._record(decision,result)
                self._repair_notice=""
                restored_action=False
                if clean.get("uncertain"):
                    self._pause("上一条操作的执行状态未知，请核对目标系统、网页或 Android 项目设备后继续。")
                    return
                if clean.get("browser_pause"):
                    self._pause(clean.get("note") or "网页操作需要人工检查。")
                    return
                if clean.get("android_pause"):
                    self._pause(clean.get("note") or "Android 操作需要人工检查。")
                    return
                if clean.get("connection_failed") or action=="connect" and clean["status"]!="ok":
                    self._pause("SSH 连接未完成，请检查登录配置、主机密钥和网络后继续。")
                    return
            self._pause("已达到最大执行步数，可调整步数后继续或查看当前结果。")
        except RelayFailure as exc:
            self._pause(f"模型服务异常（{exc.code}）：{exc}")
        except Exception as exc:
            try:
                self._pause(f"客户端操作异常：{exc}")
            except Exception:
                task["status"]="paused"
                task["reason"]="无法保存任务记录，请检查磁盘和文件权限。"
                self._publish()
                self._log(task["reason"],"warning")
        finally:
            if self.browser is not None:
                try:
                    self.browser.close()
                except Exception:
                    self._log("专用浏览器关闭异常，请手动关闭该专用窗口后继续。","warning")
            if self.android is not None:
                try:self.android.close()
                except Exception:self._log("Android 工具关闭异常，请检查本机项目。","warning")
            try:
                self.executor.close()
            except Exception:
                pass
            self.emit("done",{"id":task["id"],"status":task["status"]})

