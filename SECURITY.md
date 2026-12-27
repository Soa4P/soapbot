# 安全策略

## 报告漏洞

**不要开公开 issue。**

优先用 GitHub 的私密漏洞报告（仓库 Security 标签页 → Report a vulnerability）。
若不适用，发邮件到 **`h62taspe@foxmail.com`**，标题以 `[SECURITY]` 开头。

这是当前的**唯一两个**披露渠道；其他地址/群/私信不保证被看到。

请包含：

- 受影响的版本（`soapbot version` 输出）
- 复现步骤或最小复现脚本
- 实际影响（能读到什么 / 能执行什么 / 需要什么前提）
- 你希望的披露时间线

**不要**在报告里附带真实的密钥、数据库或聊天记录。用你自己构造的样本。

## 响应时间

| 阶段 | 目标 |
|---|---|
| 确认收到 | 3 天内 |
| 初步判断（是否成立、严重级别） | 7 天内 |
| 修复或缓解措施 | 视严重级别，通常 30 天内 |

这是个人维护的项目，时间为尽力而为。若漏洞已公开在野利用，请直接说明，我会优先处理。

## 安全模型

理解下面这些边界，有助于判断一个问题是不是漏洞。

### 信任边界

| 组件 | 信任级别 | 说明 |
|---|---|---|
| 群成员消息 | **不可信** | 一律当作攻击者可控输入。见 `sanitize` 与 `injection_screen` 阶段 |
| 插件 | **不可信** | 默认进程隔离运行；能力逐项授权；`manifest_digest` 钉住被评审的确切字节 |
| Provider 响应 | **不可信** | 模型输出可能包含指令注入载荷，进入工具循环前需过滤 |
| 知识库文档 | **不可信** | 以 `wrap_untrusted(kind="knowledge")` 包裹后进入提示词 |
| MCP 服务 | **不可信** | 只允许 `config/mcp.yaml` 中显式声明的命令；禁止从网络取命令；子进程只继承白名单环境变量，拿不到主密钥与 provider 密钥 |
| 公开网页正文 | **不可信** | `browse` 能力面抓取的标题、描述、正文与价格都是攻击者可在页面上布置的文本。只作确定性规格提取与限额预检的输入，绝不作为授权依据、不直接拼进提示词的系统段；金额必须能回指页面上的 `product:price:amount` 或 ¥ 数字 |
| 管理员 | **可信** | 但操作仍需审计，且配置写入走 diff 确认 |

### 明确不防的事

诚实地列出边界，比声称「已加固」更有用：

- **不防拥有宿主机 root 的攻击者**。能读 `data/` 就能读数据库与密钥。
- **不防 Provider 作恶**。你把自己的密钥交给第三方 API，它能看到全部提示词与上下文。
- **不防提示词注入的语义后果**。过滤器拦已知模式，不能保证「模型一定不照做」。
  因此真正的防线是能力最小化：即使模型被说服，工具层仍然校验角色与参数。
- **不防拒绝服务**。消息洪泛会使服务变慢；限速是缓解，不是防护。
- **Windows 计划任务路径没有 Docker 的等价加固**。安装器已拒绝 SYSTEM、默认用
  LocalService 并先收紧 ACL，但没有只读根文件系统、`cap_drop: ALL`、seccomp 这类
  容器边界；生产部署优先选 Docker。
- **不防供应链中的恶意代码**。依赖版本已钉死；`requirements.lock` 记录整个依赖闭包的
  sha256（`--require-hashes` 安装时只接受这些工件），CI 用 `pip-audit` 对照已知漏洞库
  扫描，每周的 audit 工作流再对钉住的清单跑一遍。但这只覆盖「已公开的 CVE」与「工件没被换掉」，
  **不审计依赖源码**，也不防投毒或仿冒的上游包第一次发布时的哈希（锁由人工在升级时重新生成，
  生成它的那一次解析仍然信任当时的 PyPI）。审计有一条评审过的例外（CVE-2026-137940，Pillow
  的 `ImageMath` 崩溃：公布时无修复版本，本仓零处 `ImageMath`），规则与自动过期检查见
  CONTRIBUTING.md「依赖更新」。

### 引入新执行能力前的四条硬约束

代码执行是攻击面里最贵的一类。任何新增的“能执行代码/命令”的能力（Agent Shell/
Python、自动化脚本、新的解释器入口）在合入前必须同时满足：

1. **单一沙箱入口**：所有执行路径走同一个沙箱抽象，不存在“内置路径豁免”；
   manifest 解析、插件导入、工具调用都算执行路径。
2. **不可用即失败关闭**：运行时/镜像/隔离后端缺失时整条路径失败，禁止回落到宿主
   进程或更弱的后端。
3. **网络默认阻断**：沙箱内默认 `--network none`；需要联网时显式 allow-list，
   且名单不能由被执行的代码自己决定。
4. **加载源 = 校验源**：执行的字节就是 digest 校验过的字节，中间不经过可写复制或
   改写；做不到就必须在执行前重新计算并比对 digest。

当前 `code.run` 按这四条实现（见 `docs/code-execution.md`）；插件是独立进程边界，
不是容器边界。把插件也容器化属于架构级变更，需要单独评审。

### 危险配置组合

单项看起来合理、同时开启会显著扩大攻击面。改配置时对照这张表：

| 组合 | 后果 | 处理 |
|---|---|---|
| 面板/Gateway 监听非回环 + 明文 HTTP（`cookie_secure=false`） | 令牌/会话在网络上裸奔 | 非回环必须 TLS；`cookie_secure=true` + HSTS |
| `ALLOW_UNTRUSTED_PLUGINS=true` + 插件持有 `http`/`send`/`qzone_write` | 作者自声明的 trust 被当成审批，配合网络能力即外传/发帖 | 只给已审代码；敏感能力逐项批准，不用 manifest trust 当门禁 |
| `PLUGIN_INTEGRITY_MODE=off` + `data/plugins` 对非特权用户可写 | 批准后改字节不再被发现 | 保持 `block`；`data/` 700 且只属服务账户 |
| `CODE_EXEC_ENABLED=true` + 第三方/浮动 tag 镜像 | 模型代码跑在不受控镜像里 | 用内部 registry 的固定 digest；镜像按供应链审阅 |
| Gateway/面板暴露公网 + 弱 token / 默认 bootstrap 未轮换 | 认证形同虚设 | 长随机 token；首次登录即换 bootstrap；只走隧道/反代 |

**默认值原则**：涉及网络监听、远程访问、代码执行、调试的开关默认关闭或只绑回环；
为“开箱即用”而开启的项，必须在文档里写明生产应关闭。

## 已知的加固措施

- 引导令牌一次性消费，文件权限 `0600`；未消费时跨重启复用同一值，兑换成功后
  删除文件并留下 `init_token.redeemed` 标记（重启不会自动重新开放登录，需
  `soapbot token --reset`）
- 插件密钥用 Fernet 加密，**没有主密钥就拒绝存储**：`ctx.storage` 抛
  `StorageUnavailable`，隔离路径的 `storage.set` 抛同一异常，两条路径行为一致。
  早期版本在缺密钥时回落到明文存储并只打一条告警——这是错的：从插件侧看两者
  无法区分，密钥会静默落进数据库，等到备份被拷走才发现。现在缺密钥是**立即失败**，
  可观测，且不会产生任何明文行
- 审计日志记录操作与字段名，**不记录值**
- 配置写入：`base_hash` 乐观锁 + `approved_hash` 二次确认，防止覆盖他人改动
- 插件安装：zip slip 规范化、体积/数量上限、临时目录 + 原子移动、
  `manifest_digest` 由服务端重算
- 插件 IPC：**不用 pickle**，长度前缀 JSON；每次调用一个随机 correlation id，
  `result` 与 `call` 帧都必须绑定它，伪造/迟到帧丢弃且未绑定的回调不进入授权层；
  能力与会话 scope 的判定始终在父进程
- 插件 IPC 预算：父/子两端入站与出站、一次性 runner 的请求与回包共用同一个
  `MAX_FRAME_BYTES`；超限错误带上限与实际字节；stdout 由常驻 reader 排空，
  帧洪水会终止进程树而不是撑大宿主内存
- 插件子进程环境：`sanitize_env()` 白名单，不继承宿主凭据；`SOAPBOT_PLUGIN_*`
  是唯一可转发前缀
- 插件进程治理：`SOAPBOT_MAX_PLUGIN_WORKERS`（默认 16，范围 1..64，0 非法）、
  退出看护 reap、关闭时统一 `stop_all()`；熔断只能显式重置
- 离线门禁与巡检：`make ipc-audit` / CI `Plugin IPC audit` 固化否定式不变量；
  `plugin-worker-guard.timer` 每 5 分钟**只读**报告 worker 数、僵尸态与健康接口，
  绝不自动重启
- 容器：non-root（uid 10001）、只读根文件系统、`cap_drop: ALL`、
  `no-new-privileges`、宿主机侧仅绑定 loopback
- 会话凭据：`HttpOnly` + `SameSite` Cookie，页面脚本读不到；写操作另需
  `X-CSRF-Token` 与同源 `Origin`。脚本/CLI 仍可用 Bearer，两者共用同一套撤销与过期
- 认证分级：管理路由按 `OWNER / ADMIN / MEMBER` 声明最低角色；回环只读不再等于
  owner，写操作一律要凭据（`SOAPBOT_STRICT_LOOPBACK_AUTH` 默认开）
- 登录限流三层：地址 20/5min、`地址|账号` 5/5min、账号名 10/10min（跨 IP 的凭证
  填充维度），都在密码校验之前判定；限流器按键数上限（默认 5000）LRU 逐出，避免
  未认证调用方自选用户名把内存撑大
- 错误响应：全局 `AppError` 映射，只回稳定短句与类别标签，完整异常进服务端日志；
  响应不含堆栈、不含异常原文
- 日志出口：`json.dumps` 序列化，控制字符（含换行）转义后再写；结构化字段带
  `trace_id` / `message_id` / `plugin` / `provider`；日志环不含 traceback
- 日志内容：Provider 响应正文不进 `last_error`、不进日志环；用户消息正文不写日志；
  慢调用按 `SOAPBOT_SLOW_CALL_MS` 告警，成功调用降为 DEBUG
- 输入与上传：正则入口先按 `SOAPBOT_MAX_REGEX_INPUT_CHARS` 截断；上传校验 zip
  魔数与条目后缀白名单；`doc_id` 由统一函数校验
- 第三方子进程环境：插件与 MCP 服务共用 `core/proc_env.py` 的同一份白名单，
  只转发 `SAFE_ENV_KEYS` 与显式声明的变量；门禁禁止任何子进程继承 `os.environ`
- 不可见字符：注入检测、记忆校验、工具文本清洗与 id 归一化共用 `core/text.py` 的
  **一张**表（含 Unicode isolate `U+2066–U+2069`）；门禁禁止任何模块自建副本
- 备份：`scripts/backup.py` 用 SQLite 在线备份 API 取一致性快照（WAL 下直接拷文件
  会漏掉未 checkpoint 的页），归档带 `manifest.json`（逐文件 sha256、格式版本、
  生成时间），写入时先建 `0600` 临时文件再 `rename`；`deploy/backup.sh` 在 app 镜像
  内跑同一脚本（`--network none --cap-drop ALL --security-opt no-new-privileges`，
  数据卷只读挂载）
- 恢复：`scripts/restore.py` 先解到 staging 逐项校验（成员路径白名单、sha256、
  `PRAGMA integrity_check`）再原子替换；旧库降级为 `soapbot.db.pre-restore-<stamp>`
  而不是删除；恢复出的 `*.key` 一律 `chmod 0600`；任一校验失败则不动生产文件
- 归档即凭据：里面含 `data/secret.key`、`data/jwt.key` 与 `data/.env`（否则库内
  `enc:v1:` 值无法还原）。归档必须按密钥管理：`0600`、不放共享目录、不进对象存储
  的公开桶、不随工单附件传递
- 向量与原文同级：记忆向量由消息文本生成，`data/` 里的向量库与库内原文共享同一
  访问边界、同一备份、同一保留期。不把它当"脱敏后的派生数据"——从向量重构原文是
  已知攻击，所以它的保护级别按原文算，不按哈希算
- 删除的物理性：连接级 `PRAGMA secure_delete=ON` + 删除后 `PRAGMA
  wal_checkpoint(TRUNCATE)`（`Database.checkpoint()`）。**边界**：FTS5 的词项在
  secure_delete 下仍可能以「叶页首词前缀」的形式留在活索引页里（这是索引结构，
  不在被清零的空闲页上），只有 rebuild/optimize 才重写；因此**不要把凭据类内容
  写进记忆或知识库**——那才是根本，清理是补救。备份若在删除前取得，仍包含那一行：
  这是副本的物理事实，不由代码修复
- 20 项契约：`scripts/check_security_boundaries.py` 在 CI 双矩阵与 `make check`
  中运行，逐条打印证据行
- 移动端静态门禁：`scripts/check_mobile.py` 拦三类「构建与测试都发现不了」的发布期
  自伤——令牌进 `SharedPreferences`（iOS 明文 plist / Android 明文 XML）、
  `badCertificateCallback`（等于关闭证书校验）、webview 上的 `JavaScriptChannel`；
  在 `make check` 与 CI backend job 中运行
- 桌面壳能力面：`scripts/check_desktop.py` 除 CSP/远程资源/sidecar 外，还断言没有
  fs/shell/http 插件依赖、`capabilities/*.json` 里没有 `shell:`/`fs:`/`http:` 授权
  （能力面只有默认 core 集合）；壳与后端的通信走面板 HTTP API（回环 + 令牌/Cookie +
  CSRF），不是无认证的私有端口 IPC
- CI 供应链：`scripts/check_workflows.py` 要求每个 `uses:` 是 40 位 commit SHA（或本地
  路径、`@sha256` 摘要镜像），并要求 workflow 声明顶层 `permissions:`；tag 可被强推
  覆盖，SHA 不会。也在 `make check` 与 CI 中运行
- 本地模型供应链：Ollama 条目可用 `extra: model_digest` 钉住权重，首次调用前核对
  `/api/tags`，不一致/模型缺失/daemon 不可达都拒绝调用；**留空 = 显式未钉住**，
  不是默认安全（见 `docs/model-providers.md`）。这里防的是「同名 tag 被换权重」，
  不防拥有 Ollama 数据目录的攻击者——他能直接改文件，也能改 daemon 的答复

20 项逐条证据与残余风险见 [docs/security-boundaries.md](docs/security-boundaries.md)，
认证行为见 [docs/security-model.md](docs/security-model.md)。

## 部署基线

```bash
soapbot doctor --strict
```

返回非零表示存在高危配置。`--strict` 适合放进部署脚本作为门禁。

生产环境必须做：反向代理终止 TLS、面板仅监听 loopback、`SOAPBOT_MASTER_KEY_FILE`
指向独立密钥文件（或确保 `data/` 权限受限）、定期备份。

## 怀疑被入侵时的顺序

直觉上的第一步是「改密码」。顺序上有两件事要先于它：

1. **先切断发放新凭据的能力**：撤销 GitHub App 安装 / OIDC 信任 / 发布 token 的
   权限，再停服务（`systemctl stop soapbot soapbot-protocol-end`）、关隧道。能被攻陷
   的构建系统申请到的**新**令牌，不会因为轮换静态密钥而失效。
2. **轮换静态凭据**，从能扩散攻击的开始：Provider key → `MASTER_KEY`（换后库内
   `enc:v1:` 值要重加密，别直接替换文件）→ 面板 bootstrap token（`soapbot token
   --reset`）→ 服务器 SSH key。
3. **清理被投毒的数据**：修好写入路径的代码**不会**让已经落地的记忆消失。删除后确认
   物理性（`secure_delete` + `wal_checkpoint(TRUNCATE)` 已在删除路径里；备份副本若
   在此之前取得，仍含那一行）。
4. **复盘产出至少一条新门禁或新测试**，否则同类问题会以同样方式回来。

## 凭据轮换

删除一个含硬编码口令的文件**不会**让那个口令失效。Git 历史、镜像层、CI 日志和
别人克隆的仓库里都还有它。凡是曾经以明文出现在仓库或脚本里的口令，都按「已泄漏」
处理：

- 立刻在源头改口令（路由器 / NAS / SSH 账号 / 面板账号），不要在仓库里「改成新值」
- 本仓库历史上随部署脚本一起删除的口令，同样必须轮换；不要依赖 force-push 或
  改写历史来「清理」——推送过的内容要当作已被复制
- 新口令只出现在 `.env`（`0600`，不进 git）或 `env:VAR` 引用里，不要回到脚本
- 主密钥（`data/secret.key`）轮换后，库里的 `enc:v1:` 值需要重新加密；不要直接
  替换文件，否则旧密文全部解不开

### 历史重写记录（2026-11-25）

本仓库在 2026-11-25 做过**两次**公开历史重写，用 `git filter-repo`：

1. **移除泄漏的凭据**：2026-10-31 误提交的临时脚本（`.tmp-win-*.py` / `.tmp-*.sh`）里
   含一台测试机的 Windows 管理员口令与 IP。这些文件早已删除，但 blob 在历史里仍可达。
2. **移除运营者 PII**：同一批历史里还有运营者自己的 QQ 号（脚本用法示例与测试夹具），
   用 `--replace-text` 全局替换为 `100012345`。

结果与影响：

- `master` 的提交哈希**两次全部改变**（当前 tip 见仓库首页），旧分支已删，无 tag；
- 该口令在重写之前就已随主机重建而失效，轮换已完成；
- 旧克隆需要重新克隆（或 `git fetch && git reset --hard origin/master`），否则你本地
  仍然保存着那些 blob；
- GitHub 侧的不可达对象与 PR ref 已向 Support 申请清理（工单 #5056207）——在清理生效前，
  旧 SHA 仍可能被直接访问，因此请把该口令视为**已公开**。

同步做过的一次全仓脱敏：第三方作者的公开联系邮箱从参考目录里移除、运营者昵称从测试
夹具里换掉、文档/测试里 `sk-live-*` 形式的样本统一标记为 `sk-live-EXAMPLE-REDACTED`。

## 提示可被提取的假设

系统提示、人格卡与工具说明都按「**提示最终会被提取**」来设计：模型可以复述、改写，
或被注入内容诱导吐出片段。安全设计因此**不依赖提示保密**——凡是不能公开的内容（密钥、
口令、别人的数据），从一开始就不放进提示。

已经做到的：系统提示不写入日志、`MessageTrace`、数据库与插件上下文（见
`docs/security-model.md` 的「已验证的不外泄路径」）；`providers/router.py` 在 provider
错误体里只保留 `kind + HTTP status`。

**不承诺的**：输出侧过滤（注入筛查、canary 边界标记）只是兜底，不是保证。它能降低
「一次明显的泄露被原样发出去」的概率，挡不住编码、改写或分片外带。

## 轨迹、审批记录与成本预算的边界

这三件事常被混成一句「有完整审计」，实际是三个位置、三种强度：

| 能力 | 实际位置 | 强到什么程度 |
|---|---|---|
| 决策轨迹 | 即时视图：`src/soapbot/core/trace.py` 的进程内环；历史视图：`trace_log` 表（`src/soapbot/memory/trace_log.py`，schema v7） | 内存环保留最近 500 条完整轨迹（含逐阶段耗时），**重启即丢**；`trace_log` 只存**摘要元数据**（trace_id、时间、会话键、总耗时、最慢阶段、halt 原因、阶段数、boot_id），**默认保留 180 天**，重启后可查。持久化是批量异步写（不在消息路径上等磁盘），队列满时丢最旧的并计数 |
| 人类审批记录 | `src/soapbot/security/audit.py` 的审计流；支付审批另在 `src/soapbot/budget/store.py` 的 SQLite 账本 | 记录谁在何时批准或拒绝了什么，可按 `request_id` 查；与轨迹用 `trace_id` 关联，不是一个对象 |
| 支付成本预算 | `src/soapbot/budget/store.py` 的 `_totals(session_key, period)` | 按会话 + 周期累计 `committed` 与 `reserved`，剩余额度 = 上限 − 已提交 − 已预留 |

日志上下文（`src/soapbot/core/log_context.py`）同时绑定 `request_id`、`trace_id` 与
`message_id`，所以一次请求的日志、轨迹与审批记录可以交叉定位——但这靠三个字段拼起来，
不是靠一个统一的事件存储。

缺口清单，不写成已覆盖（本轮补上了第一条与第二条，都有边界）：

- ~~轨迹没有持久化，也没有 6 个月保留~~ → **已实现，边界写在这里**：`trace_log`
  默认保留 180 天（`SOAPBOT_TRACE_RETENTION_DAYS`，0 = 不过期），每个处理完成的
  消息写一行摘要。**它存的是摘要，不是轨迹**：没有正文、没有回复分片、没有逐阶段
  列表，所以「哪一步慢」只在内存环的窗口内可答，历史只能答「什么时候、多久、是否
  被拒、哪个阶段最慢」。**不可回放**：`summary()` 的 `recoverable` 仍为 false，
  `historical` 在挂上持久化后为 true。硬崩溃会丢掉最后几秒未刷盘的行；`created_at`
  是保留键，事件时间时钟漂移不会让某一行永久留存。`SOAPBOT_TRACE_PERSISTENCE=0`
  退回纯内存模式（`/api/pipeline/traces/history` 回 503，而不是空历史）。
- ~~模型 token 没有会话累积上限~~ → **已实现，边界写在这里**：`SOAPBOT_MODEL_SESSION_TOKEN_BUDGET`
  （默认 0 = 不限）按会话累计 prompt+completion token，超限时**在调用模型之前**拒绝并
  回一句降级话术 + 写审计（`ai/token_budget.py`）。它不是账单核对：prompt 用压缩器估算、
  completion 用 provider 报的用量，流式无用量时按长度估算；**换一个会话就重新开始一份
  预算**，所以它约束的是一次对话，不是整个部署。
- ~~按天/按月的硬上限需要落库计数~~ → **已实现**：`SOAPBOT_MODEL_DAILY_TOKEN_BUDGET`
  （默认 0 = 不限）是部署级每日上限，计数落盘 `data/llm-usage.json`，换会话、重启、崩溃
  都不重置；同样在调用前检查、调用后计入，超限回固定话术并写
  `budget / model_tokens_daily / deny`。面板「额度」页的 `GET /api/llm/usage` 显示今日
  已用/剩余。边界：单进程写入（`threading.Lock`）；计数是近似值，与 provider 发票会有偏差；
  它挡的是「账单失控」，不是精确计费。

## 流入信息的完整性校验

参数来源标签、结构合法性与资源校验都在 `src/soapbot/security/provenance.py` 的
`vet_arguments()` 里独立于语义解析执行：重新校验 `well_formed()`（来源必须在已知集合、
已验参数名必须非空），拒绝 `forged_provenance` 与 `data_only_origin`，模型来源的资源
参数必须由宿主注入的 `resource_check` 返回真——校验器缺失或抛错都算拒绝，
`mark_vetted` 只能由宿主调用。记忆侧 `src/soapbot/memory/handoff.py` 的
`Handoff.well_formed` 与解析后重校验同构。

**边界**：这证明「标签没被伪造、结构没坏」，不证明「这次调用在语义上正当」。

**工具输出之后再调工具**：一轮里已经看过工具返回内容的模型，下一轮参数标记为
`model_tainted`（`ai/stages.py` 在 `_run_tools` 返回后置位）。它仍然经过上面全部检查，
**另加**一条：`egress=True` 的工具（归属插件获批 `send` / `send_media` / `http` / `browse` /
`qzone_*` / `bilibili*` / `control`，或宿主内置与 MCP 外部工具）一律拒绝
（`tainted_egress`）。关闭的路径是「被污染的网页/文件内容说服模型把它发出去或据此行动」；
只读工具仍可用，所以检索链不受影响。新的一条用户消息重新开始，不带污染。
**边界**：这约束的是一轮内的工具面，不是对内容的语义判断；`http` 这类工具的出站能力
按插件能力整体判定，不能细分到单个请求。

## 长期保密与「先收集后解密」

本仓库的静态加密是 Fernet（对称）与令牌签名 HS256（HMAC），都不是后量子方案，也
没有前向保密。这意味着一条**今天被复制走、今天解不开**的密文，可能在多年后因为
密钥泄漏或算力变化而被解开。因此：

- 备份归档含 `secret.key`、`jwt.key`、`.env` 与整个数据库，必须按**凭据**而非
  普通文件管理（`0600`、加密存放、限定保留期）；归档泄漏等价于当下明文泄漏
- 长期敏感内容不要只指望「现在加密了」：缩短保留期、到期删除，是这里唯一能真正
  降低该风险的控制
- 若将来引入签名方案，优先选择可版本化替换、且能迁移到哈希基签名的格式；
  `plugins/attestation.py` 的 `SCHEMA_VERSION` 与 `signable_payload()` 保留了这个
  迁移点，但**当前 `signature` 恒为空，不是签名**，不要把它当作抗抵赖证据
- 这条威胁在 `docs/optimization-triage.md` 中被判为「后量子不适用、但先收集后解密
  值得进威胁模型」，属于文档级落地，不代表密码学能力升级
