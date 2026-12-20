# 交付就绪评估 v2

> 本文替代 `delivery-readiness-assessment.md` 的结论部分。旧文保留为历史记录：
> 它记录的是「内核扎实但仓库为零提交」那一刻的状态，删掉会让之后的人无法判断
> 哪些问题是曾经存在过的。

**当前状态**：可 clone、可安装、可运行、可升级；本机（Windows）`3337 passed, 31 skipped`；
CI 各平台的 skip 数不同（平台专用用例），总数以本机为准，job 日志里是各平台自己的数字；CI 六个
必需检查全绿（`backend` 两个平台、`frontend`、`desktop`、`package`、`review`），另有两个
按需 job：`desktop-bundle`（`workflow_dispatch`）出 Windows 安装包；**发布不在 CI**——更新签名私钥不进 CI，发版在本机签名后手工 `gh release create`（见 `docs/desktop-signing.md` §六）。

> 上一版此处写着「ubuntu 因一个偶发用例失败」，并把它归因于重启竞态。**那个判断是错的**，
> 修正记录留在这一节里，因为「当时为什么看错」比结论本身更有用：
>
> 失败现象是 `WorkerCrashedError: plugin worker echo died (code=1)`——新 worker 成功报告
> 5 个命令，12ms 后死于第一次调用。真因是子进程给自己设的 `RLIMIT_NPROC = 64`：它按
> **真实 uid 全系统**计数，而且把**线程**也算进去。CI runner 上整个账号共享这份配额，
> worker 第一次 `run_in_executor` 创建读帧线程时就可能撞上 `can't start new thread`，
> 异常逃出主循环 → 进程以 1 退出。账号当时有多忙决定了它是「偶发」还是「必现」，这正是
> 它看起来随机的全部原因；而 `RLIMIT_NPROC` 是 POSIX 专有，Windows 任务永远看不到。
>
> 为什么查了这么多轮：子进程的 stderr 只进了 DEBUG 日志，而 Python 在未捕获异常退出时
> 恰好只把 traceback 写到 stderr——唯一能解释failure的那行被丢了，宿主只剩一个数字。
> 现在 worker 保留最近 40 行 stderr（脱敏），崩溃消息与 ERROR 日志都带上它；读循环里
> 的环境性失败也会变成一帧 `fatal` 上报，而不是静默退出。
>
> 同样的错误还有第二处：`RLIMIT_AS = 256 MiB` 计的是**虚拟**地址空间，裸 CPython 在跑
> 任何插件代码前就已占用数百 MB，于是连一个 8MB 线程栈都可能放不下。已提到 512 MiB，
> 并在 `isolation.py` 里定义为唯一常量，避免loader/supervisor/runner 三处再次漂移。

---

## 一、这一轮新增了什么

### 1. 分句渐进发送（流式）

QQ 没有消息编辑接口，OneBot v11 与官方 API 都不提供，所以「气泡里逐字刷新」在这个
协议上无法表达。能用的是**多条消息**。因此这里的流式定义为：模型还在生成时，第一句
完成就发出去，后续按节奏跟上。

三条规则是**强制**的，不是期望：

| 规则 | 为什么 |
| --- | --- |
| 在 `。！？…` 与 `. `（句点后跟空格）切分 | 中文无词间空格，句号无歧义；英文必须要求后续空格，否则 `3.14`、`example.com` 会被切成两条消息 |
| 单句超过字符预算时在最近的逗号/空格处切 | 模型偶尔不写句号 |
| 累计超过 `first_packet_deadline` 仍无完整句，就把已有内容发出去 | 否则慢模型的「首条消息延迟」等于「总延迟」，流式的唯一收益归零 |

**失败策略**（半句话发出去就收不回来）：provider 在**首句之前**挂掉 → 回落为普通
单条调用；**首句之后**挂掉 → 保留已发送的片段并记录中断，而不是再补一条完整答案。

开关：`SOAPBOT_STREAM_REPLY`（默认关）。默认关的理由是它会改变群里收到的消息**条数**，
这是行为变更，应由运维主动打开，而不是部署后自己数出来。适配器还必须声明
`Capability.PROGRESSIVE`，官方 QQ 的被动回复窗口不允许第二条消息，因此不支持者自动
退化为单条。

控制台「09 流水线追踪」已可读取 `chunks` 与 `stream` 字段（首 token、首发送、中断标记）。

### 2. 插件市场：安装 ≠ 批准

这是本轮最关键的边界。若上传即批准，「上传一个文件」就成了完整的提权路径。

`plugins/installer.py` 只落地字节，**从不写批准记录**，并且每种恶意包都对应一条防线：

| 攻击 | 防线 |
| --- | --- |
| `../../etc/cron.d/x` | 每个解压路径规范化后必须落在目标目录内，越界即拒 |
| 绝对路径 `/etc/passwd` | 直接拒绝 |
| 符号链接指向树外 | 拒绝 symlink 条目 |
| zip 炸弹 | 按**实际写盘字节**计数（不信任头部声明），超限即中断 |
| 海量小文件 | 解压前先查条目数上限 |
| 清单不在单层根目录 | 拒绝，不猜布局 |
| 包内两个 `plugin.yaml` | 拒绝 |
| 先装后改清单提权 | 批准以 `manifest_digest` 为准，摘要由服务端从落盘字节重算 |
| 中断留下半个目录 | 先解压到 staging，校验通过后原子移动；失败留旧版本完好 |

控制台新增第 11 页「插件市场」：上传区明确写「安装后仍需逐项批准」，能力按风险分三档
（颜色 + 文字标签，色盲可用），空状态给出 `data/plugins/` 的目录树，覆盖无法上传的场景。

### 3. MCP 工具汇入同一张工具表

两个决定偏离了「显而易见」的做法，理由都写在代码里：

1. **没有引入官方 SDK**。这里实现了实际用到的四个调用（`initialize` / `tools/list` /
   `tools/call`），走 stdio 换行分隔 JSON-RPC。MCP 服务端按定义是第三方代码，解析面越小
   越可审；为可选能力引入并锁死一棵依赖树不划算。将来若需要 sampling / roots / prompts，
   那时再换 SDK 才是对的，本模块就是那时要删的东西。
2. **MCP 工具进 `PluginToolRegistry`，不开第二条通道**。否则 MCP 工具会有自己的一份
   鉴权代码，而被忘掉的那一份就是被利用的那一份。

命令必须是 **argv 列表**并以 `execve` 启动、经 PATH 解析，永不经过 shell；配置里写成字符串
会被直接拒绝——字符串必须被切分，而切分正是引号把「读文件」变成「执行命令」的地方。
`min_role` 按服务端配置，每次请求都过滤；角色名写错按 anonymous 处理（失败即收紧）。

服务进程由 runtime 持有：重启机器人不会留下孤儿进程；某个服务起不来只降级为「没有外部
工具」，不会拖垮整个进程。`GET /api/mcp` 报告每个服务与工具数（含失败原因，因为「0 个工具」
和「服务崩了」是同一张空列表，但修法相反）。

### 4. 语音：两个方向都失败开放为文本

入站走 Provider 的 `transcribe` 槽位（与 chat/embed 同一套 router，带降级与故障转移），
出站用 `edge-tts`，作为**可选**依赖 `[voice]`——语音是单一厂商的网络客户端，绝大多数部署
永远不会调用它。

两个决定值得单独说：

**音频 URL 是攻击者给的。** 群成员发一条语音，协议交给我们一个 URL，由服务器带着自己的
网络位置去取。若不检查，「发语音」就变成了「让服务器访问 `169.254.169.254`」——云上
IAP/metadata 凭证窃取的标准手法。所以 URL 先解析、解析出的地址必须是公网（`is_global`
一次覆盖 loopback/private/link-local/reserved），且 **不跟随重定向**——否则公网 URL 可以
先通过检查再 302 到内网。

这条规则有个必须承认的例外：NapCat 从**它自己的 HTTP 端口**提供语音文件，同机部署下
`record.url` 就是 `http://127.0.0.1:3000/...`，一律拒绝等于把语音功能在最常见的部署里
关掉，且是静默降级。所以有 `SOAPBOT_VOICE_ALLOW_HOSTS`：默认空（保持严格），运维显式
指名哪个内网主机可信。把「信任一个内网地址」变成一次写在 `.env` 里、可审计的决定，
而不是一个藏在代码里的隐含假设。

DNS 解析走 `loop.getaddrinfo`，不是同步的 `socket.getaddrinfo`：后者在协程里会挡住整个
事件循环，一个慢名字就能冻住所有会话。

**失败绝不用编造的内容填补。** 转写失败 → `[语音]`（所有人可见的缺口）；合成长文本失败
或依赖缺失 → 发文本，并在日志里说明原因。让模型「猜一段语音说了什么」，等于把从没人说过
的话记在这个用户名下——比一个缺口糟得多。同理，语音段发送失败会**再发一次文本**，否则群
里收到的是一条都没有，看起来就是机器人挂了。

### 5. 多语言：只翻译给人看的话

**边界**：12 个管理页 + 第 13 页存档（含外壳、图表、对话框、阶段图）与机器人对外文案都已接通；日志与
异常堆栈保持英文。这条边界现在由测试守着，而不是由文档声明——见下文。

三处文案被翻译，其余一律不翻：

- **机器人发到群里的话**（拒绝文案、`[语音]` 标签、语音转写前缀）；
- **API 的 `detail`**，按请求的 `Accept-Language` 协商；
- **面板界面**，按浏览器 `localStorage` 持久化。

日志与异常堆栈保持英文。这不是偷懒：日志是给 `grep` 和告警规则用的，同一个事件在不同
语言下变成不同字符串，会让关键字搜索静默失效。`tests/test_i18n.py` 里有一条 AST 扫描，
专门禁止 `logger.*(t(...))` 这种写法——规则写在文档里活不过一周，写成测试才活得下去。

语言跟着**消息**走，不跟进程走：`PipelineContext.locale` 由运行时初始化、人格卡的
`locale` 字段可逐群覆盖。一个进程同时服务中英文两个群时，用模块级「当前语言」会让回复
取决于「上一条消息是谁的」。

### 6. 数据库迁移

`create_all` 只补建缺失的表，**不会改已有列**。所以「启动即可、无需 CLI 迁移」这句话在
第一版是成立的、在第一次加列时就会变成假的：老库被 `create_all` 跳过，新程序按新列查，
崩在生产环境、崩在有真实聊天记录的库上，而且没有版本号可以对照。

`memory/migrations.py` 因此存在，并守住三条：

1. **只向前，一次一步**——不存在「直接跳到最新」而跳过某一步数据修正的路径；
2. **库比程序新则拒绝启动**，报错同时给出两个版本号。继续跑等于把旧 schema 的假设写进
   新行，属于静默损坏；
3. **每一步与它的版本号在同一事务内**，中途失败则该步整体回滚、下次重跑，而不是被跳过。

`MIGRATIONS` 现在有 v2..v8 七步（`memory/migrations.py`：消息查找索引、场景层、记忆分层、
产物索引、消息状态、轨迹日志、消息 client_id），`SCHEMA_VERSION = 8`。`tests/test_migrations.py` 用 9 项覆盖「按序执行、
恰好一次、缺步报错、库比程序新时拒绝」与 v6→v7 / v7→v8 的真实迁移结果。

### 7. 系统设置页（第 12 页）

四张独立卡片，各自保存，**没有整页保存按钮**——设置彼此无关，一个按钮会暗示一个并不存在
的事务。

写入口是**封闭白名单**（语言、两个语音开关、音色），不是「任意环境变量」。`host`、
`data_dir`、`master_key`、`group_allowlist` 这类都在拒绝之列：它们改的是安全边界，
让面板 token 持有者从输入框里重画边界，等于把提权做成了表单。

保存写进 `.env`，且**只改对应行**——不整文件重写。`.env` 是运维的文件，里面有解释某个值
为何如此的注释、有本程序不读的变量；重新生成会把它们静默删掉，而运维要到下次打开文件
才发现。

最关键的一条：保存后**进程值不变**，界面显示「待重启生效」。一个看起来生效、实际要重启
才生效的开关，和「文档说有、实际没有」是同一类谎言。

### 8. 可运维面

- `GET /healthz`：存活探针（与 `/api/health` 同一事实，两个名字是因为容器 healthcheck 与
  各家反代的默认期望不同）。
- `GET /readyz`：就绪探针。只检查「让它无法工作」的事——数据目录不可写（SQLite 会先在这里
  表现出来）、请求了运行时却没构建起来、或构建了但没在跑。**不**因为某个 QQ 号离线就返回
  503，那会把控制台从负载均衡里摘掉，恰好是运维最需要它的时候。
  响应分两档：匿名调用者只拿到 `status`、`problems`（**机器可读代码**，如
  `data_dir_not_writable`）和 `startup_error_count`；带有效凭据（或部署显式信任 loopback）
  才拿到 `data_dir`、`details`（可读句子）与 `startup_errors` 列表。探针必须无凭据可用，
  而「数据目录在哪、哪个适配器/插件失败」拼起来就是这台机器的地图（S-AUTH-07）。
- `scripts/backup.py`：用 `sqlite3.Connection.backup` 取一致性快照（服务以 WAL 运行，
  `cp` 出来的库可能缺最后几条已提交的消息），含 `data/soapbot.db` + `config/` + manifest，
  先写临时文件再改名。
- `scripts/restore.py`：先读 manifest 校验 `schema_version`（高于当前程序直接拒绝，而不是
  恢复后崩在迁移上），拒绝越界条目，旧库改名为 `soapbot.db.pre-restore-<时间戳>` 而非覆盖。

---

## 二、能力对照（对标参考项目）

| 能力 | 状态 | 证据 |
| --- | --- | --- |
| 群聊对话 / 人格 / 记忆 / RAG | 已有 | 前序 wave |
| 插件能力逐项授权 + 进程隔离 | 已有 | `test_plugin_isolation` 等 |
| **流式（分句渐进发送）** | **已完成** | `tests/test_streaming_wiring.py`（14 项，含「trace 是否带上面板要读的两个字段」）；浏览器用真实 stages 生成的数据实测 |
| **插件市场（上传/校验/安装）** | **已完成** | `tests/test_plugin_installer.py`（15 项）、`test_wave4_plugin_api.py` 上传 3 项 |
| **MCP 客户端** | **已完成** | `tests/test_mcp_wiring.py`（17 项）+ `tests/test_mcp_live.py`（opt-in）；已接真实 filesystem server，14 个工具 |
| **面板内编辑 MCP 服务器** | **本轮新增** | `tests/test_mcp_write.py`（18 项）+ `test_mcp_config_api.py`（14 项）；浏览器实测「新增→diff→确认→写入→落盘」 |
| **语音（转写 + 合成）** | **本轮新增（后端）** | `tests/test_voice.py`（33 项） |
| **多语言（对外文案 + 面板全 13 页）** | **已完成** | 后端 `tests/test_i18n.py`（20 项）、面板 `test_webui_i18n.py`（8 项）；12 个管理页浏览器逐页实测中英双向切换，第 13 页存档由 `test_webui_i18n.py` 保证键齐全与「模板无中文残留」，**未做浏览器实测** |
| **系统设置页（12 页）** | **已完成** | `tests/test_settings_api.py`（20 项，含 S-AIM-08 的 MCP 错误脱敏）；浏览器实测保存→重启→生效 |
| **多用户账号 + 只读聊天存档（13 页）** | **本轮新增（后端 + 网页 + 手机骨架）** | `tests/test_accounts.py`（17 项）、`test_accounts_api.py`（13 项）、`test_chat_api.py`（12 项）；`npm run verify` 全绿并重建 `dist`；**未做浏览器实测与 Flutter 真机构建**，见 [chat-archive.md](chat-archive.md) |
| **外部仓库分析与去 AI 味规范** | **本轮新增（文档 / 工具）** | `tests/test_ai_flavor_check.py`（7 项）；两处链接拼写纠正由 GitHub API 核实，`dsh-longing` 适配为只读 `warmth-observer` 示例插件。**`Fangi8` 仍 404，待用户提供正确地址**；`ai_flavor_scan.py` 是可选自查工具，不进 CI |
| **人格卡自主字段 / 温度 / WBI 字幕** | **本轮新增** | `tests/test_persona_autonomy_warmth.py`（17 项）；修好回滚丢 `extra` 的旧缺陷。挑音色管线已实现（voice/picker.py，候选表+缓存+回退，#55）；字幕已做六条真实视频实测（aid/cid 修复，#59） |
| **QQ 空间读写能力面** | **本轮新增（默认完全关闭）** | `tests/test_qzone_surface.py`（15 项）；读写分开审批、四个白名单协议动作、写三重确认、审计零正文。**未做真实协议端联调**，官方机器人无此接口，个人号风控/冻结风险由操作者承担 |
| **手机审批页 + 可下载 debug APK** | **本轮新增（客户端 / CI）** | `mobile/test/approval_test.dart`（5 项）；CI `mobile` job 现构建 debug APK 并上传 artifact（14 天）。owner 账号可在手机上批准/驳回，member 收 403。**未做真机 / 模拟器端到端实测**；release 签名与上架仍不做 |
| **审批通知：QQ / Webhook / 手机 feed** | **本轮新增（服务端）** | `tests/test_approval_notifications.py`（13 项）；单一订阅点 + `(request_id, kind)` 幂等 + HMAC 签名 + 密钥零泄漏。三条通道默认全关，需运维逐项配置；**未做真实通道实测**，Flutter 审批页在下一阶段 |
| **公开网页浏览 + 消费提案** | **本轮新增（静态渲染）** | `tests/test_browse_proposal.py`（26 项，含 S-MSG-12 的价格来源/证据标注）；`npm run verify` 全绿。**未做**无头浏览器 / 模拟手机 JS 渲染与真机网页实测；白名单默认空，未点名域名时能力不可用 |
| **额度审批：面板决策 + 事件总线** | **本轮新增** | `tests/test_budget_events.py`（13 项）、`tests/test_budget_approval_api.py`（11 项）；`npm run verify` 全绿并重建 `dist`。默认开启、单 owner 需显式降级且事件标 `degraded`；QQ / Webhook / 手机三条通知通道**本阶段尚未接线**，见下一段 |
| **消息图片段按需能力面** | **本轮新增（宿主）** | `tests/test_plugin_media_observe.py`（16 项，含消息钩子→inbox→插件接线）；`npm run verify` 全绿并重建 `dist`。进程内与隔离形态各有路径，但**未做真实插件包（sticker-album）联调**，插件仓库不在本仓库内 |
| **面板流式观察（09 页）** | **已完成** | 三段耗时阶梯（首 token / 首句送达 / 整条回复）、分句序列、中断与截断角标；中英双语浏览器实测 |
| **上游连通性自检（doctor）** | **已完成** | `tests/test_posture.py`（63 项）；`doctor` 实跑输出 `[warn] provider.upstream`；`--probe` 为可选网络探测 |

---

## 三、未验证项（写在前面，不假装）

1. **容器已实测**（2026-10-30，真机）。`deploy_remote.py --verify` 14 项全 PASS，
   `systemctl reboot` 后容器自行回到 `Up (healthy)`、复跑仍 14/14，见
   [`deploy-layer.md` §8.2](deploy-layer.md)。静态检查（`scripts/check_deploy.py`，16 项）
   仍只证明配置里写了什么，不构成构建成功的证明——两者是不同层次的证据。
2. **真机 QQ 未接**。流式与工具链都由 mock 适配器验证；真实 OneBot 下的 5 msg/s 限频、
   被动回复窗口表现未测。
3. **香港服务器未部署**。SSH 在协议握手前被本机出向策略掐断（22 与 443 均如此，对照
   `ssh.github.com:443` 可正常握手），因此部署命令一条都没执行。

> MCP 曾在这份清单里（「只测了假服务端」）。现在接了真实的
> `@modelcontextprotocol/server-filesystem`：14 个工具、`tools/call` 读回文件内容，
> 并从面板写入后热加载成功。证据见 [`verification-matrix.md`](verification-matrix.md)，
> 复跑用 `SOAPBOT_LIVE_MCP=1 pytest tests/test_mcp_live.py`（opt-in，需联网装 npm 包）。

---

## 四、剩余工作（按建议顺序）

1. ~~容器实测~~：已完成，见 [`deploy-layer.md` §8.2](deploy-layer.md)（2026-10-30 真机
   14/14 PASS，重启自愈）。剩余的是「换一台机器复现」，不是「首次验证」。
2. **真实语音链路实测**：转写槽位由 mock provider 验证过（含 URL 拒绝与降级），但**没有接**
   真实的 STT 厂商端点，`edge-tts` 也只验证了「依赖缺失时明确报错」这一条路径。
3. **真实云端 Provider 未接**：`config/providers.yaml` 是 `providers: []`，进程没有连接任何
   上游模型端点。流式链路是用本地 fake provider 打通的（见
   [`verification-matrix.md`](verification-matrix.md)），**不是真实云端**。拿到主机地址与凭据后，
   `doctor --probe` 可以直接回答「通不通」。
4. ~~第二个迁移版本~~：已完成。`MIGRATIONS` 有 v2..v8 七步，`SCHEMA_VERSION = 8`，
   `soapbot migrate` 可手动执行（`--status` / `--dry-run` 只读）。剩余的是「在真实老库上
   演练一次」，见 [`UPDATING.md`](../UPDATING.md)。

---

## 五、如何自行验证

```bash
python -m pytest -q                 # 本机 Windows：3337 passed, 31 skipped（CI 数字随平台 skip 不同）
python -m ruff check src tests
python scripts/check_deploy.py      # 静态检查，0 阻断
python scripts/check_contrast.py    # 配色对比度
(cd webui && npm run typecheck)     # vue-tsc
(cd webui && npm run build)         # 控制台构建

# 备份 / 恢复
python scripts/backup.py --out /tmp/b.zip
python scripts/restore.py /tmp/b.zip
```
