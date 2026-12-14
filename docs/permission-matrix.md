# 权限矩阵（角色 × 接口 × 能力）

一张可核对的表：**代码是唯一权威**，本文给出各组的最低门槛与例外。改权限时三处必须同时改：
`security/principal.py`（permission→role）、`api/*.py`（路由依赖）、`plugins/manifest.py`
（插件能力）；`tests/test_security_authz.py` 等测试锁定行为。

## 1. 角色

| 角色 | rank | 如何获得 | 说明 |
|---|---|---|---|
| ANONYMOUS | 0 | 未认证 | 只能读回环健康探针；不能触发流水线 |
| GUEST | 1 | 自动（未绑定成员） | 只能命中 `USE_COMMAND` 级别的沙盒/演示面 |
| MEMBER | 2 | 账号 + 会话成员关系 | 聊天、自己会话的存档、已授权插件命令 |
| ADMIN | 3 | 账号角色 | 配置、知识库管理、审计、插件安装/审批 |
| OWNER | 4 | 首个账号 / 显式授予 | 授权矩阵、支付审批、工具组合审批、MCP、控制面授权窗 |

两层独立门（`Principal.can`）：**认证**（`authenticated`）且 **权限**（显式授予或
role ≥ 该 permission 的最低角色）。只满足一层不放行。

## 2. Permission → 最低角色

| Permission | 最低角色 | 典型入口 |
|---|---|---|
| `USE_COMMAND` | GUEST | 演示/沙盒命令 |
| `CHAT` | MEMBER | 发消息给模型 |
| `RECALL_OWN` | MEMBER | 召回自己会话的记忆 |
| `VIEW_TIMELINE` | GUEST | 只读时间线 |
| `RECALL_ANY` | ADMIN | 跨会话召回 |
| `MANAGE_MEMORY` | ADMIN | 改记忆 |
| `MANAGE_MEMORY_ANY` | OWNER | 跨会话写记忆（读得广 ≠ 写得广） |
| `READ_KNOWLEDGE` | ADMIN | 读知识库 |
| `MANAGE_KNOWLEDGE` | ADMIN | 增删知识库文档 |
| `MANAGE_CONFIG` | ADMIN | provider/adapter/面板配置 |
| `MODERATE_GROUP` | ADMIN | 群管理动作 |
| `VIEW_SCREEN` | ADMIN | 看屏幕（另需 flag + 专用机声明） |
| `VIEW_AUDIT` | ADMIN | 审计/拒绝记录 |
| `MANAGE_AUTHORITY` | OWNER | 授权矩阵（S-AUTH-11：原 ADMIN 可自提权） |
| `APPROVE_PAYMENT` | OWNER | 额度审批 |
| `APPROVE_TOOL` | OWNER | 跨类工具组合审批（面板/API，决策另需 token 凭据） |
| `MANAGE_MCP` | OWNER | MCP 服务器配置 |
| `CONTROL_GRANT` | OWNER | 键鼠控制授权窗 |

## 3. HTTP API 分组

所有 `/api` 变更请求都要凭据；回环只读可免凭据（`strict_loopback_auth=true` 默认），
cookie 写请求还要 CSRF 双提交（`X-CSRF-Token`）。

| 前缀 | 路由最低角色 | 写操作额外要求 | 例外/说明 |
|---|---|---|---|
| `/api/health`、`/healthz`、`/readyz` | 无 | — | 只读探针；`readyz` 报告可写性但不含配置 |
| `/api/auth` | 无（登录端点） | 登录限流 | `/status`、`/logout`、`/refresh` 需已认证；`revoke-all` ADMIN+cred |
| `/api/chat` | MEMBER | 凭据 | 会话可见性由 membership 在 SQL 层过滤；未授权会话 404 |
| `/api/accounts` | 无（login/register） | 邀请/成员/绑定 OWNER+cred；`/owner` ADMIN+cred | 无凭据签发邀请 401 |
| `/api`（admin） | MEMBER | 大多数写操作 ADMIN+cred | `/access`、runtime、logs 等按 handler 收紧 |
| `/api/settings` | ADMIN | 凭据 | 保存配置写 `.env`，需 approved_hash |
| `/api/config/*` | ADMIN（providers/adapters/mcp） | 凭据 + approved_hash | 探针/模型列表同样 ADMIN |
| `/api/plugins` | ADMIN | 凭据 | 安装/启停/审批；loopback 也要凭据 |
| `/api/security` | MEMBER | 审计/拒绝/授权矩阵 ADMIN+cred；`/authority` OWNER+cred | `/authority` 原 ADMIN 可自改 owners，已收紧 |
| `/api/pipeline` | MEMBER | 改管线 ADMIN+cred | 只读 trace 按会话 scope |
| `/api/bilibili` | MEMBER | 无 | 只读，登录态由宿主注入 |
| `/api/screen` | OWNER+cred | 凭据 | 另需 flag + 专用机声明；像素不落盘 |
| `/api/protocol/*`、`/api/protocol/napcat` | ADMIN | 凭据 | 协议端管理；不代管第三方登录 |
| `/api/budget`、`/api/approvals` | ADMIN | 决策 OWNER+cred | 成员只能看自己的申请 |
| `/api/tool-approvals` | OWNER | 决策 OWNER+cred | 待批读取类+出站类工具组合；不携带参数值 |

## 4. 插件能力 → surface

能力双重门：manifest `capabilities` ∩ 操作者批准。未声明即无 surface；未批准即
`CapabilityDeniedError`。下表是**能力能到达的宿主面**，不是自动授予：

| 能力 | 可调用 surface | 敏感说明 |
|---|---|---|
| `command` | 注册斜杠命令（`min_role` 由插件声明，默认 MEMBER） | 命令名有保留前缀；未知角色按 ADMIN 收紧 |
| `tool` | 注册模型工具（`min_role` 默认 MEMBER） | 工具参数过 provenance/资源校验 |
| `message` | `session.view`、消息钩子（observe-only） | 钩子天然看到所有会话 → 等于全集发送许可 |
| `notice` | notice 钩子 | 同上，仅观察 |
| `storage` | `storage.get/set/delete` | 加密（内存态）；键无路径语义 |
| `http` | `http.request` | **无目的地白名单**：只拦私网/元数据/重定向/超限 |
| `cron` | 注册周期任务 | 表达式宿主校验 |
| `session` | `session.view` | 只读元数据 |
| `memory_read` | `memory.recall`、`memory.about_me` | 调用者 scope 内 |
| `kb_read` | `kb.search`、`kb.list_documents` | ADMIN 级内容 |
| `send` | `send.message` | 仅宿主记录为“观察过”的会话；rate limit |
| `send_media` | `send_media.request` | 同上 + 图片大小帽 |
| `media_observe` | `media.observe` | 一次性引用；不进日志/审计/DB |
| `tasks` | `tasks.update` | 仅自己的行；配额 |
| `bilibili` | `bilibili.request/subtitle/view` | Cookie 宿主注入；主机白名单 api.bilibili.com |
| `bilibili_write` | `bilibili.write` | 写需 `confirm=true`；开关 + Cookie（含 bili_jct）+ 每日硬上限；风控即停 |
| `qzone_read` / `qzone_write` | `qzone.read` / `qzone.write` | 写需 `confirm=true` + 操作者启用协议端 |
| `browse` | `browse.read`、`browse.propose` | 域名白名单 + robots + 无 Cookie/重定向 |
| `screen` | `screen.capture` | flag + 专用机；像素留宿主 |
| `control` | `control.act` | 急停 + flag + 主机名 + 操作者授权窗 |

## 5. 模型工具面

- 插件工具：`min_role` 由 manifest 声明，默认 MEMBER；调用时按**当前 principal**
  重查，模型文本不能提权。
- **工具预算**：单次调用 15s、单轮总计 45s；超时返回「未完成/结果未知」，不重试、
  不把部分结果当成功；单轮最多 8 次调用。
- MCP 工具：名称必须 `mcp__` 前缀；参数必须带 provenance 标记；各服务器自己声明
  `min_role`。
- 内置 `code.run`（默认关闭）：**ADMIN**；开启还需 `SOAPBOT_CODE_EXEC_IMAGE`，
  容器无网络、只读根、64 MiB tmpfs、15s/256 MB/1 CPU/64 PIDs。细节与不防什么见
  [`code-execution.md`](code-execution.md)。

## 6. 已知边界

- 插件与宿主同 uid 时，能力门是**进程内**边界；真正的恶意隔离需要
  `PLUGIN_RUN_UID` 或容器（见 `plugin-isolation.md`）。
- `code.run` 不防容器逃逸/内核 bug；它防的是“模型输出直接变成宿主进程”。
- 回环读免凭据假设本机没有恶意进程；`strict_loopback_auth=true` 只收紧写。
