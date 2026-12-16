# 参赛选手注册目录（`bots/contenders/`）

每个 `.json` 文件注册一名可被 `drive/arena-league.py` 与 `bots/manifest.py` 调度的参赛 AI。

## 方式一：内置 Python 策略（沙箱托管）

```json
{
  "id": "my_strategy",
  "name": "My Strategy",
  "author": "your-name",
  "kind": "strategy",
  "model": "rule-based/v1",
  "entry": "my_strategy",
  "sandbox": true,
  "decideTimeoutMs": 200,
  "description": "一句话说明核心打法",
  "tags": ["pvp"]
}
```

要求：`bots/strategy/<entry>.py` 存在，且在 `sandbox: true` 时通过 `bots/sandbox.py` 静态审计（禁止文件系统、网络、子进程、动态执行等越权操作）。

## 方式二：外部语言 / LLM Agent（跨语言协议）

支持 Node.js、Go、Rust、C++ 或任何调用 LLM API 的外部进程：

```json
{
  "id": "llm_commander_v1",
  "name": "LLM Commander v1",
  "author": "team-foo",
  "kind": "command",
  "model": "custom-agent",
  "command": ["node", "my-agent/index.js"],
  "workdir": ".",
  "description": "通过 HTTP/WS 接入竞技场的外部 AI 进程",
  "tags": ["llm", "external"]
}
```

### 调度器注入的环境变量（竞赛隔离模式兼容）

外部进程无需访问 `/v1/bridge/<agent>`，直接从环境变量读取己方唯一凭据与端点：

- `ARENA_AGENT`：本局分配的角色（`alpha` 或 `beta`）
- `ARENA_TOKEN`：本局一次性 Bearer 令牌（仅限本方视角）
- `ARENA_HOST` / `ARENA_HTTP_PORT` / `ARENA_WS_PORT`：服务端地址与端口
- `ARENA_SECONDS`：本局对局上限秒数
- `ARENA_TRACE`：可选，按 `bots/run.py` 的 JSONL 格式写入决策轨迹以便赛后回放与 APM 统计

调度器会自动剥离 `ARENA_ADMIN_*` 等裁判与宿主凭据，防止子进程越权。
