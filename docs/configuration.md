# 配置项与依赖

每一个环境变量、每一个配置文件、以及运行时依赖。

**写给：** 部署后在调参的人。第一次跑起来不需要读这里。

> 这部分从 `README.md` 搬出来，是为了让 README 只回答「是什么、怎么跑起来、坏了怎么办」。
> 内容没有删减。

---

## 配置清单

### 配置文件

| 文件 | 作用 | 缺失时 |
|---|---|---|
| `config/providers.yaml` | 模型端点与故障转移顺序 | 模型阶段禁用，机器人收消息但不回复 |
| `config/adapters.yaml` | QQ 协议端连接参数 | 不连接任何平台，只提供管理 API |
| `config/personas/*.yaml` | 人格卡 | 使用空系统提示（能回复，但没人格） |

密钥有三种写法：字面量、`env:VAR`、`enc:v1:...`（Fernet 密文）。
`env:` 指向的变量未设置时**启动失败**。

### 环境变量（前缀 `SOAPBOT_`，也可写入 `.env`）

完整模板见 [`.env.example`](../.env.example)。

> `SOAPBOT_ENV_FILE` 改变进程读取哪个 `.env`（默认工作目录下的 `.env`）。它本身只能由
> 环境变量给出、不能写进 `.env`。**用 systemd 或容器部署时建议显式设置**：这类环境的工作
> 目录不是仓库根目录，相对路径的 `.env` 会指向一个没人读的位置，而第 12 页的保存按钮
> 会以为自己保存成功了。

要点：

| 变量 | 默认 | 说明 |
|---|---|---|
| `HOST` / `PORT` | `127.0.0.1` / `6185` | 绑定 `0.0.0.0` 会暴露管理 API，务必同时配置鉴权 |
| `DATA_DIR` | `./data` | 可写卷 |
| `CONFIG_DIR` | `<data>/config` | **运行期配置，可写**。面板从这里读写 |
| `CONFIG_TEMPLATE_DIR` | `./config` | 镜像自带的默认值，**只读**；文件缺失时复制到 `CONFIG_DIR`，已有文件永不覆盖 |
| `MASTER_KEY` / `MASTER_KEY_FILE` | 空（自动生成到 `data/master.key`） | 容器优先用文件：环境变量对 `docker inspect` 可见 |
| `OWNER_IDS` / `ADMIN_IDS` / `MEMBER_IDS` | 空 | **唯一**的权限来源，逗号分隔 |
| `REPLY_GROUPS` | 空 | 在哪些群回话。空 = 所有群都回 |
| `MEMORY_COLLECT_GROUPS` | 空 | 在哪些群归档消息、写记忆。空 = 所有群都采集 |
| `GROUP_PERSONAS` | 空 | 按群绑定人格卡，`群号:人格ID`，逗号分隔。不列出的群走默认卡 |
| `GROUP_ALLOWLIST` / `GROUP_BLACKLIST` | 空 | `GROUP_ALLOWLIST` 是 `REPLY_GROUPS` 的旧名，仍可用但会告警；`GROUP_BLACKLIST` 是硬拒绝，优先于两者 |
| `PRIVATE_ALLOWLIST` | 空 | 私聊范围。**空 = 谁都不行**，不是谁都行 |
| `ALLOW_UNKNOWN_PRIVATE` | `false` | 「任何人都能私聊」的显式开关 |
| `ALLOW_UNTRUSTED_PLUGINS` | `false` | 允许 `trust: untrusted` 插件持有敏感能力 |
| `PLUGIN_INTEGRITY_MODE` | `block` | 插件代码在批准后被改动时的处理：`block` 拒绝加载、`warn` 放行并审计、`off` 不检查（批准记录里没有内容摘要时视为 `unknown`，不阻断；**首次加载会把当前摘要补录进这条旧批准**，此后任何改动都能被检出——否则旧批准永远停在 `unknown`，等于从未被这条检查保护过）|
| `MAX_PLUGIN_WORKERS` | `16` | 同时存在的插件 worker **进程数**上限，一个插件一个进程。范围 `1..64`；与 `MAX_INFLIGHT_HANDLERS` 不同，`0` 是**非法值**（启动时报错），因为这是安全边界而非吞吐旋钮。注册时卡注册数，启动时再按存活进程数兜底。容量规划：每个 worker 自带一个解释器、一对管道与独立地址空间上限，调大前先按内存估算；容器的 `pids_limit` 只是最后一道兜底。健康报告会同时输出 `max_workers` 与 `live_workers`，只读巡检见 `deploy/plugin-worker-guard.timer` |
| `PLUGIN_RUN_UID` | 未设置（同 uid） | 让插件 worker 以**另一个 uid** 运行（仅 POSIX）。这是"同 uid 自批"（S-PLUG-04）唯一真实的解法：同一用户下 worker 可以直接重写审批文件给自己批权限，任何 HMAC 都用同一把它能读的钥匙签名。设了它，worker 无法写宿主文件。要求：宿主以 root 启动（或持 `CAP_SETUID`）、插件目录对新 uid 可读；Windows 无等价机制，会 warn 并忽略 |
| `PLUGIN_RUN_GID` | 未设置 | 上一条的分组；单独设置也生效（只换组是更弱的隔离，但那是运维的要求） |
| `CODE_EXEC_ENABLED` | `false` | 向模型开放 `code.run`（ADMIN）。容器无网络、只读根、64 MiB tmpfs、cap-drop、非 root；细节与边界见 `docs/code-execution.md` |
| `CODE_EXEC_RUNTIME` | `docker` | `docker` 或 `podman`；不存在时工具直接失败（fail closed） |
| `CODE_EXEC_IMAGE` | 空 | **开启时必填**。没有默认镜像：有默认值就等于信任某个 registry 当天的内容。建议用内部 registry 的固定 digest |
| `CODE_EXEC_TIMEOUT_S` | `15` | 单次执行墙钟，范围 `(0,60]`；超时先杀客户端再 `rm -f` 兜底 |
| `CODE_EXEC_MEMORY_MB` | `256` | 内存上限，范围 `64..4096` |
| `CODE_EXEC_CPUS` | `1.0` | CPU 上限，范围 `(0,4]` |
| `PLUGIN_INDEX_URL` | 官方目录 | 社区插件索引地址（默认指向 `Soa4P/soapbot-plugins` 的 `plugins.json`）。**只读**。一键安装的信任链：索引决定「有什么」→ 下载后校验索引声明的 SHA-256 → 同一安装器落盘 → 审批屏（人勾能力清单）决定「能做什么」。索引被篡改的后果是「下载与声明不符、被拒绝」，不是代码执行。air-gapped 部署可设**空**恢复旧行为（不发现、不出站） |
| `PLUGIN_INDEX_URL` | 官方目录 | 社区插件索引地址（默认指向 `Soa4P/soapbot-plugins` 的 `plugins.json`）。**只读**。一键安装的信任链：索引决定「有什么」→ 下载后校验索引声明的 SHA-256 → 同一安装器落盘 → 审批屏（人勾能力清单）决定「能做什么」。索引被篡改的后果是「下载与声明不符、被拒绝」，不是代码执行。air-gapped 部署可设**空**恢复旧行为（不发现、不出站） |
| `PLUGIN_INDEX_TIMEOUT_SECONDS` | `5` | 单次拉取索引的超时，范围 `0.5..15`。短是刻意的：这次拉取发生在运维正等插件页渲染的时候，慢索引等同于坏索引，页面显示「无法发现」并保持可用 |
| `PLUGIN_INDEX_TTL_SECONDS` | `900` | 索引缓存时长，范围 `60..86400`。十五分钟：反复打开插件页不会去打别人的服务器，同时一个刚被封禁的版本能在同一次会话里显示出来 |
| `PLUGIN_INDEX_REQUIRE_SIGNATURE` | `true` | 一键安装要求索引带有效分离签名（`index.sig.json`，Ed25519）。digest 只证明「下载包与索引声明一致」，签名才证明「索引本身是维护者发布的」——否则改索引的人可以声明自己的 digest。无签名 → 409 并说明原因；**发现**与**手工上传 zip** 不受影响（后者的语义本来就是「我手上有这份字节」，且仍需人工审批）。详见 `docs/plugin-index-signing.md` |
| `PERSONA_GROWTH_ENABLED` | `true` | 允许模型改写人格卡并**立即生效**，不经过人工批准。每次写入前落一个不可变版本，面板可按版本回滚；只允许改 `system_prompt`、`style`、`banned_words`、`max_reply_chars`，身份字段与开关永不可写。关掉后成长接口直接拒绝，历史版本仍可读 |
| `PERSONA_GROWTH_MAX_CHARS` | `2000` | 单张卡渲染后的字符上限，范围 `200..20000`。超出通常意味着模型在倾倒上下文，而不是人格变具体了 |
| `PERSONA_GROWTH_PER_HOUR` | `6` | 每张卡每小时允许的模型写入次数，范围 `1..60`。起点版本与人工回滚不计入额度，否则第一次成长就会把额度占满 |
| `SELF_NOTES_LIMIT` | `40` | L4 selfNote 保留条数，范围 `1..200`。同句只刷新时间不新增，超出按 `updated_at` 淘汰最旧的一条 |
| `COMPACTION_IDLE_MINUTES` | `30` | 会话安静多少分钟后才有资格压缩，范围 `0..1440`；`0` 表示关闭。与 `COMPACTION_TOKEN_THRESHOLD` 同时满足才触发 |
| `COMPACTION_TOKEN_THRESHOLD` | `6000` | 估算上下文达到多少 token 才值得多花一次模型调用，范围 `0..200000`；`0` 表示关闭 |
| `DREAM_ENABLED` | `false` | **Dream 记忆提炼**：闲置折叠前对将被折叠的轮次跑一次模型提炼（LIGHT 槽），把内容蒸馏进 L2 再折叠——「先写记忆、再压缩」。提炼失败不阻断折叠；所有提炼行过 vet 守卫 |
| `DREAM_MAX_CALLS_PER_DAY` | `12` | Dream 每日模型调用上限（SeekMemory 的 Dream 预算模板）。内存计数，重启清零；超限跳过提炼、折叠照旧 |
| `TIMELINE_WINDOW` | `10` | 注入「近期事件」的条数上限，范围 `1..50`。时间线只记事件摘要，不复制消息正文 |
| `SHUTDOWN_GRACE_SECONDS` | `10` | 关闭时等待适配器与后台任务收敛的秒数，范围 `1..120`。超时后进程照常退出，避免一个卡住的读循环让每次重启都像挂死 |
| `ENABLE_RUNTIME` | `true` | 关掉则只提供 HTTP API |
| `ENABLE_BUDGET` | `true` | 额度账本默认开启（¥500/期、¥100/笔的保守上限），设 `false` 可完全移除 `/budget` 命令族 |
| `BUDGET_REQUIRE_DISTINCT_APPROVER` | `true` | 需第二位审批人；单 owner 部署可显式设 `false`，但审批退化为确认框，事件与审计都会标 `degraded` |
| `ENABLE_BILIBILI` | `false` | 可选能力，默认关闭 |
| `BILIBILI_LIVE_ROOMS` | 空 | 关注的直播间号，逗号分隔（`live.bilibili.com/22612345` 里最后那串数字）。空 = 不轮询。非数字项会被丢并记一条日志 |
| `BILIBILI_LIVE_SESSIONS` | 空 | 开播/下播播报到哪些会话，逗号分隔的会话键（`onebot11:group:123`）。**显式写键**是因为播报由宿主发起，没有请求可以继承目标；这也避免它变成向所有群的广播 |
| `BILIBILI_LIVE_INTERVAL_MINUTES` | `5` | 轮询间隔（1–60 分钟）。直播状态不会按秒变化，而每次轮询都花账号的请求预算（`BILIBILI_RATE_PER_MINUTE`） |
| `BROWSE_ALLOW_HOSTS` | 空 | 允许读取公开页面的域名，逗号分隔；**空 = 拒绝一切**。可写 `.example.com` 覆盖子域 |
| `BROWSE_MAX_BYTES` | `524288` | 单个页面响应体硬上限 |
| `BROWSE_TIMEOUT_SECONDS` | `10` | 页面与 robots.txt 的读取超时 |
| `BROWSE_ROBOTS_TTL_SECONDS` | `3600` | 每个域的 robots.txt 内存缓存时长 |
| `NOTIFY_SESSION_KEY` | 空 | 审批事件推送到的 `adapter:scene:target` 会话；空则关闭 QQ 通道 |
| `NOTIFY_WEBHOOK_URL` | 空 | 审批事件 Webhook 地址；空则关闭该通道 |
| `NOTIFY_WEBHOOK_SECRET` | 空 | HMAC-SHA256 签名密钥，`SecretStr`，永不进头 / 日志 / 审计 |
| `TOOL_COMBINATION_APPROVAL_TIMEOUT_S` | `30` | 同一轮内读取类 + 出站类工具组合等待 owner 在面板/移动端确认的秒数；拒绝、超时、取消均按未批准处理（fail-closed），仍受单轮工具预算限制 |
| `QZONE_VIA_PROTOCOL` | `false` | 空间能力总开关。官方机器人无空间接口，开启即表示接受个人号协议端的风控 / 冻结风险 |
| `QZONE_API_URL` | 空 | 操作者自己的 OneBot 兼容 HTTP 端点基址，不会被自动发现 |
| `QZONE_ACCESS_TOKEN` | 空 | 该端点的 Bearer token，`SecretStr`，只留在宿主 |
| `STREAM_REPLY` | `true` | 边生成边发。仅在适配器声明 `PROGRESSIVE` 时生效（目前只有 OneBot v11）。关掉则等整段回复生成完才发，首字延迟 = 总延迟 |
| `HISTORY_TURNS` | `16` | 回放进提示词的历史条数。调大会让上下文更容易超出预算，从而在每次回复前多一次摘要调用 |
| `MAX_PROMPT_TOKENS` | `6000` | 提示词硬上限。超出时压缩器会折叠历史（**多一次模型调用**），这是「回复慢」最常见的成因 |
| `COMPRESSION_RESERVE_FOR_REPLY` | `1200` | 预算里预留给回复的空间。回复经常被截断就调大；provider 上下文紧张、折叠过于频繁就调小 |
| `COMPRESSION_EXTRACTION` | `true` | 摘要仍超预算时的关键事实抽取层（纯正则，无模型调用）。嫌事实块冗余可关 |
| `COMPRESSION_IMAGE_SHRINK` | `true` | 把更早的图片附件替换为缓存文字描述（免费省 token）。只在排查视觉问题时关 |
| `MAX_EMBEDDING_CHARS` | `2000` | 送去嵌入的最长字符数。超长文本各家行为不一致（截断/报错/换维度），在这里截断让行为可控且可复现 |
| `MAX_RECALL_ITEMS` | `20` | 单次召回条数上限。召回内容会进入**后续每一轮**提示词，这是成本的上界 |
| `USER_QUOTA_CALLS` | `30` | 单个用户每窗口的模型调用上限。限流此前只统计「被拒绝的动作」，不管正常高频对话 |
| `USER_QUOTA_WINDOW_SECONDS` | `300` | 上述配额的时间窗口（滑动窗口，不是固定窗口） |
| `USER_QUOTA_NOTICE` | 见下 | 超配额时回复用户的固定话术。静默会让人以为机器人坏了 |
| `BREAKER_THRESHOLD` | `3` | 连续多少次「全部提供方失败」后才暂停模型调用。设为 1 会挡住流式空内容后的正常回退 |
| `MAX_INFLIGHT_HANDLERS` | `32` | 单个适配器同时处理的消息数上限。**超限丢弃而不是排队**：排队会让之后每条回复都背上积压延迟，且每个等待的消息仍占一个任务。`0` 关闭上限。被丢弃的 @ 消息会回一句 `BUSY_NOTICE`，普通群聊消息静默丢弃 |
| `HANDLER_TIMEOUT_SECONDS` | `60` | 单条消息从开始处理到放弃的总时限。超时即取消该任务并写审计；已发出的部分回复不回收。略高于一次最坏模型调用加一次重试，因此触发即代表「卡住」而非「慢」。`0` 关闭 |
| `BUSY_NOTICE` | `忙不过来啦，稍后再试一次` | 因上限被丢弃的 @ 消息收到的回复。**沉默不是可接受的回答**：在成员看来，被无视的 @ 和机器人挂了没有区别。设为空字符串则连 @ 也静默丢弃 |
| `BREAKER_BASE_SECONDS` | `15` | 暂停的首次时长，之后按指数增长 |
| `BREAKER_MAX_SECONDS` | `300` | 暂停时长上限 |
| `OUTBOUND_CONNECT_TIMEOUT` | `5` | 建连超时（秒），**与读取超时分开**。合并成一个值时，一个挂掉的端点要耗掉整段生成预算才触发故障转移 |
| `OUTBOUND_READ_TIMEOUT` | `60` | 读取超时（秒）默认值。Provider 在 `providers.yaml` 里配了 `timeout` 时以它为准 |
| `OUTBOUND_WRITE_TIMEOUT` | `10` | 发送请求体超时（秒） |
| `OUTBOUND_POOL_TIMEOUT` | `5` | 连接池满时等待空闲连接的时长（秒）。短是刻意的：排在池后面一分钟和挂死无法区分 |
| `OUTBOUND_MAX_CONNECTIONS` | `32` | 出站并发连接上限（所有主机合计）。不设上限时，一个热闹的群会为每条并发回复各开一条连接 |
| `OUTBOUND_MAX_KEEPALIVE` | `16` | 保留的空闲连接数。让同一会话里两条消息之间能复用连接与 TLS 会话 |
| `OUTBOUND_KEEPALIVE_EXPIRY` | `30` | 空闲连接保留秒数 |
| `OUTBOUND_MAX_REDIRECTS` | `3` | 允许的重定向跳数。**默认不自动跟随重定向**，每一跳都要重新校验目标 |
| `OUTBOUND_USER_AGENT` | `soapbot/0.1 (+https://github.com/soapbot/soapbot)` | 出站 UA。默认值标识的是库而不是部署，会让本机器人的流量在提供方的滥用看板上和任何 httpx 客户端无法区分 |
| `MODEL_ERROR_NOTICE` | 见下 | 所有提供方不可用时回复用户的降级话术 |
| `MODEL_SESSION_TOKEN_BUDGET` | `0` | 单个会话允许累计的模型 token 上限；`0` = 不限。超限后不再调用模型、回一句降级话术并写审计。计数是近似值（prompt 用压缩器估算、completion 用 provider 报的用量，流式无用量时按长度估算），**换一个会话就重新开始一份预算**——它约束一次对话，不是整个部署 |
| `MODEL_DAILY_TOKEN_BUDGET` | `0` | 整个部署每天允许累计的模型 token 硬上限；`0` = 不限。计数落盘在 `data/llm-usage.json`，**换会话、重启、崩溃都不会重置**；用完即停止调用模型并回一句固定话术，面板「额度」页显示今日已用/剩余。同样按 token 计（不换算货币） |
| `TRACE_PERSISTENCE` | `true` | 把紧凑的轨迹元数据（trace_id、总耗时、最慢阶段、halt 原因）批量写入 SQLite，重启后仍可查。**只存摘要**：无正文、无回复分片、无逐阶段列表。关掉退回纯内存环，`/api/pipeline/traces/history` 返回 503 而不是空历史 |
| `UIA_ENABLED` | `false` | 允许**只读** UI Automation 控件树（`soapbot uia list` / `soapbot uia tree <序号>`）。与 `SCREEN_ENABLED` 分开：能看像素不等于能枚举控件。仍需 `SCREEN_DEDICATED_MACHINE` 等于本机名，且窗口在 `UIA_WINDOW_ALLOWLIST` 里；固定上限 depth 4 / 200 节点 / 名称 120 字符；不做任何注入 |
| `UIA_WINDOW_ALLOWLIST` | 空 | 允许读取的窗口：标题或可执行文件名的子串，逗号分隔，大小写不敏感；空 = 一个都不允许。`soapbot uia tree` 只能读过滤后列表里的窗口 |
| `BACKUP_PASSPHRASE` | 空 | 可选：给备份归档做静态加密的口令（≥12 字符）。设置后 `backup create` 写 `.zip.enc`（scrypt + AES-256-GCM），`restore`/`verify` 需要同一口令。只从环境变量读，不落盘、不入归档、不上传；默认空 = 明文 zip。保护的是离开主机的副本，不是已攻陷的运行中主机 |
| `TRACE_RETENTION_DAYS` | `180` | 这些行的保留天数；`0` = 不过期（只适合由外部对数据库文件做保留）。删除按写入时间而不是事件时间，时钟漂移不会让某一行永久留存 |
| `VOICE_ENABLED` | `false` | 入站语音转写。需要 Provider 声明 `transcribe` 槽位 |
| `VOICE_TTS_ENABLED` / `VOICE_TTS_VOICE` | `false` / `zh-CN-XiaoxiaoNeural` | 回复转语音。需要 `pip install -e ".[voice]"` |
| `VOICE_ALLOW_HOSTS` | 空 | 允许下载音频的内网主机，逗号分隔。**同机部署 NapCat 必须配**，见下 |
| `VOICE_MAX_BYTES` / `VOICE_LANGUAGE` | `8388608` / `zh` | 单条音频上限与转写语言提示 |
| `NAPCAT_WS_PORT` | `3001` | 协议端 OneBot WebSocket 端口。面板自己起容器时绑这个端口，扫描/连上时也用它 |
| `NAPCAT_HOME` / `NAPCAT_WEBUI_TOKEN` | 空 | 手工安装的 NapCat 才需要：前者指向它的目录（从中找 `webui.json`），后者直接给 token；容器方案的路径自动发现 |
| `DEFAULT_LOCALE` | `zh-CN` | 机器人**对群里说话**的语言（拒绝文案、语音标签）。不影响面板，面板按浏览器语言走；人格卡可用 `locale` 逐群覆盖 |
| `LOG_LEVEL` / `LOG_JSON` | `INFO` / `true` | `LOG_JSON=false` 便于人读终端 |

OneBot 11 网关（阶段二）用五个变量：

| 变量 | 默认 | 说明 |
|---|---|---|
| `ONEBOT_GATEWAY_ENABLED` | `false` | 是否把官方机器人暴露给 OneBot 11 客户端 |
| `ONEBOT_GATEWAY_HOST` | `127.0.0.1` | 监听地址；默认只回环 |
| `ONEBOT_GATEWAY_PORT` | `6700` | 监听端口 |
| `ONEBOT_GATEWAY_PATH` | `/onebot/v11/ws` | 文档与客户端约定的路径（鉴权在握手后按 token 判断，不按路径） |
| `ONEBOT_GATEWAY_TOKEN` | 空 | 客户端必须携带的 Bearer token；**为空时网关拒绝启动** |
| `ONEBOT_ALLOW_QUERY_TOKEN` | `false` | 是否接受 `?access_token=` 形式的 token（网关与 OneBot 桥的反向监听共用）。默认只认 `Authorization` 头：完整 URL 会进代理日志、CDN 缓存与历史记录；只有无法设置头的实现才打开 |

聊天存档有三个端开关，决定 `/api/chat/*` 是否存在；第四个决定这些端能不能**对话**：

| 变量 | 默认 | 说明 |
|---|---|---|
| `CHAT_WEB_ENABLED` | `true` | 浏览器端；唯一常开的入口，因为它同时是验证存档是否正确的工具 |
| `CHAT_APP_ENABLED` | `false` | Flutter 手机端可以访问聊天接口 |
| `CHAT_DESKTOP_ENABLED` | `false` | 桌面壳可以访问聊天接口 |
| `CHAT_TALK_ENABLED` | `false` | 允许被授权的账号在网页/手机端与机器人**对话**（`POST /api/chat/messages`） |
| `CHAT_UNIFIED_ENABLED` | `false` | **统一会话**：已绑定 QQ 号的账号，其 QQ 私聊落进同一个 `web:private:account-<id>` 会话（绑定在第 15 页由 owner 设置） |
| `SCREEN_ENABLED` | `false` | **看屏幕**（只看不碰）：机器人可以看「专用工作机」的画面。双门之一，还需下一项声明 |
| `SCREEN_DEDICATED_MACHINE` | 空 | 专用工作机的主机名（`hostname` 命令输出）。**空 = 没有任何机器被声明**，看屏幕永远拒绝——这是物理隔离声明，只写给你专门给 bot 用的那台机器 |
| `SCREEN_FRAMES_MAX` | `6` | 单次抓帧上限（1–6），多帧自动拼成一张网格图 |
| `SCREEN_CAPTURE_INTERVAL_MS` | `500` | 同一次抓帧内相邻两帧的间隔，让模型看到变化而不是 N 张相同的图 |
| `CONTROL_ENABLED` | `false` | **碰屏幕**（键鼠注入，控制面第二阶段）：机器人可以在专用工作机上执行点击/键入/按键/滚轮。复用与抓屏相同的双门（`SCREEN_ENABLED` + `SCREEN_DEDICATED_MACHINE`），另需本开关单独打开 |
| `CONTROL_HOLD_MINUTES` | `15` | 授权窗默认时长（分钟）：owner 签发后注入动作只在该窗口内可用，窗口外一律拒绝 |
| `CONTROL_HOLD_MAX_MINUTES` | `60` | 授权窗上限（分钟）：签发时超出的请求被钳制；窗口只存内存，进程重启即失效 |
| `BILI_COOKIE` | 空 | B 站登录 Cookie（`SESSDATA=...`），供插件的 `bilibili` 能力使用；宿主持有并在请求时注入，不进日志/审计。**这是凭据**，泄露等于交出 B 站账号，只在本机或容器挂载文件里配置。写面另需其中的 `bili_jct`（CSRF） |
| `BILI_WRITE_ENABLED` | `false` | **以你的账号说话**：放开 `bilibili.write`（评论/动态/点赞/投币）。三重门——本开关、插件获批 `bilibili_write`、Cookie 含 `SESSDATA` 与 `bili_jct`；每次真正写还要 `confirm=true`。每动词有最小间隔、每小时与每日硬上限（持久化在 `data/bilibili-write.json`），风控立即停 |

三个端开关全关时 `/api/chat/*` 返回 **404 而不是 403**：这个部署里就像没有这些路由。
`CHAT_TALK_ENABLED` 单独控制发送端点，关掉时它同样 404。开启后也不是「能登录就能聊」：
账号需要在第 15 页被授权自己的会话（`web:private:account-<id>`），每条消息都走与 QQ
消息相同的管线门禁（注入检测、按适配器限频）。`CHAT_UNIFIED_ENABLED` 再进一步：在第
15 页把 QQ 号绑定到账号后，该 QQ 号的私聊落进同一会话，四端共享一份连续对话——信任链
是 owner 绑定 + 该开关 + 既有 membership 三重，缺一即回到旧隔离。改这些开关要重启
进程——web 适配器在启动时注册。手机端与桌面壳默认关闭，是因为它们是装到别人设备上的
二进制，默认能读存档不合适；开启等于所有者明确同意。账号本身由邀请码创建，首个所有者
用面板的一次性 bootstrap token 建立（`POST /api/accounts/owner`）。开关的完整语义见
[`chat-archive.md`](./chat-archive.md)。

看屏幕是能力面里最贴隐私的一个，因此是「双门」设计：`SCREEN_ENABLED` 与
`SCREEN_DEDICATED_MACHINE` 必须同时成立（flag 开 + 当前主机名与声明一致），缺一即拒绝
且拒绝原因是一个短 token。帧只进模型上下文，不落盘、不进审计、插件拿不到位图；四端
可用 `/look [帧数]` 触发。抓屏依赖可选安装：`pip install 'soapbot[screen]'`。第二阶段
（键鼠注入）已落地：`CONTROL_ENABLED` 打开后，owner 经面板或 `/act-grant [分钟]` 签发
授权窗（默认 15 分钟、上限 60、只存内存、重启即失效），窗内四端 `/act click 120 300`
这类动作才会执行——急停仍然高于一切，门禁链逐项见
[autonomous-capabilities-design.md](./autonomous-capabilities-design.md)。

急停开关不靠配置：四端发 `/panic [原因]` 或面板安全页一键拉闸，都会写
`data/control_kill.switch`——门禁每次现读这个文件，急停优先于一切 flag，文件损坏仍
视为已停。**恢复**只有两条路：面板安全页（owner + Token 凭据）或亲手删掉那个文件；
聊天侧没有恢复命令。每次看屏幕操作（成功或被拒）都进操作日志，面板安全页实时可见。

> `NAPCAT_*` 是历史命名：它们指的是「协议端 WebSocket 端口 / 目录」，在官方机器人
> 路线上不使用。官方机器人的 AppID/AppSecret 写在 `config/adapters.yaml` 的
> `kind: qq_official` 条目里，AppSecret 建议引用环境变量（例如 `env:QQ_BOT_SECRET`），
> 不要把明文写进 YAML。
>
> 自备协议端用 `kind: soapbot_protocol`：`ws_url` 默认必须指向回环、`access_token`
> 必填；契约与一致性套件见 [protocol-contract.md](./protocol-contract.md)。

> 列表型变量支持三种写法：`123,456`、`123;456`、`["123","456"]`。
> 早期版本只接受 JSON，用逗号会以一条不说明正确语法的 `SettingsError` 启动失败。

> **`VOICE_ALLOW_HOSTS` 为什么必须显式配。** 音频 URL 由群成员给出，服务器带着自己的
> 网络位置去取，所以默认只允许公网地址（防 `169.254.169.254` 这类元数据端点）。但
> NapCat 从**它自己的 HTTP 端口**提供语音文件，同机部署下 `record.url` 就是
> `http://127.0.0.1:3000/...`——严格规则会把每一条语音都拒掉，而且是静默降级成
> `[语音]`。因此内网媒体端点要由运维在 `.env` 里指名：
>
> ```bash
> SOAPBOT_VOICE_ALLOW_HOSTS=127.0.0.1
> ```
>
> 默认留空是刻意的：让「信任一个内网地址」成为一次显式、可审计的决定，而不是藏在
> 代码里的隐含假设。白名单只豁免地址判定，不豁免协议——`file://` 仍然被拒。

---

## 依赖清单

运行时（`requirements.txt` 与 `pyproject.toml` 由 `make check-deps` 校验一致）：

| 依赖 | 用途 |
|---|---|
| `fastapi` + `uvicorn[standard]` | HTTP API 与控制台托管 |
| `pydantic` + `pydantic-settings` | 校验模型与配置解析 |
| `sqlalchemy[asyncio]` + `aiosqlite` | 异步 ORM 与 SQLite（含 FTS5） |
| `httpx` | 调用模型端点与 B 站 API |
| `websockets` | OneBot v11 的 WebSocket 客户端 |
| `pyyaml` | 配置与插件清单（用 `safe_load`） |
| `pillow` + `numpy` | 图片预处理；向量 BLOB 与余弦计算 |
| `pyjwt` | 控制台会话令牌 |
| `cryptography` | Fernet 加密 Provider 密钥 |
| `croniter` + `apscheduler` | 插件 cron 表达式与周期调度 |

可选与开发：

```bash
pip install -e ".[qq-official]"   # qq-botpy：仅 QQ 官方适配器需要
pip install -e ".[precision]"     # tiktoken：更精确的 token 计数
pip install -e ".[voice]"         # edge-tts：回复转语音（入站转写不需要它）
pip install -e ".[dev]"           # pytest / ruff / mypy / respx
```

> `structlog`、`watchdog`、`python-multipart` 已从依赖中移除：代码里没有任何引用。
> 依赖清单是审计面的一部分，留着它们会让评审者以为项目具备实际不存在的功能
> （结构化日志、热监听、multipart 上传）。插件上传改收原始请求体，因此不需要
> `python-multipart`。
>
> `edge-tts` 曾因「语音合成不存在」被一并移除。语音现在存在了，所以它回到了
> **可选** extra 里，而不是默认依赖：它是一个大多数部署永远不会调用的厂商网络
> 客户端，放进默认集只会让「pip install 就能跑」为单个功能变重。

---

## 边界与可观测性

这一组决定「谁可以改状态」以及「日志里留下什么」，默认值都按严格一侧选。

| 变量 | 默认 | 说明 |
|---|---|---|
| `SOAPBOT_STRICT_LOOPBACK_AUTH` | `true` | 回环客户端可以读，但任何写操作都要有效凭据。关掉它等于恢复「本机即管理员」的旧行为，只应在测试里出现；`tests/conftest.py` 就是这么做的，认证边界本身由 `tests/test_auth_cookie.py` 在严格模式下验证 |
| `SOAPBOT_TRUSTED_HOSTS` | 空 | 额外的 `Host` 头取值，逗号分隔。免凭据的本机读取还要求 `Host` 指向本机（`127.0.0.1` / `localhost` / `::1`）——DNS rebinding 能让外部页面发出真正的本机连接，只是 `Host` 写着攻击者的域名（审计 S-AUTH-10）。只有**同一台机器上**用反代以域名访问面板时才需要登记那个域名；带凭据的请求不走这条判断，登录后照常可用 |
| `SOAPBOT_COOKIE_SECURE` | `false` | 放在 HTTPS 反代后面时设为 `true`。本地纯 HTTP 打开时设 `true` 会让浏览器不回传会话 Cookie，表现为「登录没反应」 |
| `SOAPBOT_PUBLIC_ORIGIN` | 空 | 反代部署时写浏览器实际访问的源，例如 `https://bot.example`（scheme + host + 可选端口，**不能带路径**）。Cookie 写操作的 `Origin` 校验只信任回环源与这一项；留空等于「只信回环」，此时反向代理部署的每次写都会 403。旧实现拿 `Origin` 主机名与请求自己的 `Host` 头比较——那个值来自请求本身（CVE-2026-48710 的形状），是攻击者可以两边都写的等式 |
| `SOAPBOT_STRICT_STARTUP` | `true` | 已启用的适配器构造失败就在启动阶段中止，而不是几小时后表现为「连不上」。面板专用、允许可选适配器坏掉也要起服务的部署才设 `false` |
| `SOAPBOT_SLOW_CALL_MS` | `3000` | Provider 调用超过这个毫秒数才记 WARNING；低于阈值记 DEBUG。每次成功调用都记 INFO 会让真正慢的那一次淹没在数字里 |
| `SOAPBOT_MAX_REGEX_INPUT_CHARS` | `20000` | 任何跑在用户或运维输入上的正则，匹配前先按这个长度截断。标准库 `re` 没有超时参数，这是不加依赖时唯一可验证的上界 |
| `SOAPBOT_MAX_INCOMING_CHARS` | `8000` | 单条入站消息渲染后的总字符上限，超出部分截断而不是丢弃。下游每一段（注入筛查、召回、拼 prompt）的耗时都与这个长度成正比，没有上限时一条 5 MB 的粘贴会让整组消息排队 |
| `SOAPBOT_MAX_SEGMENTS` | `64` | 单条消息的段数上限。OneBot 允许客户端发任意长的数组，每段都会被渲染、筛查、落库各走一遍 |
| `SOAPBOT_MAX_SEGMENT_CHARS` | `4000` | 单个文本段的长度上限，防止一段巨长文本藏在很小的段数里 |
| `SOAPBOT_MAX_JSON_DEPTH` | `32` | 解析不可信 JSON 前的嵌套深度上限。`json` 本身是递归的，几千层 `[[[[` 会抛 `RecursionError`——它不是 `ValueError`，绕过所有 `except JSONDecodeError`，把解码所在的协程直接打死 |

`SOAPBOT_STRICT_LOOPBACK_AUTH` 与 `SOAPBOT_COOKIE_SECURE` 是安全边界，不是性能旋钮：
前者不能靠环境变量随手关掉来获得「方便」，后者设错会直接导致无法登录。两项的当前值都
能在 `POST /api/auth/status` 与 `soapbot doctor` 里核对。
