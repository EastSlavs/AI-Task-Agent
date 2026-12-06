"""Actual local Android build test; never uses a live phone or the AI relay."""
import argparse
import hashlib
from pathlib import Path
import sys
import tempfile
import uuid

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from tools.android_setup import options
from ops_agent.android import AndroidExecutor


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--sdk")
    ap.add_argument("--jdk")
    ap.add_argument("--gradle")
    ap.add_argument("--gradle-home")
    ap.add_argument("--timeout",type=int)
    ap.add_argument("--offline",action="store_true")
    ap.add_argument("--verify-recovery",action="store_true",help="Also deliberately fail and repair a Java build")
    ap.add_argument("--keep",help="Optional empty project directory for keeping the generated APK")
    args=ap.parse_args()
    opts=options(args)
    with tempfile.TemporaryDirectory(prefix="ai-agent-android-smoke-") as temp:
        base=Path(temp)
        project=Path(args.keep).expanduser().resolve() if args.keep else base/"SmokeApp"
        if project.exists() and any(project.iterdir()):raise ValueError("测试项目目录必须为空。")
        # Keep normal reusable toolchain/cache paths under the real client
        # data directory, but create the project in a fresh independent dir.
        agent=AndroidExecutor(project,ROOT/"data","smoke",opts,
            approve=lambda kind,msg:"approve" if kind in ("android_build","android_write") else "deny",
            emit=lambda kind,value:print(value.get("message",""),flush=True))
        def run(tool,args=None,expect="ok"):
            action={"turn_id":uuid.uuid4().hex[:12],"action":"android","target":"android","tool":tool,"args":args or {}}
            result=agent.execute(action,auto_all=True)
            if result["status"]!=expect:
                raise RuntimeError(result.get("android_observation",result["note"]))
            print("PASS",tool,result["note"],flush=True)
            return result
        try:
            env=run("android_env")
            print(env["android_observation"])
            if not env.get("android_evidence",{}).get("template_ready"):
                raise RuntimeError("请先准备 JDK、SDK API35 / Build Tools35.0.0。")
            run("android_init",{"app_name":"AI Agent 实机测试","package":"com.example.agentcheck","min_sdk":23})
            first=run("android_build")
            evidence=first["android_evidence"]["artifacts"]
            assert evidence and evidence[0]["signed"] and evidence[0]["package"]=="com.example.agentcheck"
            tested=run("android_test")
            assert tested["android_evidence"]["verified"],"没有取得真实单元测试通过证据"
            if args.verify_recovery:
                rel="app/src/main/java/com/example/agentcheck/StarterLogic.java"
                file=project/rel
                original=file.read_text(encoding="utf-8")
                run("android_read_file",{"path":rel})
                run("android_write_file",{"path":rel,"content":original+"\ninvalid java\n",
                    "expected_sha256":hashlib.sha256(file.read_bytes()).hexdigest()})
                failed=run("android_build",expect="error")
                assert not failed["android_evidence"]["success"] and not agent.artifacts
                run("android_read_file",{"path":rel})
                run("android_write_file",{"path":rel,"content":original+"\n// recovery verified\n",
                    "expected_sha256":hashlib.sha256(file.read_bytes()).hexdigest()})
                repaired=run("android_build")
                assert repaired["android_evidence"]["artifacts"][0]["signed"]
                assert run("android_test")["android_evidence"]["verified"]
                evidence=repaired["android_evidence"]["artifacts"]
            print("APK SHA-256:",evidence[0]["sha256"])
            print("ALL REAL ANDROID BUILD CHECKS PASSED")
            print(("保留测试项目："+str(project)) if args.keep else "临时测试项目在检查结束后清理，构建日志保留。")
        finally:agent.close()
    return 0


if __name__=="__main__":
    try:sys.exit(main())
    except Exception as exc:
        print("ANDROID BUILD TEST FAILED:",exc,file=sys.stderr)
        sys.exit(1)
