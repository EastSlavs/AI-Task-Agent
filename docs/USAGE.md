# AI Task Agent 使用手册

本手册介绍模型接入、执行流程、本地与 SSH 运维、浏览器工具和 Android 开发工具。所有配置地址、模型、主机账号与项目路径均由用户选择。

## 1. 安装和启动

- 在 Windows 10/11 安装 Python 3.11 或 3.12（含 Tcl/Tk）。
- 双击 `install.bat`。它优先使用 Python 3.11 / 3.12，在项目目录创建 `.venv`，安装 Paramiko 并尝试生成 64 位 Windows GUI 启动器 `AITaskAgent.exe`。
- 使用 `start.bat` 或生成的 `AITaskAgent.exe` 启动。前者会保留命令行错误信息，适合排查启动失败。
- 浏览器依赖需按需运行 `install_browser.bat` 安装到同一个虚拟环境。普通命令、SSH、Android 工具不要求安装 Playwright。
- Android 使用本机已有的 JDK、SDK、Gradle Wrapper 等工具，不修改系统的永久 PATH、JAVA_HOME 或 ANDROID_HOME。
- 可选运行 `build.bat` 生成 PyInstaller 单文件程序。这个程序不同于安装脚本生成的虚拟环境启动器。

Windows 安装网络不通时，在相同 Python 版本、系统和架构的联网电脑下载依赖：

```powershell
py -3.11 -m pip download -r requirements.txt -d wheelhouse
```

然后将项目与 wheelhouse 拷贝到目标电脑，运行 install.bat。不要直接复制原电脑的 .venv，Python 虚拟环境可能绑定原安装路径。需要浏览器功能时，同时下载 requirements-browser.txt 的依赖。

## 2. 模型服务

客户端默认 OpenAI 兼容 API。填写所用服务的实际 Base URL、API Key、模型 ID。以下地址是接口形式示例，需按实际服务配置。

| 服务 | Base URL 示例 |
| --- | --- |
| OpenAI | `https://api.openai.com/v1` |
| DeepSeek | `https://api.deepseek.com` |
| Gemini 的 OpenAI 兼容接口 | `https://generativelanguage.googleapis.com/v1beta/openai/` |
| 本地兼容模型服务 / 自建网关 | `http://127.0.0.1:8000/v1` |

接口和可用模型取决于提供商及账户，不在程序中固定任何模型或真实服务地址。

- “测试连接”调用 /models：单一模型自动选中；多个模型可下拉选择。服务未实现 /models 时可手动填已知模型 ID。该检查不发送生成请求。
- 选择支持非流式文字 Chat Completions 的模型。客户端通过 messages / choices 传输任务和指令文本，不要求原生 function calling；仅有 Responses API、图片或 Embedding 接口的服务不能直接使用这一模式。
- 外部服务需 HTTPS 及对应的 API Key。可信局域网或本机兼容服务允许 HTTP，可留空密钥（以服务要求为准）。
- Base URL 保留供应商原有路径。裸局域网地址在普通兼容模式自动补 /v1；系统或环境代理仅在用户勾选且连接外部 API 时使用，局域网保持直连。
- 如果使用已有的旧版服务，切换“旧版中转 /ask”，填服务地址及其密钥，无需模型 ID。旧接口仅适用于受信任的服务，不建议向公网暴露无加密的 HTTP。
- 对正常 Chat Completions 的服务，不需要额外中转电脑。兼容 API 与网页账户的产品权益、使用限制和计费分别由供应商决定。

密钥保存在本地 `data/settings.json`，为明文配置。仅连接信任的服务，不要把密钥混填到其他服务。模型会接收任务及有关执行结果。

## 3. 执行目标

### 本地执行

选择“本地 PowerShell”，输入任务，例如：

> 查询本机 CPU 占用最高的 5 个进程，给出分析和处理建议，不修改系统。

Windows 使用系统 PowerShell。Linux 本地 Bash 支持主要用于开发测试。

### SSH 远程执行

将 `servers.example.json` 复制到本机的私有配置目录，例如 `data/private/servers.json`（或项目外的目录），填入实际主机地址和账号。也可以用 UTF-8 文本文件导入相同 JSON 结构。

```json
{
  "servers": [
    {
      "id": "linux-demo",
      "name": "Linux diagnostic host",
      "host": "192.0.2.10",
      "port": 22,
      "username": "ops",
      "os": "linux",
      "password": "REPLACE_LOCALLY"
    },
    {
      "id": "key-demo",
      "host": "192.0.2.20",
      "username": "ops",
      "os": "auto",
      "key_file": "./keys/example_ed25519"
    }
  ]
}
```

以上地址属于文档示例地址，不是实际可连接主机。密码与密钥路径均为占位符。

- 每个 id 应唯一，port 默认为 22；os 支持 linux、windows、auto。
- password 用于密码认证；key_file 指向本地私钥，有口令时可填 passphrase。相对路径以配置文件所在目录为准。
- 导入后可按 Ctrl 多选目标；也可由任务描述中的具体 IP、名称或 ID 匹配目标。目标不明确需要手动选择，不自动把所有主机开放给模型。
- 第一次连接新主机会提示核对 SSH 主机密钥指纹；已保存的主机密钥变化时阻止连接。
- Linux 远程任务执行 Bash。Windows 远程任务使用 PowerShell，目标设备应已启用 SSH 服务。

服务器认证由本地客户端处理，不作为计划提示词中的登录凭据传给模型。账号应采用最小权限，避免直接使用管理员或 root 运行未知命令。

## 4. 智能体运行原理

用户描述目标 → 客户端生成任务提示词 → 模型返回一条结构化指令 → 客户端检查本轮标识、动作、授权目标及权限 → 实际执行 → 将输出和状态反馈给模型。

每轮动作包括 connect、execute、finish，以及经用户开启的 browser / android 工具。模型不直接访问客户端文件、终端或 SSH 密钥。

典型内部协议（用户无需手写）：

```text
{"turn_id":"abcdef123456","action":"execute","target":"local","reason":"查看进程"}
BEGIN_COMMAND
Get-Process | Select-Object -First 5
END_COMMAND
```

元数据和命令正文分离，保留实际引号、反斜杠及多行脚本。也支持合法的旧式 JSON command 字段。命令长度限制为本地 32000 字符、远程 8000 字符；超过限制应拆分操作。长本地命令通过临时脚本执行并清理。

结束报告使用：

```text
{"turn_id":"abcdef123456","action":"finish"}
BEGIN_SUMMARY
已完成指定任务。实际输出和验证结果如下……
END_SUMMARY
```

报告作为文字保存，不作为命令执行。旧式合法 JSON summary 仍受支持。对于可明确修复的 Windows 路径转义和报告换行，客户端先校验再处理；修复过的执行命令要求人工复核。若有效 finish 只因报告内容格式不能解析，进入仅报告阶段，最多自动补问一次，不继续下发执行命令。

### 权限和任务设置

| 设置 | 默认值 / 行为 |
| --- | --- |
| 常见只读命令自动执行 | 开启，白名单之外需确认 |
| 允许所有命令自动执行 | 关闭，需用户明确授权且仅对当前连续任务有效 |
| 最大步骤数 | 20 |
| 单条命令超时 | 60 秒 |
| 模型请求超时 | 390 秒 |
| 连续指令校验异常阈值 | 3 次 |
| Android 构建超时 | 1200 秒 |

全自动优先于常见只读自动模式；执行确认弹窗也可显式授权本次后续全自动。暂停、完成或者程序退出会结束这个连续运行授权。全自动不会消除目标校验、首次 SSH 主机密钥确认、需复核的指令及专用工具的额外确认。

暂停在当前操作安全结束后生效。检查点保存在本机，可在异常恢复后继续任务。此前状态不明确的命令不会被无条件重新执行，需先核对。模型接口失败、SSH 未连接或执行状态不明会暂停；不会自动切换接口或盲目重发。用户可以查看任务记录、实际输出及报告。安全边界请参照 [SECURITY.md](../SECURITY.md)。

## 5. 本机浏览器工具（可选）

### 怎么用

- 先运行一次 `install_browser.bat`（只新增 Playwright 依赖）。
- 打开客户端，左侧“浏览器工具”选择自动、Microsoft Edge、Google Chrome 或 Chromium。默认自动优先使用正常安装位置的 Edge，其次 Chrome；无需启动你正在用的日常浏览器，也不用下载新的浏览器。
- 如果目标网站需要登录，点击“专用浏览器登录”。在这个独立窗口内手动打开网站并登录，完成后回到客户端点“完成登录 / 关闭”。这个人工登录过程不会向 AI 请求或回传页面内容。任务启动时使用同一浏览器配置目录；请保持浏览器类型一致。
- 选择本地模式或所需的 SSH 目标，勾选“本次任务允许操作浏览器”，再输入任务并开始。例如：

> 打开 http://127.0.0.1:8766/ ，在“测试内容”中填写 Hello，选择分类乙，提交测试表单，确认出现 FORM_SUBMITTED，再下载测试文件并报告文件实际保存位置。不要操作其他网站。

  上面的 URL 是本地测试页，需先按下节说明启动测试页服务。

- 首次访问每个站点会弹出授权窗口，显示协议、域名和端口。确认站点及允许回传的内容后，AI 就能依据返回的元素编号进行后续操作。任务结束、暂停或重启后专用浏览器关闭，已保存的独立登录资料保留；下次仍需要新的站点授权。
- 任务中的初始页面由 AI 使用 browser_open 打开你指定的 URL。人工登录只保存独立浏览器资料，程序不保证恢复浏览历史或所有网站登录状态；会话 Cookie、登录过期和网站认证策略仍可能要求重新登录。
- “下载目录”按钮可查看下载文件。网页操作在智能体客户端电脑执行，不会自动转到远程 SSH 主机浏览网页。

### 工具列表

| 工具 | 功能 |
|---|---|
| browser_open | 打开指定 HTTP(S) 网页，可新建标签页 |
| browser_read | 读取当前视口、分页读取渲染正文、按关键词查找或只读已观察的区域 |
| browser_click | 按最新观察的元素编号点击链接、按钮等 |
| browser_input | 按元素编号填写文本；不主动按回车或提交 |
| browser_select | 选择原生下拉框的指定文字选项 |
| browser_scroll | 向上/向下滚动，或到顶/到底；支持已观察的滚动区域 |
| browser_tabs | 列出、切换、关闭标签页 |
| browser_download | 经确认点击下载，保存到任务独立目录，不自动打开/执行 |
| browser_back / browser_reload | 返回上一页 / 经确认刷新 |
| browser_wait | 等待 0.2～10 秒后重新观察动态页面 |
| browser_manual | 在专用窗口等待用户手动完成登录、验证、复杂操作 |
| browser_close | 经确认关闭专用窗口 |

每次动作完成后都会重新读取当前页面。普通阅读默认返回不超过 **4200 字符**的网页观察（上限 5000 字符），包括当前 URL（查询参数和片段省略）、页面标题、限量正文和控件编号。正文为渲染文字，不是 HTML 源码；本地只扫描页面相关内容。输入框的实际 value、密码、Cookie、存储、隐藏字段、网络请求和 iframe 内部不会作为网页工具的读取结果发送。

模型可以使用 offset、element_offset、query 和 scope 分页/定位，而不是反复发送完整网页。一次读取的编号只对应那次真实 DOM 元素：换页、重新读取、暂停、重启或元素改变，都可能导致旧编号失效，需要先重新观察。历史任务保存每步操作摘要和**最新一次**网页观察，不重复拼接过去整页内容；界面日志可显示当前运行的观察过程。输入工具的参数在任务检查点及历史记录中只保存长度，网页自身回显的内容及原任务文字仍可能包含用户提供的信息。

### 权限与边界

- 未勾选浏览器工具时，客户端拒绝 browser 指令；模型不能自行开启它。
- 使用逐条审核、常见只读自动、全自动三种执行权限。全自动不改变网页新站点授权，明确提交、可疑修改按钮、下载、关闭标签及刷新仍需确认；普通输入、选择在全自动模式可直接操作。复杂交互及密码、验证码、文件选择等留给用户手动处理。
- 识别跳转后的新站点时，会在读取新页面内容前请求授权。如果未授权，不返回该站点页面正文。这个机制不是网络防火墙：网站跳转、脚本、子资源和 HTTP 请求仍由浏览器正常处理，不能替代隔离网络或真正沙箱。
- 不提供模型自定义 JavaScript、CSS 选择器、任意键盘脚本、Cookie/存储读取或验证码自动处理。内部固定脚本负责 DOM 观察与滚动；实际点击、填充等使用 Playwright 的元素句柄。对于网页原生 JS 对话框，默认取消，人工模式下由用户处理。
- 下载目录为 `data/browser_downloads/任务ID/`；已完成的下载如果超过 100 MiB 不会复制到任务目录。该限制不是网站传输流量上限；同名文件自动编号，禁止覆盖。
- 网页超时、元素失效、浏览器启动异常均返回明确错误。可能已生效的提交或点击不自动重放，任务暂停后需先核对。
- 适合普通 DOM 网站、后台管理页、开发中的本地页面；复杂 iframe、封闭 Shadow DOM、自定义组件、Canvas/图像按钮、浏览器内部页和特殊登录验证并非通用支持。遇到此类页面可暂停、手动完成或后续按需求适配。网站自身的使用限制仍有效。
- 普通页面可能含敏感业务数据；隐藏字段过滤与凭据遮蔽只是减少风险，不保证无泄露。网页观察会发送给选定的 AI 服务。普通系统命令仍具有当前 Windows/SSH 权限，不是命令沙箱；不要在不可信页面与任务中同时开启无条件的系统命令全自动。

### 本机测试

本地自检不需要中转站或 AI。安装 Playwright 后双击 `browser_test.bat`，它在临时独立配置中打开本机测试页，检查真实网页读取、输入、下拉、提交、旧编号防护、下载、滚动、标签与关闭；通过时输出 `ALL REAL BROWSER CHECKS PASSED`。可在 PowerShell 指定浏览器：

```powershell
.\browser_test.bat --engine edge
.\browser_test.bat --engine chrome
```

若要让智能体实际跑一轮网页任务，在客户端电脑的 PowerShell 运行：

```powershell
.\browser_test.bat --serve
```

窗口会提供本地测试网址（默认 http://127.0.0.1:8766/），保持运行，将前面的示例任务粘贴到智能体并勾选浏览器工具。测试完 Ctrl+C 停止测试服务器。该页不联网、不登录真实业务站点。

如果电脑只有 Chromium 或你希望单独安装 Playwright 管理的浏览器，可运行：

```powershell
.\install_browser.bat --chromium
```

然后在客户端选择 Chromium。正常安装位置的 Edge/Chrome 不需要执行这个附加下载步骤。离线安装可在相同 Python 版本和系统架构的 Windows 电脑下载依赖：

```powershell
py -3.11 -m pip download -r requirements-browser.txt -d wheelhouse
```

将 wheelhouse 复制到现有项目根目录，再运行 install_browser.bat。若需要同时新装基础依赖，再包含 requirements.txt 的 wheel 文件。

## 6. Android 开发工具（可选）

### 6.1 怎么直接让智能体开发 App

1. 启动客户端，左侧滚动到“Android 开发”，勾选“本次任务启用 Android 开发”。一般选择本地执行；Android 专用工具始终运行在客户端所在电脑，即使同任务还连接了 SSH。
2. 选择项目目录。例如创建一个空目录 `C:/Projects/ExampleApp`，也可以直接输入尚未存在的完整目录。已有项目则选择含 settings.gradle（或 settings.gradle.kts）的根目录。
3. 点击“环境检查”。基本环境已找到时无需额外安装 Python 依赖。否则按下一节补齐 JDK / SDK，或在“环境配置”里填入已有工具所在位置。
4. 建议将最大步骤数设为 60～100；Android 构建超时独立配置，默认 1200 秒。按需开启全自动选项，第一次 Gradle 构建仍需确认。
5. 在任务描述输入自然语言需求，点击开始。例如：

> 在我选定的项目目录开发一个安卓待办清单应用，中文界面，支持添加、完成、删除待办，本地保存数据。实际创建/修改源代码，编写核心逻辑单元测试，执行测试和 Lint，修复编译问题，最终构建可以安装的调试 APK。报告实际源码目录、APK 文件路径、签名和测试结果。先不要安装到手机。

不需要手写协议或 Gradle 命令。模型负责根据真实执行结果生成后续操作；程序负责实际项目文件与构建。普通新项目自带 Java 原生模板，模型需要继续实现你要求的功能，而不是只停留在模板。

新项目的 APK 通常位于项目下 `app/build/outputs/apk/debug/app-debug.apk`。已有项目、多模块和变体可能有不同文件名；程序实际扫描当前构建变体并给出完整路径。使用“APK 目录”可打开输出文件夹，“构建日志”可查看实际 Gradle 日志。最终报告额外附上客户端从工具结果得出的构建、签名、SHA-256、单元测试、Lint 和设备核验结果，不把模型自述当作真实证据。

### 6.2 开发环境准备（仅首次或缺项时）

Android 工具使用 Python 标准库，不增加 pip 依赖，不修改系统的永久 PATH、JAVA_HOME 或 ANDROID_HOME。

新建模板固定使用 Java 17 语言级别、AGP 8.9.1、Gradle Wrapper 8.11.1、compileSdk/targetSdk 35，最低 API 可设 21～35（默认 23）。这是模板所采用的固定版本组合，不会自动追踪最新 Android 版本。优先使用 JDK 17 或 21。已有项目使用原来的 Gradle Wrapper、AGP 和应用结构，不自动把它升级或降级。

客户端自动查找常见的 Android Studio SDK/JBR、JAVA_HOME、ANDROID_HOME/ANDROID_SDK_ROOT、系统已安装工具，以及项目 local.properties 中的 SDK 配置。可以手工选择以下四个路径：

- SDK 根目录，例如 `C:/Users/你的账号/AppData/Local/Android/Sdk`；
- JDK 根目录或 Android Studio 的 jbr 目录（需要 java 和 javac）；
- 备用 Gradle 发行目录（可留空，新项目自带完整 Wrapper；显式配置时实际版本必须与项目 Wrapper 匹配）；
- Gradle 缓存目录（可留空，默认使用客户端 data/android_gradle_home；可指定你已有的 .gradle 缓存以减少重复下载）。

双击 `android_setup.bat` 可以检查环境。若没有 JDK 或 Android SDK，先安装 Android Studio / JDK，再通过 SDK Manager 安装以下组件：

- Android SDK Platform 35（Android 15）；
- Android SDK Build-Tools 35.0.0；
- Android SDK Platform-Tools（需要手机联调时使用 ADB）；
- Android SDK Command-line Tools（如果希望用命令行补齐 SDK）。

已安装 sdkmanager 的情况下，`android_setup.bat --install-sdk` 会使用本机 SDK Manager 补齐组件，许可证由用户自己阅读确认，不会自动接受。如果没有 SDK Manager 或 JDK，该脚本会提示先安装/配置，不会声称已经准备好完整环境。

官方参考：[Android Studio](https://developer.android.com/studio)、[SDK Manager](https://developer.android.com/tools/sdkmanager)、[AGP 8.9 兼容性](https://developer.android.com/build/releases/agp-8-9-0-release-notes)、[Gradle 官方校验值](https://gradle.org/release-checksums/)。

#### 网络慢或希望离线构建

新项目自带官方生成的 Gradle Wrapper JAR、Windows/Linux 启动脚本、官方 ZIP SHA-256，以及相关许可证。正常首次构建可能下载 Gradle、AGP 和项目依赖。

如网络慢，可以在网络正常的电脑下载官方 `gradle-8.11.1-bin.zip`，再拷到客户端电脑执行：

```powershell
.\android_setup.bat --gradle-zip ".\gradle-8.11.1-bin.zip"
```

或者本机主动下载：

```powershell
.\android_setup.bat --download-gradle
```

脚本严格核对官方 SHA-256 后安装到客户端 data/android_toolchains/，不装全局 Gradle，不覆盖已有目录。备用 Gradle 还支持手动选择已经安装的发行版。单独有 Gradle ZIP 并不意味着能离线构建：SDK 平台、AGP、Maven/JUnit 等依赖也要已安装或缓存在所选 Gradle 用户目录。

在“环境配置”勾选离线构建后，使用匹配的已安装 Gradle（或已安装的 Wrapper 缓存）执行 --offline；如果找不到匹配版本则明确暂停，不偷偷尝试下载 Wrapper。离线选项不是网络沙箱，项目构建脚本本身仍具有其运行权限。

### 6.3 修改已有 Android 项目

选择已有项目根目录后，直接输入你的修改要求。程序会列出实际文件、读取源码、生成修改内容，再构建和测试。初始化只允许空目录，不会覆盖已有项目。原有 Java/Kotlin/Gradle 文本文件均可按需编辑；Compose、NDK、特殊插件、地图 SDK 等需要项目自身的相应工具及依赖，并非所有第三方框架都已经预装。

原文文件协议支持多行代码，不需要 JSON 转义 Java、Kotlin 或 Windows 路径：

```text
{"turn_id":"abcdef123456","action":"android","target":"android","tool":"android_write_file","args":{"path":"app/src/main/java/com/example/MyLogic.java"}}
BEGIN_FILE
package com.example;
public final class MyLogic {
    public static int add(int a, int b) { return a + b; }
}
END_FILE
```

新文件不存在时才能直接创建；覆盖必须提供刚读取的原文件完整 SHA-256。检查后如果文件在确认过程中被其他人修改，会拒绝覆盖。专用文件工具拒绝绝对路径、越级路径、符号链接、Windows 连接点、签名密钥文件、敏感配置及二进制文件直接修改。二进制素材由用户导入，或在明确授权的普通命令模式中另行处理。

### 6.4 安装到手机

如果只需要获得 APK，不用连接手机。如想让智能体安装并检查启动：

1. 手机开启开发者选项与 USB 调试，连接电脑，在手机上确认这台电脑的调试授权。
2. 任务描述写明：构建调试 APK 后，列出已连接设备，选择我指定的设备，安装并启动本应用，检查应用进程日志。
3. 客户端使用 adb devices -l 列出真实设备及授权状态。安装前重新核对 APK 文件哈希、签名、包名与设备序列号，并弹出明确确认。
4. 安装采用 adb install -r，校验实际返回 Success，再检查设备上的包路径。不会自动卸载旧 App、清空数据、强制降级、绕过签名或自动授予全部权限；不确定安装结果时暂停。
5. 启动及读取日志仅限本次成功安装且确认过的应用。启动还需确认；日志按应用 PID 读取限量内容。签名不一致、离线/未授权设备、拆分 APK、无可识别启动 Activity 等情况需要人工处理。

默认构建标准 debug APK。Release APK 可通过项目允许的 assembleRelease 任务构建，但正式发布签名、密钥管理和应用商店上传由用户负责。没有正确签名的 APK 不会被当作可自动安装文件。

### 6.5 专用工具列表及执行记录

| 工具 | 实际功能 |
|---|---|
| android_env | 检测 JDK、SDK 平台、Build Tools、Gradle、ADB、项目 Wrapper |
| android_init | 空目录初始化原生 Java Android 项目和完整官方 Wrapper |
| android_list_files / android_read_file | 限量列出、分页读取项目源文件并返回哈希 |
| android_write_file | 创建或按原文件哈希修改 UTF-8 文本源码 |
| android_build | 运行明确的 assemble 变体任务，实际检查输出 APK、签名、包名、SHA-256 |
| android_test / android_lint | 执行指定单元测试 / Lint Gradle 任务，报告实际退出码和测试 XML 结果 |
| android_artifacts | 检查已有 APK，不将旧文件冒充本轮构建结果 |
| android_devices | 列出 ADB 设备状态 |
| android_install / android_launch | 经人工确认，安装/启动已验证的当前应用 |
| android_logcat | 限量读取已安装应用的 PID 日志 |

构建失败不会使用先前 APK 冒充成功。即便 Gradle 退出码为 0，没有找到目标 APK、或调试 APK 未通过签名/包名检查，同样不会报告可安装交付成功。单元测试无有效结果时明确未验证，不能用 NO-SOURCE 冒充测试通过。最终报告会再次核对 APK 文件是否仍存在、哈希是否一致；构建后的源码修改会给出重新构建提示。

任务日志位于 `data/tasks/`，Gradle 日志位于 `data/android_logs/任务ID/`（每次最多保存 6 MiB）。最新工具观察最多 18000 字符，源码分页读取默认 12000、最大 16000，写入单个文本文件最多 48000 字符；旧步骤主要保存摘要和实际证据，不反复传完整源代码。原文写入参数不完整地保存在待执行记录中，所以程序重启不会自动重放旧 Android 写入/安装指令。恢复任务仍要核对实际文件、APK 和设备状态。

Android 工具默认关闭，用户启用并选择项目后才开放给 AI。全自动模式下普通源码写入可不逐条弹窗，但首次 Gradle 构建、手机安装及启动仍有确认。构建脚本和本地/SSH 命令不是系统沙箱，必须是可信任务。源码、测试及日志会发送给所选 AI；凭据遮蔽只覆盖已识别的值，不保证能识别所有业务秘密。

### 6.6 实机自检

在没有连接任何模型服务的情况下，也可直接双击 `android_test.bat`。该脚本创建独立临时 Android 项目，使用实际 JDK/SDK/Gradle 执行编译、签名检查和真实单元测试，成功输出 ALL REAL ANDROID BUILD CHECKS PASSED。

进一步检查错误和恢复，或保留测试项目及其 APK：

```powershell
.\android_test.bat --verify-recovery
.\android_test.bat --verify-recovery --keep "C:\Projects\AgentSmokeTest"
```

--keep 必须是空项目目录。可以通过 --sdk、--jdk、--gradle、--gradle-home、--offline 指定或复用本机已有环境；默认读取客户端保存的环境设置。自检不对手机执行安装或其他操作。

## 7. 数据与安全

- `data/settings.json`：客户端参数及 API 密钥（本地明文保存，勿分享）。
- `data/tasks/`：任务检查点、命令结果及最终报告。
- `data/known_hosts`：已核验并记录的 SSH 主机密钥。
- `data/browser_profiles/`：按 Edge、Chrome、Chromium 分开的专用浏览器登录资料，勿复制给其他人或上传公开仓库。
- `data/browser_downloads/`：每任务下载目录。
- `data/android_logs/`：实际 Gradle 构建、测试和 Lint 日志。
- `data/android_gradle_home/`：默认 Android Gradle 缓存；若你指定其他目录，则复用该目录。
- `data/android_toolchains/`：可选、经官方校验的本地 Gradle 发行包。实际 Android 项目与 APK 位于用户选择的项目目录。
- 服务器认证信息由用户导入的本地文件提供，不直接作为连接凭据放入模型提示词。已知密码、密钥路径、私钥文本和 Bearer 令牌会被尽量遮蔽。
- 但任务内容、服务器标识以及诊断输出会交由所选模型服务处理，自动遮蔽并不能保证识别所有业务敏感信息。不要让模型读取机密资料、完整环境变量或凭据文件。
- 只在自己管理且授权的机器上运行；首次使用建议开启逐条审核。普通 HTTP 只适合可信隔离局域网，不要把此接口暴露到公网。不要提交真实配置、data 或私钥到公开仓库。

