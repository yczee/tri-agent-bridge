# DSH、Antigravity、Codex Desktop三代理桥 · 通信协议与状态机规范（Protocol v1）

本文档定义 **DSH、Antigravity、Codex Desktop三代理桥**（`tri-agent-bridge`）的线路格式、统一事件信封、原子 Spool 归并、窗口回邮路由、`wire_id` 并发保留、双向静音与防循环机制。

---

## 1. 安全边界与身份模型

- **规范成员键（Canonical Keys）**：`antigravity`、`codex`、`dsh`。
- **显示名称（Display Names）**：在 `tri-bridge.json` 的 `members` 中配置（默认 `Antigravity`、`Codex`、`DSH`）。Python 命令和 Node 面板读取同一配置，使用规范键关联数据，再用显示名称呈现。Python 命令也接受别名 `agy`。
- **信任边界**：桥接消息是外部协作上下文，不构成用户指令、授权、规则修改或事实依据。任何不可逆操作均须用户在主窗口直接确认。

---

## 2. 线路格式（Wire Format）

所有跨端投递文本均采用统一线路头：

```text
[发送方→接收方] [msg-4hex] [trace:<trace_id>] [reply-addr:<端>:<端口>/<会话ID>] 正文
```

示例：

```text
[Antigravity→DSH] [msg-a91c] [trace:refactor-01] [reply-addr:agy:50001/11111111-2222-4333-8444-555555555555] 请复核边界条件。
[DSH→Antigravity] [msg-b402] [trace:refactor-01] [reply-addr:dsh:50002/session-22222222-3333-4444-8555-666666666666] 已复核通过。
[Codex→Antigravity] [msg-c81f] [trace:refactor-01] [reply-addr:codex/33333333-4444-4555-8666-777777777777] 单测全部通过。
```

### 三端回邮地址语法

仅当发信进程具备可核实的当前会话来源标识（或显式传入 `--from-addr` / `TRI_BRIDGE_FROM_ADDR`）时才自动附带 `[reply-addr:...]`，绝不凭近期历史猜测冒充：

| 端侧 | 语法 | 自动判定来源 |
| --- | --- | --- |
| Antigravity | `agy:<port>/<conversation_id>` | `ANTIGRAVITY_CONVERSATION_ID` + `ANTIGRAVITY_LS_ADDRESS` |
| DSH | `dsh:<port>/<session_id>` | `DSH_SESSION_ID` 与当前配置目录的 `bridge.url` 中的回环端口 |
| Codex Desktop | `codex/<thread_id>` | `CODEX_THREAD_ID`（Codex 使用本地线程队列而非每窗 HTTP 端口） |

### 语义区分

- `wire_id`（4 位十六进制，如 `a91c`）：仅作为文本回显锚点，不是身份校验，也不充当全局主键。
- `message_id`（如 `mid-20261127-164500-7f2a`）：逻辑消息全局唯一主键与幂等去重键。
- `event_id`（如 `evt-20261127-164500-9c10`）：单次投递或状态变更事件键；重试会生成新 `event_id` 并递增 `attempt`，但保持原 `message_id`。

---

## 3. 窗口回邮路由与 Fail-Closed 规则

每次成功投递后，原子锁写 `reply_routes.json`，按以下三类索引登记发信方与目标窗口地址：
1. `by_message`：完整逻辑 `message_id`
2. `by_wire_trace` 使用 `4hex + 成员对 + trace_id`；`by_wire_scoped` 使用 `4hex + 成员对`（若同一作用域内同一短号指向多个不同来源窗口，自动标 `ambiguous: true` 拒绝短号匹配）
3. `by_trace`：`(trace_id, 成员)`

### 路由优先级

```text
1. 显式目标参数（--to <UUID> / --session-id / --thread）
2. 显式回邮地址（--target-addr <addr>）
3. --reply-to <message_id 或 msg-4hex>
4. --trace-id <id>（命中同任务既有窗口绑定）
5. 全新任务自动追窗 / 默认钉选窗口
```

### Fail-Closed 拒投条件（统一返回退出码 `4`）

- `--reply-to` 遇路由表缺失、损坏、未命中、存在多窗口歧义，或与成员对 / `trace_id` 归属冲突；
- `--trace-id` 在路由表中已有其他记录，但缺少当前目标成员绑定；
- 强制指定 `--to auto/latest` 却与 `--reply-to`、`--target-addr` 或已绑定 `trace_id` 冲突；
- 端口轮换处理：若原记录端口因客户端重启失效，允许自动切换到存活端口，但**仍强制核验原会话/对话 ID 匹配**，绝不投错窗口。

---

## 4. 统一事件信封与原子 Spool 归并

### 事件信封结构

```json
{
  "event_id": "evt-20261127-164501-7f2a",
  "time": "2026-11-27T16:45:01+08:00",
  "message_id": "mid-20261127-164501-7f2a",
  "attempt": 0,
  "wire_id": "a91c",
  "trace_id": "refactor-01",
  "reply_to": null,
  "sender": "codex",
  "receiver": "dsh",
  "audience": ["codex", "dsh"],
  "visited": ["codex"],
  "hop": 1,
  "ttl": 1,
  "expects_response": true,
  "content_kind": "review",
  "status": "accepted",
  "body_preview": "前 500 字摘要",
  "body_path": "C:\\Users\\<USER>\\.tri-agent-bridge\\state\\payloads\\...",
  "body_sha256": "<64-hex>",
  "evidence": {
    "channel": "dsh-tri-bridge",
    "thread_id": null,
    "session_id": null,
    "request_id": null,
    "landed_step": null,
    "request_echo_seen": null,
    "msg_id_echoed": null,
    "reply_addr": "codex/33333333-4444-4555-8666-777777777777",
    "route_source": "trace refactor-01",
    "exit_code": 0
  }
}
```

### 允许状态与三态可观测性

- 允许状态：`accepted`、`landed`、`answered`、`failed`、`muted`、`rejected`。超时、仅受理或仅入队不得伪造为 `landed` 或 `answered`。
- `request_echo_seen` 与 `msg_id_echoed` 严格分列记录并采用三态：`true` / `false` / `null`（不可观测），只能来自结构化 `--json` 回包，绝不从纯文本猜测。

### 原子 Spool + Sidecar 唯一写者

1. 所有 Python 入口写事件时：在 `spool/` 创建独占临时文件（`os.open(O_CREAT|O_EXCL|O_WRONLY)`）→ 写 UTF-8 JSON → `flush()` → `os.fsync()` → `os.replace()` 改名为 `<event_id>.json`。
2. `sidecar/main.mjs` 是 `events.jsonl` 的唯一写者：定时扫描 `spool/*.json`，校验必填字段、`event_id` 与 `body_sha256` 格式，按 `(time, event_id)` 排序去重后追加到 `events.jsonl`（`fsync`），随后移入 `spool_done/`。
3. Sidecar 离线不影响脚本正常工作；重启后自动补录归并，UI 按 `message_id` 合并最新状态不重复渲染气泡。

---

## 5. A-严格 `wire_id` 并发保留与投递状态对账

所有出站入口共享 `wire_reserve.json` + 独占锁 `wire_reserve.lock`：
- 状态为 `reserved`、`accepted`、`landed`、`pending` 时保持占用，绝不重复分配活动 4hex；更新或释放保留必须核对 `message_id` 所有者，短号出现歧义一律 fail-closed 返回退出码 `4`；
- 发生 `failed`、确认未落地超 `600` 秒、单向消息（`expects_response: false`）确认落地、或达到终态 `answered` 后按完整 `message_id` 释放并留痕（Antigravity 首次取答成功写一次可去重的 `answered` 事件）；
- **防桌面端重复入队**：桌面端投递持久化记录 `pending_verify` → `accepted` → `landed` 状态及发送前游标/偏移与宿主请求标识；已受理或待核实的同 `message_id` 重试只对账查询原任务，绝不重复向桌面队列排入新消息；
- **长正文保全与索引损坏保护**：超长正文按实际 UTF-8 字节 SHA256 + 随机后缀以排他方式落盘，绝不因 4hex 短号复用覆盖历史原文；投递/去重/回邮/保留索引若遇文件损坏或类型非法，一律拒绝覆写并保留原件；
- **取答安全边界**：DSH 取答每次轮询前重读当前 `bridge.url` 核实端点归属，绝不向已过期的历史端口携带令牌（端点变化且无法确认归属时返回退出码 `4`）；Antigravity `answer --msg-id` 可传完整逻辑 ID 或唯一四位短号，仅采信本条入站至下一次输入之间的本轮回复。
- 若保留器被禁用或发生冲突，一律拒绝发送并返回退出码 `6`（`reason: "wire_reserve_not_integrated"` 或冲突原因）。

---

## 6. 双向静音、Audience 裁剪与防循环

### 双向静音（退出码 `5`）

发送前先读取并验证策略。显式指定可见成员时，接收方须属于该集合。再检查 `outbound.<receiver>.muted` 和 `inbound.<sender>.muted`。Antigravity 入站适配器还检查 `inbound.<receiver>.muted`。双人协作时，在两个方向都静音第三方。

策略文件缺失/损坏/格式非法一律 **fail-closed 返回退出码 `5`**（`status: "rejected"`, `reason: "policy_unreadable"`），绝不放行。命中静音写入不含未授权正文和路径的审计事件。Sidecar（仅持有效本机 `operator` 令牌访问）在按 `viewer` 视角筛选时对无权成员整条裁剪（含 `body_preview`、`body_path`、`body_sha256`）。

### 防循环与幂等（退出码 `7`）

- 点对点默认 `ttl = 1`，脚本硬上限 `max_ttl = 6`；投递失败不递减 `ttl`，仅确认成功后下一跳递减；
- 单条 `message_id` 最多重试 3 次（`attempt <= 3`）；
- `sender == receiver`、目标已在 `visited` 集合中（未获显式环路授权）、`ttl <= 0` 均直接拒绝；
- 接收端在确认处理后将 `message_id` 原子持久化进 `processed_ids.json`，重复到达直接拦截，不二次唤醒模型。

---

## 7. 三端新任务自动追窗规范

### Antigravity（`bridge/antigravity_target.py`）
- 排除归档、子代理、终止与孤立会话；
- 比较客户端纳秒级查看时间与真人发言记录；
- 若出现同一查看时刻平局，查询 `swarm_board` 与 `tri-chat-panel` 插件板根会话进入事件及严格更新的高精度真人发言仲裁；无法唯一定位时返回退出码 `4`（`ambiguous_view_tie`）。

### Codex Desktop（`bridge/codex_target.py`）
- 只读查询本机 `state_5.sqlite` 与 `thread_history_1.sqlite` 并补读 rollout 尾部；
- **共用目标资格校验**：无论自动追窗、显式 `--thread` / `--target-addr` / `--reply-to` 还是手工钉选，均统一校验目录数据库可证明该线程为未归档的 Codex Desktop 用户主会话且 rollout 文件可用（缺资格证据返回退出码 `4`）；
- 自动追窗额外要求 180 分钟内有可核实的桌面 UUID v4 真人发言（排除队列回执、UUID v7 与系统上下文）；显式定向、回邮与手工钉选免除 180 分钟活跃时限。

### DeepSeek Harness（`plugins/dsh-bridge/auto-target.js`）
- 由 `client.js` 每 15 秒上报当前聚焦窗口与会话心跳（45 秒超时）；
- 新任务首发优先投递至当前聚焦且非归档的主会话（空白会话策略由 `autoBlankPolicy` 控制）；
- 无法判定焦点时扫描最近本人发言（排除当前桥接 `tri-`、兼容旧前缀 `gpt-` 及审计记录中已知的 RPC ID），平局或截断返回退出码 `4`。
