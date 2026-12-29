# AGENTS.md

本文件用于指导 AI 编码助手（Agent）在本仓库中高效、正确地工作。开始改动前请通读全文，每次有新的代码实现后都要检查并同步变更本文档，保证始终反应当前工程的真实现状。

## 1. 项目简介

`cockpit_agent` 是一个**智能座舱车载助手**原型，使用 OpenAI 兼容接口的大模型，通过"工具集动态加载"机制为车内多音区、多用户提供车辆控制、信息查询、娱乐导航等对话服务。

核心设计目标：

- **固定 System Prompt**：最大化服务端 Prefix KV Cache 命中率，降低首字延迟。
- **工具集按需加载**：全量工具集过大，模型按用户意图调用 `load_toolsets` 激活子集，最多同时激活 3 个，LRU 淘汰。
- **技能（Skill）按需注入**：技能是独立于工具集的能力层（指令+参考文档+附带资源），模型或用户显式调用 `load_skills` 加载，SKILL.md 内容随工具结果消息返回，无数量限制、无 LRU。
- **多音区多用户**：front_left / front_right / rear_left / rear_right 共享同一辆车状态与对话上下文，按音区做权限隔离。
- **安全校验**：行车安全限制（如高速下车窗开度）、主驾专属权限（门锁、放电、泊车等）在网关层强制拦截。
- **多供应商 + 思考深度（effort）**：运行期可切换供应商与 effort（none/low/high/max），各供应商映射为各自的 payload 字段。

## 2. 技术栈

- 语言：Python 3.12（无框架，纯标准库 + `requests`；A2A 服务器模式依赖 `grpcio`）
- 依赖：见 `requirements.txt`：`requests>=2.31.0`、`grpcio>=1.60.0`、`grpcio-tools>=1.60.0`（仅重新生成 pb2 时需要）、`protobuf>=5.0.0`
- 运行环境：macOS / Linux（CLI 使用 `termios`+`tty`，Windows 回退 `msvcrt`）
- 虚拟环境：项目根 `venv/`（已 gitignore），VSCode 默认环境管理器为 venv

## 3. 目录结构

```
cockpit_agent/
├── a2a/                   # A2A 协议 gRPC 生成代码（由 a2a/a2a.proto 经 grpcio-tools 生成，已 vendor）
│   ├── a2a.proto          # A2A 协议 proto（官方 spec，已剥离 google.api HTTP 注解）
│   ├── a2a_pb2.py         # protobuf 消息类（勿手改，重新生成）
│   └── a2a_pb2_grpc.py    # A2AService stub/servicer（勿手改，重新生成）
├── a2a_agent.py           # A2A 适配层：TaskStore（context_id→CockpitAgent LRU 管理）+ 消息转换工具
├── a2a_server.py          # A2A gRPC 服务器：A2AServiceServicer 实现 + serve() 启动
├── a2a_client.py          # A2A gRPC 交互式客户端：流式多轮对话 + INPUT_REQUIRED 自动续接
├── main.py                # 入口：argparse 解析 --effort/--provider/--interactive/--web/--a2a，跑演示多轮对话
├── web_console.py         # Web 控制台：HTTP 服务器 + SSE 流式对话 API + 会话管理
├── web/index.html         # Web 控制台前端单页（原生 HTML/JS/CSS，无框架）
├── cockpit_agent.py       # CockpitAgent：核心对话编排（chat / chat_stream / _trim_history / reload_skills）
├── llm_client.py          # MockLLMClient（离线跑通）+ OpenAICompatibleLLM（真实接口/流式）
├── llm_config.py          # 供应商注册表 + effort→payload 映射（⚠️ 已 gitignore，含真实密钥）
├── config.py              # System Prompt 模板、系统工具定义、音区/车辆状态常量
├── toolset_manager.py     # ToolsetManager：加载/LRU淘汰/动态组装工具列表/生成 toolset listing
├── tool_gateway.py        # ToolGateway：白名单→权限→安全→执行，集中拦截
├── skill_manager.py       # SkillManager：技能发现/解析SKILL.md/生成load_skills工具/生成skill listing
├── mcp_auth.py            # MCP OAuth：元数据发现/DCR/PKCE交互授权/token静默刷新与持久化（仅HTTP传输）
├── mcp_manager.py         # MCPManager：外部MCP服务器接入（stdio/HTTP双传输），工具集 mcp:<server> 注入
├── zone_context.py        # 多音区用户消息标签的打包/解析（[zone=xx,user=yy]）
├── cli_repl.py            # CockpitRePL：交互式 REPL + Esc 打断监听 + 耗时统计
├── prefs.py               # provider/effort 偏好持久化：~/.cockpit_agent/prefs.json 读写与启动优先级解析
├── toolsets.json          # 全量工具集定义（12 个工具集，工具 ID 与 enum 的唯一真相源）
├── toolsets.md            # 工具集人类可读文档（由 toolsets.json 派生，仅供参考）
├── test_*.py              # 单元测试（unittest）
├── requirements.txt
├── web/                   # Web 控制台静态资源（index.html）
├── .gitignore             # 忽略 venv/ __pycache__/ llm_config.py
└── .vscode/settings.json

# 技能目录与MCP配置（用户级，不在仓库内）
~/.cockpit_agent/
├── skills/                # 技能发现目录，每个子目录含 SKILL.md 即一个技能
│   └── <skill-name>/SKILL.md
├── mcp_config.json        # MCP服务器配置（servers数组：stdio含command/args/env，http含url/可选client_id/secret/scopes）
└── mcp_tokens/            # MCP OAuth token 持久化（chmod 600，不入库）
```

## 4. 架构与数据流

```
用户输入
  │  zone_context.tag_user_message  →  [zone=front_left,user=guest] 有点闷
  ▼
CockpitAgent.chat / chat_stream
  │  ┌─ messages 历史（System Prompt 在前，全程不变）
  │  ├─ ToolsetManager.get_current_tools()  →  load_toolsets/list_active_toolsets/request_user_input + 已激活业务工具
  │  ├─ SkillManager.get_system_tool()  →  load_skills 工具（enum 为已发现技能名）
  │  └─ LLMClient.chat / chat_stream (effort, tools)
  ▼
模型返回 tool_calls？
  ├─ load_skills → SkillManager.load_skills（技能内容嵌入工具结果消息的 content 字段）
  ├─ load_toolsets → ToolsetManager.load_toolsets（LRU 淘汰，更新可用工具；mcp:<server> 经 MCPManager 懒连接）
  ├─ request_user_input → 不执行操作，置 agent.needs_input 并终止本轮返回澄清问题（A2A 层任务转 INPUT_REQUIRED）
  ├─ list_active_toolsets / 业务工具 → ToolGateway.execute
  │        └─ check_whitelist → check_permission(音区) → check_security(车速等) → 执行 → 回填 tool 结果
  └─ 无 tool_calls → 最终回复，结束
```

- 技能发现路径：`~/.cockpit_agent/skills/`（用户级），每个含 `SKILL.md` 的子目录为一个技能。
- 技能与工具集完全独立：技能加载无数量限制，无 LRU 淘汰，内容随工具结果消息返回。
- 单轮用户输入最多 `max_turns=8` 轮工具调用，防死循环。
- 流式模式支持 Esc 打断（`agent.interrupt()` 置标志，循环中 `_check_interrupt()` 抛 `InterruptedError`）。
- `chat`/`chat_stream`：追加用户消息后自动 `_trim_history`，仅保留 System Prompt + 最近 20 轮用户对话（在 user 消息边界截断），不产生孤儿 tool/assistant 消息。

**Web 控制台模式**（`python3 main.py --web`）：

```
浏览器（web/index.html）
  │  GET /api/state → 页面初始化（音区/供应商/effort/工具集/技能）
  │  POST /api/chat → SSE 流式事件 reasoning/content/tool_call/tool_result/done
  │  POST /api/stop → agent.interrupt() 打断 → 流式返回 interrupted 事件
  │  POST /api/config → 切换 zone/provider/effort（provider/effort 持久化偏好）
  │  POST /api/clear → 丢弃会话 agent，重建 System Prompt
  │  POST /api/reload → 重新发现技能并刷新 System Prompt
  ▼
WebConsoleHandler (web_console.py)
  └─ WebSessionStore → session_id（X-Session-Id 头）→ CockpitAgent（上限 50，LRU 淘汰）
       └─ 复用主对话编排链路（chat_stream 回调 → SSE 事件）
```

- 纯标准库实现（`http.server.ThreadingHTTPServer`），无新依赖；SSE 单向推送适配 `chat_stream` 回调，不使用 WebSocket。
- 每个浏览器会话（`X-Session-Id` 头）独立 `CockpitAgent`，LLM 客户端经 `llm_factory` 工厂逐会话创建，provider 运行期切换互不影响其它会话。
- busy 并发守卫：同一 session 同时仅处理一个 chat，并发请求返回 409；`/api/stop` 不占用守卫，仍可打断 busy 会话。
- 音区从请求体 `zone` 字段提取（校验 `AUDIO_ZONES`），回退到会话音区，缺省 `front_left`。

**A2A gRPC 服务器模式**（`python3 main.py --a2a`）：

```
外部 Agent (gRPC client)
  │  GetExtendedAgentCard  →  AgentCard（工具集+技能派生 skills，streaming=True）
  │  SendMessage           →  解析 task_id/context_id（新建或续接）→ busy 守卫 → 同步 chat
  │  SendStreamingMessage  →  busy 守卫 → 新任务发 Task / 续接发 WORKING status_update → 终态 status_update（回复随 status.message）
  │  GetTask               →  查询 Task 状态与历史（history_length 可限制条数）
  │  CancelTask            →  标记 CANCELED + agent.interrupt() 打断
  ▼
A2AServiceServicer (a2a_server.py)
  └─ TaskStore (a2a_agent.py)  →  context_id → CockpitAgent（上限 50，LRU 淘汰）
       └─ 复用主对话编排链路（工具集/技能/网关同 REPL 模式）
```

- 音区从 `Message.metadata["zone"]` 提取，缺省 `front_left`。
- `task_id`/`context_id` 解析（遵循 proto 语义）：无 `task_id` 则新建 Task（`context_id` 复用或新建，同 context 复用同一 `CockpitAgent`）；传 `task_id` 必须命中已有**非终态**任务（SUBMITTED/WORKING/INPUT_REQUIRED/AUTH_REQUIRED）并续接，否则返回 FAILED 响应（**不写入 store**，不影响原任务）；仅传 `task_id` 时服务端从任务推断 `context_id`；同时传两者时校验与任务绑定一致，不一致返回 FAILED。
- 未实现 RPC（`ListTasks`/`SubscribeToTask`/推送通知等）返回 `UNIMPLEMENTED`。
- **INPUT_REQUIRED 生命周期**：模型调用系统工具 `request_user_input`（歧义/缺参数时）→ `CockpitAgent` 置 `needs_input` 并终止本轮返回澄清问题 → 任务转 `TASK_STATE_INPUT_REQUIRED`；客户端用 `task_id` 续接补充输入后 → `COMPLETED`（闭环）。
- **流式事件规范**（A2A）：新任务首事件为 `Task` 对象（WORKING 状态）；续接已有任务首事件为 WORKING `TaskStatusUpdateEvent`（不发 Task 事件）；解析失败与并发拒绝均为单一 FAILED `TaskStatusUpdateEvent`；agent 回复经终态事件的 `status.message` 投递，**不发独立 Message 事件**。
- **并发保护（busy 守卫）**：同一 `context_id`（即同一 `CockpitAgent`）同时仅处理一个请求；并行请求直接拒绝并返回 FAILED"任务处理中，请稍后重试"（不写入 store）。不同 context 互不互斥；串行多轮与 INPUT_REQUIRED 续接不受影响；`CancelTask` 不获取守卫锁，仍可打断 busy 任务。

## 5. 关键模块职责

| 模块                 | 职责                                                                                                                                                               | 改动注意                                                            |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------- |
| `config.py`          | System Prompt 模板、`build_system_prompt`、音区常量、`MOCK_VEHICLE_STATE`、`MAX_ACTIVE_TOOLSETS=3`、`MAX_USER_TURNS=20` | System Prompt 模板**全程固定**，改动会破坏 Prefix Cache 假设；含 `request_user_input` 澄清规则        |
| `toolset_manager.py` | 从 `toolsets.json` 加载全量配置；`build_system_tools`（含 `load_toolsets`/`list_active_toolsets`/`request_user_input`，enum 动态来自 toolsets.json）；`load_toolsets` 实现 LRU 淘汰；`_resolve_tools` 对 tools=None 占位的外部工具集经 provider 懒加载；`register_external_toolsets`/`set_toolset_provider` 供 MCP 注入；`get_toolset_listing` 生成 System Prompt 中的工具集清单 | 工具集 ID 是 enum 真相源；MCP 工具集 ID 为 `mcp:<server>`，注入后 enum/listing/LRU 自动生效 |
| `mcp_manager.py`     | `MCPManager`：加载用户级 `~/.cockpit_agent/mcp_config.json`；`MCPStdioClient`（换行分隔 JSON-RPC 2.0 子进程，懒启动+initialize 握手）；`MCPHttpClient`（Streamable HTTP + Bearer + Mcp-Session-Id）；工具名 `mcp__<server>__<tool>` 转换；`load_server_tools` 懒加载回调；未认证时返回 `auth_required` | 一个 MCP Server ≈ 一个工具集；MCP 工具不受音区权限/车辆安全校验约束，仅白名单校验 |
| `skill_manager.py`   | 从 `~/.cockpit_agent/skills/` 发现技能；解析 SKILL.md frontmatter；`load_skills` 将技能内容嵌入工具结果消息（`content` 字段）；`get_skill_listing` 生成 System Prompt 中的技能清单；`get_system_tool` 生成 `load_skills` 工具定义 | 技能名是 `SKILL.md` 中 frontmatter `name` 字段；新增技能只需在目录中添加，无需修改代码 |
| `mcp_auth.py`        | MCP HTTP 传输的 OAuth 认证：`discover_auth_metadata`（401→resource metadata→AS metadata 回退链）；`dynamic_register`（RFC 7591，优先DCR、回退预注册 client_id）；PKCE 授权码流程（本地回调监听+浏览器+手动粘贴兜底）；`ensure_token` 静默刷新 | 仅 REPL `/mcp login` 交互式授权；token 存 `~/.cockpit_agent/mcp_tokens/` chmod 600；测试 monkeypatch `mcp_auth.requests` |
| `tool_gateway.py`    | 三段校验（白名单→权限→安全）后执行；`mcp__*` 工具白名单通过后直接分流 MCPManager（免音区/安全校验）；`DRIVER_ONLY_TOOLS` 定义主驾专属工具                                                                                           | 新增涉及行车安全/门锁/放电/泊车的工具，务必加入 `DRIVER_ONLY_TOOLS` |
| `zone_context.py`    | 用户消息打 `[zone=,user=]` 前缀，解析用户消息音区标签                                                                                                            | 多音区规则见 System Prompt「多音区多用户对话」段                    |
| `llm_client.py`      | `MockLLMClient` 关键词匹配模拟工具调用链（含 `request_user_input` 歧义触发）；`OpenAICompatibleLLM` 支持运行期 `configure` 重配供应商                                                                   | 流式需正确合并 `tool_calls` 增量（按 index 累加 name/arguments）    |
| `llm_config.py`      | `PROVIDERS` 注册表，每供应商绑定 `build_effort_payload`；`build_effort_payload(effort, provider)` 统一入口                                                         | **已 gitignore**，含真实 api_key；改动需本地保留，勿提交            |
| `cockpit_agent.py`   | 编排：消息管理、工具调用分派（`_dispatch_tool`）、`needs_input` 状态、打断、历史裁剪（`_trim_history`）、`set_provider`/`reload_skills` 运行期切换                                             | 构造时创建 `MCPManager`（mcp_config_path 可注入），配置缺失时 MCP 禁用；`request_user_input` 置 `needs_input` 并终止本轮；A2A 层据此转 INPUT_REQUIRED |
| `cli_repl.py`        | REPL 命令 `/exit /clear /history /effort /provider /zone /skill /reload /mcp [login <server>]`；`EscListener` 后台线程监听 Esc                                                     | `/mcp` 查看服务器状态；`/mcp login` 触发 OAuth 浏览器授权（token 持久化，仅需一次）；打断后需 `_flush_input` 清空残留输入，否则污染下一次 `input()`      |
| `prefs.py`           | 偏好持久化（`~/.cockpit_agent/prefs.json`）：`load_prefs`/`save_prefs`/`update_pref`/`resolve_pref`                                                              | 不依赖业务配置，校验由调用方传入 valid 集合，避免循环依赖             |
| `a2a_agent.py`       | A2A 适配层：`TaskStore`（context_id→CockpitAgent，上限 50，LRU 淘汰，线程安全；busy 守卫 `try_acquire_context`/`release_context`）、`extract_text`/`extract_zone`/`build_agent_message` 消息转换 | context_id 相同复用同一 agent（共享对话历史）；`metadata["zone"]` 提取音区，缺省 front_left |
| `a2a_server.py`      | A2A gRPC 服务器：`A2AServiceServicer` 实现 `GetExtendedAgentCard`/`SendMessage`/`SendStreamingMessage`/`GetTask`/`CancelTask`；task_id/context_id 解析；busy 并发守卫；`needs_input` → INPUT_REQUIRED；`serve()` 启动 | `a2a/` 下 pb2 生成代码勿手改；未实现 RPC 返回 `UNIMPLEMENTED`，新增时同步更新此说明 |
| `a2a_client.py`      | A2A gRPC 交互式客户端：`A2AClient` 流式发送、实时打印 Task/status_update/artifact_update 事件；`A2AClientSession` 管理 context_id 与 INPUT_REQUIRED 自动续接（下一轮带 task_id） | 纯 gRPC 客户端，不依赖 `llm_config.py`；命令 `/exit`/`/clear`/`/zone`/`/help` |
| `web_console.py`     | Web 控制台：`WebConsoleHandler` 路由（`/api/state`/`chat`/`stop`/`config`/`clear`/`reload`）；`WebSessionStore` 会话管理（上限 50，LRU 淘汰，busy 守卫）；`chat_stream` 回调 → SSE 事件；`serve_web()` 启动 | 纯标准库 HTTP（ThreadingHTTPServer）；每会话经 `llm_factory` 创建独立 LLM 客户端，provider 切换互不影响；无认证仅本地/内网用 |

## 6. 运行方式

```bash
# 激活虚拟环境（若未创建：python3 -m venv venv）
source venv/bin/activate
pip install -r requirements.txt

# 演示多轮对话（使用 MockLLMClient，无需真实密钥）
python3 main.py

# 指定供应商与思考深度
python3 main.py --provider voyah --effort high

# 交互式 REPL（流式输出，Esc 打断，支持 /effort /provider /zone /skill /reload 切换）
python3 main.py -i

# A2A gRPC 服务器模式（接收外部 Agent 请求，默认监听 0.0.0.0:50051）
python3 main.py --a2a
python3 main.py --a2a --a2a-host 0.0.0.0 --a2a-port 50051

# Web 控制台模式（浏览器访问 http://127.0.0.1:8080，SSE 流式对话 + 停止/清空/切换）
python3 main.py --web
python3 main.py --web --web-host 127.0.0.1 --web-port 8080

# A2A gRPC 交互式客户端（连本地服务器，流式多轮对话 + INPUT_REQUIRED 自动续接）
python3 a2a_client.py
python3 a2a_client.py --host 127.0.0.1 --port 50051
```

> 真实供应商调用依赖本地 `llm_config.py`（已 gitignore）。未提供时，MockLLMClient 可跑通全部流程。
> **偏好持久化**：REPL 中 `/effort` `/provider` 切换会写入 `~/.cockpit_agent/prefs.json`，下次启动自动恢复；命令行显式参数优先且不写回。优先级：命令行 > 持久化 > 代码默认。
> **技能**：技能目录为 `~/.cockpit_agent/skills/`，每个含 `SKILL.md` 的子目录即一个技能；REPL 中 `/skill [name]` 查看或显式加载，`/reload` 重新发现技能并刷新 System Prompt。
> **MCP 能力**：在 `~/.cockpit_agent/mcp_config.json` 配置 `servers` 数组（stdio：`name/transport/command/args/env`；http：`name/transport/url` 及可选 `client_id/client_secret/scopes`）；每个 MCP Server 是一个 `mcp:<server>` 工具集，模型经 `load_toolsets` 按需激活（懒连接，LRU 同样生效），工具名为 `mcp__<server>__<tool>`。stdio 类型无需认证；http 类型首次使用前在 REPL 执行 `/mcp login <server>` 完成 OAuth 授权（发现→动态注册→PKCE→浏览器授权→token 持久化），token 过期自动静默刷新，失效时工具结果返回 `auth_required` 提示重新登录。
> **A2A 模式**：`--a2a` 启动 gRPC 服务器（insecure，无认证，仅供内网/开发环境）；`context_id` 相同的请求共享同一对话上下文，最多同时维护 50 个上下文（LRU 淘汰）；需本地 `llm_config.py` 提供真实供应商配置。歧义指令可触发 `request_user_input` 澄清（任务转 `INPUT_REQUIRED`，用 `task_id` 续接）。
> **Web 控制台模式**：`--web` 启动 HTTP 服务器（无认证，仅本地/内网用，默认 127.0.0.1:8080）；每个浏览器会话独立对话上下文（上限 50，LRU 淘汰）；前端支持思考过程折叠、工具调用展示、⏹ 停止、🗑 清空、技能列表；需本地 `llm_config.py` 提供真实供应商配置（未提供时用 MockLLMClient 跑通）。

## 7. 测试约定

- 框架：`unittest`，测试文件 `test_*.py`。
- 运行：`python3 -m unittest discover -p 'test_*.py'`
- 测试通过 `monkeypatch llm_client.requests.post` 或 `FakeLLMClient` 注入，**不发起真实网络请求**。

## 8. 编码规范

- 缩进 2 空格；中文字符串与注释使用简体中文。
- 函数/方法体内流程用空行分段，注释简洁说明意图。
- 面向"配置驱动"：工具集、供应商、effort 均以注册表/JSON 形式声明，避免散落硬编码。
- 类型注解按需添加（如 `zone_context.py` 使用 `tuple[str | None, ...]`），不强求全覆盖。
- 一个函数只做一件事，关注一个点，有效代码行建议 ≤20行，最大禁止超过40行
- 一个类只做一件事，关注一个点，成员变量禁止超过7个
- 需求不清楚时跟人类澄清，不要自作聪明
- 除非非常简单的局部修改，否则必须先有设计并跟人类确认（每次提出了修改意见都必须重新发起确认确保理解正确）再做实际编码
- 除非非常简单的局部修改，否则必须写测试代码并保证新增用例以及受影响的用例全部测试通过

## 9. 安全与合规要点

- **密钥不入库**：`llm_config.py` 已 gitignore，禁止把真实 `api_key`/`base_url` 写进其它已跟踪文件或提交。
- **权限边界**：非主驾音区禁止调用 `DRIVER_ONLY_TOOLS`（门锁、儿童锁、尾门、泊车、充电、V2L 放电等），网关层强制拦截。
- **行车安全**：高速（>60km/h）下车窗开度限制在 25%，新增动态控制工具需在 `ToolGateway.check_security` 增加对应规则。
- **隐私隔离**：通讯/消息/日程等涉及个人隐私的工具，回复仅对发起音区，不跨区泄露。

## 10. 常见任务指引

- **新增工具集**：在 `toolsets.json` 添加条目（含 `name`/`description`/`tools`/可选 `execution_rules`）→ 在 `tool_gateway.py` 实现各工具执行分支 → 涉及安全/权限的补充 `check_security`/`DRIVER_ONLY_TOOLS` → 同步更新 `toolsets.md` 文档。
- **新增技能**：在 `~/.cockpit_agent/skills/` 下创建目录并写入 `SKILL.md`（含 frontmatter `name`/`description`）→ REPL 中 `/reload` 重新发现 → 模型按需调用 `load_skills` 加载。技能与工具集独立，无需修改 `toolsets.json`。
- **接入 MCP 服务器**：在 `~/.cockpit_agent/mcp_config.json` 的 `servers` 数组添加条目（stdio 含 `command/args`，http 含 `url`，http 需认证时可选配预注册 `client_id/client_secret/scopes`）→ 重启会话后工具集清单自动包含 `mcp:<name>` → http 类型在 REPL 执行 `/mcp login <server>` 授权。无需修改代码；MCP 工具不受音区权限/安全校验约束。
- **新增供应商**：在 `llm_config.py` 的 `PROVIDERS` 注册，绑定该供应商的 `build_effort_payload` 函数 → 确保 `build_effort_payload(effort, provider_id)` 覆盖所有 effort 模式。
- **调整思考深度**：`EFFORT_MODES`/`DEFAULT_EFFORT` 在 `llm_config.py`；改动映射函数后同步修测试。
- **持久化偏好**：`prefs.py` 读写 `~/.cockpit_agent/prefs.json`；`resolve_pref` 负责命令行>持久化>默认的优先级。新增需持久化的偏好项时，在 `main.py` 启动解析与 `cli_repl.py` 切换处同步接入，并 monkeypatch `PREFS_FILE` 补测试。
- **调整 System Prompt**：改 `config.py` 的 `SYSTEM_PROMPT_TEMPLATE`，注意这是"全程固定"的缓存前缀，频繁改动会削弱缓存收益。
- **重新生成 A2A proto 代码**：改 `a2a/a2a.proto` 后在项目根执行 `python3 -m grpc_tools.protoc -I a2a --python_out=a2a --grpc_python_out=a2a a2a/a2a.proto`，生成后需把 `a2a_pb2_grpc.py` 里的 `import a2a_pb2` 改为 `from . import a2a_pb2`（保持包内相对导入）。

## 11. 提交检查清单

- [ ] `python3 -m unittest discover -p 'test_*.py'` 通过（或已记录预期失败原因）
- [ ] 未提交 `llm_config.py`、`venv/`、`__pycache__/`
- [ ] 未在已跟踪文件中硬编码真实密钥
- [ ] 新增工具集/供应商/effort 字段时，`toolsets.md`、测试、文档同步更新
