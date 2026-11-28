# 故障排查与避坑手册（Troubleshooting）

遇到问题优先双击根目录 **`manage.cmd` → `[1]` 三端一键体检**，或在终端执行：

```powershell
python -B bridge/cli_manage.py doctor --json
```

再对照报错的 `exit_code`、`status`、`reason` 与 `--explain` 诊断信息查下表定位。

---

## 1. 统一退出码排障速查

| 退出码 | 状态/原因 | 常见根因 | 解决方法 |
| --- | --- | --- | --- |
| `1` | `failed` | 下游进程未启动、端口不可达、`agentapi` / `codex.exe` / DSH HTTP 报错 | 确认目标客户端正在运行，执行对应 `check` 命令查看具体 `error` 字段 |
| `2` | `accepted`（未确认落地），或参数错误（显示 usage） | 目标会话正忙于长耗时推理，超过确认等待窗 | 用 `answer --msg-id <4hex> --wait 60` 继续查询，勿盲目重发 |
| `3` | `landed`（暂无回复） | 消息已送入目标窗口，对方尚未生成回答 | 稍后再次调用 `answer --wait` 轮询 |
| `4` | `unresolved` / 路由失败 | 自动追窗无合适候选、两窗平局、`--reply-to` 找不到记录、钉选会话已归档 | 在原命令后加 `--explain` 看决策链；必要时手动钉选（`target --set` / `codex-target --set` / `dsh-target --set`）或在目标窗口发一条消息 |
| `5` | `muted` 或 `policy_unreadable` | 成员被静音，或 `routing_policy.json` 缺失、不可读、格式错误 | 缺少策略时先运行 `scripts/install.ps1`。核对已配置的状态目录及 `inbound`、`outbound` 静音值 |
| `6` | `wire_reserve_not_integrated` / 冲突 | 保留器被禁用、锁文件无写权限、或手动指定了正被占用的 `wire_id` | 运行 `python -B bridge/wire_reserve.py status --json` 检查活跃占位与目录写权限 |
| `7` | `rejected`（防环/去重） | `ttl<=0`、`attempt>3`、`sender==receiver`、`visited` 成环、重复 `message_id` | 属于防死循环保护；如确需开启新会话轮次请生成新消息而非复用旧 `message_id` |

---

## 2. Windows 高频避坑指南

### 坑 1：调用 `codex.exe` 时报错退出码 `3221225794`（`0xC0000142`）

- **现象**：运行 `send_from_antigravity.py send --to codex` 时子进程直接崩溃，退出码为 `3221225794`（`STATUS_DLL_INIT_FAILED`）。
- **根因**：你使用了 Python 虚拟环境（`.venv\Scripts\python.exe`）。Windows 下的 `venvlauncher.exe` 包装器在派生 Microsoft Store / WindowsApps 封装的 `codex.exe` 时会触发 DLL 初始化失败。
- **解法**：**统一使用系统主 Python 解释器加 `-B` 参数**，例如：
  ```powershell
  & (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python311\python.exe') -B bridge/send_from_antigravity.py check
  ```

### 坑 2：用 PowerShell 5.1 修改配置文件后触发 `policy_unreadable` 或 JSON 解析异常

- **现象**：用 Windows 自带 PowerShell 5.1 的 `Set-Content -Encoding UTF8` 或 `>` 重定向改写配置/消息文件后出现乱码或异常。
- **根因**：PowerShell 5.1 的 `-Encoding UTF8` 会强制写入 UTF-8 BOM（`EF BB BF`），部分工具或旧脚本不兼容 BOM。
- **解法**：虽然本项目的 Python/Node 代码读取端已兼容 `utf-8-sig`，但写入配置和消息文件时仍建议使用编辑器直接保存 UTF-8 无 BOM，或用 PowerShell `.NET` API / Python 写入：
  ```powershell
  [System.IO.File]::WriteAllText("task.md", "正文内容", [System.Text.UTF8Encoding]::new($false))
  ```

### 坑 3：PowerShell 报错“无法加载文件 `install.ps1`，因为在此系统上禁止运行脚本”

- **原因**：当前 PowerShell 执行策略限制了本地脚本。
- **解法**：不要随意降低全局执行策略，仅在本次命令的子进程中显式放行即可：
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install.ps1 -DryRun
  ```

### 坑 4：受限目录（Low Mandatory Level）下的锁文件或写入失败

- **现象**：把 `state_dir` 放到受特殊完整性标签约束的目录时，报 `PermissionError` 无法创建 `.lock` 或 `.tmp`。
- **解法**：
  - 本项目已禁用容易在 Windows 死循环的 `tempfile.NamedTemporaryFile`，改为 `os.open(O_CREAT|O_EXCL)` 快速失败；
  - 将 `state_dir` 改到正常的当前用户目录（如默认的 `%USERPROFILE%\.tri-agent-bridge\state` 或无特殊 ACL 限制的数据盘目录）。

---

## 3. 各客户端专项排障

### Antigravity

1. **右侧栏看不到“三方会话面板”**
   - 检查 `%USERPROFILE%\.gemini\config\plugins\tri-chat-panel\plugin.json` 与 `sidecars\board\sidecar.json` 是否存在；
   - 核对 `sidecar.json` 里的 `args` 中的 `sidecar\main.mjs` 和 `--config` 后的配置路径是否仍存在，且 `node --version` 可在 PATH 中直接执行；
   - 在 Antigravity 的 Customizations 页面开关一次 `tri-chat-panel`，并查看平台日志 `%USERPROFILE%\.gemini\antigravity\sidecar_data\tri-chat-panel\board\logs\sidecar.log`。
2. **自动追窗报 `ambiguous_view_tie`（退出码 `4`）**
   - 快速切换两个窗口时可能产生相同时间戳的查看记录。在目标窗口停留 2 秒刷新查看时间，或启用 `tri-chat-panel` 插件板后重试；也可直接用 `python -B bridge/send_to_antigravity.py target --set <UUID>` 临时钉选。

### Codex Desktop

1. **自动追窗报超龄或找不到活跃线程（退出码 `4`）**
   - 默认自动模式只选 **180 分钟内由你本人亲自发过消息** 的未归档桌面主线程（队友发去的桥接消息不算本人发言）。
   - 解法：在目标 Codex 窗口发一句话，或在目标窗口按 `Ctrl+Alt+L` 复制链接后运行 `scripts\switch-codex-window.cmd` 手动钉选（钉选不受 180 分钟限制，隔夜仍有效）。
2. **找不到 `codex.exe`**
   - 运行 `python -B bridge/send_from_antigravity.py check` 查看探测路径；如安装在自定义目录，在 `check` 或 `send` 加 `--codex "完整的 exe 路径"`，并检查该版本是否支持 `queue`。

### DeepSeek Harness（DSH）

1. **报错找不到 `bridge.url` 或连接拒绝**
   - 确认已导入并启用安装脚本组装出的 `<DshBridgeDir>\dsh-tri-bridge\` 本地插件包；
   - 确认 `tri-bridge.json` 里的 `dsh_bridge_dir` 与 `<DshBridgeDir>\dsh-tri-bridge\cordis.patch.yml` 中的 `configFile` / `urlFile` 所在目录一致；
   - 若出现 HTTP 401/403 鉴权失败，确认 CLI 环境变量 `TRI_BRIDGE_TOKEN`（如设置）与 `<DshBridgeDir>\bridge.config.json` 中的 `token` 一致；
   - DSH 重启后端口会变化，若新任务连不上旧端口，请检查 `bridge.url` 是否已刷新为新端口。
2. **自动追窗报 `dsh_auto_target_unresolved`**
   - 切到你想接收消息的 DSH 窗口点一下（触发 `client.js` 上报焦点心跳），或用 `python -B bridge/send_from_antigravity.py dsh-target --set <完整sessionId>` 手动钉选。
   - 注意：`dsh-tri-bridge` 通过 `ctx.agents.get(sessionId).followup` 投递，仅投递给活跃 Agent 会话。

---

## 4. Sidecar 离线与灾难恢复

- **Sidecar 关了还能发消息吗？** 可以。所有脚本只原子写 `spool/*.json`，不依赖 Sidecar 在线。
- **Sidecar 重开后消息会丢或重复吗？** 不会。`sidecar/main.mjs` 启动后会按 `(time, event_id)` 顺序补录 `spool/*.json` 到 `events.jsonl` 并按 `event_id` 去重，归并完自动移到 `spool_done/`。
- **Windows 上提示锁被占用怎么办？** 正常退出或持锁进程终止时系统会关闭锁句柄。先等待当前收发结束，再检查报错路径的写权限并重试。保留表的 600 秒未落地超时与锁等待是两个独立机制。
- **从其他工作目录运行出现找不到脚本或 `No module named bridge`？** 可用脚本绝对路径。使用 `-m` 时按[仓外运行示例](SETUP_GUIDE.md#cli-reference)设置当前终端的 `PYTHONPATH`。
- **改过配置后面板仍显示旧名字或 DSH 路由仍是旧值？** 检查 `TRI_BRIDGE_CONFIG`、`TRI_BRIDGE_STATE_DIR` 和 `TRI_BRIDGE_DSH_DIR` 是否覆盖了预期文件。重新运行安装脚本并重载面板或 DSH 插件。面板使用安装时记录的仓库位置，移动仓库后也需更新。
