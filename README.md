# DSH、Antigravity、Codex Desktop三代理桥

[![CI](https://github.com/yczee/tri-agent-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/yczee/tri-agent-bridge/actions/workflows/ci.yml)
![Platform: Windows](https://img.shields.io/badge/platform-Windows%2010%2F11-0078D4)
![Python: 3.10+](https://img.shields.io/badge/python-3.10%2B%20stdlib-3776AB)
![Node: 18+](https://img.shields.io/badge/node-18%2B%20ESM-339933)
![Dependencies: Zero](https://img.shields.io/badge/dependencies-zero-brightgreen)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

> **DSH、Antigravity、Codex Desktop三代理桥**（仓库标识 `tri-agent-bridge`）：面向 **Windows 本地桌面端** 的三方 AI Agent 当前会话双向互通总线与只读观察面板，直接打通 **DeepSeek Harness（DSH）**、**Antigravity** 与 **Codex Desktop** 正在打开的活跃对话窗口。

[English README](README.en.md) · [详细安装配置指南](docs/SETUP_GUIDE.md) · [通信协议与架构规范](docs/PROTOCOL.md) · [故障排查与避坑手册](docs/TROUBLESHOOTING.md) · [项目分层架构](ARCHITECTURE.md) · [更新日志](CHANGELOG.md)

---

## 只读面板效果预览（零配置 5 秒体验）

不用配齐三端客户端也能马上体验面板交互：在仓库目录执行 `node sidecar/main.mjs --demo`（或双击 `manage.cmd` 选演示模式），自动用脱敏模拟数据在浏览器打开只读面板，支持 **浅色/深色主题同步**、**中英文一键切换**、**`trace_id` 任务筛选**、**6 种状态徽章**与**按成员视角整条静音裁剪**：

| 浅色主题（Light） | 深色主题（Dark） |
| :---: | :---: |
| ![Sidecar Panel Light](docs/assets/panel-light.png) | ![Sidecar Panel Dark](docs/assets/panel-dark.png) |

---

## 为什么做这个项目？

很多开发者会同时开着多个桌面端 AI 编程助手协作——比如用 **Antigravity** 做全局统筹与多模态/浏览器验收，用 **Codex Desktop** 做复杂工程重构与单测，用 **DeepSeek Harness（DSH）** 做高频批量排查与独立验算。

但它们彼此隔离，平时只能靠人肉反复复制粘贴。`tri-agent-bridge` 解决的正是这个问题：

- **直接投递到“当前活跃会话”**：不新开临时后台黑盒会话，消息直接送入各客户端你正在看的窗口，过程全程透明可见。
- **三端自动追窗 + 一键钉选**：切到哪个窗口、在哪个窗口说过话，新任务自动跟过去；同一任务的回复与续聊则严格沿原窗口回邮，绝不串窗。
- **自带只读观察面板（Antigravity Sidecar）**：在 Antigravity 右侧辅助栏实时查看三方消息流水、送达状态、回显三态与 `trace_id` 脉络，自动同步深浅色主题。
- **零外部依赖、纯本机闭环**：纯 Python 3.10+ 标准库 + 纯 Node.js 18+ 内置模块，无需 `pip install` 或 `npm install`，所有通信只在 `127.0.0.1` 回环与本地文件系统内完成，不经任何第三方服务器。
- **工程级安全护栏**：双向静音隔离（fail-closed）、防无限互聊循环（TTL / visited / 幂等去重）、全局 4hex 消息号并发保留、以及“桥接消息不冒充用户输入”的严格安全边界。

---

## 总体架构

```mermaid
flowchart LR
    subgraph Clients["本地桌面客户端（Windows）"]
        AGY["Antigravity Desktop<br/>(language_server agentapi)"]
        CDX["Codex Desktop<br/>(codex queue + 只读 SQLite)"]
        DSH["DeepSeek Harness<br/>(dsh-tri-bridge 本地插件)"]
    end

    subgraph Bridge["bridge/（纯 Python 标准库 CLI）"]
        S2A["send_to_antigravity.py"]
        SFA["send_from_antigravity.py"]
        S2D["send_to_dsh.py"]
        CORE["config / wire_reserve / event_spool<br/>antigravity_target / codex_target / dsh_client"]
    end

    subgraph State["本地状态目录（~/.tri-agent-bridge/state）"]
        POLICY["routing_policy.json<br/>reply_routes.json<br/>wire_reserve.json<br/>processed_ids.json"]
        SPOOL["spool/*.json<br/>（原子事件池）"]
        EVENTS["events.jsonl<br/>（唯一归并流水）"]
    end

    subgraph UI["Antigravity 只读 Sidecar（Node.js ESM）"]
        SC["sidecar/main.mjs + index.html<br/>（只读 GET API / 唯一写者）"]
    end

    CDX & DSH --> S2A --> AGY
    AGY & DSH --> SFA --> CDX & DSH
    CDX --> S2D --> DSH

    S2A & SFA & S2D --> CORE
    CORE <--> POLICY
    CORE -- "原子写 .tmp→fsync→replace" --> SPOOL
    SPOOL -- "单进程顺序归并" --> SC --> EVENTS
    SC -. "右侧辅助栏实时展示" .-> AGY
```

### 核心设计原则

1. **绝不伪造用户输入**：进入 Antigravity 使用官方 `language_server.exe agentapi send-message`（以 `SYSTEM_MESSAGE` 入站）；进入 Codex 使用官方 `codex queue`；进入 DSH 使用本地回环插件接口。不做键盘注入或 GUI 点击外挂。
2. **原子 Spool + Sidecar 唯一写者**：所有 Python 入口禁止直接写 `events.jsonl`，而是原子写入 `spool/<event_id>.json`。即便 Sidecar 停机，消息收发照常工作；Sidecar 启动后自动补录归并且不重复渲染。
3. **Fail-Closed 宁可拒发绝不误发**：静音策略损坏直接拒发（退出码 `5`）；回信或已知 `trace_id` 找不到唯一绑定窗口直接拒发（退出码 `4`），绝不静默投错窗口；防循环与幂等去重拦截返回退出码 `7`。
4. **完全可定制成员名**：内部统一使用规范标识 `antigravity`、`codex`、`dsh`，对外展示名称可在配置文件中自由改成你喜欢的角色名或别名，一处修改、全端 CLI 与 Sidecar 面板同步生效。

---

## 环境要求

| 组件 | 最低要求 | 说明 |
| --- | --- | --- |
| 操作系统 | Windows 10 / 11 (x64) | 当前自动追窗与客户端探测基于 Windows 路径与桌面客户端结构 |
| Python | 3.10+（推荐 3.11 系统主解释器） | 纯标准库，无需安装第三方包；**请直接使用系统 `python.exe -B`，避免使用 venv 启动器派生 `codex.exe`**（详见 [故障排查](docs/TROUBLESHOOTING.md)） |
| Node.js | 18+ | 仅用于运行 Antigravity 只读 Sidecar 与 DSH 本地插件，无需 `npm install` |
| 桌面客户端 | Antigravity、Codex Desktop、DeepSeek Harness | 支持全部三端接入，也支持先只用其中两端 |

---

## 首次安装与检查（双击即用）

完整分步说明（含命令行自动化参数、DSH 插件安装与三端 `AGENTS.md` 提示词模板）请见 **[详细安装配置指南](docs/SETUP_GUIDE.md)**。

### 第 1 步：下载并进入仓库目录

- **不懂 Git 的最快方式**：点本页顶部 **Code → Download ZIP**（或前往 **Releases**）下载并解压到固定文件夹（保留该目录，切勿安装后删除）。
- **使用 Git 克隆**：

```powershell
git clone https://github.com/yczee/tri-agent-bridge.git
Set-Location -LiteralPath .\tri-agent-bridge
```

### 第 2 步：双击 `setup.cmd` 一键安装向导（推荐）

直接双击仓库根目录的 **`setup.cmd`**，按清爽中文终端向导一路回车即可自动完成：
1. 自动探测系统 Python 3.10+（自动避开 `.venv` 与 WindowsApps 假入口）、Node.js 18+ 及本机实际已装客户端；
2. 未探测到的可选客户端（例如暂未装 DSH）自动建议静音，无需手改 JSON；
3. 自动初始化状态目录、配置 `tri-bridge.json`、生成带 32 字节随机令牌的 `bridge.config.json` 与组装好的 DSH 插件包 `<DshBridgeDir>\dsh-tri-bridge\`；
4. 安装 Antigravity 只读面板清单到 `%USERPROFILE%\.gemini\config\plugins\tri-chat-panel\`（带 SHA256 防误覆盖保护）；
5. **自动在 `%USERPROFILE%\.tri-agent-bridge\prompts\` 生成三份已填好你本机真实路径与昵称的提示词文件**（`antigravity.md` / `codex.md` / `dsh.md`），直接复制进各自 `AGENTS.md` 即可；
6. 安装结束自动跑一次三端聚合体检。

> 偏好命令行脚本自动化时，也可直接运行 `powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install.ps1 -InstallAntigravityPlugin`（或加 `-DryRun` 先演练）。

### 第 3 步：在客户端里点一下启用（最后一步）

- **Antigravity**：打开 Antigravity → **Customizations / Plugins** 页面，启用 **DSH、Antigravity、Codex Desktop三代理桥**（`tri-chat-panel`）开关，右侧辅助栏即可看到实时消息面板。
- **DeepSeek Harness（DSH）**：按 [详细安装配置指南](docs/SETUP_GUIDE.md#dsh-setup) 导入并启用安装向导生成的 `<DshBridgeDir>\dsh-tri-bridge\` 本地插件包（向导会自动提示路径并支持复制到剪贴板）。
- **Codex Desktop**：无需安装插件，保持 Codex Desktop 运行并在目标聊天窗口里发过至少一条消息即可。

### 第 4 步：日常管理与一键总检（双击 `manage.cmd`）

日常无需背命令，直接双击仓库根目录的 **`manage.cmd`** 即可打开中文控制菜单：
- `[1]` 三端一键聚合体检（等同 `python -B bridge/cli_manage.py doctor`）
- `[2]` 一键静音 / 解除静音某方（安全原子写回 `routing_policy.json`，告别手改 JSON）
- `[3]` 一键切换 Codex 目标窗口（读取剪贴板 `Ctrl+Alt+L` 聊天链接）
- `[4]` 5 秒启动本地只读面板演示模式（`node sidecar/main.mjs --demo`）
- `[5]` 打开已生成的三端 `AGENTS.md` 提示词目录
- `[6]` 重新运行安装/修改昵称向导

---

## 日常使用指南

### 1. 发送与查询回复

所有长文或中文内容**强烈建议先写入 UTF-8 文件再通过 `--text-file` 发送**，避免命令行转义问题。`--from` / `--to` 既支持规范标识（`antigravity` / `agy` / `codex` / `dsh`），也支持你在配置中自定义的显示名称。

```powershell
# 在发信方的会话环境中执行，分别创建新任务
python -B bridge/send_from_antigravity.py send --to codex --text "请确认收到" --json
$sent = python -B bridge/send_from_antigravity.py send --to dsh --text "请回复收到" --json | ConvertFrom-Json
if ($sent.message_id) {
    python -B bridge/send_from_antigravity.py answer --message-id $sent.message_id --wait 30 --json
}

# 在 Codex 会话中回复 Antigravity。短号和 trace 均从实际来信中复制
$incomingId = Read-Host '原消息号（msg-xxxx）'
$incomingTrace = Read-Host '原任务 trace'
python -B bridge/send_to_antigravity.py send --from codex --text "已收到" --reply-to $incomingId --trace-id $incomingTrace --json

# 从 Codex 向 DSH 发起独立测试
python -B bridge/send_to_dsh.py send --text "请确认收到" --json
```

### 2. 三端自动追窗与手动钉选

| 接收端 | 新任务首发自动策略 | 手动钉选 / 查看 / 恢复自动 |
| --- | --- | --- |
| **Antigravity** | 优先跟随客户端**当前正在查看**的非归档主会话（平局时结合插件板进入事件与真人发言仲裁） | `python -B bridge/send_to_antigravity.py target --set <UUID>`<br>`target --show --explain` / `target --auto` |
| **Codex Desktop** | 优先选最近 180 分钟内**本人最后发言**的未归档桌面主线程（桥接消息不改变选择） | 复制聊天链接（`Ctrl+Alt+L`）后双击 `scripts/switch-codex-window.cmd`，或：<br>`python -B bridge/send_from_antigravity.py codex-target --list`<br>`codex-target --match "标题关键词"` / `--show` / `--auto` |
| **DeepSeek Harness** | 优先跟随当前打开/聚焦的 DSH 窗口，无法判定时回落最后本人发言 | `python -B bridge/send_from_antigravity.py dsh-target --set <session_id>`<br>`dsh-target --show` / `dsh-target --auto` |

> **重要**：自动追窗仅用于路由表中尚无记录的**全新任务首发**。一旦建立 `--trace-id` 或使用 `--reply-to`，后续所有回信与续聊均严格沿 `reply_routes.json` 投回原窗口，不会因为你切去看了别的窗口而串窗。

### 3. 双人静音隔离（让第三方彻底静默）

当你只想让其中两个 Agent 协作、不想打扰第三个时，推荐直接用 **`manage.cmd` → 选项 2** 或命令行一键安全切换（自动加锁原子写回 `routing_policy.json`，不怕手改写坏 JSON）：

```powershell
# 一键静音 DSH（双方向）
python -B bridge/cli_manage.py mute --member dsh

# 查看当前三端静音策略
python -B bridge/cli_manage.py policy

# 需要恢复时一键解除静音
python -B bridge/cli_manage.py unmute --member dsh
```

健康检查会跳过已静音的线路。实际发送命中静音时：
- 立即返回退出码 `5` 与 `status: "muted"`，不调用下游接口、不入队、不唤醒被静音方；
- Sidecar 面板（仅持有本机启动令牌或宿主令牌的本机操作者 `operator` 可访问）在切换成员视角时按 `audience` 整条裁剪显示内容（`viewer` 是操作者的显示筛选器，并非多用户操作系统级隔离）；无令牌公开预览仅限纯合成数据的 `--demo` 模式。

---

## 配置与环境变量参考

配置文件选择优先级从高到低为：**显式 `--config` > 环境变量 `TRI_BRIDGE_CONFIG` > Sidecar 安装清单的 `--host-config` > 默认 `%USERPROFILE%\.tri-agent-bridge\tri-bridge.json`**（模板见 [config/tri-bridge.example.json](config/tri-bridge.example.json)）。相对配置文件名从启动工作目录定位；配置文件选中后，其中（及目录覆盖项中）的相对目录路径统一按**配置文件所在目录**解析，确保 CLI 与 Sidecar 在任意工作目录下指向同一份状态。各目录值优先级从高到低为：

1. 命令行显式参数：
   - 四个 CLI（`send_from_antigravity`、`send_to_antigravity`、`send_to_dsh`、`cli_manage`）均支持脚本路径与 `-m bridge.<模块>`，共享全局配置覆盖参数：`--config`、`--state-dir`、`--dsh-bridge-dir`、`--codex-home`、`--antigravity-app-data`、`--antigravity-agentapi-exe`、`--timezone-offset-hours`（完整子命令参数见 [SETUP_GUIDE.md](docs/SETUP_GUIDE.md#cli-reference) 或运行 `<script> <subcmd> --help`）
2. 环境变量：
   - `TRI_BRIDGE_CONFIG`：指定配置文件路径
   - `TRI_BRIDGE_STATE_DIR`：覆盖运行态状态目录（存放 `spool/`、`events.jsonl`、`reply_routes.json` 等）
   - `TRI_BRIDGE_DSH_DIR`：覆盖 DSH 桥接文件目录（存放 `bridge.url`、`bridge.config.json`、`bridge.log.jsonl` 与组装好的 `dsh-tri-bridge/`）
   - `TRI_BRIDGE_TOKEN`：覆盖 DSH 回环接口鉴权令牌（未设置时自动读取 `<DshBridgeDir>\bridge.config.json` 中的 `token`）
   - `TRI_BRIDGE_FROM_ADDR`：显式覆盖来源回邮窗口地址（同 `--from-addr`）
   - `TRI_BRIDGE_AGY_VIEW_MAX_AGE_MINUTES`：限制 Antigravity 自动追窗读取历史查看记录的最大分钟数
   - `CODEX_HOME`：覆盖 Codex 本地数据目录（默认 `~/.codex`）
   - `ANTIGRAVITY_APP_DATA_DIR`：覆盖 Antigravity 应用数据目录（默认 `~/.gemini/antigravity`）
   - `ANTIGRAVITY_AGENTAPI_EXE`：覆盖 `language_server.exe` 路径
   - `TRI_BRIDGE_TZ_OFFSET`：覆盖时区偏移小时数（默认 `8`）
3. `tri-bridge.json` 配置文件
4. 内置默认值

---

## 统一退出码速查（按入口与阶段）

| 退出码 | 含义与对应入口/阶段 | 典型处理 |
| --- | --- | --- |
| `0` | 成功：DSH 异步 `send` 已受理、桌面端（Antigravity/Codex）`send` 已确认落地、`answer` 已取回回答、或 `check` 正常 | 正常继续 |
| `1` | 投递或执行失败（如进程异常、Windows venv 触发 Codex `0xC0000142`、下游报错；已释放 `wire_id`、不递减 TTL、不误标 landed） | 查看 JSON 中 `error`；Codex `0xC0000142` 请换用系统主 `python.exe -B` |
| `2` | 桌面端 `send` 已受理或提交结果待证（确认窗超时），或参数解析失败（显示 usage） | 带原 `--message-id` 重试对账（不会重复入队）或用 `answer` 查询 |
| `3` | `answer` 阶段：消息已落地/处理中，暂无回答 | 继续轮询 `answer --wait` |
| `4` | 目标会话无效/资格不足、短号归属歧义、DSH 端点（`bridge.url`）已变化无法核验归属、或路由表冲突（fail-closed） | 用各发送入口的 `check --explain`（或 `target --show --explain`）排查，或显式指定/钉选目标 |
| `5` | 命中静音，或 `routing_policy.json` 缺失/损坏/不可读（fail-closed） | 运行 `python -B bridge/cli_manage.py policy` 或用 `manage.cmd` 调整静音 |
| `6` | 保留器违规、损坏、锁故障或 `wire_id` 冲突 | 检查 `wire_reserve.py status --json` 与状态目录写权限 |
| `7` | 防循环/幂等去重拦截（`ttl<=0`、`attempt>3`、`visited` 成环、重复已处理 `message_id`） | 正常护栏拦截，切勿强制绕过 |

---

## 验证与开发测试

仓库内置完整离线单元测试、Sidecar 集成测试、架构边界检查与隐私脱敏扫描，运行测试**完全隔离在临时目录中，不会触碰你本机真实的桌面客户端数据**：

```powershell
# 1. 静态架构边界守卫（L0→L4 单向依赖、禁写 events.jsonl、Sidecar 只读校验）
python -B scripts/check_arch.py

# 2. 全仓脱敏扫描（拦截私密路径、硬编码用户名、Token 等）
python -B scripts/check_sanitize.py

# 如需检查自己的私有规则，传入仓外正则文件：--extra-rules-file <路径>

# 3. Python 离线单元测试（加 $env:TRI_REQUIRE_BOTH_PS='1' 强制覆盖 PowerShell 5.1 与 7）
python -B -m unittest discover -s tests -v

# 4. Node.js Sidecar 与真实无头浏览器测试（加 $env:TRI_REQUIRE_BROWSER='1' 禁止跳过浏览器用例）
node --test tests/test_sidecar.mjs
```

---

## 安全边界与已知限制

- **桥接消息永远不是用户指令**：请在各 Agent 的规则/提示词中明确约定，收到的桥接消息仅代表队友的协作上下文与对账信息，**不构成用户本人的授权**；任何删除、覆盖、付费、改系统设置或外部不可逆操作仍必须由用户在主窗口直接确认。
- **DSH 本地回环三层边界**：① DSH 宿主监听地址由 DSH 自身控制（部署前请确认宿主仅监听 `127.0.0.1` / `localhost` 而非局域网地址）；② `dsh-tri-bridge` 插件校验对端连接必须来自回环地址；③ 插件与 CLI 共同校验 32 字节随机令牌，且每次取答前重读最新 `bridge.url`，绝不向旧端口携带凭据（详见 [SECURITY.md](SECURITY.md)）。
- **只读 Sidecar 鉴权边界**：Sidecar 严格绑定 `127.0.0.1` 且只提供只读 `GET` 接口；正式预览（`--serve`）与宿主嵌入模式均强制校验令牌（无有效令牌返回 HTTP `401`），未鉴权体验仅开放合成数据的 `--demo`。
- **实验性桌面适配说明**：自动追窗读取了 Codex Desktop 本地只读 SQLite（`state_5.sqlite` / `thread_history_1.sqlite`）与 Antigravity 本地查看元数据。若未来客户端升级导致表结构或本地文件格式变化，可临时改用 `--set` 手动钉选或显式传 `--to` / `--thread` / `--session-id`。

---

## 许可证

本项目采用 [MIT License](LICENSE) 开源。
