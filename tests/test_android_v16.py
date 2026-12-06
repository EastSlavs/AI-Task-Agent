"""Android V1.6 regressions: real file/protocol/process execution plus fake Gradle/ADB.

The opt-in tools/android_smoke_test.py uses actual SDK and Gradle, separately
from fast tests that intentionally simulate the external tool boundary.
"""
import hashlib
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid
import zipfile

from ops_agent.android import (AndroidExecutor,project_root,template_files,apk_paths,
                               parse_devices,verification_report)
from ops_agent.android_protocol import (validate_android_action,AndroidValidationError,
    source_path,gradle_task,WRAPPER_SHA256,STATE_LIMIT,record_action,GRADLE_VERSION)
from ops_agent.android_toolchain import (AndroidOptions,detect_toolchain,ProcessResult,run_process,
                                        JAVA,JAVAC,ADB,AAPT,GRADLE)
from ops_agent.core import AgentRunner
from ops_agent.execution import tool_result
from ops_agent.inventory import Redactor
from ops_agent.protocol import parse_decision,DecisionError,build_prompt
from ops_agent.relay import OpenAIClient, RelayClient
from ops_agent.tasks import new_task,TaskStore
from test_agent import FakeExecutor,FakeRelay,FINISH
from tools.android_setup import install_gradle

TURN="abcdef123456"
TARGETS=[{"id":"local","name":"本机","os":"linux","shell":"bash"}]


def action(tool,args=None,**extra):
    return {"turn_id":TURN,"action":"android","target":"android",
            "tool":tool,"args":args if args is not None else {},**extra}


def sha(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def fake_environment(root):
    root=Path(root)
    sdk=root/"sdk"
    jdk=root/"jdk"
    gradle=root/"gradle"
    for p in (sdk/"platforms/android-35/android.jar",sdk/"build-tools/35.0.0"/AAPT,
              sdk/"build-tools/35.0.0/lib/apksigner.jar",sdk/"platform-tools"/ADB,
              jdk/"bin"/JAVA,jdk/"bin"/JAVAC,gradle/"bin"/GRADLE):
        p.parent.mkdir(parents=True,exist_ok=True)
        p.write_bytes(b"test tool")
    (jdk/"release").write_text('JAVA_VERSION="21.0.2"\n',encoding="utf-8")
    (sdk/"platforms/android-35/package.xml").write_text('<localPackage path="platforms;android-35"/>',encoding="utf-8")
    (sdk/"build-tools/35.0.0/package.xml").write_text('<localPackage path="build-tools;35.0.0"/>',encoding="utf-8")
    return AndroidOptions(str(sdk),str(jdk),str(gradle),str(root/"cache"),60,True)


class ProtocolTests(unittest.TestCase):
    def test_disabled_android_rejects(self):
        with self.assertRaises(DecisionError):
            parse_decision(json.dumps(action("android_env")),TURN,"local",{"local"},{})

    def test_raw_file_preserves_multiline_windows_path(self):
        header=action("android_write_file",{"path":"app/src/main/java/Test.java"})
        content='public class Test {\r\n  String path = "C:\\\\work";\r\n}\r\n'
        raw=json.dumps(header)+"\nBEGIN_FILE\n"+content+"\nEND_FILE"
        parsed=parse_decision(raw,TURN,"local",{"local"},{},android_enabled=True)
        self.assertEqual(parsed["args"]["content"],content)

    def test_raw_file_cannot_attach_other_action_or_duplicate_content(self):
        for d in (action("android_env"),action("android_write_file",{"path":"a.java","content":"x"}),
                  {"turn_id":TURN,"action":"execute","target":"local"}):
            with self.subTest(d=d),self.assertRaises(DecisionError):
                parse_decision(json.dumps(d)+"\nBEGIN_FILE\nx\nEND_FILE",TURN,
                               "local",{"local"},{},android_enabled=True)

    def test_empty_file_is_allowed(self):
        d=parse_decision(json.dumps(action("android_write_file",{"path":"empty.txt"}))+"\nBEGIN_FILE\nEND_FILE",
                         TURN,"local",{"local"},{},android_enabled=True)
        self.assertEqual(d["args"]["content"],"")

    def test_source_path_traversal_and_secret_names(self):
        for path in ("../a.java","C:/a.kt","\\\\server\\share\\a.txt","/etc/a.txt","x/../../a.xml",
                     "foo/CON.txt","x/aux.java","app/build/a.java",".git/config.txt","local.properties",
                     ".env","keys/key.jks","secrets.properties","gradle/wrapper/gradle-wrapper.properties",
                     "app/src/main/a.java:stream","app//a.kt","app/a.txt.","app/a.png"):
            with self.subTest(path=path),self.assertRaises(AndroidValidationError):
                source_path(path)
        self.assertEqual(source_path("app\\src\\main\\Main.java"),"app/src/main/Main.java")

    def test_gradle_single_allowlisted_task(self):
        for task in ("assembleDebug",":app:assembleRelease",":module:feature:assembleDemoDebug"):
            self.assertEqual(gradle_task("android_build",task),task)
        for task in ("assembleDebug --init-script /tmp/x","assembleDebug;whoami","--scan","publish",
                     "clean","assembleDebug assembleRelease",":../app:assembleDebug",":appassembleDebug"):
            with self.subTest(task=task),self.assertRaises(AndroidValidationError):
                gradle_task("android_build",task)

    def test_reject_extra_fields_unsafe_device_and_package(self):
        cases=[action("android_env",{"command":"whoami"}),
               action("android_build",{"task":"assembleDebug","flags":["--scan"]}),
               action("android_init",{"app_name":"test","package":"com.example.class"}),
               action("android_init",{"app_name":"test","package":"com.example';evil"}),
               action("android_write_file",{"path":"x.txt","content":"x"*48001}),
               action("android_read_file",{"path":"x.txt","max_chars":16001}),
               action("android_install",{"serial":"--help","artifact_id":"apk-"+"a"*16}),
               action("android_install",{"serial":"phone","artifact_id":"../abc"}),
               action("android_env",auto_all=True)]
        for d in cases:
            with self.subTest(tool=d["tool"]),self.assertRaises(AndroidValidationError):
                validate_android_action(d)

    def test_source_record_has_no_raw_body(self):
        d=action("android_write_file",{"path":"a.java","content":"PRIVATE SOURCE CONTENT"})
        saved=record_action(d)
        self.assertNotIn("PRIVATE SOURCE CONTENT",str(saved))
        self.assertEqual(saved,record_action(saved))


class ToolchainTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.opts=fake_environment(self.root/"tools")
        self.project=self.root/"project";self.project.mkdir()
        self.data=self.root/"data"

    def test_explicit_toolchain_paths_and_env(self):
        c=detect_toolchain(self.project,self.data,self.opts)
        self.assertTrue(c.ready_template)
        self.assertEqual(c.platforms,(35,))
        before=os.environ.copy()
        env=c.environment()
        self.assertEqual(env["JAVA_HOME"],self.opts.jdk)
        self.assertEqual(env["ANDROID_HOME"],self.opts.sdk)
        self.assertEqual(env["ANDROID_SDK_ROOT"],self.opts.sdk)
        self.assertEqual(before,os.environ)

    def test_bad_sdk_package_id_not_reported_ready(self):
        p=Path(self.opts.sdk)/"platforms/android-35/package.xml"
        p.write_text('<localPackage path="platforms;android-35-ext15"/>')
        c=detect_toolchain(self.project,self.data,self.opts)
        self.assertFalse(c.ready_template)
        self.assertNotIn(35,c.platforms)
        self.assertTrue(c.warnings)

    def test_local_properties_conflict_is_not_overwritten(self):
        f=self.project/"local.properties"
        f.write_text("sdk.dir="+str(self.root/"other-sdk"))
        c=detect_toolchain(self.project,self.data,self.opts)
        self.assertFalse(c.ready_template)
        self.assertTrue(any("sdk.dir" in w for w in c.warnings))
        self.assertIn("other-sdk",f.read_text())

    def test_invalid_explicit_paths_no_silent_fallback(self):
        c=detect_toolchain(self.project,self.data,AndroidOptions(sdk=str(self.root/"missing"),jdk=str(self.root/"missing")))
        self.assertIsNone(c.sdk);self.assertIsNone(c.jdk)
        self.assertTrue(c.warnings)

    def test_wrapper_template_checksum(self):
        files=template_files('测试 & "应用"',"com.example.agenttest",23)
        self.assertEqual(hashlib.sha256(files["gradle/wrapper/gradle-wrapper.jar"]).hexdigest(),WRAPPER_SHA256)
        self.assertIn(b"distributionSha256Sum=",files["gradle/wrapper/gradle-wrapper.properties"])
        self.assertIn(b"8.11.1",files["gradle/wrapper/gradle-wrapper.properties"])
        self.assertIn(b"8.9.1",files["build.gradle"])
        self.assertIn(b"compileSdk 35",files["app/build.gradle"])
        self.assertIn(b"android:exported=\"true\"",files["app/src/main/AndroidManifest.xml"])

    def test_portable_gradle_archive_checksum_and_no_overwrite(self):
        archive=self.root/"fixture.zip"
        with zipfile.ZipFile(archive,"w") as z:z.writestr(f"gradle-{GRADLE_VERSION}/bin/{GRADLE}","test")
        with self.assertRaises(ValueError):install_gradle(archive,self.data)
        self.assertFalse((self.data/"android_toolchains").exists())
        dest=install_gradle(archive,self.data,expected_hash=sha(archive))
        self.assertEqual((dest/"bin"/GRADLE).read_text(),"test")
        (dest/"bin"/GRADLE).write_text("keep")
        install_gradle(archive,self.data,expected_hash=sha(archive))
        self.assertEqual((dest/"bin"/GRADLE).read_text(),"keep")

    def test_portable_zip_traversal_rejected(self):
        archive=self.root/"fixture.zip"
        with zipfile.ZipFile(archive,"w") as z:z.writestr(f"gradle-{GRADLE_VERSION}/../../outside.txt","bad")
        with self.assertRaises(ValueError):install_gradle(archive,self.data,expected_hash=sha(archive))
        self.assertFalse((self.root/"outside.txt").exists())


class FakeProcesses:
    def __init__(self,root):
        self.root=Path(root)
        self.calls=[]
        self.build_code=0
        self.produce_apk=True
        self.sign=True
        self.apk_generation=0
        self.test_count=2
        self.no_source=False
        self.version=GRADLE_VERSION
        self.devices="List of devices attached\nphone1 device model:Demo\nphone2 unauthorized\n"
        self.install_output="Performing Streamed Install\nSuccess\n"
        self.install_code=0
        self.pm_output="package:/data/app/test/base.apk\n"
        self.launch_output="Starting: Intent\nStatus: ok\n"
        self.pid="1234\n"
        self.timeout_build=False
        self.installs=[]
        self.package="com.example.agenttest"

    def create_apk(self,variant="debug"):
        folder=self.root/"app/build/outputs/apk"/variant
        folder.mkdir(parents=True,exist_ok=True)
        file=folder/f"app-{variant}.apk"
        self.apk_generation+=1
        with zipfile.ZipFile(file,"w") as z:
            z.writestr("AndroidManifest.xml","fake binary manifest")
            z.writestr("classes.dex",f"fake dex {self.apk_generation}")
        (folder/"output-metadata.json").write_text(json.dumps({"variantName":variant,
            "elements":[{"outputFile":file.name}]}))
        return file

    def __call__(self,command,*,cwd,env,timeout,pause_event,log_path=None,sanitize=None):
        cmd=list(map(str,command));self.calls.append((cmd,Path(cwd),dict(env)))
        output="";code=0
        if cmd[-1]=="-version":
            output='openjdk version "21.0.2"\n'
        elif cmd[-1]=="--version":
            output="Gradle "+self.version+"\n"
        elif "dump" in cmd and "badging" in cmd:
            output=f"package: name='{self.package}' versionCode='1'\nlaunchable-activity: name='{self.package}.MainActivity'\n"
        elif "verify" in cmd and "-jar" in cmd:
            code=0 if self.sign else 1;output="Verified" if self.sign else "DOES NOT VERIFY"
        elif cmd[-1].split(":")[-1].startswith("assemble"):
            if self.timeout_build:return ProcessResult(None,"building",1,timed_out=True)
            code=self.build_code
            if code==0 and self.produce_apk:
                variant=cmd[-1].split(":")[-1][len("assemble"):]
                self.create_apk(variant[0].lower()+variant[1:])
            output="BUILD SUCCESSFUL" if code==0 else "error: illegal start of expression\nBUILD FAILED"
        elif cmd[-1].split(":")[-1].startswith("test"):
            task=cmd[-1].split(":")[-1]
            folder=self.root/"app/build/test-results"/task
            folder.mkdir(parents=True,exist_ok=True)
            (folder/"TEST-sample.xml").write_text(f'<testsuite tests="{self.test_count}" failures="0" errors="0" skipped="0"/>')
            output="> Task :app:"+task+(" NO-SOURCE" if self.no_source else "")+"\nBUILD SUCCESSFUL"
        elif "devices" in cmd:output=self.devices
        elif "install" in cmd:
            self.installs.append((cmd[2],sha(cmd[-1])))
            code=self.install_code;output=self.install_output
        elif "pm" in cmd:output=self.pm_output
        elif "start" in cmd:output=self.launch_output
        elif "pidof" in cmd:output=self.pid
        elif "logcat" in cmd:output="I/Demo: app log"
        elif cmd[-1].split(":")[-1].startswith("lint"):output="BUILD SUCCESSFUL"
        else:raise AssertionError("Unexpected tool: "+repr(cmd))
        if log_path is not None:
            log_path=Path(log_path);log_path.parent.mkdir(parents=True,exist_ok=True)
            log_path.write_text(output,encoding="utf-8")
        return ProcessResult(code,output,.01,log_path=str(log_path or ""))


class AndroidTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base=Path(self.tmp.name)
        self.root=self.base/"项目 with spaces"
        self.data=self.base/"data"
        self.opts=fake_environment(self.base/"tools")
        self.proc=FakeProcesses(self.root)
        self.approvals=[]
        self.on_approval=lambda kind,msg:"approve"
        self.pause=threading.Event()
        self.agent=AndroidExecutor(self.root,self.data,uuid.uuid4().hex,self.opts,
            approve=self.approve,redactor=Redactor(["relay-private-secret"]),
            pause_event=self.pause,process_runner=self.proc)
        self.addCleanup(self.agent.close)

    def approve(self,kind,message):
        self.approvals.append((kind,message))
        return self.on_approval(kind,message)

    def do(self,tool,args=None,*,status="ok",auto_all=True,auto_readonly=True):
        r=self.agent.execute(action(tool,args),auto_all=auto_all,auto_readonly=auto_readonly)
        self.assertEqual(r["status"],status,r)
        self.assertLessEqual(len(r["android_observation"]),STATE_LIMIT)
        return r

    def init(self):
        self.do("android_init",{"app_name":"测试应用","package":"com.example.agenttest"})

    def build(self):
        self.init()
        return self.do("android_build")["android_evidence"]["artifacts"][0]

    def test_init_empty_folder_and_never_overwrite(self):
        self.init()
        self.assertTrue((self.root/"app/build.gradle").exists())
        old=sha(self.root/"app/build.gradle")
        r=self.do("android_init",{"app_name":"other","package":"com.example.other"},status="error")
        self.assertEqual(r["android_error"],"android_project_not_empty")
        self.assertEqual(sha(self.root/"app/build.gradle"),old)

    def test_root_scoping(self):
        for root in (self.base,self.data,Path.home(),Path(self.root.anchor),"relative"):
            with self.subTest(root=root),self.assertRaises(ValueError):project_root(root,self.data)

    def test_file_write_read_and_stale_hash(self):
        self.init()
        rel="app/src/main/java/com/example/agenttest/StarterLogic.java"
        r=self.do("android_read_file",{"path":rel})
        current=sha(self.root/rel)
        self.assertIn(current,r["android_observation"])
        denied=self.do("android_write_file",{"path":rel,"content":"changed"},status="error")
        self.assertEqual(denied["android_error"],"android_file_changed")
        self.do("android_write_file",{"path":rel,"expected_sha256":current,"content":"// updated"})
        self.assertEqual((self.root/rel).read_text(),"// updated")
        self.do("android_write_file",{"path":rel,"expected_sha256":current,"content":"bad"},status="error")
        self.assertEqual((self.root/rel).read_text(),"// updated")

    def test_file_changed_during_approval(self):
        self.init();f=self.root/"README.md";digest=sha(f)
        def change(kind,msg):
            f.write_text("user edit",encoding="utf-8")
            return "approve"
        self.on_approval=change
        r=self.do("android_write_file",{"path":"README.md","content":"model edit","expected_sha256":digest},status="error",auto_all=False)
        self.assertEqual(r["android_error"],"android_file_changed")
        self.assertEqual(f.read_text(),"user edit")

    @unittest.skipIf(os.name=="nt","Symlink privileges vary on Windows")
    def test_symlink_and_hardlink_blocked(self):
        self.init()
        outside=self.base/"private.txt";outside.write_text("private")
        (self.root/"linked.txt").symlink_to(outside)
        (self.root/"linked_dir").symlink_to(self.base,target_is_directory=True)
        os.link(outside,self.root/"hard.txt")
        for name in ("linked.txt","linked_dir/private.txt","hard.txt"):
            self.do("android_read_file",{"path":name},status="error")
        self.do("android_write_file",{"path":"linked_dir/new.txt","content":"oops"},status="error")
        self.assertFalse((self.base/"new.txt").exists())

    def test_known_credentials_masked_and_existing_file_not_overwritten(self):
        self.init()
        f=self.root/"gradle.properties";f.write_text("STORE_PASSWORD=private-signing-password\n")
        r=self.do("android_read_file",{"path":"gradle.properties"})
        self.assertNotIn("private-signing-password",r["android_observation"])
        self.do("android_write_file",{"path":"gradle.properties","content":"safe","expected_sha256":sha(f)},status="error")
        self.assertIn("private-signing-password",f.read_text())
        self.do("android_write_file",{"path":"x.txt","content":"relay-private-secret"},status="error")

    def test_listing_and_read_limits(self):
        self.init()
        (self.root/".env").write_text("private")
        r=self.do("android_list_files",{"limit":2})
        self.assertIn("offset=2",r["android_observation"])
        self.assertNotIn(".env",self.do("android_list_files")["android_observation"])
        self.do("android_write_file",{"path":"long.txt","content":"hello "*6000})
        r=self.do("android_read_file",{"path":"long.txt","max_chars":1000,"offset":2000})
        self.assertIn("offset=3000",r["android_observation"])

    def test_pause_before_file_creation(self):
        self.pause.set()
        r=self.do("android_write_file",{"path":"new.java","content":"x"},status="denied")
        self.assertTrue(r["android_pause"])
        self.assertFalse(self.root.exists())

    def test_manual_write_denied(self):
        self.on_approval=lambda *_:"deny"
        r=self.do("android_write_file",{"path":"new.java","content":"x"},status="denied",auto_all=False)
        self.assertFalse(self.root.exists())
        self.assertEqual(self.approvals[-1][0],"android_write")

    def test_build_actual_path_hash_variant_and_signed_evidence(self):
        a=self.build()
        file=Path(a["path"])
        self.assertTrue(file.is_file())
        self.assertEqual(a["sha256"],sha(file))
        self.assertTrue(a["signed"])
        self.assertEqual(a["package"],self.proc.package)
        self.assertEqual([k for k,_ in self.approvals],["android_build"])
        self.assertTrue(any("--offline" in cmd for cmd,_,_ in self.proc.calls))
        self.proc.create_apk("release")
        self.assertEqual(len(apk_paths(self.root,"assembleDebug")),1)

    def test_first_build_requires_approval_even_auto_all(self):
        self.init();self.on_approval=lambda *_:"deny"
        r=self.do("android_build",status="denied")
        self.assertFalse(any("assembleDebug" in cmd for cmd,_,_ in self.proc.calls))
        self.assertEqual(self.approvals[0][0],"android_build")

    def test_failed_build_cannot_reuse_old_apk(self):
        a=self.build()
        self.proc.build_code=1
        r=self.do("android_build",status="error")
        self.assertFalse(r["android_evidence"]["success"])
        self.assertFalse(self.agent.artifacts)
        self.assertTrue(Path(a["path"]).is_file()) # old output exists but is not a success result

    def test_zero_exit_without_apk_not_success(self):
        self.init();self.proc.produce_apk=False
        r=self.do("android_build",status="error")
        self.assertEqual(r["exit_code"],0)
        self.assertFalse(r["android_evidence"]["success"])

    def test_invalid_debug_signature_is_not_verified_delivery(self):
        self.init();self.proc.sign=False
        b=self.do("android_build",status="error")
        self.assertFalse(b["android_evidence"]["success"])
        a=b["android_evidence"]["artifacts"][0]
        self.assertFalse(a["signed"])

    def test_unsigned_release_is_reported_but_not_installable(self):
        self.init();self.proc.sign=False
        b=self.do("android_build",{"task":"assembleRelease"})
        a=b["android_evidence"]["artifacts"][0]
        self.assertFalse(a["signed"])
        self.do("android_devices")
        self.do("android_install",{"artifact_id":a["artifact_id"],"serial":"phone1"},status="error")
        self.assertFalse(self.proc.installs)

    def test_existing_apk_distinguishes_prior_artifact(self):
        self.init();self.proc.create_apk()
        r=self.do("android_artifacts")
        self.assertIn("本次未构建",r["android_observation"])

    def test_missing_sdk_component_pauses_before_gradle(self):
        self.init()
        (self.root/"app/build.gradle").write_text("android {\n compileSdk 36\n}")
        r=self.do("android_build",status="error")
        self.assertTrue(r["android_pause"])
        self.assertEqual(r["android_error"],"android_sdk_components_missing")
        self.assertFalse(any("assembleDebug" in cmd for cmd,_,_ in self.proc.calls))

    def test_explicit_gradle_version_mismatch_pauses(self):
        self.init();self.proc.version="9.0"
        r=self.do("android_build",status="error")
        self.assertEqual(r["android_error"],"android_gradle_version_mismatch")
        self.assertTrue(r["android_pause"])

    def test_partial_wrapper_stops(self):
        self.init()
        (self.root/"gradle/wrapper/gradle-wrapper.jar").unlink()
        r=self.do("android_build",status="error")
        self.assertEqual(r["android_error"],"android_wrapper_incomplete")

    def test_offline_missing_gradle_never_downloads(self):
        self.init()
        self.agent.options=AndroidOptions(self.opts.sdk,self.opts.jdk,"",self.opts.gradle_home,60,True)
        with patch.dict(os.environ,{"GRADLE_HOME":""},clear=False),patch("ops_agent.android_toolchain.shutil.which",return_value=None):
            r=self.do("android_build",status="error")
        self.assertEqual(r["android_error"],"android_offline_gradle_missing")
        self.assertFalse(any("GradleWrapperMain" in " ".join(cmd) for cmd,_,_ in self.proc.calls))

    def test_gradle_timeout_uncertain_and_pauses(self):
        self.init();self.proc.timeout_build=True
        r=self.do("android_build",status="unknown")
        self.assertTrue(r["uncertain"]);self.assertTrue(r["android_pause"])

    def test_unit_test_results_actual_counts(self):
        self.init()
        r=self.do("android_test")
        self.assertEqual(r["android_evidence"]["tests"],2)
        self.assertTrue(r["android_evidence"]["verified"])
        self.proc.test_count=0
        self.assertFalse(self.do("android_test")["android_evidence"]["verified"])

    def test_device_explicit_selection_and_install_confirmation(self):
        a=self.build()
        self.do("android_devices")
        self.do("android_install",{"artifact_id":a["artifact_id"],"serial":"phone2"},status="error")
        self.assertFalse(self.proc.installs)
        r=self.do("android_install",{"artifact_id":a["artifact_id"],"serial":"phone1"})
        self.assertTrue(r["android_evidence"]["success"])
        self.assertEqual(self.proc.installs,[("phone1",a["sha256"])])
        self.assertTrue(any(k=="android_device" for k,_ in self.approvals))
        self.assertTrue(any(["-s","phone1","install","-r"]==cmd[1:5] for cmd,_,_ in self.proc.calls))

    def test_device_denied_even_full_auto(self):
        a=self.build();self.do("android_devices")
        self.on_approval=lambda *_:"deny"
        self.do("android_install",{"artifact_id":a["artifact_id"],"serial":"phone1"},status="denied")
        self.assertFalse(self.proc.installs)

    def test_changed_apk_rejected_before_install(self):
        a=self.build();self.do("android_devices")
        Path(a["path"]).write_bytes(b"changed")
        r=self.do("android_install",{"artifact_id":a["artifact_id"],"serial":"phone1"},status="error")
        self.assertEqual(r["android_error"],"android_apk_changed")
        self.assertFalse(self.proc.installs)

    def test_install_device_changes_during_approval(self):
        a=self.build();self.do("android_devices")
        def change(*_):
            self.proc.devices="List of devices attached\nphone1 offline\n"
            return "approve"
        self.on_approval=change
        r=self.do("android_install",{"artifact_id":a["artifact_id"],"serial":"phone1"},status="error")
        self.assertEqual(r["android_error"],"android_device_changed")
        self.assertFalse(self.proc.installs)

    def test_install_uncertain_pauses(self):
        a=self.build();self.do("android_devices")
        self.proc.install_output="device disconnected";self.proc.install_code=1
        r=self.do("android_install",{"artifact_id":a["artifact_id"],"serial":"phone1"},status="unknown")
        self.assertTrue(r["uncertain"]);self.assertTrue(r["android_pause"])

    def test_install_success_requires_pm_path(self):
        a=self.build();self.do("android_devices")
        self.proc.pm_output=""
        r=self.do("android_install",{"artifact_id":a["artifact_id"],"serial":"phone1"},status="unknown")
        self.assertEqual(r["android_error"],"android_install_uncertain")
        self.assertTrue(r["uncertain"])
        self.assertFalse(self.agent.installed)

    def test_launch_and_logs_only_after_verified_install(self):
        a=self.build();self.do("android_devices")
        args={"artifact_id":a["artifact_id"],"serial":"phone1"}
        self.do("android_launch",args,status="error")
        self.do("android_install",args)
        self.do("android_launch",args)
        r=self.do("android_logcat",{**args,"lines":40})
        self.assertIn("I/Demo",r["android_observation"])
        self.assertTrue(any("--pid=1234" in cmd and "-t" in cmd and "40" in cmd for cmd,_,_ in self.proc.calls))
        self.assertTrue(any("com.example.agenttest/com.example.agenttest.MainActivity" in cmd for cmd,_,_ in self.proc.calls))

    def test_existing_same_apk_marked_reused_not_new(self):
        a=self.build()
        self.proc.produce_apk=False
        r=self.do("android_build")
        self.assertEqual(r["android_evidence"]["artifacts"][0]["sha256"],a["sha256"])
        self.assertIn("Gradle 复用",r["android_observation"])

    def test_standard_wrapper_invocation_non_offline(self):
        self.init()
        self.agent.options=AndroidOptions(self.opts.sdk,self.opts.jdk,"",self.opts.gradle_home,60,False)
        with patch.dict(os.environ,{"GRADLE_HOME":""},clear=False),patch("ops_agent.android_toolchain.shutil.which",return_value=None):
            r=self.do("android_build")
        self.assertTrue(r["android_evidence"]["success"])
        self.assertTrue(any("org.gradle.wrapper.GradleWrapperMain" in cmd for cmd,_,_ in self.proc.calls))

    def test_offline_cached_distribution_version_checked(self):
        self.init()
        self.agent.options=AndroidOptions(self.opts.sdk,self.opts.jdk,"",self.opts.gradle_home,60,True)
        cache=Path(self.opts.gradle_home)/"wrapper/dists"/f"gradle-{GRADLE_VERSION}-bin"/"cache-key"
        target=cache/f"gradle-{GRADLE_VERSION}/bin/{GRADLE}"
        target.parent.mkdir(parents=True)
        target.write_text("fixture")
        (cache/f"gradle-{GRADLE_VERSION}-bin.zip.ok").write_text("")
        with patch.dict(os.environ,{"GRADLE_HOME":""},clear=False),patch("ops_agent.android_toolchain.shutil.which",return_value=None):
            self.do("android_build")
        self.assertTrue(any(cmd[0]==str(target) and "--version" in cmd for cmd,_,_ in self.proc.calls))

    def test_no_source_does_not_report_stale_xml(self):
        self.init()
        self.assertTrue(self.do("android_test")["android_evidence"]["verified"])
        self.proc.no_source=True
        self.assertFalse(self.do("android_test")["android_evidence"]["verified"])


class ProcessTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)

    def run_python(self,code,timeout=5,pause=None,log=None):
        return run_process([sys.executable,"-X","utf8","-c",code],cwd=self.root,env=os.environ,
                           timeout=timeout,pause_event=pause or threading.Event(),log_path=log)

    def test_real_subprocess_exit_and_utf8_log(self):
        log=self.root/"command.log"
        p=self.run_python("print('中文输出'); raise SystemExit(7)",log=log)
        self.assertEqual(p.code,7);self.assertFalse(p.ok)
        self.assertIn("中文输出",p.output)
        self.assertIn("中文输出",log.read_text(encoding="utf-8"))

    def test_real_process_timeout(self):
        p=self.run_python("import time; time.sleep(5)",timeout=.25)
        self.assertTrue(p.timed_out);self.assertFalse(p.ok)
        self.assertLess(p.elapsed,4)

    def test_pause_before_subprocess_launch(self):
        pause=threading.Event();pause.set()
        p=self.run_python("raise RuntimeError('not run')",pause=pause)
        self.assertFalse(p.started);self.assertTrue(p.paused)

    def test_real_process_pause_while_running(self):
        pause=threading.Event()
        timer=threading.Timer(.2,pause.set);timer.start()
        try:p=self.run_python("import time; time.sleep(5)",pause=pause)
        finally:timer.cancel()
        self.assertTrue(p.paused);self.assertFalse(p.ok)

    @unittest.skipIf(os.name=="nt","Unix process group verification")
    def test_timeout_terminates_spawned_child_too(self):
        child="import time; from pathlib import Path; time.sleep(1); Path('late.txt').write_text('bad')"
        p=self.run_python("import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',"+repr(child)+"]); time.sleep(4)",timeout=.25)
        self.assertTrue(p.timed_out)
        time.sleep(1.1)
        self.assertFalse((self.root/"late.txt").exists())


class WindowsAndUIConfigTests(unittest.TestCase):
    def test_windows_gradle_batch_path_and_arguments_not_shell_fragments(self):
        from ops_agent.android_toolchain import _batch_command
        path=r"C:\Program Files\Gradle & Tools\bin\gradle.bat"
        env={}
        with patch("ops_agent.android_toolchain.WINDOWS",True):
            line,exe=_batch_command([path,"--no-daemon","--offline",":app:assembleDebug"],env)
            self.assertIn('"%AI_AGENT_ANDROID_BATCH%"',line)
            self.assertNotIn(path,line)
            self.assertIn(":app:assembleDebug",line)
            self.assertEqual(env["AI_AGENT_ANDROID_BATCH"],path)
            with self.assertRaises(ValueError):_batch_command([path,"assembleDebug & whoami"],{})

    def test_ui_options_and_old_settings_remain_compatible(self):
        from ops_agent.app import DesktopApp, DEFAULT_SETTINGS
        class Var:
            def __init__(self,v):self.v=v
            def get(self):return self.v
        app=DesktopApp.__new__(DesktopApp)
        app.settings=dict(DEFAULT_SETTINGS)
        for key in ("sdk","jdk","gradle","gradle_home","timeout","offline","project"):
            name="android_"+key
            setattr(app,name,Var(app.settings[name]))
        opts=app._android_options()
        self.assertEqual(opts.timeout,1200)
        self.assertFalse(opts.offline)
        app.android_timeout=Var("1800")
        app.android_project=Var("C:/Android/TestApp")
        app._remember_android_settings(strict=True)
        self.assertEqual(app.settings["android_timeout"],1800)
        self.assertEqual(app.settings["android_project"],"C:/Android/TestApp")
        self.assertNotIn("android_enabled",app.settings)


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base=Path(self.temp.name)
        self.root=self.base/"project"
        self.store=TaskStore(self.base/"data/tasks")
        self.task=new_task("开发 Android 测试应用","local",[],"","linux",30,10,
                           android_enabled=True,android_project=str(self.root))
        self.store.save(self.task)
        self.redactor=Redactor(["test-android-relay-key"])
        self.pause=threading.Event()
        self.events=[];self.approvals=[]
        self.proc=FakeProcesses(self.root)

    def make_android(self):
        def approve(kind,msg):
            self.approvals.append((kind,msg));return "approve"
        return AndroidExecutor(self.root,self.base/"data",self.task["id"],fake_environment(self.base/"tools"),
            approve=approve,redactor=self.redactor,pause_event=self.pause,process_runner=self.proc)

    def runner(self,relay,android=None):
        def approve(kind,msg):
            self.approvals.append((kind,msg));return "approve"
        executor=FakeExecutor(self.store,self.task)
        runner=AgentRunner(self.task,self.store,relay,executor,TARGETS,self.redactor,
            lambda k,d:self.events.append((k,d)),approve,self.pause,True,auto_all=True,android=android)
        runner.run()
        return executor

    def test_http_full_loop_source_build_test_and_finish(self):
        self._run_http_android(False)

    def test_openai_http_android_loop(self):
        self._run_http_android(True)

    def _run_http_android(self,standard):
        prompts=[];errors=[]
        root=self.root
        source_marker="ACTUAL_PRIVATE_SOURCE_BODY_2026"
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_POST(self):
                try:
                    body=json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode())
                    assert self.headers["Authorization"]=="Bearer test-android-relay-key"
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
                    index=len(prompts);prompts.append(ctx)
                    if index==0:
                        d=action("android_env")
                    elif index==1:
                        d=action("android_init",{"app_name":"HTTP 测试","package":"com.example.agenttest"})
                    elif index==2:
                        d=action("android_write_file",{"path":"app/src/main/java/com/example/agenttest/Extra.java"})
                    elif index==3:
                        assert (root/"app/src/main/java/com/example/agenttest/Extra.java").exists()
                        d=action("android_build")
                    elif index==4:
                        assert ctx["android_artifacts"][0]["signed"]
                        d=action("android_test")
                    elif index==5:
                        d={"action":"execute","target":"local","command":"uptime"}
                    else:
                        d=FINISH
                    reply=json.dumps({**d,"turn_id":turn},ensure_ascii=False)
                    if index==2:
                        reply+="\nBEGIN_FILE\npackage com.example.agenttest;\n// "+source_marker+"\npublic class Extra {}\nEND_FILE"
                    result=({"id":"chatcmpl-"+str(index+1),"object":"chat.completion",
                              "choices":[{"index":0,"message":{"role":"assistant","content":reply},"finish_reason":"stop"}]}
                            if standard else {"ok":True,"request_id":str(index+1),"reply":reply})
                    payload=json.dumps(result,ensure_ascii=False).encode()
                    self.send_response(200);self.send_header("Content-Type","application/json; charset=utf-8")
                    self.send_header("Content-Length",str(len(payload)));self.end_headers();self.wfile.write(payload)
                except Exception as exc:
                    errors.append(exc);self.send_error(500)
        server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            url=f"http://127.0.0.1:{server.server_port}"
            relay=OpenAIClient(url,"test-android-relay-key",10,model="test-model") if standard else RelayClient(url,"test-android-relay-key",10)
            exe=self.runner(relay,self.make_android())
        finally:
            server.shutdown();server.server_close();thread.join(3)
        self.assertFalse(errors,errors)
        self.assertEqual(self.task["status"],"finished",self.task["reason"])
        self.assertEqual(len(prompts),7)
        self.assertEqual(exe.calls,[("execute","local","uptime","linux")])
        self.assertIn(source_marker,(root/"app/src/main/java/com/example/agenttest/Extra.java").read_text())
        self.assertNotIn(source_marker,self.store.path(self.task["id"]).read_text())
        self.assertIn("客户端实际核验",self.task["summary"])
        self.assertIn("签名已验证",self.task["summary"])
        self.assertIn("SHA-256 一致",self.task["summary"])
        self.assertIn("单元测试：2 项",self.task["summary"])
        self.assertTrue(prompts[0]["android_enabled"])
        self.assertIn("android_artifacts",prompts[-1])

    def test_disabled_tool_cannot_execute(self):
        self.task["android_enabled"]=False
        relay=FakeRelay([lambda turn,prompt:{**action("android_init",{"app_name":"x","package":"com.example.x"}),"turn_id":turn},FINISH])
        self.runner(relay,self.make_android())
        self.assertFalse(self.root.exists())
        self.assertEqual(self.task["steps"],[])
        self.assertEqual(self.task["status"],"finished")

    def test_prepared_checkpoint_never_replayed(self):
        self.task["phase"]="prepared"
        self.task["pending"]=record_action(action("android_write_file",{"path":"a.txt","content":"private"}))
        self.store.save(self.task)
        self.runner(FakeRelay([FINISH]),self.make_android())
        self.assertEqual(self.task["steps"][0]["result"]["status"],"denied")
        self.assertFalse(self.root.exists())
        self.assertIn("未重放",self.task["steps"][0]["result"]["note"])

    def test_interrupted_build_and_install_recovery_not_replayed(self):
        self.task["phase"]="executing"
        self.task["pending"]=action("android_install",{"artifact_id":"apk-"+"a"*16,"serial":"phone1"})
        self.store.save(self.task)
        self.runner(FakeRelay([FINISH]),self.make_android())
        self.assertEqual(self.approvals[0][0],"recover")
        self.assertEqual(self.task["steps"][0]["result"]["status"],"unknown")
        self.assertFalse(self.proc.calls)

    def test_old_saved_task_compatible(self):
        old=dict(self.task)
        for k in list(old):
            if k.startswith("android_"):old.pop(k)
        self.store.save(old)
        loaded=self.store.load(self.store.path(old["id"]))
        self.assertFalse(loaded["android_enabled"])
        self.assertEqual(loaded["android_project"],"")
        self.assertEqual(loaded["android_timeout"],1200)

    def test_report_only_refuses_android_action(self):
        self.task["report_only"]=True
        relay=FakeRelay([lambda turn,prompt:{**action("android_env"),"turn_id":turn},FINISH])
        self.runner(relay,self.make_android())
        self.assertEqual(self.task["status"],"finished")
        self.assertFalse(self.proc.calls)
        self.assertNotIn("可用工具及 args",relay.prompts[0])

    def test_ready_finish_without_build_reports_unverified(self):
        self.runner(FakeRelay([{"action":"finish","summary":"APK 已构建成功（模拟模型声称）"}]),self.make_android())
        self.assertIn("本任务未实际构建 APK",self.task["summary"])

    def test_prompt_does_not_repeat_source_write_content(self):
        self.task["android_state"]="CURRENT_FILE_EVIDENCE"
        self.task["steps"].append({"action":action("android_write_file",{"path":"source.java","content":"OLD_CODE_SECRET"}),
                                   "result":tool_result("ok",stdout="OLD_FULL_SOURCE")})
        p=build_prompt(self.task,TURN,TARGETS,self.redactor,android_enabled=True)
        self.assertIn("CURRENT_FILE_EVIDENCE",p)
        self.assertNotIn("OLD_CODE_SECRET",p)
        self.assertNotIn("OLD_FULL_SOURCE",p)

    def test_combined_browser_android_prompt_under_relay_limit(self):
        self.task["browser_enabled"]=True
        self.task["browser_state"]="\\"*5000
        self.task["android_state"]="\\"*18000
        self.task["task"]="\\"*8000
        self.task["steps"]=[{"action":{"action":"execute","target":"local","command":"\\"*8000},
             "result":tool_result("ok",stdout="\\"*10000,stderr="\\"*10000)} for _ in range(80)]
        self.task["steps"].append({"action":action("android_build"),"result":{"android_evidence":{
             "kind":"build","success":True,"task":"assembleDebug","artifacts":[
                {"artifact_id":"apk-"+"a"*16,"path":"\\"*2000,"sha256":"b"*64,"signed":True} for _ in range(20)]}}})
        result=build_prompt(self.task,TURN,TARGETS,self.redactor,android_enabled=True,browser_enabled=True)
        self.assertLess(len(result),100000)
        context=json.loads(result.split("任务与工具执行数据（JSON）：\n",1)[1])
        self.assertTrue(context["android_enabled"])
        self.assertIn("android_state",context)

    def test_final_report_detects_changed_apk_and_later_write(self):
        android=self.make_android()
        init=android.execute(action("android_init",{"app_name":"x","package":"com.example.agenttest"}),auto_all=True)
        b=android.execute(action("android_build"),auto_all=True)
        a=b["android_evidence"]["artifacts"][0]
        self.task["steps"]=[{"action":action("android_build"),"result":b}]
        self.assertIn("SHA-256 一致",verification_report(self.task,root=android.root))
        Path(a["path"]).write_bytes(b"changed")
        self.task["steps"].append({"action":action("android_write_file",{"path":"x.java","content":"x"}),
            "result":{"android_evidence":{"kind":"source_write"}}})
        report=verification_report(self.task,root=android.root)
        self.assertIn("构建后源码被修改",report)
        self.assertIn("文件缺失或已变化",report)
        android.close()


if __name__=="__main__":
    unittest.main()
