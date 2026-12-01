# 改动文档：远程 / 按会话加载 SOUL.md

状态：已在分支 `feat/remote-soul` 实现（相对 `main`）

范围：`agent/` 的 SOUL.md 身份加载链路、API Server 的会话身份稳定性、配置项、`/context` 展示、文档与测试。

> **维护约定**：本分支后续每次改动源码，都要同步更新本文档 —— 见 [§9 文档维护约定](#9-文档维护约定)。

---

## 1. 背景与目标

原先 `SOUL.md` 只能来自 `HERMES_HOME`，同一个 profile 下的所有用户、所有会话共享同一份人格。本改动让身份文件可以放在外部 HTTP(S) 地址上，并支持按会话（`chat_id`）为每个对话加载各自的 soul。

目标：

- 从外部地址加载 `SOUL.md`，支持按会话模板生成每人/每聊天的地址。
- 外部源不可用时逐级回退：会话缓存 → 会话地址 → 全局缓存 → 全局地址 → 本地文件 → 内置身份。
- 不改变会话内系统提示词稳定性（每个会话构建时解析一次，之后冻结，符合 prompt caching 不变量）。
- 不改变现有安全模型：远程内容仍按不可信处理，命中注入扫描即不加载。

非目标：

- 不改变 SOUL.md 在 system prompt 中的位置和渲染方式。
- 不改变本地 `SOUL.md` 的行为；未配置远程源时行为与改动前一致。
- 不实现会话内切换人格（这会破坏 prompt 缓存）。

---

## 2. 用户可见行为

### 2.1 配置

```yaml
soul:
  url: https://example.com/hermes/SOUL.md                  # 全局兜底；null = 不启用
  url_template: https://example.com/souls/{chat_id}.md     # 按会话，优先于 url
  cache_ttl_seconds: 300                                   # 0 = 每个新会话都重新校验
```

### 2.2 模板占位符

| 占位符 | 含义 |
|---|---|
| `{chat_id}` | 消息平台的会话 ID：一个对话一份 soul；私聊即一人一份 |
| `{user_id}` | 发送者 ID；群聊要做到每人一份时使用 |
| `{platform}` | `telegram` / `discord` / `wechat` / `cli` / `tui` … |
| `{session_id}` | Hermes 会话 ID，所有界面都有 |
| `{session_key}` | 网关的稳定会话键（API Server 即 `X-Hermes-Session-Key`），跨 `/new` 稳定；多用户前端“每频道一份 soul”用它 |

- 占位符值会做 URL 百分号编码（例如 `../../admin` → `..%2F..%2Fadmin`），不能借此穿越路径或篡改主机。
- 模板中引用的值在当前界面为空（如 CLI 没有 `{chat_id}`）时，该模板被跳过，直接走全局 `url`。
- 模板含未知占位符时忽略模板并 warn 一次。

### 2.3 加载时机

- 每个会话构建 agent 时解析一次，写入该会话的系统提示词。
- 会话进行中不会因多轮消息重新加载；修改远程 soul 的最迟生效点是 TTL 之后的下一个新会话。
- `/context` 重新渲染统计时可能触发一次 TTL 过期后的远程校验，但不修改当前会话已缓存的系统提示词。
- 同一 `chat_id` 在 `/new` 之后仍使用同一份 soul（按聊天而非按单次 session）。

### 2.4 回退链

1. 会话模板 URL 的缓存（TTL 内）
2. 会话模板 URL（条件请求）
3. 全局 `url` 的缓存
4. 全局 `url`
5. 本地 `<home>/SOUL.md`
6. 内置 `DEFAULT_AGENT_IDENTITY`

注入扫描命中的层会被跳过：会话 soul 被拦截时会继续尝试全局 soul，全部远程层不可用才落到本地文件。

### 2.5 群聊与 CLI

- 群聊默认一个会话共用一个 agent，`{chat_id}` 对全群相同 → 整群共享一份 soul。
- 群内每人一份：开启 `group_sessions_per_user`，模板改用 `{user_id}`。
- CLI/TUI 没有 `chat_id`；按会话区分请用 `{session_id}`，否则回退到全局 `url`。
- API Server（Open WebUI 等多用户前端）：用 `{session_key}`（即 `X-Hermes-Session-Key`）做“每频道/每人一份”，它跨 `/new` 稳定；`{session_id}` 会随 `/new` 轮换，`{chat_id}`/`{user_id}` 在该适配器上为空。
  - 同一会话内必须保持 key 不变：`/v1/responses`、`/v1/runs` 会把首个 key 记录到会话行，服务端解析时以**行上已记录的 key** 为准，后到的不同 header 不会改变系统提示词；`/v1/chat/completions` 不记录 declared key，客户端需自行保持 key 恒定。

### 2.6 `/context` 展示

- 会话 soul：`SOUL.md (session remote)` / `SOUL.md (session cache)`
- 全局 soul：`SOUL.md (remote)` / `SOUL.md (cache)`
- 远程层全部失败：回退展示本地 `SOUL.md`

---

## 3. 实现说明

### 3.1 新增 `agent/soul_source.py`

- `SoulScope`：一次会话的身份快照（`platform` / `chat_id` / `session_id` / `user_id` / `session_key`）。
- `scope_for_agent(agent)`：从 `agent.platform`、`agent._chat_id`、`agent.session_id`、`agent._user_id`、`agent._gateway_session_key` 组装。
- `iter_remote_souls(home, scope)`：按优先级逐个产出可用远程副本（会话模板 → 全局 URL），便于上层在扫描拦截后继续尝试下一层。
- 每个解析后的 URL 使用独立缓存：`<home>/cache/remote_soul/<sha256(url)[:16]>.json`，包含 URL、内容、`fetched_at`、ETag、Last-Modified，原子写入、`0600`。
- HTTP 客户端：`requests`，连接/读取超时来自 `context_file_read_timeout`，整体再加 `run_bounded_sync` 墙钟上限；响应体超过 1 MB 视为失败；ETag / Last-Modified 条件请求；支持 `charset`，缺省按 UTF-8。
- 安全：仅 http(s)；`is_always_blocked_url` 拒绝云元数据端点（内网/回环地址仍可用）；日志剥离 query/fragment；失败 warn 每 URL 每进程一次。
- 任何网络/配置异常都不会冒泡：返回 None，由上层继续回退。

### 3.2 `agent/prompt_builder.py`

- `load_soul_md(..., soul_scope=None)`：新增会话身份参数。
- `_load_remote_soul(home, soul_scope)`：遍历远程层，逐层执行 `strip_legacy_protocol`、注入扫描（`user_authored=False`，命中即跳过该层），返回第一个通过的 `(content, origin, cache_path, session_scoped)`。
- `build_context_files_prompt(..., soul_scope=None)`：把身份透传给 `load_soul_md`。
- 远程内容仍走原有截断逻辑（`context_file_max_chars`），截断提示的 `read_path` 指向该 URL 的缓存文件。

### 3.3 `agent/system_prompt.py`

- 新增 `_soul_scope(agent)`。
- `_identity_parts` 与 `_context_files_part` 都传入该 scope，保证身份槽和上下文文件两条路径解析一致。

### 3.4 `agent/context_file_sources.py`

- `list_context_file_sources(..., soul_scope=None)`，`context_file_sources_for_agent(agent)` 从 live agent 生成 scope。
- 根据 `session_scoped` 输出不同 label，其余状态判定不变。

### 3.5 `gateway/platforms/api_server.py`（会话身份稳定性）

- `_create_agent` 构造 agent 前，用 `_session_bound_key(session_id)` 读取会话行上已记录的 `session_key`；非空则覆盖请求 header 的值，再传给 `_select_agent_runtime` 与 `AIAgent(gateway_session_key=...)`。
- 效果：同一会话内后续请求即使携带不同的 `X-Hermes-Session-Key`，soul 模板与记忆作用域仍按会话首次声明的 key 解析，系统提示词前缀不在会话中途改变。
- 只有 `/v1/responses`、`/v1/runs` 会把 declared key 写入会话行（既有行为），因此覆盖在首次请求之后生效；`/v1/chat/completions` 的行没有 key，行为保持不变。
- 读取失败（存储异常）静默回退到请求值，不阻断请求。

### 3.6 配置默认值结构

`hermes_cli/config_defaults.py` 触发了 code-health 的 `FILE_LINES` 上限（文件已超过 2000 行，禁止继续增长）。按仓库规定的抵消方式改为包结构：

- `hermes_cli/config_defaults.py` → `hermes_cli/config_defaults/__init__.py`
- 新增 `hermes_cli/config_defaults/context_files.py`，承载 context-file 限制与 `soul.*` 默认值，由 `DEFAULT_CONFIG` 以 `**CONTEXT_DEFAULTS` 合并。
- 模块名 `hermes_cli.config_defaults` 不变，所有导入路径兼容；冻结的旧更新器面（`tests/compat/old_updater_surface.json`）仍可解析。
- `scripts/move/renames.py::config_keys` 增强为解析 `**NAME` 展开，保证移动审计工具仍能看到这些配置键。

---

## 4. 文件清单

| 文件 | 改动 |
|---|---|
| `agent/soul_source.py` | 新增：模板渲染、身份快照、拉取、缓存、回退迭代；占位符含 `{session_key}` |
| `gateway/platforms/api_server.py` | `_session_bound_key`：会话行记录的 key 优先于请求 header |
| `agent/prompt_builder.py` | `load_soul_md` / `_load_remote_soul` / `build_context_files_prompt` 支持会话 scope，逐层扫描回退 |
| `agent/system_prompt.py` | 从 agent 提取 scope 并传入身份槽与上下文文件 |
| `agent/context_file_sources.py` | `/context` 展示会话/全局来源 |
| `hermes_cli/config_defaults/__init__.py` | 由单文件改为包（内容基本不变，换入 `**CONTEXT_DEFAULTS`） |
| `hermes_cli/config_defaults/context_files.py` | 新增：context-file + `soul.*` 默认值与注释 |
| `scripts/move/renames.py` | 解析 `DEFAULT_CONFIG` 中的 `**` 展开 |
| `agent/AGENTS.md` | 更新身份槽加载说明 |
| `hermes_cli/AGENTS.md` | 更新 config_defaults 路径 |
| `agent/prompt_caching.py` | 注释中的模块路径更新 |
| `website/docs/user-guide/configuration.md` | 新增 Remote SOUL.md 章节 |
| `website/docs/developer-guide/prompt-assembly.md` | 更新加载流程与回退说明 |
| `website/docs/user-guide/features/context-files.md` | 更新 SOUL.md 来源说明 |
| `website/docs/user-guide/features/personality.md` | 同上 |
| `website/docs/reference/slash-commands.md` | `/context` 可能刷新缓存 |
| `website/docs/user-guide/features/tool-search.md` | 模块路径更新 |
| `website/docs/user-guide/features/api-server.md` | `X-Hermes-Session-Key` 同时作为 soul 作用域；行上记录的 key 优先 |
| `tests/agent/test_remote_soul.py` | 新增 22 个行为契约测试 |
| `tests/agent/test_system_prompt.py` | 测试桩接受新增的 `soul_scope` 参数 |
| `tests/gateway/test_api_server.py` | `_create_agent` 采用会话行上记录的 key |
| `tests/gateway/test_api_server_declared_conversation.py` | `_session_bound_key` 的 4 个契约测试（有记录/无记录/无 store/存储异常） |

---

## 5. 兼容性与迁移

- **未配置 `soul.*`**：行为与 `main` 完全一致（只读本地 `SOUL.md`）。
- **新增配置键**：`soul.url_template` 是可选键，通过默认配置深合并生效，`_config_version` 不需要提升。
- **缓存路径**：本特性开发期间从单文件 `<home>/cache/remote_soul.json` 演进为按 URL 的目录 `<home>/cache/remote_soul/`。该功能尚未发布，因此没有用户迁移成本。
- **包结构变化**：`hermes_cli.config_defaults` 的导入路径、`DEFAULT_CONFIG`、`OPTIONAL_ENV_VARS` 以及相关常量保持不变。
- **子代理**：普通委派子代理不加载 soul（`skip_context_files=True`）；profile 路由子代理按 profile 身份加载，无 chat 身份时回退到全局 `url`/本地。

---

## 6. 安全与隐私

- 远程内容按不可信输入处理，命中 context-scope 注入模式即拒绝该层。
- 远程层全部被拦截时回退本地文件，不会把 `[BLOCKED: …]` 当作身份注入。
- 占位符值强制 URL 编码，避免路径穿越与主机注入；占位符应放在 path/query，模板 host 不应包含占位符（客户端可自选 `{session_key}`，否则会扩大可取主机范围）。
- `{session_key}` 由持有 API key 的客户端自选，服务端抓取时不带用户凭据；按 key 区分敏感内容时，模板源站需自行鉴权。
- 只接受 `http(s)`；拒绝云元数据地址；内网/回环保持可用（配置由用户自己掌握）。
- 日志中的 URL 去除 query/fragment；异常文本只 debug 记录；缓存文件 `0600`。
- 拉取有墙钟上限和 1 MB 体积上限，避免拖慢会话构建或写入超大文件。

---

## 7. 验证

### 7.1 测试面

| 套件 | 覆盖 |
|---|---|
| `tests/agent/test_remote_soul.py` | 22 个用例：模板渲染与百分号编码、占位符缺值跳过、未知占位符、回退链各层、注入扫描逐层跳过、缓存命中/TTL/条件请求、体积与超时上限、`/context` label |
| `tests/gateway/test_api_server_declared_conversation.py::TestSessionBoundKey` | 4 个用例：行上有记录 / 无记录 / 无 store / 存储异常 |
| `tests/gateway/test_api_server.py::test_create_agent_prefers_the_sessions_recorded_key` | `_create_agent` 采用行上记录的 key 而非请求 header |
| `tests/agent/test_system_prompt.py` | 测试桩接受 `soul_scope` 参数 |

### 7.2 执行记录

此前在可用环境上执行过（功能实现时）：

- `scripts/run_tests.sh tests/agent/test_remote_soul.py` → 19 passed（当时的用例数；之后随 `{session_key}` 增补到 22，新增用例未在同一环境复跑）
- 相关既有套件（prompt builder、system prompt、soul 隔离/迁移、profile home、delegation、docs drift）→ 159 passed
- `scripts/check` → 22/22 项通过
- `scripts/ci/check_docs_drift.py` → ok

**当前状态（2026-12-01）：未复跑。** 本机 `scripts/run_tests.sh` 在环境准备阶段即失败，与本改动无关：

```
uv lock: pilk==0.2.4 has no publish time → hermes-agent[silk] unsatisfiable
```

配置的包索引不返回 upload time，而 Hermes 的 3 天 release-age 检查需要它。需要换到 `https://pypi.org/simple` 或提供上传时间的镜像（`UV_INDEX_URL`）后重跑 §9.3 的三条命令。

已知与本改动无关的 Windows 环境失败（此前均已在未修改的 HEAD 上复现）：

- `tests/agent/test_context_file_sources.py`：`../` 与 `..\` 路径分隔符断言
- `tests/agent/test_safe_worker_policy.py::...[ordinary]`：本地插件发现差异
- `tests/hermes_cli/test_config.py` 两个 env-writer 大小写测试

---

## 8. 已知限制 / 后续可选项

- 群聊按 `{chat_id}` 会共享一份 soul；每人一份需要 `group_sessions_per_user` + `{user_id}`。
- 按聊天缓存的 JSON 文件不会自动清理；单个文件很小，但聊天很多时会持续累积，后续可加保留期清理。
- 没有提供 CLI 清理/强制刷新命令；目前依赖 `cache_ttl_seconds` 与 `hermes sessions refresh-prompts`。
- 子代理不继承父会话的 chat 身份（普通子代理本就不加载 soul）。

---

## 9. 文档维护约定

本文档是这条特性在本分支上的单一改动记录。**本分支每次再动源码，都在同一个提交里更新本文档**，不要留到合并前补。

### 9.1 每次改动要同步的位置

| 改动类型 | 需要更新的章节 |
|---|---|
| 新增/删除/重命名源码文件 | §4 文件清单（一行一个文件 + 一句改动说明） |
| 新增或改名配置键 | §2.1 配置示例、§5 兼容性（是否需要 `_config_version`） |
| 新增模板占位符或改变其取值来源 | §2.2 占位符表、§3.1、§6 安全（编码与可取主机范围） |
| 改变回退顺序或某层的跳过条件 | §2.4 回退链、§3.2 |
| 改变加载时机、缓存键或 TTL 行为 | §2.3 加载时机、§3.1 缓存段 |
| 改变 `/context` 的 label 或状态判定 | §2.6、§3.4 |
| 改变会话身份（`session_key`）的解析优先级 | §2.5、§3.5、§6 |
| 新增/删除测试 | §7 验证（更新实际数字，不要写约数） |
| 发现新的已知问题或放弃某个方案 | §8 已知限制 |

### 9.2 更新规则

- §7 的测试数与通过数必须是**本次实际跑出来的结果**；没跑就写「未验证」，不要沿用上一次的数字。
- §4 文件清单与 `git diff --stat $(git merge-base main HEAD) HEAD` 的文件集合保持一致（本文档自身除外）。
- 章节编号保持连续；插入新小节时顺延后面的编号。
- 删掉的行为要从文档里删除，而不是另起一段说明「已不再如此」——本文档描述的是当前状态，不是演进史。唯一例外是 §5 里对用户有迁移影响的变化。
- 本文档面向这条特性的实现者与评审者；用户可见行为同时要落到 `website/docs/`，两边不要只改一边。

### 9.3 提交前自检

```bash
B=$(git merge-base main HEAD)
git diff --stat $B HEAD                       # 文件集合是否都在 §4
bash scripts/run_tests.sh tests/agent/test_remote_soul.py   # §7 的数字
python scripts/check                          # code-health / 配置键 / docs drift
```
