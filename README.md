# AI Task Agent

面向自动化运维、软件开发与测试的桌面 AI 智能体。通过自然语言描述目标，结合大模型的规划能力和本机执行工具，将问题分析、命令执行、结果反馈与任务报告串联成完整闭环。

**版本：1.7.1 · Python / Tkinter · Windows 桌面端**

## 界面预览

### 模型接入与任务执行

![模型接入、本地命令与远程 SSH 执行](docs/images/overview.webp)

### 浏览器、Android 开发与执行权限

![浏览器工具、Android 开发及执行权限设置](docs/images/tools-settings.webp)

## 核心功能

| 模块 | 能力 |
| --- | --- |
| 模型接入 | OpenAI 兼容 Chat Completions API，可接入云端、本地及第三方兼容模型服务；保留可选的旧版中转接口 |
| 自动化运维 | 本地 PowerShell、远程 SSH，按目标执行 Windows PowerShell / Linux Bash 命令 |
| Agent 执行循环 | 自动生成任务提示、校验指令、执行工具、回传实际结果、继续分析并生成报告 |
| 权限控制 | 默认常见只读命令白名单自动执行；其他命令人工确认；可选择逐条审核或本次任务全自动 |
| 任务管理 | 步骤限制、执行超时、异常暂停、任务检查点、历史任务恢复与日志 |
| 浏览器工具（可选） | Playwright 独立浏览器会话，支持读取、点击、填写、选择、滚动、下载及标签页管理 |
| Android 开发（可选） | 项目初始化、源码读写、Gradle 构建、测试、Lint、APK 校验与 ADB 联调 |

工具由客户端负责执行，不要求模型服务具有 SSH、终端或原生 function calling 能力。模型接入层与执行层相互独立。

## 系统架构

```text
                          用户任务
                             |
                             v
                    Windows 桌面客户端
                             |
                             v
          +------------ Agent Runner ------------+
          |                                      |
          |   提示词构造 <------> 模型服务适配层   |---- OpenAI 兼容 API
          |      ^               (HTTP / JSON)   |---- 可选旧版 /ask
          |      |                               |
          |   执行结果      回合与指令校验         |
          |      ^               |               |
          |      |               v               |
          |      +-------  权限审核与工具调度      |
          +----------------------+---------------+
                                 |
                 +---------------+---------------+
                 |               |               |
             本地 / SSH      本机浏览器       Android 工具
           PowerShell/Bash    Playwright      Gradle / ADB

             任务检查点、执行日志和分析报告保存在本地
```

典型运维流程：接收故障描述 → 选择授权目标 → 模型生成诊断命令 → 校验并审核 → 执行 → 利用真实输出继续排查 → 给出结论与建议。

## 快速开始

运行环境：Windows 10 / 11，建议 Python 3.11 或 3.12（包含 Tcl/Tk）；SSH 使用 Paramiko。

1. 将完整项目解压或克隆到可写目录。
2. 双击 `install.bat`，创建项目独立 `.venv` 并安装基础依赖。不安装全局 Python 包。
3. 双击 `start.bat` 或安装脚本生成的 `AITaskAgent.exe`。生成的 EXE 是 Windows 启动器，不能脱离项目目录和虚拟环境单独移动。
4. 在“模型服务”填入实际 Base URL、对应 API 密钥及模型 ID，点击“测试连接”。

### 配置模型

| 配置项 | 说明 |
| --- | --- |
| 接口类型 | 默认 OpenAI 兼容 API |
| Base URL | 默认为空，填所选模型服务提供的地址 |
| API 密钥 | 默认留空；使用所选服务的密钥 |
| 模型 ID | 通过模型列表选择或手动输入 |
| HTTP 超时 | 默认 390 秒 |
| 系统代理 | 默认关闭，按所选外部服务需要手动启用 |

支持实现文字 Chat Completions 的 OpenAI 兼容服务。例如供应商官方 API、自建兼容网关、运行在本机的模型服务。外部 OpenAI 兼容服务必须使用 HTTPS；可信局域网的兼容服务可使用 HTTP。测试连接只检查连接及模型列表，不代表所有模型都能遵循智能体指令协议。

不需要独立的网页中转电脑即可连接兼容 API。已有合法的旧版中转服务也可以通过“旧版中转 /ask”选择使用。

### 示例任务

**本地模式**

> 排查本机 CPU 占用最高的 5 个进程，分析原因并给出处理建议，不修改系统。

**远程 SSH 模式**

将 `servers.example.json` 复制到本地私有配置路径，替换成自己的授权主机地址及认证信息，在客户端导入并选择目标。

> 检查指定 Linux 服务器的 CPU、内存、磁盘与 Nginx 服务状态；先只读诊断，最后给出证据与处理建议。

**开发模式**

> 在指定项目目录创建一个带独立 Python 虚拟环境的工具程序，完成代码、功能测试和启动说明，只修改该项目目录。

浏览器、Android 工具需要另外启用。安装要求、完整操作步骤及任务示例见 [使用手册](docs/USAGE.md)。

## 安全与执行权限

- 默认仅符合常见只读命令规则的指令自动执行。规则检查命令名、部分参数、路径与管道，不依赖模型自行判断权限。
- 白名单以外的普通命令默认弹窗确认。关闭只读自动选项可逐条审核；全自动属于显式授权的本次任务设置，暂停后恢复需要重新确认。
- 校验本轮指令标识和目标范围；SSH 主机密钥首次核对、变更检测、恢复时不确定动作复核等保护独立保留。
- 浏览器及 Android 工具默认关闭，需用户选择任务范围后启用。专用工具有额外的操作确认和范围检查。
- 所有普通命令使用实际运行账号的权限，**这不是操作系统级只读隔离或命令沙箱**。不建议直接对生产环境开启全自动。
- 实际模型输入和部分执行结果会发送给用户选定的服务。API Key、服务器登录配置、浏览器登录资料与任务日志应妥善管理，不可提交真实数据。

完整边界见 [SECURITY.md](SECURITY.md)。

## 项目结构

```text
AI-Task-Agent/
├── main.py                       # 程序入口与单实例保护
├── ops_agent/
│   ├── app.py                    # Tkinter 界面、配置与审批交互
│   ├── core.py                   # Agent 执行循环、任务状态
│   ├── relay.py                  # 模型 API 适配
│   ├── protocol.py               # 结构化指令与回合校验
│   ├── execution.py              # 命令执行、只读规则
│   ├── inventory.py              # SSH 目标清单与凭据遮蔽
│   ├── tasks.py                  # 检查点与任务记录
│   ├── browser*.py               # 浏览器工具与指令校验
│   ├── android*.py               # Android 专用工具与环境检测
│   └── android_template/         # Android Gradle Wrapper 资源
├── tools/                        # 启动器、环境配置与实机自检
├── tests/                        # 自动化回归测试
├── docs/USAGE.md                 # 完整使用手册
├── servers.example.json          # 仅示意，不是真实服务器配置
├── requirements.txt
├── requirements-browser.txt
├── install.bat                   # 创建虚拟环境和安装基础依赖
├── install_browser.bat           # 可选浏览器依赖
├── start.bat
├── build.bat                     # 可选 Windows 单文件打包
└── SECURITY.md
```

## 测试与构建

Windows 下运行自动化回归测试：

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests -v
```

本机浏览器、Android 环境自检分别使用 `browser_test.bat`、`android_test.bat`。可选运行 `build.bat`，使用 PyInstaller 生成 `dist/AITaskAgent.exe`。

当前源码版本的回归结果和未覆盖的真实环境见 [TEST-RESULTS.txt](TEST-RESULTS.txt)。

实际开发和运维能力依赖所选模型的指令遵循能力、用户授权、本机依赖和目标系统权限。

第三方软件及资源的许可说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
