"""Local Android environment setup. Only explicit options install components."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from ops_agent.android_toolchain import AndroidOptions, detect_toolchain, GRADLE
from ops_agent.android_protocol import (GRADLE_VERSION,GRADLE_SHA256,GRADLE_URL,
                                         COMPILE_SDK,BUILD_TOOLS)


def settings():
    path=ROOT/"data/settings.json"
    try:
        value=json.loads(path.read_text(encoding="utf-8-sig"))
        return value if isinstance(value,dict) else {}
    except (ValueError,OSError):return {}


def options(args):
    saved=settings()
    return AndroidOptions(
        args.sdk or str(saved.get("android_sdk") or ""),
        args.jdk or str(saved.get("android_jdk") or ""),
        getattr(args,"gradle",None) or str(saved.get("android_gradle") or ""),
        getattr(args,"gradle_home",None) or str(saved.get("android_gradle_home") or ""),
        int(getattr(args,"timeout",None) or saved.get("android_timeout") or 1200),
        bool(getattr(args,"offline",False) or saved.get("android_offline",False)))


def install_gradle(archive,data_dir,*,expected_hash=GRADLE_SHA256):
    archive=Path(archive)
    sha=hashlib.sha256()
    with archive.open("rb") as f:
        while block:=f.read(1024*1024):sha.update(block)
    if sha.hexdigest()!=expected_hash:
        raise ValueError("Gradle ZIP SHA-256 与官方校验值不符，拒绝解压/执行。")
    parent=Path(data_dir)/"android_toolchains"
    target=parent/f"gradle-{GRADLE_VERSION}"
    if target.exists():
        if (target/"bin"/GRADLE).is_file():
            print("已有 Gradle 目录，不覆盖："+str(target))
            return target
        raise ValueError("Gradle 目标目录已存在但不完整；请人工整理后重试。")
    parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="gradle-stage-",dir=parent) as tmp:
        dest=Path(tmp)
        with zipfile.ZipFile(archive) as z:
            infos=z.infolist()
            if len(infos)>5000 or sum(i.file_size for i in infos)>600*1024*1024:
                raise ValueError("Gradle 压缩包内容超出预期限制。")
            for info in infos:
                name=info.filename.replace("\\","/")
                rel=PurePosixPath(name)
                if (rel.is_absolute() or not rel.parts or rel.parts[0]!=target.name or
                        ".." in rel.parts or any(":" in v for v in rel.parts) or
                        stat.S_ISLNK(info.external_attr>>16)):
                    raise ValueError("Gradle 压缩包含不安全条目。")
            z.extractall(dest)
        installed=dest/target.name
        if not (installed/"bin"/GRADLE).is_file():raise ValueError("Gradle 发行包缺少启动文件。")
        if os.name!="nt":(installed/"bin/gradle").chmod(0o755)
        if target.exists():raise ValueError("安装期间目标出现变化，未覆盖。")
        installed.rename(target)
    print("Gradle 官方 ZIP 校验通过，已解压："+str(target))
    return target


def download_gradle(data_dir):
    with tempfile.TemporaryDirectory(prefix="gradle-download-") as tmp:
        target=Path(tmp)/f"gradle-{GRADLE_VERSION}-bin.zip"
        print("从 Gradle 官方分发站下载；支持系统/环境代理。")
        request=urllib.request.Request(GRADLE_URL,headers={"User-Agent":"AI-Agent-Android-Setup/1.6"})
        total=0
        with urllib.request.urlopen(request,timeout=90) as response, target.open("xb") as out:
            while chunk:=response.read(1024*1024):
                total+=len(chunk)
                if total>300*1024*1024:raise ValueError("Gradle 下载超过大小上限。")
                out.write(chunk)
                if total%(16*1024*1024)<len(chunk):print(f"已下载 {total//(1024*1024)} MiB",flush=True)
        return install_gradle(target,data_dir)


def sdk_command(chain,args):
    env=chain.environment()
    if os.name=="nt":
        env["AI_AGENT_SDKMANAGER"]=str(chain.sdkmanager)
        cmd=os.path.join(os.environ.get("SystemRoot",r"C:\Windows"),"System32","cmd.exe")
        command=subprocess.list2cmdline([cmd,"/d","/v:off","/s","/c"])
        # All argument strings here are fixed package IDs or --licenses.
        command+=' ""%AI_AGENT_SDKMANAGER%" "--sdk_root=%ANDROID_SDK_ROOT%"'
        command+="".join(' "'+arg+'"' for arg in args)+'"'
        result=subprocess.run(command,executable=cmd,env=env,check=False)
    else:
        result=subprocess.run([str(chain.sdkmanager),f"--sdk_root={chain.sdk}",*args],env=env,check=False)
    if result.returncode!=0:raise RuntimeError(f"sdkmanager 返回 {result.returncode}，请查看上面的安装信息。")


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--sdk",help="SDK root")
    ap.add_argument("--jdk",help="JDK root")
    ap.add_argument("--gradle",help="Optional installed Gradle directory")
    ap.add_argument("--gradle-home",help="Gradle cache directory")
    ap.add_argument("--project",help="Existing Android project")
    group=ap.add_mutually_exclusive_group()
    group.add_argument("--download-gradle",action="store_true",help="Download verified portable Gradle")
    group.add_argument("--gradle-zip",help="Install a locally downloaded official Gradle ZIP")
    ap.add_argument("--install-sdk",action="store_true",help="Install needed SDK packages using local sdkmanager")
    args=ap.parse_args()
    data=ROOT/"data"
    saved=settings()
    project=Path(args.project or saved.get("android_project") or ROOT/"AndroidEnvironmentCheck")
    opts=options(args)
    chain=detect_toolchain(project,data,opts)
    print(chain.description())
    if args.gradle_zip:install_gradle(args.gradle_zip,data)
    elif args.download_gradle:download_gradle(data)
    install=args.install_sdk
    if not install and not chain.ready_template and chain.sdkmanager and chain.jdk and sys.stdin.isatty():
        install=input("\n是否使用已安装 sdkmanager 补齐 API35 / Build Tools / 平台工具？需联网和确认许可 [y/N]：").strip().lower()=="y"
    if install:
        if not chain.sdk or not chain.sdkmanager or not chain.jdk:
            raise RuntimeError("需要已安装的 SDK Command-line Tools 与 JDK。请通过 Android Studio SDK Manager 安装，或手动选择路径。")
        print("请阅读并自行确认 Android SDK 许可；程序不会自动接受。")
        sdk_command(chain,["--licenses"])
        sdk_command(chain,["platform-tools",f"platforms;android-{COMPILE_SDK}",f"build-tools;{BUILD_TOOLS}"])
    print("\n重新检查：")
    chain=detect_toolchain(project,data,opts)
    print(chain.description())
    if not chain.ready_template:
        print("\n如未找到 SDK/JDK：安装 Android Studio，在 SDK Manager 选择 Android 15/API 35、Build Tools 35.0.0、Platform-Tools。")
        print("回到客户端 Android 环境配置，选择 SDK 和 JDK/jbr 根目录。")
    print("\n新项目自带官方 Wrapper，通常不需要全局 Gradle。")
    print("网络不便时：android_setup.bat --gradle-zip X:\\downloads\\gradle-8.11.1-bin.zip")
    print("需要时可使用 --download-gradle，或复用已有 Gradle 缓存。")
    return 0 if chain.ready_template else 2


if __name__=="__main__":
    try:sys.exit(main())
    except (ValueError,OSError,RuntimeError) as exc:
        print("环境准备未完成："+str(exc),file=sys.stderr)
        sys.exit(1)
