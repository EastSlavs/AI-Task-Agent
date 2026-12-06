"""Local/SSH command execution with bounded output and explicit approval rules."""
import base64
from dataclasses import dataclass
import os
from pathlib import Path
import platform
import re
import shlex
import signal
import subprocess
import tempfile
import threading
import time


@dataclass(frozen=True)
class SystemInfo:
    os: str
    shell: str

    def as_data(self):
        return {"os":self.os,"shell":self.shell}


def local_system():
    name = platform.system().lower()
    if name == "windows":
        return SystemInfo("windows","powershell")
    if name == "linux" or name == "darwin":
        return SystemInfo("linux","bash")
    raise RuntimeError("当前系统尚未支持本地命令执行。")


def tool_result(status, *, stdout="", stderr="", exit_code=None, note="",
                uncertain=False, duration=0, truncated=False, system=None):
    result = {"status":status,"stdout":stdout,"stderr":stderr,"exit_code":exit_code,
              "note":note,"uncertain":uncertain,"duration_seconds":round(duration,3),
              "truncated":truncated}
    if system is not None:
        result["system"]=system.as_data()
    return result


def _pipeline(command):
    if not command.strip() or re.search(r"[\r\n;&<>$`{}()]", command):
        return None
    try:
        lexer = shlex.shlex(command,posix=True,punctuation_chars="|")
        lexer.whitespace_split=True
        lexer.commenters=""
        stages=[[]]
        for token in lexer:
            if token=="|":
                stages.append([])
            elif "|" in token:
                return None
            else:
                stages[-1].append(token)
    except ValueError:
        return None
    return stages if all(stages) else None


def _journal_readonly(args):
    valued={"-u","--unit","-n","--lines","--since","--until","-p","--priority",
            "-o","--output","--grep","-t","--identifier"}
    flags={"--no-pager","-b","--boot","-k","--dmesg","--utc","-r","--reverse",
           "-q","--quiet","--list-boots","-x","--catalog"}
    index=0
    while index<len(args):
        arg=args[index]
        if arg in flags or re.fullmatch(r"-n\d+",arg):
            index+=1
        elif arg.split("=",1)[0] in valued and "=" in arg:
            index+=1
        elif arg in valued and index+1<len(args) and not args[index+1].startswith("-"):
            index+=2
        else:
            return False
    return True


def _safe_log_path(path):
    if not path.startswith("/") or ".." in path.split("/") or re.search(r"[*?\[\]~]",path):
        return False
    return (path=="/var/log" or path.startswith("/var/log/") or
            path in {"/proc/meminfo","/proc/cpuinfo","/proc/loadavg","/proc/uptime",
                     "/proc/stat","/proc/vmstat","/proc/diskstats","/proc/interrupts",
                     "/etc/os-release"} or
            bool(re.fullmatch(r"/proc/\d+/(?:status|stat|io|limits|sched)",path)))


def _linux_stage(tokens):
    name,args=tokens[0],tokens[1:]
    if name in {"uptime","free","df","lsblk","lscpu","lspci","nproc","uname","whoami",
                "id","pwd","vmstat","iostat","mpstat"}:
        return True
    if name=="sar":
        return not any(a=="-o" or a.startswith("-o") or a.startswith("--output") for a in args)
    if name=="ps":
        return not any(a in ("e","eww","--environment") for a in args)
    if name=="top":
        return "-b" in args and ("-n" in args or any(a.startswith("-n") and len(a)>2 for a in args))
    if name=="hostname":
        return all(a in ("-f","-s","-I","-i","-d","--fqdn","--short") for a in args)
    if name=="date":
        return not args or len(args)==1 and args[0].startswith("+")
    if name=="ss":
        return all(re.fullmatch(r"-[tuanplxeismrh46wOdZzb]+",a) or a in
                   ("--tcp","--udp","--listening","--numeric","--processes","--all") for a in args)
    if name=="netstat":
        return all(re.fullmatch(r"-[tuanplrsi46ceW]+",a) for a in args)
    if name=="ip":
        filtered=[a for a in args if a in ("-s","-4","-6","-br") or not a.startswith("-")]
        return args==filtered and (not args or tuple(a for a in args if not a.startswith("-"))
                                   in (("addr",),("a",),("addr","show"),("address","show"),
                                       ("route",),("route","show"),("link",),("link","show"),
                                       ("neigh",),("neigh","show")))
    if name=="systemctl":
        allowed_flags={"--no-pager","--full","--plain","--no-legend","--all","-l","-a"}
        clean=[a for a in args if a not in allowed_flags]
        if not clean or clean[0] not in ("status","is-active","is-failed","show",
                                        "list-units","list-unit-files"):
            return False
        return all(not a.startswith("-") or a.startswith(("--property=","--type=","--state="))
                   for a in clean[1:])
    if name=="journalctl":
        return _journal_readonly(args)
    if name in ("head","tail","cat","wc","ls","stat"):
        if not all(not a.startswith("/") or _safe_log_path(a) for a in args):
            return False
        # Only explicit log/proc paths, simple options, or piped input.
        for arg in args:
            if arg.startswith("/") or arg.isdigit() or re.fullmatch(r"-\d+",arg):
                continue
            if arg in ("-n","-c","-h","-l","-a","-la","-lh","-lah","-L","-w","-m","-b","-v"):
                continue
            return False
        return True
    if name=="grep":
        seen_pattern=False
        index=0
        while index<len(args):
            arg=args[index]
            if re.fullmatch(r"-[invEFwcq]+",arg):
                index+=1
            elif arg in ("-A","-B","-C") and index+1<len(args) and args[index+1].isdigit():
                index+=2
            elif arg=="-e" and index+1<len(args):
                seen_pattern=True
                index+=2
            elif not arg.startswith("-") and not seen_pattern:
                seen_pattern=True
                index+=1
            elif _safe_log_path(arg):
                index+=1
            else:
                return False
        return seen_pattern
    return False


def _windows_stage(tokens):
    name=tokens[0].lower()
    args=[a.lower() for a in tokens[1:]]
    # Remote targets must use the imported SSH configuration. Scriptblocks,
    # command substitution and redirection are excluded by _pipeline().
    cmdlets={"get-process","get-service","get-date","get-uptime","get-ciminstance",
             "get-wmiobject","get-computerinfo","get-psdrive","get-volume",
             "get-counter","get-nettcpconnection","get-netudpendpoint","get-netadapter",
             "get-netipaddress","get-winevent","get-eventlog","sort-object","select-object",
             "format-table","format-list","measure-object","out-string"}
    if name in cmdlets:
        # PowerShell allows abbreviated parameter names, so enumerate known
        # diagnostic parameters instead of blacklisting remote parameters.
        permitted={"-name","-id","-classname","-class","-query","-filter","-namespace",
                   "-property","-first","-last","-skip","-unique","-descending","-ascending",
                   "-autosize","-wrap","-wide","-expandproperty","-include","-exclude",
                   "-counter","-sampleinterval","-maxsamples","-logname","-newest","-maxevents",
                   "-filterxpath","-listlog","-level","-providername","-erroraction",
                   "-format","-displayname","-dependentservices","-requiredservices",
                   "-sum","-average","-maximum","-minimum","-line","-word","-character",
                   "-stream","-width","-nospace","-force","-detailed"}
        return all(not a.startswith("-") or a.split(":",1)[0] in permitted for a in args)
    if name in ("hostname","whoami"):
        return not args or name=="whoami" and all(a in ("/user","/groups","/priv","/all") for a in args)
    if name=="ipconfig":
        return all(a in ("/all","/displaydns") for a in args)
    if name=="netstat":
        return all(re.fullmatch(r"-[abefnoprst]+",a) for a in args)
    if name in ("systeminfo","tasklist"):
        return not args
    return False


def is_readonly(command, os_type):
    """Automatic execution is limited to a small, conservative diagnostic set."""
    stages=_pipeline(command)
    if stages is None:
        return False
    validate=_windows_stage if os_type=="windows" else _linux_stage
    return all(validate(stage) for stage in stages)


class _OutputBuffer:
    def __init__(self, limit=96000):
        self.head_limit=limit//2
        self.tail_limit=limit-self.head_limit
        self.head=bytearray()
        self.tail=bytearray()
        self.total=0

    def add(self,data):
        self.total+=len(data)
        front=min(len(data),max(0,self.head_limit-len(self.head)))
        self.head.extend(data[:front])
        if front<len(data):
            self.tail.extend(data[front:])
            if len(self.tail)>self.tail_limit:
                del self.tail[:-self.tail_limit]

    @property
    def truncated(self):
        return self.total>self.head_limit+self.tail_limit

    @staticmethod
    def decode(data):
        for encoding in ("utf-8-sig","gb18030"):
            try:
                return bytes(data).decode(encoding)
            except UnicodeError:
                pass
        return bytes(data).decode("utf-8",errors="replace")

    def text(self):
        if not self.truncated:
            return self.decode(self.head+self.tail)
        return self.decode(self.head)+"\n[中间输出已截断]\n"+self.decode(self.tail)


def _powershell_script(command):
    return (
        "$ErrorActionPreference = 'Stop'\n"
        "[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)\n"
        "$OutputEncoding = [Console]::OutputEncoding\n"
        +command+"\nif ($null -ne $LASTEXITCODE) { exit $LASTEXITCODE }\n"
    )


def _encoded_powershell(script):
    encoded=base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return ["powershell.exe","-NoLogo","-NoProfile","-NonInteractive","-EncodedCommand",encoded]


def powershell_args(command):
    # Short scripts are passed as an EncodedCommand exactly as before.
    return _encoded_powershell(_powershell_script(command))


def run_local_command(command,os_type,timeout):
    """Keep long scripts off the operating system's command-line argument."""
    if os_type=="windows":
        args=powershell_args(command)
        if len(command)<=8000 and len(args[-1])<=24000:
            return run_process(args,timeout)
        # Read UTF-8 code from a private temporary file using a short loader.
        # This keeps the same non-interactive PowerShell/script semantics
        # without altering the machine's execution policy.
        with tempfile.TemporaryDirectory(prefix="AITaskAgent-",ignore_cleanup_errors=True) as folder:
            path=Path(folder)/"command.ps1"
            path.write_text(_powershell_script(command),encoding="utf-8",newline="")
            quoted=str(path).replace("'","''")
            loader=(". ([ScriptBlock]::Create([System.IO.File]::ReadAllText('"+
                    quoted+"',[System.Text.Encoding]::UTF8)))")
            return run_process(_encoded_powershell(loader),timeout)
    if len(command.encode("utf-8"))<=24000:
        return run_process(["bash","--noprofile","--norc","-c",command],timeout)
    with tempfile.TemporaryDirectory(prefix="AITaskAgent-",ignore_cleanup_errors=True) as folder:
        path=Path(folder)/"command.sh"
        path.write_text(command,encoding="utf-8",newline="")
        return run_process(["bash","--noprofile","--norc",str(path)],timeout)


def _drain(stream,buffer):
    try:
        while True:
            block=stream.read(8192)
            if not block:
                return
            buffer.add(block)
    except (OSError,ValueError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def run_process(args, timeout):
    started=time.monotonic()
    out,err=_OutputBuffer(),_OutputBuffer()
    options={"stdin":subprocess.DEVNULL,"stdout":subprocess.PIPE,"stderr":subprocess.PIPE}
    if os.name=="nt":
        options["creationflags"]=subprocess.CREATE_NO_WINDOW
    else:
        options["start_new_session"]=True
    try:
        process=subprocess.Popen(args,**options)
    except OSError as exc:
        return tool_result("error",note=f"无法启动命令：{exc}")
    readers=[threading.Thread(target=_drain,args=(stream,buffer),daemon=True)
             for stream,buffer in ((process.stdout,out),(process.stderr,err))]
    for reader in readers:
        reader.start()
    timed_out=False
    try:
        code=process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out=True
        try:
            if os.name=="nt":
                process.kill()
            else:
                os.killpg(process.pid,signal.SIGKILL)
        except (OSError,ProcessLookupError):
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        code=process.returncode
    for reader in readers:
        reader.join(timeout=1)
    if timed_out or any(reader.is_alive() for reader in readers):
        return tool_result("unknown",stdout=out.text(),stderr=err.text(),exit_code=code,
                           uncertain=True,note="命令超时或仍有子进程输出，执行状态需要核对。",
                           duration=time.monotonic()-started,truncated=out.truncated or err.truncated)
    return tool_result("ok" if code==0 else "error",stdout=out.text(),stderr=err.text(),
                       exit_code=code,duration=time.monotonic()-started,
                       truncated=out.truncated or err.truncated)


def run_channel(client, command, timeout):
    """Drain both SSH streams before reading exit status."""
    started=time.monotonic()
    out,err=_OutputBuffer(),_OutputBuffer()
    channel=None
    submitted=False
    try:
        transport=client.get_transport()
        if transport is None or not transport.is_active():
            return tool_result("error",note="SSH 连接已断开。")
        channel=transport.open_session(timeout=min(timeout,15))
        channel.settimeout(min(timeout,10))
        deadline=started+timeout
        submitted=True
        # A server may stall while acknowledging an exec request. Keep that
        # acknowledgement inside the same command deadline.
        acknowledged=threading.Event()
        rejected=[]
        def request_execution():
            try:
                channel.exec_command(command)
            except Exception as exc:
                rejected.append(exc)
            finally:
                acknowledged.set()
        threading.Thread(target=request_execution,daemon=True).start()
        if not acknowledged.wait(max(0,deadline-time.monotonic())):
            return tool_result("unknown",uncertain=True,note="SSH 执行请求未获及时确认，命令可能已提交。",
                               duration=time.monotonic()-started)
        if rejected:
            raise rejected[0]
        try:
            channel.shutdown_write()
        except (OSError,EOFError):
            # A very short command can close its input before this call.
            if not channel.exit_status_ready():
                raise
        quiet_since=None
        while time.monotonic()<deadline:
            received=False
            if channel.recv_ready():
                out.add(channel.recv(32768))
                received=True
            if channel.recv_stderr_ready():
                err.add(channel.recv_stderr(32768))
                received=True
            if (channel.exit_status_ready() and not channel.recv_ready()
                    and not channel.recv_stderr_ready()):
                if received or quiet_since is None:
                    quiet_since=time.monotonic()
                if not (getattr(channel,"eof_received",False) or getattr(channel,"closed",False)
                        or time.monotonic()-quiet_since>=.10):
                    time.sleep(.02)
                    continue
                code=channel.recv_exit_status()
                if code<0:
                    return tool_result("unknown",stdout=out.text(),stderr=err.text(),
                                       note="SSH 连接结束但未返回退出码。",uncertain=True,
                                       duration=time.monotonic()-started)
                return tool_result("ok" if code==0 else "error",stdout=out.text(),
                                   stderr=err.text(),exit_code=code,
                                   duration=time.monotonic()-started,
                                   truncated=out.truncated or err.truncated)
            else:
                quiet_since=None
            if not received:
                time.sleep(.05)
        return tool_result("unknown",stdout=out.text(),stderr=err.text(),uncertain=True,
                           note="SSH 命令超时，远程进程可能仍在运行，请核对后继续。",
                           duration=time.monotonic()-started,truncated=out.truncated or err.truncated)
    except Exception as exc:
        return tool_result("unknown" if submitted else "error",stdout=out.text(),stderr=err.text(),
                           uncertain=submitted,note=f"SSH 执行异常：{exc}",
                           duration=time.monotonic()-started,truncated=out.truncated or err.truncated)
    finally:
        if channel is not None:
            try:
                channel.close()
            except Exception:
                pass


class ToolExecutor:
    def __init__(self, servers, known_hosts, confirm_host, timeout=60):
        self.servers=servers
        self.known_hosts=Path(known_hosts)
        self.confirm_host=confirm_host
        self.timeout=timeout
        self.connections={}

    def _open_client(self, server):
        try:
            import paramiko
        except ImportError as exc:
            raise RuntimeError("缺少 SSH 依赖，请运行 install.bat。") from exc
        known_hosts=self.known_hosts
        confirm=self.confirm_host
        known_hosts.parent.mkdir(parents=True,exist_ok=True)

        class FirstUsePolicy(paramiko.MissingHostKeyPolicy):
            def missing_host_key(self, client, hostname, key):
                import hashlib
                fingerprint=base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode("ascii").rstrip("=")
                message=f"{server.name} ({hostname})\n{key.get_name()} SHA256:{fingerprint}"
                if not confirm(message):
                    raise paramiko.SSHException("首次 SSH 主机密钥未获确认。")
                client.get_host_keys().add(hostname,key.get_name(),key)
                # Write the updated host-key set atomically.
                fd,temp=tempfile.mkstemp(dir=known_hosts.parent,prefix="known_hosts.")
                os.close(fd)
                try:
                    client.save_host_keys(temp)
                    os.replace(temp,known_hosts)
                finally:
                    Path(temp).unlink(missing_ok=True)

        client=paramiko.SSHClient()
        try:
            client.load_system_host_keys()
            if known_hosts.exists():
                client.load_host_keys(str(known_hosts))
            client.set_missing_host_key_policy(FirstUsePolicy())
            if server.key_file and not Path(server.key_file).is_file():
                raise RuntimeError("配置的 SSH 私钥文件不存在。")
            client.connect(hostname=server.host,port=server.port,username=server.username,
                           password=server.password or None,key_filename=server.key_file or None,
                           passphrase=server.passphrase or None,allow_agent=False,look_for_keys=False,
                           timeout=12,banner_timeout=15,auth_timeout=15,channel_timeout=15)
            return client
        except Exception:
            client.close()
            raise

    def _detect_system(self, client, requested):
        if requested in ("auto","linux"):
            probe=run_channel(client,"uname -s",10)
            if probe["status"]=="ok" and probe["stdout"].strip().lower().startswith("linux"):
                return SystemInfo("linux","bash")
            if requested=="linux":
                raise RuntimeError("SSH 已连接，但未确认 Linux；请检查服务器 os 配置。")
        probe=run_channel(client," ".join(powershell_args("[Environment]::OSVersion.Platform.ToString()")),12)
        if probe["status"]=="ok" and "Win32NT" in probe["stdout"]:
            return SystemInfo("windows","powershell")
        raise RuntimeError("无法识别远程系统，Windows 主机需能通过 SSH 调用 PowerShell。")

    def connect(self,target):
        started=time.monotonic()
        server=self.servers[target]
        existing=self.connections.get(target)
        if existing is not None:
            client,system=existing
            transport=client.get_transport()
            if transport is not None and transport.is_active():
                return tool_result("ok",note="SSH 已连接。",system=system)
            client.close()
            del self.connections[target]
        client=None
        try:
            client=self._open_client(server)
            system=self._detect_system(client,server.os)
            self.connections[target]=(client,system)
            return tool_result("ok",stdout=f"已连接 {server.host}:{server.port}，系统 {system.os}",
                               system=system,duration=time.monotonic()-started)
        except Exception as exc:
            if client is not None:
                client.close()
            result=tool_result("error",note=f"SSH 连接失败：{exc}",duration=time.monotonic()-started)
            result["connection_failed"]=True
            return result

    def execute(self,target,command,expected_system):
        if target=="local":
            system=local_system()
            if system.os!=expected_system:
                return tool_result("error",note="本地系统与任务记录不一致。")
            return run_local_command(command,system.os,self.timeout)
        existing=self.connections.get(target)
        transport=existing[0].get_transport() if existing else None
        if transport is None or not transport.is_active():
            connected=self.connect(target)
            if connected["status"]!="ok":
                return connected
        client,system=self.connections[target]
        if system.os!=expected_system:
            return tool_result("error",note="服务器系统与原任务不一致，请重新连接核验。")
        wire=" ".join(powershell_args(command)) if system.os=="windows" else (
            "bash --noprofile --norc -c "+shlex.quote(command))
        return run_channel(client,wire,self.timeout)

    def close(self):
        for client,_ in self.connections.values():
            try:
                client.close()
            except Exception:
                pass
        self.connections.clear()

