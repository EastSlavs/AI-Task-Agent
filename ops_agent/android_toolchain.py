"""Detect a local Android SDK/JDK/Gradle and run bounded subprocesses."""
from dataclasses import dataclass
import locale
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time

from .android_protocol import GRADLE_VERSION, COMPILE_SDK, BUILD_TOOLS
from .browser_protocol import protect_text

WINDOWS=os.name=="nt"
JAVA="java.exe" if WINDOWS else "java"
JAVAC="javac.exe" if WINDOWS else "javac"
ADB="adb.exe" if WINDOWS else "adb"
AAPT="aapt.exe" if WINDOWS else "aapt"
GRADLE="gradle.bat" if WINDOWS else "gradle"
SDKMANAGER="sdkmanager.bat" if WINDOWS else "sdkmanager"
MAX_LOG=6*1024*1024
MAX_OUTPUT=120000


@dataclass(frozen=True)
class AndroidOptions:
    sdk: str=""
    jdk: str=""
    gradle: str=""
    gradle_home: str=""
    timeout: int=1200
    offline: bool=False

    def __post_init__(self):
        for value in (self.sdk,self.jdk,self.gradle,self.gradle_home):
            if not isinstance(value,str) or "\x00" in value or len(value)>2048:
                raise ValueError("Android 工具路径无效。")
        if type(self.timeout) is not int or not 60<=self.timeout<=7200 or type(self.offline) is not bool:
            raise ValueError("Android 构建超时需为 60～7200 秒。")


@dataclass
class Toolchain:
    sdk: Path | None=None
    jdk: Path | None=None
    gradle: Path | None=None
    direct_explicit: bool=False
    direct_portable: bool=False
    gradle_home: Path | None=None
    adb: Path | None=None
    sdkmanager: Path | None=None
    platforms: tuple=()
    build_tools: tuple=()
    java_major: int | None=None
    aapt: Path | None=None
    signer: Path | None=None
    wrapper: bool=False
    partial_wrapper: bool=False
    wrapper_version: str=""
    project_sdk: Path | None=None
    warnings: tuple=()

    @property
    def java(self):
        return self.jdk/"bin"/JAVA if self.jdk else None

    @property
    def ready_template(self):
        return (self.jdk is not None and self.java_major is not None and 17<=self.java_major<=23
                and COMPILE_SDK in self.platforms and BUILD_TOOLS in self.build_tools
                and not self.warnings)

    def environment(self):
        env=os.environ.copy()
        prefix=[]
        if self.jdk:
            env["JAVA_HOME"]=str(self.jdk)
            prefix.append(str(self.jdk/"bin"))
        if self.sdk:
            env["ANDROID_HOME"]=env["ANDROID_SDK_ROOT"]=str(self.sdk)
            prefix.append(str(self.sdk/"platform-tools"))
        if prefix:
            env["PATH"]=os.pathsep.join(prefix+[env.get("PATH","")])
        if self.gradle_home:
            env["GRADLE_USER_HOME"]=str(self.gradle_home)
        # All tool output is decoded as UTF-8 where possible; do not rewrite
        # global JAVA_HOME, PATH or Android Studio settings.
        env["JAVA_TOOL_OPTIONS"]=(env.get("JAVA_TOOL_OPTIONS","")+" -Dfile.encoding=UTF-8").strip()
        return env

    def description(self):
        lines=[
            "Android 本机开发环境（仅检查，不安装工具）",
            "JDK："+(str(self.jdk)+f" · Java {self.java_major or '未知'}" if self.jdk else "未找到完整 JDK（java + javac）"),
            "SDK："+(str(self.sdk) if self.sdk else "未找到 Android SDK"),
            "SDK 平台："+(", ".join(f"android-{v}" for v in self.platforms) or "无"),
            "Build Tools："+(", ".join(self.build_tools) or "无"),
            "项目 Wrapper："+("完整，版本 "+(self.wrapper_version or "自定义") if self.wrapper else
                           "不完整，需恢复脚本/JAR/配置" if self.partial_wrapper else "无；新项目会自带 Wrapper"),
            "备用 Gradle："+(str(self.gradle) if self.gradle else "未配置；可使用项目 Wrapper"),
            "Gradle 缓存："+str(self.gradle_home or "默认"),
            "ADB："+(str(self.adb) if self.adb else "未找到（不影响仅编译 APK）"),
        ]
        if self.warnings:lines.extend("注意："+w for w in self.warnings)
        if self.ready_template:
            lines.append("新项目模板所需 JDK、API 35、Build Tools 35.0.0 已找到；依赖是否完整须以真实 Gradle 构建确认。")
        else:
            lines.append("模板需要 JDK 17 或 21（兼容 Gradle 8.11.1 的其他版本亦可）、Android SDK API 35、Build Tools 35.0.0。")
            lines.append("请运行 android_setup.bat 或在 Android Studio SDK Manager 中安装缺项，然后重新检查。")
        return "\n".join(lines)


def _path(value):
    try:return Path(os.path.expandvars(str(value))).expanduser().resolve() if value else None
    except (ValueError,OSError,RuntimeError):return None


def local_project_sdk(root):
    path=Path(root)/"local.properties"
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size>65536:
            return None
        for line in path.read_text(encoding="utf-8-sig",errors="replace").splitlines():
            match=re.match(r"^\s*sdk\.dir\s*[:=]\s*(.+)$",line)
            if match:
                value=re.sub(r"\\([\\:= ])",r"\1",match.group(1).strip())
                return _path(value)
    except OSError:pass
    return None


def _java_major(home):
    try:
        text=(home/"release").read_text(encoding="utf-8",errors="replace")[:8192]
        match=re.search(r'^JAVA_VERSION="(?:1\.)?(\d+)',text,re.M)
        if match:return int(match.group(1))
    except OSError:pass
    return None


def parse_java_major(output):
    match=re.search(r'(?:openjdk|java)\s+version\s+"(?:1\.)?(\d+)',output,re.I)
    return int(match.group(1)) if match else None


def wrapper_info(project):
    root=Path(project)
    paths=[root/"gradlew",root/"gradlew.bat",root/"gradle/wrapper/gradle-wrapper.jar",
           root/"gradle/wrapper/gradle-wrapper.properties"]
    complete=all(p.is_file() and not p.is_symlink() for p in paths[2:]) and any(p.is_file() for p in paths[:2])
    partial=any(p.exists() or p.is_symlink() for p in paths) and not complete
    version=""
    if complete:
        try:
            p=paths[3]
            if p.stat().st_size<=65536:
                data=p.read_text(encoding="utf-8",errors="replace")
                m=re.search(r"^distributionUrl=.*?/gradle-([0-9][0-9.]{0,20})-(?:bin|all)\.zip\s*$",data,re.M)
                if m:version=m.group(1)
        except OSError:pass
    return complete,partial,version


def _package_id_matches(folder,expected):
    metadata=folder/"package.xml"
    try:
        if metadata.is_file() and metadata.stat().st_size<=2*1024*1024:
            value=metadata.read_text(encoding="utf-8",errors="replace")
            match=re.search(r'<(?:[A-Za-z0-9_-]+:)?localPackage\s+path="([^"]+)"',value)
            if match:return match.group(1)==expected
    except OSError:return False
    return True


def _direct(value):
    p=_path(value)
    if p is not None and p.is_dir():
        p=p/"bin"/GRADLE
    return p if p and p.is_file() else None


def detect_toolchain(project,data_dir,options=None):
    options=options or AndroidOptions()
    project=Path(project)
    data_dir=Path(data_dir)
    warnings=[]
    project_sdk=local_project_sdk(project)
    if options.sdk:
        sdk=_path(options.sdk)
        if not sdk or not sdk.is_dir():
            warnings.append("手动 SDK 路径无效，请修改环境配置。")
            sdk=None
    else:
        home=Path.home()
        sdk_candidates=[project_sdk,_path(os.environ.get("ANDROID_SDK_ROOT")),
                        _path(os.environ.get("ANDROID_HOME"))]
        if WINDOWS and os.environ.get("LOCALAPPDATA"):
            sdk_candidates.append(Path(os.environ["LOCALAPPDATA"])/"Android/Sdk")
        sdk_candidates.extend([home/"Android/Sdk",home/"Library/Android/sdk",home/"Android/sdk",
                               data_dir/"android_toolchains/sdk"])
        sdk=next((p for p in sdk_candidates if p and p.is_dir()),None)
    if project_sdk and sdk!=project_sdk:
        warnings.append("项目 local.properties 的 sdk.dir 与选用 SDK 不一致；请人工统一路径，程序不会覆盖原配置。")
    # If local.properties pins a missing SDK, do not pretend the fallback is ready.
    platforms=[]
    build_tools=[]
    aapt=signer=adb=sdkmanager=None
    if sdk:
        try:
            for p in (sdk/"platforms").iterdir():
                m=re.fullmatch(r"android-(\d+)",p.name)
                if m and (p/"android.jar").is_file():
                    if _package_id_matches(p,"platforms;"+p.name):platforms.append(int(m.group(1)))
                    else:warnings.append("SDK 平台 "+p.name+" 的 package.xml 标识不一致，需重新安装该平台。")
        except OSError:pass
        try:
            dirs=sorted((p for p in (sdk/"build-tools").iterdir() if re.fullmatch(r"\d+\.\d+\.\d+",p.name)),
                         key=lambda p:tuple(map(int,p.name.split("."))),reverse=True)
            for p in dirs:
                if (p/AAPT).is_file() and (p/"lib/apksigner.jar").is_file():
                    if not _package_id_matches(p,"build-tools;"+p.name):
                        warnings.append("Build Tools "+p.name+" 的 package.xml 标识不一致。")
                        continue
                    build_tools.append(p.name)
                    if aapt is None:aapt,signer=p/AAPT,p/"lib/apksigner.jar"
        except OSError:pass
        p=sdk/"platform-tools"/ADB
        if p.is_file():adb=p
        managers=[sdk/"cmdline-tools/latest/bin"/SDKMANAGER]
        try:
            managers.extend(p/"bin"/SDKMANAGER for p in sorted((sdk/"cmdline-tools").iterdir(),reverse=True)
                            if p.is_dir() and p.name!="latest")
        except OSError:pass
        managers.append(sdk/"tools/bin"/SDKMANAGER)
        sdkmanager=next((p for p in managers if p.is_file()),None)
    if adb is None and shutil.which(ADB):adb=_path(shutil.which(ADB))

    def jdk_ok(p):return p is not None and (p/"bin"/JAVA).is_file() and (p/"bin"/JAVAC).is_file()
    if options.jdk:
        jdk=_path(options.jdk)
        if not jdk_ok(jdk):
            warnings.append("手动 JDK 路径无效或缺少 javac，请选择 JDK 根目录。")
            jdk=None
    else:
        candidates=[_path(os.environ.get("JAVA_HOME")),_path(os.environ.get("JDK_HOME"))]
        if WINDOWS:
            for key in ("ProgramFiles","ProgramFiles(x86)","LOCALAPPDATA"):
                if os.environ.get(key):
                    base=Path(os.environ[key])
                    candidates.extend([base/"Android/Android Studio/jbr",base/"Programs/Android Studio/jbr"])
                    for sub in ("Java","Eclipse Adoptium","Microsoft"):
                        try:candidates.extend(sorted((base/sub).glob("jdk*"),reverse=True))
                        except OSError:pass
        else:
            candidates.extend([Path("/opt/android-studio/jbr"),Path("/Applications/Android Studio.app/Contents/jbr/Contents/Home")])
        javac=shutil.which(JAVAC)
        if javac:
            p=_path(javac)
            if p:candidates.append(p.parent.parent)
        jdk=next((p for p in candidates if jdk_ok(p)),None)

    direct_explicit=bool(options.gradle)
    direct_portable=False
    if direct_explicit:
        gradle=_direct(options.gradle)
        if gradle is None:warnings.append("手动 Gradle 路径无效。")
    else:
        gradle=_direct(data_dir/"android_toolchains"/("gradle-"+GRADLE_VERSION))
        direct_portable=gradle is not None
        if gradle is None:gradle=_direct(os.environ.get("GRADLE_HOME"))
        if gradle is None and shutil.which(GRADLE):gradle=_direct(shutil.which(GRADLE))
    gh=_path(options.gradle_home or os.environ.get("GRADLE_USER_HOME") or data_dir/"android_gradle_home")
    if gh is None:warnings.append("Gradle 缓存目录无效。")
    wrapper,partial,version=wrapper_info(project)
    return Toolchain(sdk,jdk,gradle,direct_explicit,direct_portable,gh,adb,sdkmanager,
                     tuple(sorted(set(platforms))),tuple(build_tools),_java_major(jdk) if jdk else None,
                     aapt,signer,wrapper,partial,version,project_sdk,tuple(warnings))


@dataclass
class ProcessResult:
    code: int | None
    output: str
    elapsed: float
    timed_out: bool=False
    paused: bool=False
    started: bool=True
    log_path: str=""

    @property
    def ok(self):return self.started and not self.timed_out and not self.paused and self.code==0


def _batch_command(command,env):
    if not WINDOWS or not str(command[0]).lower().endswith((".bat",".cmd")):
        return list(map(str,command)),None
    # No model-supplied shell fragments. Batch launcher path is passed via
    # a single environment expansion, delayed expansion disabled.
    args=list(map(str,command[1:]))
    if any(not re.fullmatch(r"[A-Za-z0-9_./:=+-]+",arg) for arg in args):
        raise ValueError("Gradle 批处理参数含有不支持的字符。")
    launcher=str(command[0])
    if any(c in launcher for c in '\r\n"'):
        raise ValueError("Gradle 可执行路径无效。")
    env["AI_AGENT_ANDROID_BATCH"]=launcher
    comspec=os.path.join(os.environ.get("SystemRoot",r"C:\Windows"),"System32","cmd.exe")
    line=subprocess.list2cmdline([comspec,"/d","/s","/v:off","/c"])
    line+=' ""%AI_AGENT_ANDROID_BATCH%"' + (" "+" ".join(args) if args else "") + '"'
    return line,comspec


def _stop_tree(process):
    try:
        if WINDOWS:
            subprocess.run([os.path.join(os.environ.get("SystemRoot",r"C:\Windows"),"System32","taskkill.exe"),
                            "/PID",str(process.pid),"/T","/F"],stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL,timeout=8,check=False)
        else:
            try:os.killpg(process.pid,signal.SIGTERM)
            except ProcessLookupError:pass
            time.sleep(.15)
            try:os.killpg(process.pid,signal.SIGKILL)
            except ProcessLookupError:pass
    except (OSError,subprocess.SubprocessError):pass
    if process.poll() is None:
        try:process.kill()
        except OSError:pass
    try:process.wait(timeout=5)
    except subprocess.TimeoutExpired:pass


def run_process(command,*,cwd,env,timeout,pause_event,log_path=None,sanitize=None):
    """Bounded stdout, local log, no shell expressions, kill own process tree on pause."""
    clock=time.monotonic()
    sanitize=sanitize or protect_text
    if pause_event.is_set():
        return ProcessResult(None,"尚未启动，已暂停。",0,paused=True,started=False)
    env=dict(env)
    try:
        argv,exe=_batch_command(command,env)
        kwargs={"cwd":str(cwd),"env":env,"stdout":subprocess.PIPE,"stderr":subprocess.STDOUT,
                "stdin":subprocess.DEVNULL,"bufsize":0,"shell":False}
        if WINDOWS:kwargs["creationflags"]=subprocess.CREATE_NEW_PROCESS_GROUP|subprocess.CREATE_NO_WINDOW
        else:kwargs["start_new_session"]=True
        if exe:kwargs["executable"]=exe
        process=subprocess.Popen(argv,**kwargs)
    except (OSError,ValueError) as exc:
        return ProcessResult(None,f"无法启动工具（{type(exc).__name__}）：{sanitize(str(exc))}",time.monotonic()-clock,started=False)
    chunks=queue.Queue(maxsize=64)
    stop=threading.Event()
    def reader():
        try:
            while not stop.is_set():
                data=process.stdout.read(4096)
                if not data:break
                while not stop.is_set():
                    try:chunks.put(data,timeout=.1);break
                    except queue.Full:pass
        except (OSError,ValueError):pass
        finally:
            while not stop.is_set():
                try:chunks.put(None,timeout=.1);break
                except queue.Full:pass
    thread=threading.Thread(target=reader,daemon=True)
    thread.start()
    import codecs
    decoder=codecs.getincrementaldecoder("utf-8")("replace")
    head="";tail="";line_buffer="";written=0
    log=None
    actual_log=""
    paused=timed_out=False
    done=False
    exit_time=None
    def consume(text):
        nonlocal head,tail,written
        text=sanitize(text)
        if len(head)<4000:head=(head+text)[:4000]
        tail=(tail+text)[-MAX_OUTPUT:]
        if log is not None and written<MAX_LOG:
            raw=text.encode("utf-8",errors="replace")[:MAX_LOG-written]
            log.write(raw);written+=len(raw)
    try:
        if log_path is not None:
            path=Path(log_path)
            path.parent.mkdir(parents=True,exist_ok=True)
            log=path.open("xb")
            actual_log=str(path)
        while not done:
            elapsed=time.monotonic()-clock
            if not (paused or timed_out):
                paused=pause_event.is_set()
                timed_out=elapsed>=timeout and not paused
                if paused or timed_out:
                    _stop_tree(process)
            if process.poll() is not None and exit_time is None:exit_time=time.monotonic()
            if exit_time is not None and time.monotonic()-exit_time>4:
                break
            try:chunk=chunks.get(timeout=.1)
            except queue.Empty:continue
            if chunk is None:
                done=True
                break
            line_buffer+=decoder.decode(chunk)
            while "\n" in line_buffer:
                line,line_buffer=line_buffer.split("\n",1)
                consume(line+"\n")
            if len(line_buffer)>16384:
                # Keep the end of a long single line available to the next chunk.
                consume(line_buffer[:-512]);line_buffer=line_buffer[-512:]
        consume(line_buffer+decoder.decode(b"",final=True))
        while process.poll() is None:
            if pause_event.is_set() or time.monotonic()-clock>=timeout:
                paused=pause_event.is_set();timed_out=not paused
                _stop_tree(process);break
            time.sleep(.05)
    finally:
        stop.set()
        if process.poll() is None:_stop_tree(process)
        try:process.stdout.close()
        except (OSError,ValueError):pass
        thread.join(timeout=.5)
        if log is not None:log.close()
    output=tail if tail.startswith(head) else head+"\n…中间日志已截断，完整日志以本地文件为准…\n"+tail
    return ProcessResult(process.poll(),output,time.monotonic()-clock,timed_out,paused,True,actual_log)
