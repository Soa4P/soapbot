# 变更记录

格式参照 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

本项目的特殊情况：0.1.0 之前的开发没有逐版本留档，因此下面把「能运行但不构成
交付物」的中间状态合并记为 `0.1.0`，并把本轮修复逐条列出。每一条都写明**原来的
错误表现**，而不是只写「修复了 X」——因为这里的缺陷几乎全部是「组件都在、线没接」，
只写结论会让人以为是从零实现，下次仍会以同样的方式漏掉。

## [Unreleased]

### 修复：第二批残余（SSE 流上限与重验降频、工具参数形状、备份口令与反向槽位释放）

- **SSE 流无数量上限且每 tick 三次查询**：每条 `/api/chat/stream` 每 1.5 s 重验一次鉴权/账户/成员（3 次 DB 查询），普通 MEMBER 登录即可开任意多标签页放大负载。现每账号最多 4 条、全局最多 200 条，超出返回 429（生成器结束即释放槽位）；鉴权重验改为每 4 个 tick 一次（最坏 6 s 发现撤销），连接建立时仍先完整校验一次。
- **工具 `parameters` 形状未校验**：上一批只限 8 KiB/可序列化；现要求必须是 JSON 对象（拒绝 list/标量）且 `allow_nan=False`（NaN/Infinity 不是标准 JSON，会让整个模型请求失败），进程内与隔离路径共用同一校验。
- **部署备份 shim 忽略已配置口令**：之前 `scripts/backup.py` 创建时不传口令、校验却读环境变量，设置 `SOAPBOT_BACKUP_PASSPHRASE` 时会写出未加密归档。现与 CLI 同源读取 `settings.backup_passphrase` 并同时传给创建与校验。
- **反向探活失败的收尾顺序**：探测失败先清槽位再关 socket（关闭握手期间新连接不会再撞 1013）；finally 先给 reader 1 秒自然结束再取消，避免打断正在派发的事件。
- **测试**：新增 `tests/test_followup2_boundaries.py`（5 项：流槽位每账号/总量上限、事件流按 cadence 重验、parameters 必须为有限 JSON 对象、加密口令经 shim 生效、反向探活先清槽）；全量 **3431 → 3436 passed / 31 skipped**（本机 Windows 口径）；`ruff check` 通过；mypy 79 条（基线 80，与 master 相同）；安全边界 95/95。

### 修复：残余边界（反向监听探活、桥异步回执、并发停机、索引版本签名覆盖与工具参数上限）

上一轮架构审查里未随 #265–#267 落地的低危残余：

- **OneBot 反向监听没有探活**：反向模式下 QQ 会话掉线时 websockets 的 ping/pong 仍通，面板一直显示健康。handler 现在把 reader 作为任务跟踪，并在静默一个存活窗口后调用真实的 `get_status` 探测；失败即关闭 socket 让运行时重拨（与正向 supervisor 同一契约）。
- **桥把「异步受理」当成失败**：适配器把 retcode `0/1/None` 都算成功，桥只认 `0/None`，收到 `1` 会抛错并让调用方重试，导致消息重复。桥改为同一成功集合。
- **`stop_all` 串行停止 worker**：每个 worker 最多等 5 s，多个忙 worker 时超出停机预算；改为并发停止。
- **重启退避只增不减**：插件稳定运行满一个重启窗口后，下一次崩溃仍背着历史上限的退避；现存活窗口满后回落到 `BACKOFF_BASE`。
- **签名不覆盖版本清单时仍采用版本**：`plugin_versions.json` 是一键安装的摘要锚点，若旧签名只覆盖 `plugins.json`，被攻陷的索引可搭配自造摘要。与 archived 同规则：不在签名覆盖范围内就丢弃并告警。
- **隔离插件 `parameters` 无体积上限**：4 MiB 的 ready 帧可把任意大的 JSON Schema 塞进每次模型请求；现隔离路径对超过 8 KiB、非 JSON 或过深嵌套的参数跳过该工具并告警（不拖垮同帧其它注册），进程内 `tool()` 同样拒绝。
- **协议端旧连接在让出槽位后仍能驱动后端**：槽位被失败推送释放或被新客户端接管后，旧连接的读循环继续把帧交给 `_on_frame`；现在每帧前核对槽位归属，不再执行已让出槽位连接的请求。
- **`runtime.drain` 两阶段各给一份超时、`_inflight` 异常未取回**：适配器排空与在途 dispatch 现共享同一个截止时间；完成回调会取回子任务异常，避免退出时 `Task exception was never retrieved`。
- **部署备份 shim 写完不校验**：`scripts/backup.py` 在创建后调用 `verify_backup`（带环境口令），失败返回非零，不再留下没人验证过的归档。
- **`SanitizeStage` docstring 与实现不符**：改为如实说明（只去零宽/双向字符、折叠空格与制表符、截断长度；ASCII 控制符不在此剥离）。
- **测试**：新增 `tests/test_followup_boundaries.py`（7 项：反向监听探活失败关 socket、桥接受 retcode 1、`stop_all` 并发、稳定后退避回落、签名未覆盖版本清单被丢弃、proxied 工具 parameters 超 8 KiB 被拒、备份 shim 校验成功）；全量 **3424 → 3431 passed / 31 skipped**（本机 Windows 口径）；`ruff check` 通过；mypy 79 条（基线 80，与 master 相同、无新增）；安全边界 95/95；IPC 审计 76。

### 修复：AI 层与生命周期边界（超时清理、摘要上界、停机预算、配置校验与 MCP 上限）

全仓只读架构审查（AI/预算/安全层 + 应用生命周期/配置/API）后逐条核实并修复：

- **`code.run` 超时容器成孤儿**：外层 `wait_for` 先到期走取消，而 `docker rm -f` 只在 `except TimeoutError` 里发、且只杀 CLI 客户端。现在任何非正常结束（超时 / 取消）都在 `finally` 里按名删容器（`asyncio.shield` 保护），超时与取消共用同一路径。
- **滚动摘要无上界**：增量折叠把新摘要拼在旧摘要后、且摘要在所有裁剪步骤被钉住——约 40 次折叠后摘要自身超过硬预算，会话此后每轮被 provider 拒收且无法自愈。折叠 prompt 本就要求模型合并新旧摘要，改为以其结果**替换**旧摘要（隔离为空时保留旧摘要），并设 1600 字硬上限；已持久化的超长旧摘要同样截断（含增量附挂路径）。
- **每日预算写盘失败炸掉已付费回合**：`charge()` 捕获 `OSError` 告警并保留内存计数，`used()` 在下一次检查时重试写盘，`snapshot()` 的 `persisted` 标出降级态；视觉描述与 LIGHT 摘要经 engine 直接调用时也计入同一日预算并在超限时跳过/拒绝。
- **`extra_note` 裸拼进系统提示**：改用 `wrap_untrusted`（当前无写入端，先框定）。
- **`parse_amount` 接受 `1e1`/`1_0`/`+5`/`.5`/`12.`**：数字形状改为严格正则（千分位或纯数字 + 最多两位小数）。
- **撤销表运行期只增不减**：`revoke()` 超过 256 条时顺手清理已过期条目（显式 `prune()` 仍只报告自己删掉的条数）。
- **流式 provider 无冷却**：流式失败改走 `_record_failure(cooldown=True)`，连续 3 次失败后进入冷却。
- **停机链路无总预算**：`_shutdown()` 以 `shutdown_grace_seconds` 为总 deadline，drain 只拿剩余时间；`runtime.drain` 并发排空各适配器（三个卡住适配器从 15 s 降到约 5 s）；取消后完成的子任务经 `add_done_callback` 从 `_inflight` 移除。
- **MCP 64 KiB 行上限**：子进程 `limit=16 MiB`、`_request` 把 `ValueError` 转 `McpError`；`close()` 先发关闭信号让在途应答等待立即中止、再限时取锁关闭（不再排在请求的完整超时后面；新请求换新信号，重载的 tools/list 不会读到旧进程），`McpManager.close` 并发关闭各服务器。
- **可写设置无下界**：`history_turns>=1`、`max_prompt_tokens>=256`、`compression_reserve_for_reply>=0`、`default_locale` 必须是已支持语言；`MemoryStore.history(limit<=0)` 夹到 1（SQLite 负 LIMIT 等于无上限）。
- **`adapters.yaml` 拼错节名静默零适配器**：`load_adapters` 拒绝未知顶层键（与 `providers.yaml` 一致）。
- **`/api/settings` 把机器布局给会员**：非 ADMIN 不返回 `data_dir`/`config_dir`/`env_file`/`startup_errors`/详情（与 `/readyz` 同口径）；`values` 返回全部可写键。
- **备份创建侧无上限且整文件读入内存**：创建改为 `zipfile.write` 流式写盘，成员超过 `MAX_MEMBER_BYTES`（恢复侧上限）时明确失败，不再产出无法恢复的归档。
- **测试**：新增 `tests/test_runtime_boundaries.py`（21 项）；全量 **3424 passed / 31 skipped**（本机 Windows 口径）、`ruff check` 通过、mypy 维护基线 80 条不变（3.12 实测 79）。

### 修复：插件子系统边界（超时取消、取消启动、cron 隔离、HTTP 流式上限与参数来源）

全仓只读架构审查（插件子系统范围）后逐条核实并修复；high 项用真实 worker 或实测复现过：

- **「超时即 kill」在生产路径不可达**：`dispatch._HANDLER_TIMEOUT` 的外层 `wait_for` 先于 worker 内层 deadline 创建，必然先到期，于是走取消而不是 `_abort`/`_kill_tree`——用户被告知超时、子进程继续跑、排队帧延后执行，挂死的 handler 让该 worker 在重载前无响应。`PluginWorker.invoke` 现捕获取消时 `shield(_abort("cancelled"))` 再上抛；`_start_unlocked` 改捕获 `BaseException`。
- **取消进行中的启动留下孤儿 worker**：`PluginWorker.start()` 等 ready 帧被取消时无清理，子进程不在 `_workers` 里、`stop_all` 杀不到且绕过 `max_workers`。现在取消同样走护盾化的 `stop()`。
- **一个永不命中的 cron 表达式拖垮后续全部插件的定时任务**：`croniter.is_valid("0 0 30 2 *")` 为 True 但 `get_next` 抛错，`run_due` 无 try，每个 tick 在该 job 处中断。现逐 job 捕获、写 `cron/block` 审计并标为不可调度（重载后重试）；加载与 `ctx.cron` 注册期实算一次 `get_next`。
- **插件 HTTP 先把整包读进宿主内存再截断**：`SafeHttpClient.fetch` 改 `client.stream()` 边读边计数，到上限即停。
- **内置 `code.run` 绕过参数来源校验**：`vet_arguments` 提到 `invoke()` 最前，内置 / 插件 / MCP 三条路径共用，`tainted_egress` 对 `code.run` 生效。
- **MCP 外部工具输出未脱敏**：`_invoke_external` 返回前过 `scrub_plugin_output` 与 canary 检查。
- **隔离注册不截断描述/用法**：`register_proxied_command`（200/100）与 `register_proxied_tool`（300）对齐进程内路径。
- **隔离启动失败不 `unregister`**：失败插件名永久占槽位；失败分支补 `unregister`。
- **看门狗正则与真实 spawn 形态脱节**：只匹配 `-I -c`，真实 argv 是 `-I <临时脚本>`；改为匹配 `soapbot-plugin-workers[/\\]worker-<16hex>.py`，自检样例同步并在测试里用真实 `worker_script_path`。
- **worker 审计钩子告警在生产级别不可见**：`log_plugin_frame` 按帧的 level 记 warning；`check_plugin_ipc.py` 的 `log.redact` 不变量指向新助手（75→76 条）。
- **畸形 URL 让 `_resource_allowed` 抛异常**：捕获 `ValueError` 返回 False（记为参数来源拒绝，不再把回合标脏）。
- **测试**：新增 `tests/test_plugin_boundaries.py`（12 项）；全量 **3403 passed / 31 skipped**（本机 Windows 口径）、`ruff check` 通过、mypy 维护基线 80 条不变（3.12 实测 79）、IPC 审计 76 条、安全边界 95/95、`check_test_gaps --strict` 通过。

### 修复：连接边界（协议端重启后的事件丢弃、未认证 NOTICE、断连清理与凭据脱敏）

全仓只读架构审查后逐条核实并修复的适配器/协议端问题。每一项都先复现再修：

- **协议端重启后机器人「装聋」**：`adapters/protocol_v1.py` 的 `_seq` 只增不重置，而协议端的
  `seq` 是进程内计数器，重启后从 1 重数；适配器把新端的头 N 条事件全判成「序号未前进」丢弃
  （N 是重启前收过的全部事件），只能靠心跳约 30 秒追平一条。现握手成功后 `_seq = 0`——序号只守
  一条连接，跨重连的重放由持久的 `_seen` 窗口去重。既有重连测试在重启前没推过消息，正好绕开。
- **端能力解析了但从不使用**：`hello_ok.capabilities` 被读进 `_end_capabilities` 后没有任何
  消费者，图片照样发给未声明 `send.image` 的端，整帧被 `unsupported_capability` 拒掉、整条回复
  丢失。`send()` 现按端声明的集合降级（文本永不降级，引用同理），`get_self()` 在端未声明
  `action.get_login_info` 时直接用握手身份，不再发起注定失败的调用。
- **未认证传输的 NOTICE 绕过守卫直达插件**：NOTICE 按设计不过流水线，`core/runtime.py`
  `_on_notice` 又不看 `transport_authenticated`，于是被传输拒绝背书的对端可以伪造 `group_id`
  驱动插件钩子（及其发送面）。现在直接拒绝并写 `authz/notice/deny` 审计。
- **OneBot 反向无 token 时回环监听被标为已认证**：`onebot11.py` 用监听地址判回环，默认绑定
  下所有连接都被信任，而 docstring 与启动警告都承诺「事件标记为未认证、被守卫拒绝」。现在
  只有**正向**回环管道保留免 token 信任。**行为变化**：`mode: reverse` + 无 token +
  `allow_unauthenticated_reverse: true` 的部署，事件将按文档所述被守卫拒绝（设置 token 即恢复）。
- **一个非对象 JSON 帧结束 reader**：`null`/`[]`/标量会走到 `payload.get` 抛 `AttributeError`，
  `sender`/`time` 类型不对则抛 `AttributeError`/`ValueError`，都被 reader 当成连接错误——一次
  畸形帧就换一次重连（反向要对端重拨）。现在先查深度再解析，非对象帧丢弃并告警，字段类型受检。
- **连接地址连同 `?access_token=` 写进日志**：`onebot11.py` 每次重连都把完整 `ws_url` 记 INFO
  日志（进面板环缓冲）。现在记录前去掉 query/userinfo。
- **`redact()` 不认复合键**：键名匹配用了 `\b`，`token=`/`api_key=` 会遮，`access_token=`、
  `refresh_token=`、`client_secret=`、`*_key=` 原样通过。现在接受以 secret 词结尾的复合键与 JSON
  引号形态；`max_tokens=`/`tokens_used=` 这类计数保持可读（secret 词必须是键的最后一段）。
- **协议端的半开客户端占着唯一槽位**：传输层 keepalive 关闭，对端无声消失时 `_ws` 不清理，
  机器人每次重连都被 1013 拒绝，直到内核放弃 TCP。现在打开 ping/pong；`_push` 遇到
  `ConnectionClosed` 立即释放槽位并转成 `RuntimeError`，`finally` 只在仍持有槽位时清理
  （否则会抹掉新客户端的连接信号）。协议端的 `received_actions` 原先无限增长并保留完整
  消息参数（含 base64 图片/语音），现在上限 64 条且超长字符串替换为长度标记。
- **OneBot 桥一次推送失败就掉线**：`onebot_backend._forward_message` 只接 `RuntimeError` 与
  契约错误，`ConnectionClosed` 不是 `RuntimeError` 的子类——soapbot 侧断开期间来一条消息，桥
  自己到运行时的连接就被报为断开。现在转发路径捕获 `Exception`（取消仍向上传播）。
- **测试**：新增 `tests/test_adapter_boundaries.py`（13 项）与 `tests/test_log_redaction.py`
  （12 项）；全量 **3366 → 3391 passed / 31 skipped**（本机 Windows 口径）；`ruff check` 通过；
  mypy 维护基线 80 条不变（Python 3.12 实测 79 条）；协议一致性 12/0/2。

### 修复：面板架构边界（身份纪元下的凭证与轮询生命周期）

一轮只读架构审查（前端）后逐条核实并修复的结构性问题：

- **revoke-all 的恢复凭证随身份纪元一起消失**：撤销全部令牌的应答会清除会话 Cookie，请求层在
  把应答交给调用方之前就触发身份纪元，KeepAlive 页面整棵重建；`SecurityView` 里组件级的
  `newBootstrap` ref 随旧实例卸载而丢失，操作员拿到一次性的恢复令牌却永远看不到。现由
  `lib/bootstrapNotice.ts` 的模块级 ref 保存并显示，任何新的登录应答由 API 客户端统一清除
  （令牌已兑换，不再留在页面上）。
- **滚动暂停监听被先卸载的页面带走**：`usePolling` 每个实例都向 `window` 添加/移除同一个
  `scroll` 监听；浏览器对相同监听去重，第一页卸载时删掉的是所有页共用的那一个，其余仍在轮询
  的页面从此不再因滚动暂停刷新。改为模块级引用计数，最后一个使用页面卸载时才移除监听并清理
  定时器。
- **ChatLoginView 停用后仍留着密码与一次性邀请码**：KeepAlive 只触发停用不卸载，离开页面后
  密码/邀请码/错误提示仍留在内存里。停用时统一清空密码、邀请码、显示密码开关与错误。
- **SecurityView 的重启轮询只在卸载时停止**：保存授权后的健康探活不响应 KeepAlive 停用，离开
  页面仍每 2 秒打 `/api/health` 最多 60 秒；等待期间的定时器也无法唤醒。改为停用时取消并唤醒
  等待中的循环，返回时若仍处重启中则用保存的基线 uptime 恢复轮询，卸载同样清理。
- **ChatView 卸载后的在途响应仍会重建 SSE/写入状态**：`isCurrent()` 只看 `viewSeq` 与
  `activeKey`，页面卸载后迟到的首屏响应仍会打开 EventSource。`isCurrent()` 纳入 `unmounted`。
- **401 把原文写回已清空的草稿**：talk 发送在途时若发生登出（清空全部草稿并递增纪元），迟到
  的 401 仍会 `parkDraftText` 把明文写回 localStorage。发送前捕获 `draftsEpochNow()`，与
  `keepUndeliveredTalk` 一样在写入前校验纪元。
- **bootstrap 失败没有可用的重试**：初始加载失败时错误放在会话内错误 ref，重试按钮绑定空的
  `activeKey` 什么都不做，侧栏还显示「暂无会话」。拆分 `bootstrapError`，侧栏与主区各自显示
  原因并提供回调 `bootstrap()` 的真正重试按钮。
- **测试**：WebUI 207 → **214 项**（`api/client.spec.ts` 10 → 11：登录应答清除恢复凭证；
  `ChatLoginView.spec.ts` 2 → 3：停用清密码/邀请码/错误；`SecurityView.spec.ts` 5 → 6：身份
  纪元卸载后重建仍显示恢复凭证；`lib/polling.spec.ts` 7 → 8：共享滚动监听跨页面卸载仍有效；
  `ChatView.ordering.spec.ts` 38 → 41：卸载后迟到首屏不建 SSE、登出清空草稿后迟到 401 不回写、
  bootstrap 失败显示原因且重试成功）；`lint`/`typecheck`/`check:i18n`/`check:api`/`build`
  通过并重建入库 `dist`；后端无代码变化（全量 3366 passed / 31 skipped）。**未做浏览器实测。**

### 修复：底层架构边界（锁生命周期、停机关闭、事件循环阻塞、事务化知识替换）

一轮只读架构审查（后端）后逐条核实并修复的结构性问题：

- **会话锁随会话永久增长**：`SessionLockManager` 用 `defaultdict(asyncio.Lock)` 为每个出现过的
  会话键保留一把锁，长期运行的机器人换过多少私聊用户/群就留下多少把。改为 `hold()` 引用计数 +
  上下文管理器，在最后一个持有者离开后删除锁对象；排队等待者仍与当前持有者严格串行。
- **停机关闭后仍在跑的 `dispatch`**：`drain()` 只等适配器与观察者，不跟踪正在执行的
  `dispatch` 任务；慢模型调用会在数据库/适配器关闭后继续写库或发消息。`BotRuntime` 现在登记
  在途任务，`drain()` 先等在途任务（超时后取消并 gather），随后才释放其余资源。
- **停机后无法重新启动**：`stop()` 清空订阅者，`start()` 之前再启动不会重新订阅适配器，
  所有事件静默丢失。`start()` 检测空订阅列表并重新 `on_event` 注册；`stop()` 同时停止并
  清空 `approval_notifier`。
- **启动失败留下半初始化的全局资源**：lifespan 只在正常退出时调 `_shutdown()`，启动中途抛错
  时调度器、适配器、MCP 客户端全部残留。启动改为 `except BaseException` 先清理再重抛。
- **环境变量写入阻塞事件循环**：配置/安全/管理 API 在 async 处理器里直接调用带线程锁与
  `flock`/`msvcrt` 的 `write_env_updates`，磁盘慢时整个事件循环停住。新增
  `write_env_updates_async()` 经 `asyncio.to_thread` 执行，四处调用点全部改用异步包装。
- **scrypt 哈希占用事件循环，邀请码兑换还在 SQLite 全局写锁内算哈希**：`create_owner`、
  `authenticate` 与 `redeem_invite` 的密码哈希/校验移到工作线程；兑换邀请码先做只读预检
  （未知/过期/已用完直接拒绝，避免白算 scrypt），哈希在写事务外完成，写事务内再次校验并消费
  邀请码（`max_uses` 竞态仍由单写锁串行化）。
- **知识库替换先删后算嵌入，失败会丢旧文档**：`ingest_document` 原来在事务内删旧行后调用
  `add_document`，嵌入阶段被取消/失败时旧文档已经没了。改为先在事务外分块与嵌入，再在单个
  写事务里检查是否存在、删除旧行并插入新块；被取消时旧内容完整保留，替换后触发 WAL
  checkpoint；`_run_checkpoint` 读取实际结果并在 `busy != 0` 时告警（此前吞掉了不完整结果）。
- **MCP 生命周期竞态与自死锁**：`McpClient.close()` 与 `_abort_handshake()` 都可能持有内部锁，
  握手失败路径在持有锁时重入 `close()` 会死锁（实测测试挂起）。拆出 `_close_locked()` 供内部
  调用；`McpManager` 增加 `_lifecycle_lock`，`ensure_tools`/`reload`/`close` 串行，重载先更新
  映射再关闭旧客户端，避免在途调用落到已关闭对象或新客户端被旧重载覆盖。
- **插件生命周期并发交错**：`PluginLoader` 的 `load`/`unload`/`reload` 无并发守卫，同一插件的
  两次重载/unload 可交错执行（先卸载后加载、重复注册）。改为按插件名各持一把锁，公共入口加锁、
  内部递归调用走无锁实现，保持单插件串行而不同插件并行。
- **唤醒词冻结在管线构建时**：`WakePolicy` 与 `StripWakeWordStage` 只在创建时读一次人设唤醒词，
  之后修改人设不生效。两者支持 provider 回调，`builder` 传入实时采集函数，策略判断与文本剥离
  都读取当前唤醒词。
- **调度器 tick 无法取消且预算清算在插件之后**：`RuntimeScheduler` 新增 `astop()` 取消并等待
  当前 tick（最多超时，超时会告警），`app._shutdown()` 改用它并保留同步 `shutdown()` 回退；
  `tick` 拆出 `_run_tick()`，把预算清扫挪到插件 cron 与直播检查之前，避免重插件拖慢后预算
  任务延后。
- **按 AI 审查再补**：`WakePolicy.wake_words_provider` 放到字段末尾（保留原位置参数顺序），
  provider 抛错/返回空列表或非字符串时回退静态词表；`dispatch` 在独立子任务中运行，
  外层被取消时同步取消子任务（未结束前保留在 `_inflight` 供后续 drain 看到），`drain()`
  超时只取消该次处理而不是承载 HTTP 响应/审计的外层请求任务，截止前循环重读集合并有界
  等待取消、仍存活时告警；
  `start()` 按适配器名追踪订阅，停机后再 `add_adapter()` 不会阻止其余适配器重新订阅；
  `create_owner` 恢复“已有账号先拒绝”的错误优先级（写事务内仍复验），`authenticate`
  在 scrypt 前释放池连接；`_format_value` 拒绝 `\r`、`\u2028`、`\u2029`、`\x85` 等
  `splitlines()` 会切分的全部行分隔符，防止经环境变量写入注入多行；mypy 3.12 下
  `memory/db.py`、`memory/store.py` 三处新增类型错误清零；lifespan 启动失败清理捕获
  `BaseException`，避免清理异常掩盖原始启动错误；`write_settings` 按 `Settings(**candidates)`
  校验后的值格式化写入（JSON `12.0`/`True` 不再落成下次启动不可解析的 `12.0`/`true`）。
- **测试**：新增 `tests/test_architecture_fixes.py` 12 项（会话锁释放与排队串行、`drain` 取消
  超时在途任务、重启重新订阅适配器、`stop` 停止通知器、环境变量写入经工作线程、邀请兑换哈希
  不在写锁内、密码哈希/校验不在事件循环线程、取消嵌入保留旧知识文档、唤醒词 provider 实时
  生效且失败回退、环境变量值拒绝全部行分隔符）；`tests/test_settings_api.py` 新增 1 项
  （规范化后的整数值写入文件）；全量 **3366 passed / 31 skipped**（本机 Windows 口径），
  `ruff check` 通过、mypy 维护基线 80 条不变。**未做浏览器与真机 E2E。**

### 修复：面板逻辑漏洞（登录 401 弹框、身份纪元绑定丢失、切换会话丢文本、草稿与流重连）

一轮只读交叉审查（前端）后逐条核实并修复的几处逻辑问题：

- **聊天登录页输错密码会弹出面板的启动令牌对话框**：`request()` 对每个 401 都派发
  `UNAUTHORIZED_EVENT`；聊天登录（`/api/accounts/login`、`/api/accounts/register`）的 401 只是
  「用户名或密码不对」，全局 401 处理器却因此打开面板的 bootstrap 对话框盖在聊天登录表单上；
  会话已过期时点退出（`/api/auth/logout` 返回 401）同样会立即弹出该对话框。处理：`client.ts`
  对这三条路径不再派发「会话过期」事件（表单自己显示原因），`handleUnauthorized` 在 `await refresh()`
  之后再次检查「主动退出」标志，避免刷新途中才确认的退出仍被弹框。
- **同一账号重新登录后，身份纪元的绑定被永久清空**：`sessionChanged()` 原先把 `bound` 置为
  `undefined`，依赖下一次状态读取来重新绑定；但若读到的是同一账号（键未变），watcher 不触发，
  `bound` 一直为空——之后真正登出时被当作「首次绑定」吞掉，缓存页不重建，上一账号的内容留下。
  改为 `rebindPending` 标志 + 监听整个 status 对象（每次读取都是新对象），同一账号的重读只消费
  标志、不重复开纪元，之后的真实变化照常开。
- **切换会话丢掉失败的 talk 文本**：气泡已标记 `send_failed` 或还在 `unconfirmed` 时切走会话，
  `openSession` 清空消息与计时器，若服务端没归档过这条，文本永久丢失。现在切走前把
  `send_failed` 的文本存入该会话草稿；`unconfirmed` 的先读一次尾部核对是否已归档，未归档才存
  （已归档的不留重复草稿）；草稿槽已有其他文字时**追加**而不是静默丢弃（`keepUndeliveredTalk`
  原先在槽被占时丢弃晚到的失败文本，一并改为追加）。
- **已保存的草稿在成功提交后没有清除**：草稿只在切换会话时写入 localStorage，提交成功后
  `NoteComposer` 只清了输入框——硬刷新会把已发出的旧文本复活成未发送输入。现在 talk / note 成功
  归档后（输入框为空时）清掉该会话的存储草稿；发送被 401 拒绝时把文本存入草稿，不再随气泡一起消失。
- **页头退出与 revoke-all 不清 `soapbot.draft.*`**：原先只有聊天页自己的退出按钮会清。抽出
  `webui/src/lib/drafts.ts` 的 `clearAllDrafts()`，在 auth store 的 `sessionAnswered(true)` 与
  `logout()` 里统一清理，聊天页退出也改用同一函数。
- **`saving` 跨会话共享**：A 会话的请求在途时切到 B，B 的输入框被禁用并显示「发送中」；按
  `savingKey` 只对发起请求的会话生效，且只有最新的操作能清除忙碌状态。
- **SSE 被浏览器放弃后永不重连**：EventSource 遇到 HTTP 错误（如 API 重启时代理的 502）会进入
  CLOSED 且不再自试，原 `onerror` 只把徽标设为「重连中」，新消息从此不再到达。现在检测
  `readyState === 2` 时关闭并在 3 秒后重建流，切换会话 / 停用 / 卸载会清掉计时器。
- **停用视图的迟到 401 把用户从别的页面拉走**：`openSession` 与 `bootstrap` 的 401 分支以前无条件
  `router.replace('/chat/login')`；KeepAlive 停用期间 `isCurrent` 仍成立，会把刚导航到别页的用户
  拉回登录页。停用（`streamHeld`）时不再跳转，交给全局 401 处理。
- **按 AI 审查再补**：
  - 登出与迟到的草稿写回竞态：`keepUndeliveredTalk` 在等待尾部读取期间若发生登出（清空全部草稿），
    迟到回来仍会 `saveDraft` 把明文写回。`lib/drafts.ts` 增加 `draftsEpochNow()` / 清空时递增的纪元，
    等待前捕获、写回前比对（并检查 `unmounted`），不匹配就不写。
  - 登出请求失败时不再清草稿：`logout()` 只在服务端确认登出后清空（`sessionAnswered(true)` 同样只在
    应答成功时触发），网络失败而会话仍活着时保留用户的草稿。
  - `parkDraftText` 的去重由子串改为整段边界比较（草稿里有 "okay" 时失败消息 "ok" 不会再被误判
    已存在；多行消息也能正确判重）。
  - `restoreNote` 同样加纪元检查：失败备注的归档核对在登出之后才回来时，不再把文本写回草稿或
    unsaved 重试项（与 `keepUndeliveredTalk` 的竞态修复对齐）。
  - `QUIET_401` 与 `SESSION_PATHS` 都按去掉 `?query`/`#hash` 后的路径匹配；SSE 重建改为指数退避
    （3s 起、上限 30s，`onopen` 重置）。
  - `rebindPending` 增加 1 秒超时释放：应答后的状态读取若始终没有落地，下一次真实变化仍会开纪元
    （此前会滞留吞掉下一次变化）。
- **测试**：WebUI 191 → **207 项**（`ChatView.ordering.spec.ts` 30 → 38：切走时保留失败气泡文本、
  槽被占时追加（含整段去重）、成功提交清除草稿、401 保存草稿、CLOSED 流重建、登出后迟到读不回写
  草稿、失败备注的核对在登出后落地不回写草稿；`api/client.spec.ts` 7 → 10；`lib/identity.spec.ts`
  8 → 10；`stores/auth.spec.ts` 21 → 24：刷新途中确认退出不弹框、登出清草稿、登出失败保留草稿）。
  `lint` / `typecheck` / `check:i18n` / `check:api` / `build` 通过并重建入库 `dist`；后端无变化
  （3353 passed / 31 skipped）。**未做浏览器实测。**

### 修复：后端逻辑漏洞（守卫拒绝计数、配额与命令、采集开关、历史回放、非 ASCII 凭据等）

一轮只读交叉审查（后端）后逐条核实并修复：

- **守卫的滥用限流把每条普通消息计入拒绝预算**：`SlidingWindowLimiter.check()` 命中即记账，而
  `GuardStage.run` 对每条消息都调用它——任何用户 60 秒内发 9 条消息就被 `abuse_rate_limited`
  拦下；真正的权限拒绝（`require()`、`AuthorizationStage`）却从不调用 `note_denial`。新增
  `SlidingWindowLimiter.peek()`（只读不记账），`GuardStage` 用它判断；`GuardStage._deny`、
  `AuthorizationStage` 的拒绝与 `require()` 失败改为调用 `note_denial` 记账。
- **`ModelQuotaStage` 不检查 `skip_model`**：`/help` 等免费命令、注入拒绝、授权提示都消耗配额，
  超限后还会有配额提示覆盖命令自己的回复，违背「免费命令不扣配额」的设计。现在 `skip_model`
  为真直接跳过（只认 `skip_model`，不以 `model_reply` 真值推断）。
- **`PersistReplyStage` 与 `MemoryWriteStage` 忽略 `memory_collect=False`**：只回复不采集的群
  仍会写入助手行（`PersistStage` 已跳过用户行）与长期记忆。两处改为提前返回。
- **`history()` 回放 `rejected` / `send_failed` 行**：被拒用户行的未净化原文被当普通用户输入
  重放；未送达的助手回复被模型当成「用户已看到」。只回放 `state IS NULL OR state = 'ok'`。
- **内部失败被当成策略拒绝**：`POST /api/chat/messages` 对 `model_failed` / `stage_error:*`
  现在返回 **502**（客户端按「结果未知」对账），不再伪造 `rejected` 行、不返回 429；策略拒绝
  （guard 等）仍是 429 + rejected 行。
- **非 ASCII 凭据导致 500**：`hmac.compare_digest` 对非 ASCII `str` 抛 `TypeError`。bootstrap
  `redeem`、CSRF 校验、`ws_auth.token_matches` 改按 UTF-8 字节比较，不匹配按未授权处理。
- **空白回复回成 200**：`SafetyStage` 把纯空白/不可见字符规整成空后保留原来的 `ctx.model_reply`
  （非空真值），`send_message` 判 `not ctx.model_reply` 为假 → 200 空文本；现清空并照常 halt。
- **重复 `session_keys` 的邀请兑换 500**：创建时按顺序去重，兑换时也跳过重复键；此前唯一索引
  冲突使注册 500、邀请未消耗、每次重试同样失败。
- **环境变量 bootstrap 的 `regenerate()` 文档与行为**：审查复核后确认，`init_token.redeemed.env`
  标记保留是 S-AUTH-02 的本意（配置值一旦兑换过、可能在终端/日志中暴露，重启不得再自动变为
  可用）；`regenerate()` 的文档却写「重启回到配置值」。改为修正文档：文件型实例写新 token 文件
  并清标记（若两步之间崩溃则保持标记、下次启动仍锁定，需 `soapbot token --reset`），环境变量型
  只轮换内存值、重启后配置值仍是已兑换，需改 `SOAPBOT_INIT_TOKEN` 或 `token --reset`。
- **停用/启用账号时都补 `_invalidate_session_mapper()`**：避免统一会话映射缓存（30 秒 TTL）
  在状态变更后仍把已停用账号的绑定 QQ 私聊写进其会话，或在重新启用后延迟恢复映射。
- **`/api/chat/sessions` 补上空的本人对话会话**：已授权、talk 开启但还没有消息的
  `web:private:account-<id>` 不在消息聚合里，客户端无法打开该会话、发不出第一条消息；现在在
  列表末尾补一行 `message_count: 0`。
- **按 AI 审查再补**：① 拒绝记账不再把 `GuardStage` 实例放进 `ctx.extras`，改为绑定当前
  principal、每条消息至多记一次的闭包 `_note_denial`（后置阶段/插件拿到它也只能记当前发送者的
  一次拒绝，不能把任意主体推进限流）；未认证/匿名的拒绝不计数（无归属身份，避免把陌生流量
  聚成一个桶）；② `peek()` 也刷新 LRU 顺序；③ 采集关闭时 `PersistReplyStage` 的早退同样跳过
  warmth 计数（与 `PersistStage` 对同样的群跳过道歉惩罚一致，注释写明）。
- **测试**：新增 `tests/test_logic_fixes.py` 10 项（peek 不记账；普通消息不触发拒绝突发、权限
  拒绝会记账；免费命令不扣配额；采集关闭时回复/记忆阶段不触碰存储；纯空白回复清空并 halt；
  非 ASCII 令牌只作不匹配；历史不重放被拒/未送达行；重复邀请键只存一次；环境变量 bootstrap
  轮换后配置值仍保持已兑换、换值才重新可用）与 `tests/test_chat_talk.py` 2 项（内部失败 502 且
  不伪造拒绝行；已授权成员能看到空的本人 talk 会话）。全量 **3353 passed / 31 skipped**，
  `ruff check` 通过、mypy 维持 76 条基线；文档四处与看板同步。
- **两处审查发现未改，记入残余**：① `revoke_subject` 的整秒 `<=` 截断使「同秒内停用→启用→
  登录」的新令牌也会被判撤销（`security/revocation.py` 注释已写明是有意权衡）；② 账号管理
  接口的「操作者是否仍 active」在写事务之外检查，操作者被并发停用时在途请求仍可改数据（需把
  操作者校验下沉进各 service 事务，留单独处理）。

### 修复：移动端传输层错误逃逸成未处理异常，加载失败显示成「这个会话还没有消息」

- **原来的错误表现**：移动端 `ChatApi._send` 只把超时转成 `ApiException`；连接在应答前断开
  （`http.ClientException` / `SocketException`）原样抛出，而 `ChatScreen._load` 与 `_loadEarlier`
  只捕获 `on ApiException`。初次打开会话时断网：错误成为未处理的异步异常，`_loading` 落到 false 后
  列表为空、没有错误横幅，界面写着「这个会话还没有消息」——把加载失败显示成空会话（同一类问题
  在 WebUI 的 `LoadFailures.spec` 里早已有守卫，移动端漏了这两处读）；「加载更早的消息」断开时
  也不显示任何原因。
- **处理**：`mobile/lib/api/client.dart` 的 `_send` 把超时以外的传输异常也转为
  `ApiException(0, '无法连接服务器，请检查网络后重试')`（`ApiException` 本身原样重抛，不重写成连接
  错误）；`mobile/lib/screens/chat_screen.dart` 在列表为空但 `_error` 非空时不再渲染「这个会话还没有
  消息」，由错误横幅说明原因，已有行与「加载更早」按钮状态不变。
- **按 AI 审查补齐**：① `_send` 先 `on ApiException { rethrow; }`，不让宽泛 catch 把已分类的错误
  （如 401）改写为「无法连接」；② `_load` 与 `_loadEarlier` 再补一个通用 `catch`——服务端某行畸形时
  `Message.fromJson` 的 cast 抛的是 `TypeError` 而非 `ApiException`，此前同样会逃逸成空会话；现在
  显示「加载失败，请稍后重试」。
- **测试**：新增 `mobile/test/transport_errors_test.dart` 3 项（首屏断链显示原因而不是空会话；
  加载更早断链显示原因、保留已有行、按钮恢复可用；畸形行显示加载失败而不是空会话），三项在修复前
  源码上确认失败；`flutter analyze` 无问题、`flutter test` 55 → **58 项**全通过。WebUI 与后端无变化
  （全量基线 3341 passed / 31 skipped，WebUI 191 项）。

### 修复：第 15 页「账号与邀请」对非所有者没有门禁，且加载失败显示成「还没有账号」

- **原来的错误表现**：这一页的每个接口（账号列表、邀请码、停用/启用、会话授权、QQ 绑定）在服务端
  都是仅所有者（`require_role(Role.OWNER, require_credential=True)`），页面却没有角色门禁。成员或
  管理员打开第 15 页，列表请求被拒（403）后界面显示「还没有账号。先用一次性令牌创建第一个所有者」
  ——把一次拒绝说成了空库；下面还完整给出邀请码与授权表单，提交只会得到 403，看起来像页面坏了而不是
  权限边界。真实浏览器验证第 15 页时撞见。
- **处理**（`webui/src/views/AccountsView.vue`）：按 `auth.canEditAuthority`（仅 owner）门禁整页：
  非所有者只看到一行说明「这一页只对所有者开放」，`useAsync` 的 loader 直接返回空而不发任何请求；
  列表加载中 / 加载失败 / 确实为空三态分开显示，失败显示错误原因而不是空库文案。所有者看到的页面
  与行为不变；不额外改接口写法（仍走原来的 `api.accounts()`）。
- **测试**：`webui/src/views/AccountsView.spec.ts` 7 → 11 项（成员看到说明且不发请求、列出 0 个按钮；
  加载失败显示原因而不是空库文案；已有列表后刷新失败仍显示原因且保留行；硬刷新 `/accounts` 时角色
  晚于首屏到达、门禁打开后补请求一次），前两项在修复前源码上确认失败；WebUI 共 191 项，`lint` /
  `typecheck` / `check:i18n` / `check:api` / `build` 通过并重建入库 `dist`；后端无代码变化
  （3341 passed / 31 skipped）。
- **按 AI 审查补齐**：① 原先页面底部的 `accounts.error` 横幅被并入列表的 `v-else-if` 链后，已有行
  时刷新失败不再显示——把错误横幅移到列表上方（只要有 error 就显示），列表区在 error 时不再显示
  「还没有账号」；② `auth.canEditAuthority` 在首屏之后才变为真时（硬刷新 `/accounts`，store 的
  状态读取晚于页面挂载）原先不会重新取数，页面上会是「仅所有者」提示随后一块空列表——加一个
  `watch`，门禁打开后调用一次 `accounts.reload()`（成员的门禁不会变真，仍然零请求）；③ 测试里
  auth store 的 mock 改用共享的 `reactive` 状态并在 `beforeEach` 重置 `bindQqUser`/`unbindQqUser`，
  避免上一个用例的 deferred 泄漏到后续用例。
- **真实浏览器**：修复后的构建上，成员 B 打开「账号与邀请」看到一行说明、无列表与表单；所有者 A
  看到两个账号与邀请码/授权表单，照常。

### 安全：换账号后，上一账号的页面状态不再留给下一个账号

- **原来的错误表现**：面板的十五个页面都放在同一个无 `key` 的 `<KeepAlive>` 里，页面状态活到标签页
  关闭，却没有任何东西把它和「加载它的那个账号」绑在一起。在同一个浏览器档案里 A 退出登录、B 登录后：
  聊天页从缓存里回来时仍开着 A 的对话、带着 A 的草稿（页头显示的已经是 B），B 发出的消息会混进
  旧账号的视图；面板页回到时不发请求，原样显示上一个账号（可能是更高角色）加载到的数据，刷新失败
  时旧行也留在屏幕上；`useAsync` 的模块级缓存按键共享，15 秒内下一位账号的总览直接画出上一位的
  供应商列表。退出登录之后数据同样留在屏幕上。另有一处相邻的旧问题：聊天登录页登录成功后不经过
  auth store，页头的账号与角色门禁一直停在登录前的状态。
- **处理**（`webui/src/lib/identity.ts`）：一个身份一个纪元。登录、注册、退出登录的请求被服务端
  应答的那一刻，`api/client.ts` 同步开启新纪元（`sessionChanged()`，并广播 `soapbot:session-changed`
  让 shell 重读会话）；auth store 读到另一个账号或角色时同样开启。`AppShell` 以纪元作 `<KeepAlive>`
  的 `key`，纪元一变整棵缓存页卸载重建，`useAsync` 缓存清空并按请求出发时的纪元打标——变化之后
  才返回的答案不会留给下一个身份。首次读到会话状态只绑定不重建（开场页的请求本来就带着 Cookie，
  否则每次打开都要请求两遍）。自己退出登录后，重建页面收到的 401 是预期结果，不再弹登录对话框盖在
  刚离开的页面上（下次登录或读到会话即恢复）；会话过期照旧弹。移动端没有 KeepAlive，换账号时整棵
  页面树重建，无需改动。
- **合并前按审查评论补齐的三条**：
  - `useAsync` 在请求返回之后再比对一次纪元：变化之后才返回的答案既不缓存，也不写到页面上。缓存页
    会随身份一起卸载，所以这只影响跨过身份变化仍存活的调用方——它保留已有的内容，而不是接住一份
    描述上一个会话的答案。
  - auth store 的「主动退出」标志改为按应答本身设置：登录被服务端应答即恢复 401 处理，哪怕紧接着的
    状态读取失败；退出被应答即静默，哪怕那次读取没有完成。审查指出回环访问下（loopback 也算「已登录」）
    标志会被立刻清掉——属实，但回环下重建页面的 401 不会弹框，因为处理器只在「刷新后仍未登录」时才弹；
    已用一项用例钉住，真实浏览器实测也是在回环上做的。
  - `webui/scripts/check-api-paths.mjs` 新增反向门禁：后端每一个应答会设置或清除会话 Cookie 的路由
    （含经 `_issue` 这类同模块辅助函数的），都必须在 `client.ts` 的 `SESSION_PATHS` 里且方向一致
    （清除 Cookie 者记为退出），`/api/auth/refresh`（同一账号新签一枚）显式豁免。此前「会话端点靠
    字面量匹配」没有任何失败信号；反向验证：删掉一条、把方向写反，各自变红。
- **第二轮审查再补三条**：
  - 反向门禁按运行时的真实匹配方式比较，不再先把路径归一化成 `:p`：带路径参数的路由、非 POST 的
    路由、表里含 `:p`/`?` 的条目都直接报错（否则脚本会放过一个运行时永远匹配不到的路由，正是门禁要
    防的静默漏检）；同时覆盖多行书写的装饰器与挂在 `app.py` 上的路由，辅助函数名按词边界匹配。
    多行装饰器一处反向验证过：改写成多行后仍被识别（此前会漏）；`/api/auth/logout` 改成带参数路由
    后门禁变红。
  - auth store 的 `logout()` 自己置上「主动退出」标志，不再只依赖 shell 转发 `sessionAnswered(true)`；
    若登出请求没送达、会话仍活着，紧接着的 `refresh()` 会读回已登录并释放标志（两项新用例）。
  - 审查另指出的两处不改：`logout` 请求本身返回 401 时会走 `UNAUTHORIZED_EVENT` → 刷新会话，
    状态从 token 变为 `none` 同样会开新纪元，页面不会留下旧账号内容；`useAsync` 的
    `onIdentityChange` 是模块级单例的一次性注册，不需要释放。
- **代价**：会话过期后重新登录，此前页面里未保存的表单内容不再保留——此前会保留，但那正是跨账号
  残留的同一个机制。
- **测试**：WebUI `npm run test` 全部通过（共 187 项）。新增 `webui/src/components/IdentityEpoch.spec.ts`
  6 项：挂真实的 `AppShell` 与内存路由，其中「换账号后页头显示新账号、页面仍是旧账号的对话」等
  4 项先在修复前的源码上确认失败，另 2 项钉住「开场页不重复加载」与「收到变化通告后重读会话」；
  `lib/identity.spec.ts` 8 项（首次只绑定、同身份重读不重建、换账号/换角色/登出/登回各开新纪元、
  登录应答后的状态读取只重新绑定）、`api/client.spec.ts` 7 项（五类改会话的请求各开一个纪元并说明
  方向、普通请求不开、被拒的登录不开）、`lib/useAsync.spec.ts` 6 → 9 项、`stores/auth.spec.ts`
  14 → 21 项（主动退出后 401 不弹框、对话框登录与别处登录各自恢复 401 处理、登录已应答但随后的
  状态读取失败时同样恢复、回环访问下主动退出后同样不弹框、`logout()` 自身置标志且无需 shell 转发、
  登出请求没送达时标志被释放）。
  `typecheck`/`lint`/`check:i18n`/`check:api`/`build` 通过并重建入库 `dist`；后端无代码变化，全量仍为
  `3341 passed, 31 skipped`。
- **真实浏览器实测**（ZCode 内置浏览器，对本机环回上的一次性服务：临时数据目录、所有者 A 与成员 B
  两个测试账号、A 会话里一条备注）。修复前的构建上，A 在聊天页退出登录、B 登录后，页头显示 `TOKEN · 2`、
  会话列表是 B 的，打开的对话却仍是 A 的 `web:private:account-1`，A 的备注与输入框里未发送的草稿原样
  可见（流因无权而停在「重连中」）。修复后的构建上同一串操作：A 退出后回到登录表单、页头变回「本机直连」、
  没有弹出登录对话框；直接打开 `/chat` 是空状态；B 登录后页头 `TOKEN · 2`、页面是 B 的空状态，A 的会话、
  备注、草稿都不在；所有者打开「账号与邀请」页后在页头退出，账号行随页面重建消失；成员 B 登录后打开
  同一页看不到所有者的账号列表。服务端访问日志与设计一致：登录 / 登出应答后各一次 `/api/auth/status`，
  重建的聊天页以匿名身份请求 `/api/accounts/me` 得 401 后回到登录页。
- **同轮扫描**：Mimosa deep 复扫 master `b02d384`（`scan-2026-12-27T17-34-44`，seal `sha256:513af7e7…`，
  仍自报 `inconclusive`）报 6 条，与 #253 加固后的复扫是同一批 advisory 跨文件误报；#254、#255 的改动
  没有带进新的发现。不据此宣称已通过完整安全扫描。

### 依赖：webui 开发链两条新公告（parse5、postcss-selector-parser）

- **原来的错误表现**：`npm audit` 在 webui 报 2 条新通告（`npm audit --omit=dev` 为 0——两条都在
  开发链上，不进入 `dist`）：`parse5` 8.1.0（high，GHSA-wp8c-jm64-5g84，低代理对配对不当时触发
  未捕获异常、可被畸形 HTML 造成拒绝服务，修复 8.1.1），仅经 `jsdom`（devDependencies，测试环境）
  引入；`postcss-selector-parser` 7.1.7（moderate，GHSA-67xj-gfww-g738，选择器解析的二次复杂度
  可耗尽 CPU，修复 7.1.8 / 6.1.6），仅经 `eslint-plugin-vue`（devDependencies，lint）引入。
  每周 `audit.yml` 的 `npm audit --audit-level=moderate` 下一次会因此变红。
- **处理**：`npm audit fix` 只改 `webui/package-lock.json`（`package.json` 的版本范围不变，
  不需要 `overrides`）：`parse5` 8.1.0 → 8.1.1；`postcss-selector-parser` 7.1.7 → 7.2.1
  （7.2 起不再依赖 `cssesc`，随节点移除 `cssesc` 3.0.0）。`npm audit` 0 漏洞；`lint` / `typecheck` /
  `check:i18n` / `check:api` / `test`（187 项）/ `build` 通过，重新构建后入库 `dist` 无变化。
- **同轮扫描**：`pip-audit` 对 `requirements.txt`、`requirements.lock`、`.venv`（另以 OSV 交叉核对
  `requirements.lock`）只报已知的 pillow CVE-2026-137940——pyproject 最新仍是 13.0.0，没有修复版
  本可升，#255 的审计例外继续生效；desktop `npm audit` 0；`cargo audit --no-fetch` 仍是 4 条
  unmaintained；updatepilot 的 `constraints.txt` 0；sqlite.org 最新仍 3.55.0（CVE-2026-152923 等
  3.56.0）。

### 文档：发布流程与配置写入两处过期表述

- **原来的情况**：CONTRIBUTING.md 写着「发布走 tag……`ci.yml` 的 `release` job 会把 wheel 与未签名
  安装包挂到 GitHub Release 上」，而那个 job 早已删除——推 tag 不触发任何工作流（`on.push` 只列
  分支，`tests/test_workflow_pinning.py` 钉住 CI 不得出现 `contents: write` 或 `gh release create`），
  发版是本机签名后 `gh release create`。`docs/architecture.md` 的 `api/` 一节写着「除知识库内容外，
  配置类写入一律不做」，而同一文件 §6.1 已修订该条：Provider / MCP / 适配器的写入在
  `config_write.py` 与 `config_adapters.py`（读取脱敏 → 校验候选并给行级 diff → 确认 → 原子写）。
  两处都在 #254、#255 的 AI 审查里被点名。
- **处理**：只改文字，对齐现状并指向 `docs/desktop-signing.md` §六；无代码与测试变化。

### 安全：依赖审计对 pillow CVE-2026-137940 的唯一例外

- **原来的情况**：GHSA-rr9w-vmjp-9cg9 / CVE-2026-137940（2026-12-22 公布，MODERATE）——Pillow 的
  `ImageMath` 整数除法/取模在 `INT32_MIN` 遇到 `-1` 时溢出并触发硬件异常崩溃，影响范围到 13.0.0。
  PyPI 上最新仍是 13.0.0，**没有修复版本可升**；`pip-audit` 自 12-22 起对每个 PR 的 CI 都是红的
  （#254 复跑即红在这一步）。本仓 `src/`、`scripts/`、`tests/` 零处 `ImageMath`，而 `PIL.ImageMath`
  是进入那段 C 代码的唯一入口——漏洞不可达。
- **处理**：`ci.yml` 与每周的 `audit.yml` 的 `pip-audit` 加 `--ignore-vuln CVE-2026-137940`，规则写进
  CONTRIBUTING.md「依赖更新」与 SECURITY.md（后者同时改掉「Dependabot 每周提议升级」这句 11-18 起
  就不成立的旧话）。`tests/test_requirements_lock.py` 13 → 16 项把例外钉住：全部工作流文件里读出的
  豁免恰好等于评审表 `AUDIT_EXCEPTIONS`——flag 的空格与等号写法、CVE/GHSA/PYSEC 编号、以及
  `PIP_AUDIT_IGNORE_VULNS` 环境变量都算，`ci.yml` 与 `audit.yml` 两处集合还必须相等；
  `src/`、`scripts/` 与 `examples/` 中零处 `ImageMath`（例外的理由就是不可达）；pillow 的钉住版本仍是
  受影响的最后一个版本 13.0.0（一旦升级，测试红，提醒删掉例外）。每项都做过反向验证：多写一个豁免、
  换成 `--ignore-vuln=` 写法或 GHSA 编号、在第三个工作流里放环境变量、源码里出现 `ImageMath`、
  把版本改成 13.0.1，各自变红。
- **这不是「修好了」**：依赖仍带着这条公告，服务器 venv 的 pillow 也仍是 13.0.0；Pillow 发布高于
  13.0.0 的版本后按 CONTRIBUTING.md 的顺序升级并删除例外。

### 修复：聊天界面在回执丢失、错误跨会话、列表回退与发送期错序（第七轮复测 R1–R4）

- **原来的错误表现**：
  - R2（高）对话 POST 已归档但响应丢失（断线/超时/5xx）时，客户端乐观气泡被标成「发送失败」；
    随后轮询或 SSE 又把服务端归档行取回来，同一条消息出现「失败气泡 + 归档行」两份，且失败气泡
    不会消失。已有修复只在请求成功返回时按归档行替换气泡，未覆盖「服务端已写、客户端没收到回执」。
  - R1（中）聊天页的备注错误（`noteError`）在切换到另一个会话时不清理，上一个会话的失败原因
    显示在新会话里；离开页面后迟到的对话失败也会写到当前打开的新会话。
  - R3（中）`refreshSessions` 的响应没有请求序号：KeepAlive 停用前的列表请求在重新激活并刷新后
    才返回时，会用旧列表覆盖新列表。
  - R4（低）发送中的归档行（推送/轮询先到）被插到待确认气泡之后，时间线顺序错乱，回执换气泡时
    又可能跳位。
- **服务端对账标识**：`messages` 表新增 `client_id` 列（schema v8，迁移 v7→v8 为旧库补列并保留
  旧行）；`POST /api/chat/messages` 接受可选 `client_id`（`[A-Za-z0-9_-]{0,64}`，非法值 422），
  管线归档的 user 行（含 429 被拒行）存下它，200 的 `message` 回执与 `GET /api/chat/messages`
  增量读取原样返回。`tests/test_chat_talk.py` 12 → 18 项、`tests/test_migrations.py` 8 → 9 项。
- **客户端未确认语义**：网络错误、超时、5xx 不再标「发送失败」，而是转为本地「结果待确认」气泡
  （`unconfirmed`，不进数据库）；只有明确的 4xx 才标发送失败。归档行按 `client_id` 精确配对清除
  对应气泡，旧行（无 `client_id`）只与确认成功的发送按正文配对，不会误认领未确认发送或同文多连发。
  提交后若已离开该会话或该会话已切换，迟到的结果不写入当前界面；明确失败且输入框为空时把原文
  存回该会话草稿。备注回执/错误同样只在仍是当前会话时生效，切换会话时清空 `noteError`。
- **列表刷新与气泡顺序**：会话列表刷新带请求序号，停用/卸载使在途响应作废（R3）；更早/推送归档
  行插在第一个待确认气泡之前，待确认气泡始终留在时间线尾部（R4）。
- **合并前按审查评论补齐的四条**：
  - 「结果待确认」原先没有出口——请求根本没到服务端时归档行永远不会来，气泡一直停在这个状态。
    现在有 60 秒宽限：到期先读尾部，读成功且没有对应 `client_id` 的归档行才转「发送失败」
    （文字留在气泡上）；读失败再等一个宽限期，最多两次。归档行在宽限期内到达则照常替换气泡；
    转成失败后对应行才到，仍然替换而不并排。KeepAlive 停用时计时器清掉，回来时重新计时。
  - 中间层返回的 408 属于「结果未知」，不再当作明确拒绝（两端）。
  - 网页端发送后切走会话、随后请求以未知结果失败时，原文会随旧视图一起消失：现在先读该会话
    尾部，确认没有归档才把原文存回该会话草稿（已归档则不留，避免诱导重发）。
  - 历史分页 `messages_page`（`latest` / `before_id`）的行补上 `state`、`reason`、`client_id`：
    此前重开会话后，首屏与「加载更早」里的被拒/发送失败行不显示徽标（增量读取有、历史页没有）。
- **测试**：WebUI `npm run test` 全部通过（共 156 项；`ChatView.spec.ts` 9 → 10、`ChatView.ordering.spec.ts` 17 → 30），
  `npm run typecheck`/`lint`/`check:i18n`/`check:api`/`build` 通过并重建入库 `dist`；移动端
  `flutter analyze` 无问题、`flutter test` 全部通过（共 55 项；`chat_ordering_test.dart` 10 → 17）；
  后端 `tests/test_chat_api.py` 20 → 21 项，本机全量 `3341 passed, 31 skipped`（含审计例外那一条的 3 项）。新增用例中
  网页端 6 项有 4 项、移动端 3 项有 2 项、后端 1 项先在修复前源码上确认失败，其余为防回归守卫。

### 安全：Mimosa deep 扫描发现项复核后的加固（14 → 6 条，余下均为 advisory 误报）

- **原来的情况**：Mimosa deep 扫描（2026-12-20，`scan-2026-12-20T08-33-30`，seal `sha256:1643eb4b…`，
  `inconclusive`）报 14 条：门禁脚本里作为禁止模式写出的 `os.system(`/`shell=True` 字面量、`check_secrets.py`
  中 AWS 文档示例键的显式 allowlist、`.gitignore` 运行时副本 `data/plugins/admin/main.py` 的
  `_SECRET_KEY = "demo_secret"`（只是演示插件的加密存储 slot 名，不是凭据）、`memory/db.py` 用 f-string 拼出的
  `PRAGMA busy_timeout=…`、`installer._extract` 的解压写入路径、`plugin_worker_guard.probe_health` 从环境变量取
  URL、两处退避抖动 `random`、`desktop/src-tauri/target/doc` 的 rustdoc 生成物，以及数条 advisory 跨文件污点。
  逐条读代码核实后没有真实漏洞，但其中多条可以消除扫描触发模式、并对解压路径与健康探测做纵深加固。
- **门禁自检与示例键**：`scripts/check_security_boundaries.py` 的 `shell=True` / `os.system(` /
  `create_subprocess_shell` 禁止模式与证据串、`scripts/check_secrets.py` 的 AWS 文档示例键改为片段拼接
  （匹配行为与输出证据不变）；`scripts/check_security_boundaries.py` 95/95、`tests/test_security_boundaries.py`
  27 项通过。
- **SQL 常量**：`memory/db.py` 的连接钩子改传字面量 `PRAGMA busy_timeout=5000`（不再用 f-string 构造；与
  `_BUSY_TIMEOUT_S = 5.0` 保持同步，`tests/test_db_concurrency.py` 断言实际值等于 5000）。
- **解压路径**：`plugins/installer.py` 的 `_extract` 对 `resolve()` 后的目标做 `Path.relative_to(staging)`
  包含检查，并用同一个解析后的路径写入（替代原先对 `staging`/`dest` 分别 resolve 再比较父目录的写法）。
- **健康探测**：`scripts/plugin_worker_guard.py` 的 `_local_probe_url` 要求主机名解析出的**所有**地址都是回环
  地址（`localhost` 被解析到远端即拒绝），探测改用不带环境代理的 opener；`tests/test_plugin_ipc_hardening.py`
  新增 1 项（24 → 25）。
- **随机源**：OneBot 重连退避与 Provider 重试退避的抖动由 `random` 改为 `secrets.SystemRandom`（分布不变，
  包内随机源统一为密码学安全）。
- **本机运行时产物（未入库）**：`.gitignore` 下的 `data/plugins/admin/main.py` 与源示例同步
  （`DEMO_NOTE_SLOT = "demo-note"`）；删除 `desktop/src-tauri/target/doc`（rustdoc 生成目录，`.gitignore`
  已忽略，3.5 MB）。
- **复扫**：`scan-2026-12-20T08-57-10`（seal `sha256:a530576a…`）剩 6 条，全部是 `advisory: true` 的跨文件
  污点误报（三个脚本的 `sys.exit(main(sys.argv[1:]))`、环境变量到 `probe_health`/`docker compose -f`/无关
  数据库 `url`）；扫描仍自报 `inconclusive`，**不宣称已通过完整安全扫描**。

### 修复：面板与手机的轮询、在途响应和弹层在 KeepAlive 下串页、覆盖或丢失

- **原来的错误表现**（继续审核：面板其余视图、移动端其余页面、预算过期事件）：
  - 面板每页都包在 `<KeepAlive>` 里，离开页面只触发 `deactivated`，不会卸载。`usePolling`/`useNow`
    只在 `onBeforeUnmount` 清定时器：预算页 2 秒轮询、安全页 5 秒轮询、协议端 3 秒状态探测（Docker + NapCat
    WebUI + OneBot 探测）、指标页 20 秒轮询与时钟在切走后一直跑，开着面板就有多少个标签页跑多少份；协议端组件
    甚至没有卸载清理。追踪页「跟随」离页后停表，回来时另起一只不走隐藏标签/输入框规则的定时器；追踪页和日志页
    首屏因 `mounted` 与 `activated` 各加载一次而请求两次。
  - `ConfirmDialog` 与管线沙箱用 `Teleport to="body"` 挂在页面 DOM 之外：打开弹层后浏览器后退（或键盘走到侧栏）
    切走页面，遮罩仍盖在下一页上面，确认按钮仍连着上一页的删除动作；沙箱的方向键经由拖放处理读取「正在拖的
    阶段」，没拖动时按了没反应，拖到别处松手后再按会移动更早拖过的阶段。
  - 面板多个视图在 `await` 之后直接写当前状态而不核对是不是同一个对象：配置页先点人设卡 A 再点 B，A 的慢
    响应把 B 的编辑框换成 A 的提示词，保存时写回 A；保存成功后的回执盖到中途新开的新卡上；供应商探活/列模型
    结果按下标存放，删掉上面一行后答案落到挪上来的行上，重载后旧答案还在。记忆页会话时间线、场景技能生成/
    删除、会话记忆列表分页（「加载更早」与筛选交错）、知识库写入（保存期间新输入的正文被清空）都有同样的
    问题；星图清除筛选只清高亮不清列表。适配器页写成功后的状态提示被随后的表单重载清掉，探活结果不随行重载
    清除。分组范围卡每次后台重载都会用服务器值覆盖未保存的输入，保存时用旧文本覆盖期间新输入的文字；头像
    组件切换人设后旧答案落到新人设；账号页第二次邀请失败会把上一次一次性邀请码清掉，一行绑定保存完成会
    关掉另一行的编辑框，一行停用按钮的结束会解禁另一行；设置页保存失败的开关停在错误位置且后续保存清掉
    错误提示，首次加载完成前就能改（随后又被加载值覆盖），两张卡共用一个「保存中」导致按钮互相解禁。
    认证存储的 401 刷新没有序号保护，登录前发出的状态请求晚到会覆盖登录后的状态并弹出登录框；取消的登录
    错误留给下一次打开。聊天登录页成功登录后密码与一次性邀请码留在 KeepAlive 的组件里。
  - 首次配置面把加载失败或尚未返回的请求渲染成「什么都没配置」：总览的供应商/适配器表、运行页 MCP 卡、
    插件市场列表、社区索引、快速开始条（「AI: 待办」）与五步检查清单（「1/5」含「配置目录不可写」）。
  - 手机端：应用内注册的账号不保存 `access_token`，此后只能走 Cookie 模式，而请求只回传会话 Cookie、不带
    `soapbot_csrf`，所有写操作（审批、备注、对话、退出）都被服务端 CSRF 拦成 403，且存下的 token 为空、重启
    依旧；启动校验 `/me` 时任何异常（断网、超时、服务器重启、代理 HTML 错误页）都清掉安全存储里的会话，
    弱网打开一次就被登出；`_send` 先 `jsonDecode` 再判状态码，代理 502 的 HTML 变成 `FormatException`，
    绕开所有 `ApiException` 处理；请求无超时，黑洞连接可让启动页与退出卡住。会话页 30 秒后台刷新把整个列表
    换成转圈、失败后整屏「读取失败」；成员账号也能看到审批入口，每 5 秒吃一次 403 并各写一条审计；审批页
    决定失败的原因被下一次成功轮询在同一屏内抹掉；轮询可重入且无序号，旧响应可把游标推回并回退刚决定的
    状态；服务端重启后 feed 游标从 0 重新计数，旧行按事件 id 排在新行上面；审批流未启用时仍显示「还没有
    审批事件」；登录页键盘回车不受按钮的 busy 保护，可发出两次登录。
  - 预算申请超时只改数据库行（`sweep_expired`、余额读取/新申请触发的清扫、审批时发现已过期），不发布任何
    审批事件：手机与 QQ/Webhook 通道仍显示「待审批」并带可点的批准/驳回按钮，重开手机又从头重放。
- **面板**：`lib/polling.ts` 的 `usePolling`/`useNow` 改为 `onMounted` 启动、`onDeactivated` 停止、
  `onActivated` 恢复并立即补一次（`start` 幂等）；预算/安全/协议端/指标页改用它。新增 `lib/keepAlive.ts`
  的 `onReactivated`（只在真正返回时触发，首次挂载不重复加载），日志页与追踪页接入；追踪页离页停表、回来
  走同一套跳过规则重启。`polling.spec.ts` 含结构门禁：`webui/src` 中任何自行 `setInterval(` 的非测试文件
  必须同时有 `onDeactivated(` 与 `onBeforeUnmount(`。
- **弹层**：`ConfirmDialog` 用 `pageShown` 在停用时撤下遮罩与焦点陷阱并 `emit('cancel')`，新增 `error` 属性
  在对话框内显示失败原因；`StageGraph` 停用即关闭沙箱，方向键直接以被聚焦阶段为起点，补 `dragend` 复位。
- **在途响应核对**：配置页人设卡 `cardRequest` 序号与保存时对象同一性核对；供应商探活/列模型用行对象同一性
  校验，删行时同步挪动按下标存的状态，重载清空。记忆页时间线与列表、场景技能各自带序号/作用域核对；列表
  单独记录分页偏移并按 id 去重；知识库写入只清空与发送时相同的正文与 id；删除对话框失败时保持打开并显示
  原因；星图筛选由父组件持有并同步。头像组件带序号；适配器探活带行核对并在重载时清空，写成功提示放到
  重载之后；分组范围卡只在未改动时用服务器值回填草稿，保存在内容未变时才用规范化结果；插件页操作失败时
  对话框保持打开。账号页邀请码只在成功后替换，绑定编辑带会话序号，停用忙碌改为按行集合；设置页开关保存
  失败回退到已确认值，首次加载完成前禁用控件，忙碌改为按卡集合，保存提示定时器按卡保存并清理。
- **认证与登录页**：`auth` 存储的 `refresh` 带序号，`login` 取消后不再保留错误；聊天登录成功后清空密码与
  邀请码，提交中禁用模式切换。
- **加载失败如实显示**：总览、运行页、插件市场、社区索引、快速开始与设置检查清单在失败/未就绪时显示错误或
  等待，不再断言「未配置」。追踪页跟随按钮文案从「每 4 秒」改为与代码一致的「每 15 秒」。
- **手机端**：`register` 与 `login` 同样保存 token；Cookie 模式回传 `soapbot_session` 与 `soapbot_csrf`
  两枚 Cookie；`_send` 先判状态码再容错解码、15 秒超时、超时转 `ApiException(0)`；`sessionRejected` 只在
  401/403 时清除本地会话。会话页保留已加载列表并在刷新失败时于其上显示原因与重试、带请求序号、被聊天页
  覆盖时不轮询、非所有者不显示审批入口、401/403 退出登录。审批页区分 feed 错误与决定错误（后者留到手动
  关闭）、轮询防重入且按序号生效、403/404 停轮询、`enabled=false` 如实说明、游标回退时清空旧行。登录页
  `_submit` 加忙碌守卫，成功后保持忙碌直到页面被替换。
- **服务端**：`BudgetStore` 在全局清扫、余额读取/新申请触发的清扫、审批已过期申请三条路径上都为每条过期
  申请发布 `expired` 事件（在写锁释放之后、尽力而为），新申请触发的清扫拆到独立的工作单元再执行插入；
  `test_budget_events.py` 9 → 13 项。
- **测试**：WebUI 测试 86 → 142（新增 `polling.spec.ts` 7、`ConfigView.stale.spec.ts` 6、`MemoryView.spec.ts` 7、
  `PluginsView.spec.ts` 2、`LateAnswers.spec.ts` 6、`OverlaysKeepAlive.spec.ts` 5、`KeptAliveViews.spec.ts` 4、
  `LoadFailures.spec.ts` 8、`SettingsView.spec.ts` 3、`ChatLoginView.spec.ts` 2；`AccountsView.spec.ts` 4 → 7、
  `auth.spec.ts` 11 → 14）。56 项新用例中 50 项在修复前的源码上验证失败，其余 6 项守护的是不该改变的行为。
  移动端新增 `stale_state_test.dart` 14 项，修复前 13 项失败；`flutter test` 全部通过（共 48 项）。

### 修复：聊天界面在请求乱序、回执与增量读取交错时显示错会话、重复或漏显消息

- **原来的错误表现**（第六轮外部复测 W01–W05、M01，逐项在 `5d3c664` 上复现）：
  - WebUI `ChatView.vue` 打开会话与「加载更早」都在 `await` 之后直接写当前列表，不核对视图是否还是自己的：
    先开 B 再立刻回 A、等 A 刷新后才放行 B 的请求，标题仍是 A、正文却换成 B；A→B→A 时第一次 A 的页面
    最晚返回，会覆盖第二次打开的结果；A 的「加载更早」在切到 B 之后返回，会把 A 的历史页前插进 B 的列表。
  - 备注回执直接把 `cursor` 推到回执 id：B 的备注回执（id 40）在切回 A（已读到 10）之后到达，A 的 30 被
    `id <= cursor` 丢掉；推送先于回执送达同一条备注时显示两次；回执跳到 22 之后，推送漏掉中间的 21。
  - 备注保存失败：`NoteComposer` 提交时已清空输入，`ChatView` 失败后又删掉临时气泡，文字直接消失。
  - KeepAlive 下 `onMounted` 与首次挂载时同样会触发的 `onActivated` 各建一个 30 秒轮询，后者覆盖前者的
    句柄：活跃时每个窗口请求 2 次，停用后仍每窗口 1 次，卸载后也停不下来。
  - 移动端 `chat_screen.dart` 把「同步失败」当成「发送失败」：POST 200 后首次增量读取 503，气泡被标成
    「发送失败」；POST 429 后同步失败，气泡永远停在「发送中」；两种情况下后续轮询取回归档行，同一条消息
    显示两条。备注回执同样会推进游标。
- **WebUI 视图身份**：每次打开会话递增 `viewSeq`，所有异步续体携带 `(seq, key)`，两者仍匹配才可写列表、
  游标与加载态——只比对键不够，A→B→A 会重开同一个键。新增 `insertArchived`（按服务端 id 去重并按 id
  序插入，待定气泡留在尾部）与 `applyRead`（只有按序读取才推进 `cursor`）；备注回执只换掉临时气泡。
- **对话提交拆成两段**：POST 的结果与随后的尾部读取分开记录。被接受或被拒的消息在归档行读到之前保留并
  显示结果，按内容与先后顺序同归档行配对（同文连发各让各的），读取失败只重试读取、不重发。
- **服务端回执**：`POST /api/chat/messages` 的 200 响应新增 `message`——本轮归档的用户行，与增量读取的行
  同形，未归档时为 `null`；`MemoryStore.find_message` 的返回补齐为完整的客户端行。客户端据此按服务端 id
  立即换掉临时气泡。服务端在回 429 之前就已归档 rejected 行，流可能先于响应送达：结算时归档行若已在
  列表里，直接撤掉气泡。
- **备注失败不再丢字**：先读一次尾部核对归档（请求可能在服务端写入之后才失败，重复提交会写两条）；
  已归档则不再恢复。否则同一会话且输入为空时放回输入框，已切走的会话写回它的草稿，输入框被占用时留一条
  带「重试」的未保存条目。
- **轮询成对**：`startPolling` 幂等、`stopPolling` 清空句柄；`onMounted` 启动，`onDeactivated` 与
  `onBeforeUnmount` 停止并关流；KeepAlive 停用期间不建流，停用之后返回的旧响应不再写入。
- **移动端**：同样的两段式与合并规则（`_insertArchived` / `_applyRead` / `_consumeSettled` / `_archiveCopy`）；
  `ChatApi.talk` 返回 `TalkResult(reply, message)`；备注保存失败时先核对归档，未归档则用
  `NoteSheet(initialText:)` 原样重开供重试；轮询的原始传输异常不再外抛成未处理异常。
- **测试**：`webui/src/views/ChatView.ordering.spec.ts` 新增 17 项（其中 15 项在修复前的 `ChatView.vue` 上
  全部失败）；`mobile/test/chat_ordering_test.dart` 新增 10 项（修复前 9 项失败）；`tests/test_chat_talk.py`
  10 → 12 项（回执与增量读取同行同形、未归档时为 `null`）。`mobile/test/screens_test.dart` 的 429 用例原先
  让首屏就带着那条 rejected 行（同步取回的是已读过的行），改为空首屏 + 同步取回新行。

### 优化：认证日志改用 ASGI 原始路径；`code.run` 子进程统一关闭 transport

- **原来的错误表现**：`api/auth.py` 的审计/告警日志字段用 `request.url.path`（由未校验 Host 重建，
  BadHost 形状），与路由器实际匹配的路径可能不一致；`code.run` 的容器子进程及超时后的
  `docker rm -f` 清理子进程没有显式关闭 transport，异常退出时可能留给 `__del__` 或在 `finally`
  里只 kill 不回收。
- `auth.py` 新增 `_request_path(request)`，从 `request.scope["path"]` 取原始路径供日志使用；
  `tests/test_route_auth.py` 新增结构门禁：`src/soapbot` 中零 `request.url.path`/`hostname`/`host` 读取。
- `code_exec.py` 的完成、超时、异常路径都调用 `core.proc_env.close_process_transport`，超时后的
  `kill` 清理子进程等待并关闭 transport，`finally` 中未退出进程先 kill + wait(5s) 再关闭；
  `tests/test_code_exec.py` 断言完成路径会关闭 transport。

### 修复：MCP 客户端在服务端失效/重启时回收旧子进程并关闭管道 transport

- **原来的错误表现**：`mcp/client.py` 在发现 stdin 已关闭（`_ensure_started`）或写管道失败（`_send`）时，
  只把 `self._proc = None`；旧子进程的管道 transport 留给 `__del__`（可能在事件循环关闭后触发），
  仍在运行的服务进程也可能成为孤儿。`close()` 里的 terminate/wait/communicate 逻辑也没有复用到这些路径。
- 把 `close_process_transport` 提到 `core/proc_env.py`（插件隔离与 MCP 共享）；`McpClient` 新增
  `_discard_process`（terminate → 3s wait → 必要时 kill → `communicate()` 收管道 → 关闭 transport），
  `close()`、`_ensure_started` 替换旧进程、`_send` 失败三条路径都走它。
- `tests/test_mcp_wiring.py` 新增 1 项（16 → 17）：杀掉服务进程后下一次请求启动新进程，并断言旧
  transport 已关闭；`docs/delivery-readiness-v2.md` 计数同步。在 `-W error::ResourceWarning` 下 17 passed。

### 安全：桌面 CSP 门禁禁止 script-src 携带 data:/blob:

- **原来的错误表现**：`scripts/check_desktop.py::check_csp` 把所有指令里的 `data:` 都当作
  合法源（注释写的是「`'self'` 和 `data:` 都是可以的」）。当前配置是 `script-src 'self'`，
  尚未暴露；但一旦有人把 `data:` 或 `blob:` 加进 `script-src`，门禁不会拦，而这两个 scheme
  在 CSP Level 3 下即使存在 nonce 也会被执行（CVE-2026-95626 类）。
- 新增 `csp.script-scheme` 检查：`script-src` 中出现 `data:` 或 `blob:` 即失败。
  `img-src data:` 不受影响。
- `tests/test_desktop_config.py` 新增 2 项参数化用例（`data:` / `blob:` 加入 `script-src`
  均被拒）。`check_desktop.py` 对仓库配置仍全绿。

### 新增：桌面后端打包时报告所带 SQLite 版本，低于 doctor 修复线即告警

- **原来的错误表现**：`desktop/sidecar/build.py` 用 CI 的 Python 3.12 冻结后端，PyInstaller
  打进去的是该解释器自带的 `_sqlite3` 与 SQLite 库（Windows 上为 3.49.1），低于 `doctor`
  `db.sqlite_version` 的 3.54.0 修复线（CVE-2026-119374/119375/119372）。构建日志里看不到这个版本，
  每个安装包装好后 `doctor` 都会报 WARN，但发布流程没有任何地方提示。
- 现在构建在前置检查之后、冻结之前打印 `bundling SQLite <版本> from <解释器>`；低于修复线时写 stderr，
  在 GitHub Actions 上另发 `::warning` 注解，显示在运行摘要里。只告警不拒绝：目前没有任何官方
  CPython 达到 3.54.0（3.12 Windows 版 3.49.1，3.13/3.14 为 3.50.4），拒绝会阻断所有发布。
  打包经哈希校验的 SQLite 留作单独 PR。
- `SQLITE_FLOOR` 与 `security/posture.py` 的 `check_sqlite_version` 是同一条线：
  `tests/test_sidecar_build.py` 增加 9 项（12 → 21），对 3.49.1 / 3.50.4 / 3.53.9 / 3.54.0 / 3.55.0 / 3.60.1
  断言构建告警与 doctor 判定一致，另有 CI 注解、达标时静默、告警先于 PyInstaller 执行三项。

### 修复：插件子进程退出后在事件循环内关闭管道 transport

- **原来的错误表现**：回收子进程并不会关闭它的 transport。崩溃、超时、中止、重启、关停和
  一次性调用路径都把 stdin/stdout/stderr 管道留给 `__del__`，常在事件循环关闭之后才触发
  （`unclosed transport` / `Event loop is closed`），每次退出泄漏一个管道。
- `plugins/isolation.py` 新增 `close_process_transport`：幂等关闭已退出子进程的 transport；
  `IsolatedRunner` 一次性调用在 `finally` 中调用。`PluginWorker` 的重启、关停、崩溃回收、
  `_abort` 四条路径都关闭旧进程的 transport。
- `tests/test_wave4_plugins.py` 新增 `tear_down`，按 app lifespan 顺序先停 runtime 再
  `unload_all` 插件 worker。原先只停 runtime，47 个 worker 活过测试，141 个管道在后续测试里
  被 GC，警告误报到无关用例。
- 验证：`tests/test_wave4_plugins.py` 与 `test_plugin_isolation*.py` 在
  `-W error::ResourceWarning -W error::PytestUnraisableExceptionWarning` 下 41 通过 1 跳过。
- 后续：一次性调用（`run_entry`）的 `finally` 补上「未回收就 kill + wait 1s」，崩溃/无输出
  路径不再把仍在运行的子进程留给 GC（Python 3.14 下报 `subprocess N is still running`）。
  测试侧清理未关闭句柄：`test_deletion_durability.py` 用 `contextlib.closing` 关闭 sqlite3
  连接（`with sqlite3.connect(...)` 只提交不关闭）、`test_protocol_scan.py` 补 `server_close()`；
  `docs/verification-matrix.md` 的 `test_sidecar_build.py` 计数同步为 21 项。

### 修复：设置写入的布尔类型检查改为从模型类读取 `model_fields`

- **原来的错误表现**：`api/settings.py` 在实例上访问 `settings.model_fields`，Pydantic 2.11 起
  对此发出 `PydanticDeprecatedSince211`（V3 将移除），全量测试中 `test_settings_api` 的 6 个用例
  各报一条。
- 改为 `type(settings).model_fields[name].default`，语义不变。在
  `-W error::pydantic.warnings.PydanticDeprecatedSince211` 下修改前 6 失败 / 14 通过，修改后 20 通过。

### 依赖：webui 用 overrides 升级 js-beautify 链路的 glob/minimatch

- **原来的错误表现**：glob/minimatch 仅经 `@vue/test-utils` → `js-beautify` 引入，`npm audit`
  报 GHSA-qxr8-q827-836c、GHSA-c6wh-w8c3-cv3g、GHSA-g3hv-75wg-m249、GHSA-c859-jr93-m5j4（moderate）。
- `webui/package.json` 的 `overrides` 只作用于 js-beautify 子树：glob → 14.0.9，minimatch → 11.0.13；
  eslint 的 minimatch 不动，也不降级 `@vue/test-utils`。`npm audit` 0 漏洞，`npm run verify` 通过。

### CI：每周审计加入 npm audit；面板 dist 检查真正生效

- **原来的错误表现（审计）**：`audit.yml` 只跑 pip-audit，npm 公告回归不会被发现。新增
  `npm-audit` job（matrix：webui、desktop），沿用 `ci.yml` 的 pinned actions，只读 lockfile、不安装依赖。
- **原来的错误表现（dist 检查）**：depth-1 clone 不含 `github.event.before`，`git diff` 以 exit 128
  失败并被 `continue-on-error` 掩盖，检查从未生效。checkout 改为 `fetch-depth: 0`；force-push 导致
  基线不可达时输出 notice 并明确跳过。

### 测试：会话结束时关闭 hang 看门狗的 dump 文件

- **原来的错误表现**：`tests/conftest.py` 在导入时打开 `pytest-hang-dump.log`，没有任何钩子关闭它，
  每次运行结束都在解释器退出阶段报 `ResourceWarning: unclosed file ... pytest-hang-dump.log`，
  干扰泄漏检查。
- 新增 `pytest_unconfigure`：先 `cancel_dump_traceback_later` 让 faulthandler 释放引用，再关闭文件。

### 修复：协议一致性检查的 `--wait-event` / `--send-test` 从未被执行过

- **原来的错误表现**：`events.message_delivery` 在循环里直接 `await ws.recv()`，只在两帧之间比较
  截止时间。如果协议端一帧都不发，这次 recv 会一直挂着，直到外层每项检查固定的 30s 超时，
  报告里只有一个空的 `TimeoutError`，看不到本检查「等待窗口内没有消息事件」的结论。
  文档里写的 `--wait-event 30` 正好等于这 30s，所以就算协议端正常，也会在窗口结束前被外层超时截断。
  这两条 opt-in 路径都没有测试，一次都没有执行过。
- 现在每次 recv 都用剩余窗口作为上限，窗口到了就结束等待，并以本检查自己的消息判定失败；
  `check()` 增加 `timeout` 参数，事件检查的外层上限改为 `wait_event + 10`。
- `tests/test_protocol_conformance.py` 增加 4 项（6 → 10）：对参考端实跑 `--send-test` 与
  `--wait-event` 并全部通过；畸形发送目标不发送即失败；静默端在等待窗口内以本检查自己的消息失败；
  发送结果缺 `message_id` 会被抓出。`docs/verification-matrix.md` 的用例数同步更新。
- 本机 3310 passed / 31 skipped。改动只在 `soapbot.protocol.conformance`（运维检查工具，不在
  机器人运行时路径上）；要让服务器上的检查脚本生效，需要重新部署。

### 安全：备份恢复的来源校验改为默认拒绝（S-DEP-13 后续）

- **原来的错误表现**：`_check_sidecar` 只在 `.sha256` 边车有 HMAC 行且校验不符时才拒绝。
  边车缺失、边车只有摘要没有 HMAC 行、主密钥不可用这三种情况，都只打一条警告就继续恢复。
  能写备份目录的攻击者替换归档后，只要删掉边车，或把它改写成仅摘要，就能绕过 S-DEP-13
  加上的来源校验。也就是说，对这个攻击者来说 MAC 是可选的。
- 现在这三种情况默认抛 `BackupError`，拒绝恢复，消息提示确认来源后加 `--allow-unverified`。
  这个开关只跳过真实性这一层：边车里记录的摘要、manifest 逐文件摘要、路径越界检查和
  `PRAGMA integrity_check` 照常执行。MAC 出现之前的旧归档仍然能取回，但需要显式加开关。
- `scripts/restore.py`（收敛前的兼容入口）原先没有 `--allow-unverified`，在新行为下旧备份
  无法经由它恢复；现在补上这个参数，并透传给包内实现。
- `docs/backup.md` 同步改写。`tests/test_ops_readiness.py` 中用自造 zip（没有边车）验证
  manifest、越界、schema 和完整性检查的 4 个用例，改为显式传 `allow_unverified=True`，
  让被测的那一层真正起作用。
- 顺带：`ruff format` 调整了 `backup.py`、`scripts/check_desktop.py` 与测试文件的排版；
  `check_desktop.py` 的 `zip()` 补上 `strict=False`（B905）。行为不变。
- 本机 3306 passed / 31 skipped。主程序代码有改动，需要重新部署。

### 修复：插件仓两个维护脚本的行为缺陷；UpdatePilot CI 加 mypy、`__version__` 与 pyproject 对齐

- **soapbot-plugins（独立仓库）PR #34（`44e4f1d`）**：ruff 的 F401/F841 告警对应两处真实问题。
  `scripts/smoke_validate.py` 的 `--host-import` 名不副实：导入结果没有被使用，加载插件的模块
  写死为 `soapbot.*`。现在按这个前缀用 `importlib` 导入 `plugins.dispatch`、`plugins.loader`、
  `plugins.supervisor` 与 `security.audit`，开跑前打印宿主的名称、版本与路径；宿主导入失败时
  开跑前报一次并 exit 2（原先逐个插件报 `ModuleNotFoundError` 并 exit 1）。默认值仍为 soapbot，
  CI 的 Smoke 步骤不传该参数，冒烟行为不变。`scripts/fix_description.py` 原先先写 manifest
  再校验，校验失败时宿主不接受的内容已经落盘；现在先跑宿主的 `parse_manifest`，通过才写文件，
  `--dry-run` 走同一校验。插件包、索引与签名均未改动。
- **UpdatePilot（独立仓库）PR #22（`c14e0bd`）**：CI 在 ubuntu/windows × 3.10/3.12 四种组合上
  运行 `mypy updatepilot`；dev extras 补 `mypy>=1.10` 与 `types-PyYAML>=6.0`（缺少存根时，
  干净环境下 mypy 报 2 个错）。`constraints.txt` 只钉 action 运行时依赖，不动。
- **UpdatePilot PR #23（`e36078e`）**：`__version__` 改为从 `importlib.metadata` 读取（原先停在
  1.4.8，而发版只改 pyproject），未安装的源码树回退为 `0+unknown`；新增 `tests/test_version.py`
  2 项，钉住与 pyproject 一致以及回退路径。这一项本地未跑测试，以 CI 4/4 通过为准。
- 主程序代码与本机 3294 passed / 31 skipped 基线不变，无需重新部署。

### 修复：UpdatePilot 1.4.15（release notes 预检失败按约定返回 None）

- **UpdatePilot（独立仓库）1.4.15**：`github_latest_release_notes` 约定失败只返回 None，
  但原先没有捕获主机名预检 `_assert_routable_hostname` 抛出的 `RegistryError`。这个异常是
  `RuntimeError` 的子类，DNS 解析失败或解析到非公网地址时都会抛出。planner 调用方已经用
  `except RegistryError` 兜住，所以之前的实际表现只是 PR 正文少了 changelog 摘录，不会让
  更新 PR 失败。现在 notes 函数自己守住约定；两处 `_opener_for` 调用前补上 hostname 判空。
  mypy 从 7 个错误降到 0，其余几条是类型声明缺失造成的误报，补了 assert 和属性注解，运行时
  行为不变。新增 `tests/test_release_notes_dns.py` 3 项：预检真实运行，只打桩 `getaddrinfo`。
  updatepilot pytest 156 passed / 1 skipped，PR #21（`791ad1a`）。主程序代码与本机
  3294 passed / 31 skipped 基线不变。

### 修复：插件交付与送达状态（第五轮，soapbot-plugins）

- **P-08 qzone-composer 0.2.2**：`setup` 内部草稿函数的无用 `self` 参数使
  `/qzc-draft-now` 与每天 10:00 回调都报 `TypeError: missing 1 required positional
  argument`（真实隔离 worker 同样复现）。去掉未使用的 `self` 后手动、定时、隔离
  worker 三条路径共用同一签名；已有待确认草稿不覆盖，RSS 不可用/全被脱敏时返回
  明确状态，人工确认仍为独立操作。
- **P-09 / P-10 auto-chat 0.5.2**：每日主动发言额度 `day_count_spoke` 原先跨天不
  重置，次日满足条件也不再开口。新增 `spoke_day` 按统一业务日期清零，`last_spoke`
  保留以跨午夜仍受 4 小时最小间隔约束；旧数据无发送日期时从 `last_spoke` 推导当日
  额度。`/autochat-dry` 与 cron tick 共用同一个只读判定 `_decide_auto_chat`（开关、
  阈值、安静时段、当日额度、最小间隔、话题、随机掷骰），返回是否允许与首个阻止
  原因，演练不写计数。
- **P-11 / P-12 bili-scroll 0.2.3**：筛选只返回报告与待确认 bvid，定时路径在 `send`
  成功后才合并 `seen_bvids`——发送失败不再把视频记成已读导致两天送达 0 次；手动
  `/bili-scroll-now` 以命令返回为展示成功。调度 cron 与配置提示统一由 21:00 的
  同一组常量生成，修复提示写 09:00 而实际 21:00 的不一致。
- **P-13 / P-14 mood-diary 0.1.4**：周年判定与当日消息数/心情分档解耦，消息数
  0/1/6/15 都会发送周年句且周年优先；只有发送成功后才登记年份，失败保留待发并在
  同日重试。日记按会话+业务日期 upsert，送达状态单独存储（`delivered`），同日重复
  tick 不新增时间线条目或重复发送，次日正常新建并发送。
- **插件回归与发布**：soapbot-plugins PR #33（`c301814`）发布上述四个补丁版本并
  重签索引；新增 `scripts/check_plugin_delivery.py` 接入 smoke-validate 功能检查。
  第五轮报告快照中的 websockets/PyYAML、weather-alert 0.2.5 与 UpdatePilot 1.4.14
  已在当前 HEAD 前一轮修复，本轮核对不复改；主程序代码与本机 3294 passed / 31
  skipped 基线不变。

### 依赖：PyYAML 6.0.4（第四轮）

- **PyYAML 6.0.3 → 6.0.4**：按维护修复记录升级（合并键展开修复、wheel 构建依赖更新至
  LibYAML 0.2.6；未确认独立 CVE 编号）。`pyproject.toml`、`requirements.in`、
  `requirements.txt` 与 `requirements.lock`（全部 75 个 6.0.4 wheel/sdist 哈希）同步；
  本机 venv 实装 6.0.4，配置/插件清单/加载相关用例通过。当前锁文件 websockets 已为
  17.4（#239 已升级）。同轮其他仓库修复：weather-alert 0.2.5（分批推进/格式校验，
  0.2.3/0.2.4 因清单禁字与隔离 dataclass 加载问题封禁）、UpdatePilot 1.4.14
  （字节级行尾/UTF-8 保留与双重失败副本保留）。主程序测试基线保持 3294 passed / 31 skipped。

### 安全与依赖：websockets 17.4、运行时清单、FTS5 表级 secure-delete、备份源归档保护（第三轮）

- **直接依赖 websockets 14.2 → 17.4**（GHSA-6m5v-9gmr-5665：14.2 在受影响范围，17.4 为
  本次目标安全版本）。`pyproject.toml`、`requirements.txt`、`requirements.in` 与
  `requirements.lock`（全部 154 个 17.4 wheel/sdist 哈希）同步；本机 venv 实装 17.4 后
  WS/协议/网关/适配器/探针等 138 项定向测试通过。未把第三方公告当作已证实的远程漏洞。
- **修正 SQLite/运行时诊断并补齐 FTS5 表级设置**：`security/posture.py` 的 CVE-2026-119374
  描述改为 FTS5 secure-delete 处理堆缓冲区溢出（不再写成「%_idx 前缀残留」），并明确核心
  `PRAGMA secure_delete=ON` 与 FTS5 表级 secure-delete 是两套设置；`memory/db.py::_create_fts`
  对三张 FTS5 表显式写入 `secure-delete=1`（旧 SQLite 不支持时只告警不阻断启动）。
  `doctor` 新增 `runtime.expat_version`（<2.7.3 WARN，CVE-2025-59375）与
  `runtime.openssl_version`（3.0.x <3.0.18 WARN，CVE-2025-9232）运行时清单；测试
  `test_posture.py` 63 项、`test_deletion_durability.py` 3 项。
- **备份恢复 S-02/S-03 第三轮加固**：成功后轮转保护本次源归档（含其 `.sha256`）与恢复前
  快照，必要时暂时超出 keep 并告警、延后清理；`dry-run` 返回 `would_remove` 并在 CLI 列出
  预计删除对象；非 dry-run 恢复全程持有跨进程顾问锁，拒绝并发恢复；`tests/test_backup.py`
  39 项（新增 dry-run 计划删除、并发恢复锁）。
- 测试基线更新为 3294 passed / 31 skipped（本机 Windows 口径）。

### 修复：全程序复测 14 项（备份恢复、隔离插件 HTTP、UpdatePilot、插件与发布脚本）

- **S-02 / S-03 备份恢复轮转与回滚**。恢复先在 staging 完成解包与 SQLite 校验，
  再用 `keep=0` 创建恢复前快照，成功后才按保留数轮转；恢复最旧的 7 份归档之一不再因
  快照轮转删掉源归档（原表现为 `FileNotFoundError`）。数据库、密钥、配置的目标替换
  前记录原文件并把数据库 WAL/SHM 成组挪开；`_install` 或任一文件替换失败时逆序恢复
  全部原文件与侧车，成功后保留 `soapbot.db.pre-restore-*` 回退副本、清理非数据库旧
  副本与侧车备份。失败路径保留源归档、`.sha256` 侧车与快照。`tests/test_backup.py`
  37 项（新增 6 项：最旧归档恢复、失败保留与回滚、首/中文件替换失败参数化、加密归档
  默认 keep）。
- **S-01 / S-04 隔离插件 HTTP 与拒绝类型**。worker 的 `ctx.http.fetch` 统一为
  `fetch(url, *, method="GET", ...)`，宿主以关键字传 `method`；请求/响应 `bytes` 经
  base64 在 JSON 帧内可逆传输，worker 解码后返回 `(status, bytes)`，保留旧
  `fetch(method, url)` / `ctx.http("GET", url)` 调用与 `SafeHttpClient.MAX_RESPONSE_BYTES`
  （2 MiB）字节截断，不再转文本并截到 8,000 字符。未知 surface 抛
  `UnknownSurfaceError`（`CapabilityDeniedError` 子类，带 plugin/reason 并记录审计），
  不再因构造参数缺失抛 `TypeError`。`tests/test_plugin_worker_http.py` 9 项（新增 3 项：
  二进制请求/响应、超限按字节截断、未知 surface 稳定拒绝并审计；真实 worker 用例覆盖
  文本/图片/超限）。
- **UpdatePilot（独立仓库）U-01 / U-02 / U-03**。计划携带扫描提交、原行与文件
  sha256，写入前核对版本/原行/行号上下界，漂移即 `PlanStaleError` 并自动重新扫描；
  每个 PR 使用独立 git worktree，多文件编辑先全量预检、同目录暂存，再逐个
  `os.replace`，任一失败逆序回滚原文件；空计划 0，任何创建或审查发布失败非零退出，
  创建失败与审查失败分列。测试 150 passed / 1 skipped（新增 `test_plan_safety.py` 12 项）。
- **插件仓库（soapbot-plugins）P-01..P-05**。weather-alert 0.2.2：查询只读、按
  目标会话+地区+预警 ID 去重、仅成功播报/管理员确认后写入，经纬度有限值与范围校验
  （0 合法，拒绝 NaN/Inf）。skill-tree 1.0.3：复习周期使用设置的 days（首次点亮满
  days，之后按上次成功提醒加 days）、每日最多 3 条并轮换、发送成功才写 reviewed、
  失败指数退避（1h 起，上限 24h）。memory-weekly 0.1.4：补齐 `typing.Any` 导入，
  `get_type_hints(_fresh)` 可解析。三个补丁版本均已发布 release、更新索引并重签。
- **soapbot-pr 发布脚本 R-01 / R-02**。查询用 `git/ref/heads/{branch}`，更新用
  `PATCH` 到 `git/refs/heads/{branch}`（默认 `force=false`，仅显式 `--force` 才覆盖），
  创建用 `POST` 且正文 `refs/heads/...`；只有明确 HTTP 404 才进入创建流程，非快进/
  未授权/超时均停止并给出可恢复提示。
- **扫描性能**：`scripts/check_secrets.py` 的 `outgoing()` / `committed()` 由每个
  blob 启动一次 `git cat-file` 改为一次 `git cat-file --batch`，严格校验响应头、
  blob 类型、声明长度、对象顺序与尾随数据；本机 795 个对象扫描从 >120s 超时降到
  约 6s，`tests/test_hooks_supply_chain.py` 6 项恢复通过，检查条件不变。
- 测试基线更新为 3290 passed / 31 skipped（本机 Windows 口径）。

### 安全：SSE 路径独立校验 Origin（CVE-2026-57112 类）

- **真改动：`/api/chat/stream` 独立校验 Origin**。SSE 是 GET，不能走 CSRF 双提交；
  新增 `auth.enforce_trusted_origin(request)`（封闭信任集：回环源 + 显式
  `SOAPBOT_PUBLIC_ORIGIN`，无 Origin 的非浏览器客户端放行，跨站/`Origin: null` 拒绝），
  `stream` 建连时和 `event_stream` 每个 1.5s 重验周期各调用一次，跨站请求返回 403。
  认证/吊销/账户/成员关系重验是上一轮 #236 加的 `_recheck_stream_access`；Host 侧仍由
  `require_api_auth` 在无凭据回环路径上校验（有凭据请求以凭据为信任锚，不依赖 Host）。
  测试 +1（`tests/test_chat_api.py` 20 项）。基线 3280 passed / 31 skipped。
- **其余材料（核对为已有控制/不适用，无代码）**：CVE-2026-59219/111917 类 realtime 吊销已由
  #236 的 `_recheck_stream_access` 覆盖（每 1.5s 重跑 authenticate/账户/成员关系）；
  CVE-2026-122250 备份 manifest 路径：`backup.py` 不读取 manifest 中的源路径，成员只允许
  `data/`/`config/` 前缀（`_safe_member` fail-closed），恢复经文件字节 + `sqlite3` API，
  不拼接 `.restore` 点命令；CVE-2026-95627 dialog 递归 scope：无 `tauri-plugin-dialog`；
  tarfile 多个 CVE：`src/` 零 tarfile；FTS5 多个 CVE：仅建 FTS5 表、无不可信 DB 入口、
  `doctor` 版本 WARN；Ollama 升级不添加认证：文档已写明只绑回环/禁 `0.0.0.0`/轮换要求。

### 安全：启动钩子覆盖 sitecustomize/usercustomize；SSE 流内重验令牌吊销

- **真改动：启动钩子检测补 `sitecustomize.py` / `usercustomize.py`**。`scripts/check_site_packages.py`
  原先只查含 `import`/`exec` 的 `.pth`；这两类文件由 `site` 在每次解释器启动时自动 import，
  没有“仅仅是路径”的惰性形态。`findings()` 现在对每个 site-packages 根目录下的这两个文件名
  无条件报 finding（含悬空符号链接），CI（`scripts/check_site_packages.py`）、`make check`
  与安装器（`scripts/bootstrap.py::pth_problems` 直接复用同一份 `findings`）三处同时生效；
  `docs/deployment.md` 同步说明。测试 +2（`tests/test_site_packages_gate.py` 7 项、
  `tests/test_bootstrap_pth.py` 9 项）。
- **真改动：SSE 长连接在流生命周期内重验认证/吊销**。`GET /api/chat/stream` 原来只在建立
  连接时过 `require_api_auth`；现在 `event_stream()` 接受 `revalidate`，每个 1.5s 轮询周期
  重新执行 `_recheck_stream_access()`：`authenticate(request)`（校验签名、exp、jti/全局/
  subject 吊销）→ 账户仍 active → 会话成员关系仍有效，任一步失败或异常即结束流。
  `tests/test_chat_api.py` +2（19 项）：revalidate 返回 false 即停流、`_recheck_stream_access`
  遇 401 撤销 fail-closed。WS 仍只使用服务令牌（无用户 JWT/session 可吊销）。
- **本轮其余材料（核对后已有控制/不适用，无代码）**：FastAPI/Starlette BadHost（CVE-2026-48710）
  已由依赖式认证 + `_origin_allowed` 拒 Host==Origin + S-HOST 校验覆盖；`HTTPEndpoint`
  （CVE-2026-48817）零子类；`StaticFiles` Windows UNC（CVE-2026-48818）锁 `starlette 1.10.0`
  且 `/assets` 由 StaticFiles（realpath+commonpath，拒绝 `/`/`\` 开头）处理、SPA 兜底固定
  index.html；SQLite FTS5 新 CVE（11824/11822/119373）仍只在 <3.54.0，`doctor` 已 WARN，
  只建 FTS5 表且不打开不可信 DB；tarfile（CVE-2026-107784/23949/87910）零 `src/` tarfile，
  zip 独立校验；pickle/weights_only 无 torch/joblib/pickle；Tauri iframe/ACL 零 iframe、
  `require_window` 覆盖 8 个 app command；Flutter 深链无 intent-filter/命名路由；
  MCP OAuth/token_url 无 OAuth（仅 stdio）；DNS 重绑定已由 IP 钉住覆盖；容器逃逸属共享内核
  残余，worker 已带 PEP 578 观察钩子；LLM 输出渲染为纯文本插值、日志控制字符转义；备份恢复
  不解析 manifest 源路径、不用 sqlite3 `.restore`；文件上传只收 raw zip 且用 manifest 名/
  生成 staging，不复用上传 filename。基线 3279 passed / 31 skipped。

### 安全：备份恢复 staging 清理去递归（CVE-2026-12345）；Vite 预览服务器显式回环

- **真改动：备份恢复不再使用 `TemporaryDirectory` 自动清理**。全仓唯一一处
  `TemporaryDirectory` 是 `backup.py::_restore_plain` 的 staging 目录，里面放的是从
  备份归档读出的内容；在 `shutil.rmtree.avoids_symlink_attacks == False` 的平台
  （本机 Windows Python 3.12.10 实测为 `False`），清理期的目录树可被替换为符号链接，
  导致以进程权限删除/改权限到临时目录之外。现改为：
  - `tempfile.mkdtemp(prefix="soapbot-restore-")` 创建 0700 staging；
  - 归档成员一律写成 `member-NNNN` 生成名（不再是归档成员名拼出的 `data/...`/`config/...`
    子目录，也不进入目录层级）；
  - 新增 `_cleanup_restore_stage()`：只 `unlink` 本次创建的文件、只对空目录
    `rmdir`；发现任意符号链接/junction、子目录或未知条目就放弃清理并把目录留在
    temp（fail-safe，不递归删除）。测试 +3（`tests/test_backup.py` 31 项）。
- **真改动：Vite 预览服务器也显式绑回环**。`webui/vite.config.ts` 增加
  `preview: { host: '127.0.0.1' }`（预览服务器是独立的文件服务路径，不依赖继承
  `server.host`）；`tests/test_webui_dev_server.py` 同步断言 dev 与 preview 两处都写明
  loopback 且脚本不得出现 `--host`。生产面板由 FastAPI 静态服务，不经过 Vite。
- **其余材料（不适用/已有控制，零代码）**：Electron preload 缓存/V8 快照（本仓桌面端是
  Tauri，无 Electron）；Flutter `file_picker` `DISPLAY_NAME`（`mobile/pubspec.yaml` 只有
  `http` 与 `flutter_secure_storage`，无文件选择器/上传；CI Flutter 钉 3.50.0，高于
  Dart Zip Slip 修复线）；Werkzeug `safe_join`（无 werkzeug 依赖，SPA 静态投递不拼路径）；
  sqladmin/sqladmin `ajax_lookup`、SQLAlchemy 隐式笛卡尔积与 SQLite `contains()`→LIKE
  （无 sqladmin/ormar，无 `.contains(`/`.like(`/`.ilike(`，账户按 id 操作全 OWNER+凭据，
  删除带显式谓词）；LangChain 模板注入、LlamaIndex 硬链接路径遍历（均无依赖，无模板编译、
  无用户可控本地文件读取路径）；picklescan 黑名单盲区（无 pickle 加载器，s03 禁 pickle 原语）。
- 基线更新为 3275 passed / 31 skipped（本机 Windows 口径，新增 3 个备份清理测试）。

### 安全：SQLite FTS/WAL、会话与模板、归档、Ollama 与 Tauri 外部 CVE 复核

外部材料（CVE-2026-119372 FTS3/FTS4 UAF、CVE-2026-119375 WAL 页大小不匹配、
CVE-2026-35464 Flask 文件会话 pickle、CVE-2025-63389/CVE-2026-7482 Ollama 未认证与
模型加载器越界读、CVE-2025-27516 Jinja `|attr`、CVE-2026-7774/CVE-2026-11940
tarfile 链接条目、CVE-2023-31134/CVE-2024-35222/CVE-2026-42184/CVE-2026-96454
Tauri IPC）逐条核对后的结论：

- **SQLite FTS（不适用）**：本仓只创建 FTS5 镜像表（`messages_fts`/`memories_fts`/
  `knowledge_fts`），源码零 `fts3`/`fts4` 建表、零 `snippet()`/`fts3BestSnippet` 调用；
  CVE-2026-119372 的 FTS3/FTS4 UAF 没有运行对象。FTS5 查询走 `_terms()` 分词并逐项
  双引号包裹（`OR` 连接），`memory/store.py` 的 `_FTS_TABLES` 白名单把表名钉死。
- **SQLite WAL 页大小不匹配（目录前提 + 版本检测）**：CVE-2026-119375（<3.54.0）
  需要攻击者能在数据库同目录放置 `-wal`。`data/` 仅服务账户可写：安装器设 `0700`、
  `doctor` 递归检查 `deploy.data_dir_mode`；服务器实测 `/opt/soapbot/data=700`
  （数据库 600，`soapbot:soapbot`）。本机 SQLite 3.49.1、服务器 3.45.1 仍低于修复线，
  `doctor` 的 `db.sqlite_version` WARN 已把 CVE-2026-119372/119375/119374 三条写进
  提示与 remediation；升级解释器前不关闭 WAL（并发契约要求），也不在运行时降级
  `journal_mode`。
- **服务端会话与模板（不适用）**：无 Flask/cachelib/Jinja2 运行时依赖；会话是无状态
  JWT，没有服务端会话文件/反序列化面；`check_security_boundaries.py` 的 s09 门禁禁止
  `from jinja2` 与 `from_string(`。CVE-2026-35464（文件会话 pickle RCE）与
  CVE-2025-27516（Jinja `|attr` 绕过，修复线 3.1.6）无作用对象。
- **归档解析（不适用）**：源码零 `tarfile`；插件安装只收 zip，逐成员拒绝绝对路径、
  `..`、符号链接条目，剥前缀后做 containment 与总量/条目数上限（不依赖任何 tarfile
  filter）；CVE-2026-7774/CVE-2026-11940 的链接条目绕过没有作用面。
- **Ollama（已复核并补文档）**：本仓只做客户端，预设地址均为回环；`docs/model-providers.md`
  新增说明：本地 API 从设计上没有认证，升级不会添加认证，CVE-2025-63389（≤0.12.3）与
  CVE-2026-7482「Bleeding Llama」（GGUF 加载器越界读，修复 0.17.1+ 但不加认证）；
  版本下限仍为 ≥0.35.0，禁止 `OLLAMA_HOST=0.0.0.0`（跨机必须前置认证代理），历史暴露
  需轮换进程内存中的密钥。
- **Tauri IPC**：8 个 app command 都在实现内 `require_window`；`withGlobalTauri=false`，
  capability 只有 `core:event` 且无 `remote`，主窗口导航到 `127.0.0.1` 面板后是远端
  origin（无 IPC）、无 iframe、无自定义 URI scheme 深链。CVE-2026-96454 的 app command
  ACL 盲区正是 #213 的 `require_window` 补齐的那层；CVE-2023-31134/CVE-2024-35222/
  CVE-2026-42184 对应路径在本壳不成立。
- 本轮只改说明与 doctor 提示（`security/posture.py`），不新增代码路径，测试基线不变。

## [0.1.3] - 2026-12-14

**安全硬化与按轮跨类工具审批版本。** 自 v0.1.2 以来合入 #200–#232：桌面壳收窄 IPC、停止后端改用绝对路径；WebSocket 共享认证与重复头拒绝；数据目录 0700、记忆归属、SQLite 隔离与 checkpoint 串行化、密钥写入 `O_NOFOLLOW`、MCP 投毒工具不暴露、插件源码审计补齐、依赖索引与静态投递门禁修复；新增按轮跨类工具组合审批（读取类 + 出站类在同一轮出现时，第二类首次调用前由 owner 在面板或移动端确认，超时默认拒绝）。同时带上 UIA 只读控件树、协议端示例骨架、备份归档可选加密、工具返回内容的来源降级、模型每日 token 硬熔断与 B 站写面（默认关闭）。

### 安全：按轮跨类工具组合审批（读取类 + 出站类需 owner 确认）

- **补上的缺口**：`ModelStage._run_tools` 在同一轮（一个入站消息的全部工具回合）内
  记录已执行的工具类别。已经执行过一类工具后，**第一次**执行另一类工具前，向现有
  `APPROVAL_BUS` 发 `tool_combination` 请求并等待 owner 确认；批准后本轮后续调用不再
  逐次询问，拒绝/超时/取消一律 fail-closed，且同轮内拒绝对该类别粘滞。同类调用和本轮
  第一次调用不询问；既有的「工具返回内容污染后的下一轮拒绝出站」（`MODEL_TAINTED`）
  保持不变。
- **分类口径**：`PluginToolRegistry.tool_class()` 复用 `_tool_is_egress`——插件工具按
  归属插件已批准能力（无出站能力＝`read`），内置工具默认 `egress`（真只读需自报
  `egress=False`），MCP 与未知名称一律 `egress`。
- **审批载荷复用总线且不含参数值**：`ApprovalEvent` 增加 `category`（默认 `budget`）、
  `tool`、`tool_class`、`prior_class` 并进入显式白名单；通知器去重键改为
  `(category, request_id, kind)`，QQ 文案与手机 feed 区分「工具审批」。参数值不进入
  待批记录、事件或审计（这些会出进程）；界面只显示工具名、两类名称与会话。
- **决策面**：新增 `APPROVE_TOOL`（OWNER，和支付审批同级）；`GET /api/tool-approvals`
  列出待批，`POST /api/tool-approvals/{id}/approve|deny` 决策，决策要求 token 凭据
  （loopback 401），未知/已决定 404，运行时无审批门 503。等待上限默认 30s，可用
  `SOAPBOT_TOOL_COMBINATION_APPROVAL_TIMEOUT_S` 调整（仍受单轮工具预算约束）。
- **客户端**：Web 面板额度页每 2s 轮询待批工具组合并可批准/驳回；移动端审批页以
  `(category, request_id)` 为键（两种审批各自从 1 编号，不能互相覆盖）并按类别路由
  到对应决策端点。面板 dist 已重建。
- **测试**：新增 `tests/test_tool_combination_approval.py`（9 项）与
  `tests/test_tool_approval_api.py`（6 项）；`tests/test_budget_events.py` 的白名单
  断言补 4 个字段；`mobile/test/approval_test.dart` 增加工具组合事件解析。本机定向
  143 项通过，前端 `typecheck` / `i18n` / `api` / `lint` / `test` / `build` 全绿。

### 依赖：SQLAlchemy 2.1.8 → 2.1.10（用户豁免 14 天冷却提前升级）

- 2.1.10（2026-12-04 发布）包含对「编译器占位符令牌在带引号标识符内被替换」SQL 注入的
  修复。本仓没有把用户输入作为表名/列名/`ORDER BY` 标识符的路径（FTS 表名过白名单、
  migrations 用常量、`order_by`/`group_by` 用列对象），该类**不可达**；本次是预防性升级。
- 按仓库规则 2.1.10 还应冷却到 2026-12-18；用户 2026-12-14 明确选择**豁免冷却、提前升**，
  所以在这里写明理由与日期。
- 改动：`requirements.txt`、`pyproject.toml` 两处 pin；`requirements.lock` 中 sqlalchemy
  块换成 2.1.10 的全部 72 个 sha256（其余 37 条依赖不变）；本机 venv 已装 2.1.10，
  `check_deps` / `check_requirements_lock` 通过，DB/账号/安全 e2e 80 项通过。CI 的
  `--require-hashes` 一次性 venv 会再验一遍完整锁。

### 安全：密钥文件写入拒绝符号链接（`O_NOFOLLOW`）；临时文件与 HTTPEndpoint 复核

- **真改动：secret 写入加 `O_NOFOLLOW`**。`security/files.write_private_file` 与
  `security/crypto._write_key_file` 都是「以 0600 打开已知最终路径再写」。目录 0700 是
  主控制（`doctor` 递归检查），但如果权限回退成组/其他可写，一个放在该路径上的符号链接
  会把密钥写进攻击者选定的文件。现在两者都用
  `O_WRONLY|O_CREAT|O_TRUNC|O_NOFOLLOW`（平台没有该 flag 时退化），POSIX 上遇到符号链接
  直接 `ELOOP` 失败。测试 3 项（`tests/test_private_files.py`，POSIX-only）：符号链接被拒、
  普通文件 0600、Fernet 密钥写入器同样拒绝。
- **临时文件（不适用/已成立）**：全仓临时写入都用 `tempfile.mkstemp(dir=parent)` 或
  `NamedTemporaryFile(delete=False)`，没有「先拿可预测路径再 open」的写法；备份、加密、
  配置写入、QQ 菜单、token 预算与 B 站写面都如此。
- **Starlette `HTTPEndpoint`（不适用）**：本仓没有 `HTTPEndpoint` 子类，路由全是
  `@router.get/post/...` 装饰器；没有「非标准方法落到内部辅助方法」的派发面。
- **Host 头 / 重定向 / pickle / tarfile / WS / Tauri / Jinja2 / MCP OAuth / Ollama**：
  与 #211–#229 同一结论，本轮无新落点。

### 安全：WAL checkpoint 串行化（堵 WAL-reset 竞态）；writelines/重定向/文件端点复核

- **真改动：checkpoint 串行化**。SQLite 3.51.3 修复的 WAL-reset 竞态需要**两个连接同时
  执行 checkpoint**：一个重置日志时另一个也在重置，已提交的页可能被跳过，已确认的写入
  静默丢失。本仓解释器自带 SQLite **3.49.1**（低于修复线），`NullPool` 让每次 checkout
  都是新连接，删除路径在每次删除后做 `wal_checkpoint(TRUNCATE)`——两个并发 `/forget`
  正好构成这对连接。`Database.checkpoint()` 现在持有 `_checkpoint_lock`，把并发 checkpoint
  串成队列；PRAGMA 本体拆到 `_run_checkpoint()`，测试用它做红绿验证（去掉锁时用例失败，
  加回后通过）。
- **asyncio `writelines()` 背压（CVE-2024-12254，不适用）**：全仓零 `writelines()`
  调用；帧写入走 `writer.write()` + `await writer.drain()`（带超时），是正确的那条路径。
- **重定向 SSRF（不适用）**：不用 aiohttp；所有出站 httpx 客户端都是
  `follow_redirects=False`，插件索引的单跳重定向是手写并重新校验目标主机。**每一跳都要
  重新校验**这条原则，在「不跟随」下不需要额外代码。
- **文件服务端点（不适用）**：SPA 兜底返回固定 `index.html`、不拼 `full_path`；
  `/assets` 用 `StaticFiles`（realpath + commonpath，且拒绝以 `/` 或 `\` 开头的路径）；
  没有接受路径参数的 `FileResponse` 端点（#225）。
- **Tauri `is_local_url()`（不适用）**：没有自定义 scheme 映射，也没有远程 IPC origin。
- **Windows 旁路文件**：`doctor` 在 Windows 上是 UNKNOWN 并给出 `icacls` 指路，而不是
  假装已验证——这一条没有变成假 PASS。

### 安全：禁止 `--extra-index-url`（依赖混淆）作为回归门禁；WS 端点级认证复核

- **依赖混淆（真钉子）**：材料给的 N 号是「私有索引 + `--extra-index-url` 时，
  pip 在所有可见索引里取最高版本」，攻击者在公共 PyPI 注册同名更高版本即可接管安装
  （MAL-2026-17198 / Langflow）。本仓现状：`requirements.txt`/`requirements.lock`/
  `pyproject.toml`、`scripts/`、`deploy/`、`.github/workflows/` 里**没有任何**
  `--extra-index-url` 或自定义 `--index-url`；安装只走默认索引 + 本地 editable，
  且 lock 的每个 artefact 都有 sha256。新增门禁
  `test_no_extra_index_url_is_configured_anywhere`：把这行加进脚本、部署文件或 workflow
  都会红。
- **WS 端点级认证（PYSEC-2026-407，不适用）**：本仓没有「每个 WS 端点自己记得调
  validate_auth」的结构——认证挂在**整台 server** 的 `process_request` 上，同一服务
  里新增一个消息类型也绕不过它；#220 的模块级门禁保证每个 `websockets` server 都必须
  有该钩子，FastAPI 侧零 WS 路由。
- **pickle / tarfile / FTS5 / MCP OAuth / Tauri / Jinja2 / DNS 重绑定**：与 #211–#227
  的结论相同（无加载器、零 tarfile、版本 WARN、只有 stdio、`#213`、零 Jinja、
  已钉住校验过的 IP），本轮没有新落点。

### 安全：Vite 开发服务器显式绑定回环；vite 相似包名回归钉子

外部材料给了两条前端供应链路径：Vite 开发服务器的 `__vite-browser-external` 转义缺陷
（CVE-2026-140097，材料称已进 CISA KEV），以及冒充官方包的 scoped 包
（`@vite-tab/tab`、`@vite-pro/vite-ui` 等）在 CLI 首次调用时拉取并执行载荷。

本仓核对结果：

- 构建链是 `vite` + `@vitejs/plugin-vue`；**没有**任何非 `@vitejs/` / `@vitest/` 的
  vite 相似包名（typosquat 前提不成立）。
- 锁文件是 `vite 8.4.0`。查询 OSV（vite/npm/8.4.0）返回 **0 条 advisory**，本地
  `npm audit` 也没有 vite 条目——材料给的 CVE 编号在当前 advisory 库里查不到。8.4.2
  发布于 2026-12-08（6 天），按仓库的 14 天冷却规则暂不升级；这一条登记为观察项，不是
  「已修」。
- 开发服务器默认只在回环，但「默认」不是决定：`webui/vite.config.ts` 现在**显式**
  `host: '127.0.0.1'`，并新增回归门禁（`tests/test_webui_dev_server.py`）：
  配置必须写明 loopback，`package.json` 的任何脚本不得出现 `--host`（防止有人用命令行
  把它放开），依赖里凡名字含 `vite` 的只能是 `vite`/`vitest`/`@vitejs/*`/`@vitest/*`。

### 安全/测试：静态投递的路径穿越用例（SPA 兜底不按路径取文件）

外部材料里的 2026 模式是 `/{full_path:path}` 直接拼到前端目录、编码后的 `%2F`/`%2E%2E`
在路由之后才解码，从而越过框架对字面 `../` 的规范化。本仓的兜底路由**不使用**
`full_path` 取文件——它永远返回同一个 `index.html`；静态资源由 `StaticFiles` 的
realpath + commonpath 包含性检查负责（starlette 1.10 的 `lookup_path` 还会拒绝以
`/` 或 `\` 开头的路径，UNC 不做出站）。

新增 3 个参数化用例（`tests/test_static_delivery.py`）：`%2e%2e` 编码、`%2f` 编码、
`/assets/../../` 三条路径都不得返回文件内容（断言响应里没有 `class Settings` 这类源码
特征，也不会出现 passwd 格式），只允许 index 或 404。这是「响应字节与请求路径无关」的
回归钉子，而不是依赖某个框架版本的规范化行为。

### 安全：重复 `Authorization` 头一律拒绝；MCP 审批锚定元数据哈希；.pth 门禁复核

- **重复头的读取语义（真改动）**：Codecov 那次事故的根因是两条传输对「哪个重复的
  Authorization 算数」不一致（一端取最后一个、Starlette 取第一个）。本仓的共享读取函数
  用 websockets 的 `Headers.get`，它在键重复时抛 `MultipleValuesError`——异常被映射为
  「没有 token」，于是**重复头直接 401**，而不是挑一个。两端都不接受歧义头，就不存在
  「HTTP 校验的令牌与 WS 使用的令牌不同」这种分歧。测试 +1（`test_ws_auth.py` 14 项）。
- **MCP 审批锚定定义哈希（已成立，只补说明）**：`list_tools` 对服务器**原始**元数据做
  规范化摘要，与批准时记录的 `pinned_tools_digest` 比对；不一致即审计
  `mcp_tool_metadata_drift` 并拒绝（要求重新批准）。这正是 CVE-2025-54136「批准后改定义
  绕过重新审批」的关闭方式——批准的是一个哈希，不是一次动作。投毒描述另有 #215 的
  不暴露/不可调。
- **`.pth` 门禁（已存在，复核未重复实现）**：CI 的 `check_site_packages.py`、`make check`
  的 `site-packages-check`、以及安装器 `bootstrap.report_pth()`（装完就查这台机器的 venv）
  三处都在跑；发现即失败并提示「卸载不等于未执行，要在干净机器上轮换凭据」。
- **SSE（不适用）**：`/api/chat/stream` 是已归档消息的游标重放，不是模型 delta 流；服务端
  自己写帧，不解析第三方 `data:` 行，所以「跨 chunk 拆分的敏感 token」与「前导空白 data
  行原样回发」两类问题都没有管道。服务端不声称对增量流做脱敏。

### 安全/测试：账户「按 id 操作」的成员侧拒绝用例；Flutter 深链与打包工具复核

- **对象级授权（单租户模型，补钉子）**：账户的状态/绑定/成员授予端点全部是
  `OWNER + 凭据`，并在处理函数里再查 `actor.is_owner`；成员的自身身份只来自 token
  subject，从不读路径或正文里的 id。原有用例只覆盖「成员不能停用账户」，本次补两条：
  成员不能给任意账户绑 QQ、不能给任意账户授予会话成员（都断言 403）。GHSA 的
  「按 id 查出来再在应用层检查」在成员侧没有入口——成员能到达的只有 `/me` 与自己的会话。
- **Flutter Android 深链（不适用）**：`AndroidManifest.xml` 只有 `MAIN`/`LAUNCHER`，
  没有 `VIEW` 深链 filter，也没有 `flutter_deeplinking_enabled`；应用没有命名路由
  （`home:` 直接给 `_restoring`），所以「显式 Intent 携带 data URI 强制导航到敏感路由」
  没有目标。零权限应用即使发显式 Intent，也没有可导航的路由表。
- **打包/解压工具**：本仓不解压 wheel/sdist（构建后端 `hatchling==1.33.0`，由 pip 在
  隔离环境执行）；插件只收 zip 且成员名/符号链接/containment 独立校验，不依赖
  tarfile 的 filter，因此 CVE-2026-7774/11940 那类「链接条目绕过过滤器」没有作用面。
- **SQLAlchemy 隐式笛卡尔积**：本仓的删除都是显式 `WHERE id = ?`（记忆删除再加
  `AND scope IN (...)`），没有「多表 delete 缺连接条件」的写法。

### 安全：宿主启动的系统程序改用绝对路径（`taskkill` / `docker`）

外部材料里的「Dart 的 PATH 把当前目录排在前面」是一条持续模式：**裸程序名由加载器解析，
不由我们解析**。Windows 的搜索顺序在 `System32`/`PATH` 之前包含**当前目录**，所以进程
启动时所在目录里放一个同名 exe，就会执行它——「这个程序在 PATH 上」并不说明会跑哪一份字节。

本仓有三处这样的裸名调用，已修：

- `plugins/isolation.py` 结束卡住的插件 worker 时的 `taskkill`；
- `ai/code_exec.py` 的 `docker`/`podman`（先 `which` 存在性检查，却把裸名交给
  `create_subprocess_exec` 再解析一次）；
- `protocol/napcat.py` 的 `docker`（同样先查后裸名执行）；
- 桌面壳 `main.rs` 的 `taskkill`（Rust `Command::new("taskkill")`，Windows 同样先查当前目录）。

新增 `core/exec_paths.py`：`system_tool("taskkill")` 固定到 `%SYSTEMROOT%\System32`，
`resolved("docker")` 返回 `shutil.which` 的结果——**检查过的字符串就是执行的字符串**。
Rust 侧用 `%SystemRoot%\System32\taskkill.exe`，文件不存在才回退到裸名。MCP 命令本来就
先 `shutil.which` 再用绝对路径执行，未改。

测试：`tests/test_exec_paths.py` 6 项（System32 固定、`resolved` 返回绝对路径、三个旧
调用点的裸名不得回归、`code.run` 的 `argv[0]` 必须是 `which` 返回的路径）。

### 安全：数据库连接串在日志与 CLI 输出中脱敏；归档/移动端/传输层复核

- **真缺陷（已修）**：`soapbot migrate` 在非 SQLite URL 时把 `SOAPBOT_DB_URL` 原样
  `print` 到 stderr，`Database.init()` 也直接 `logger.info("database ready: %s", self.url)`。
  SQLAlchemy 的 URL 字符串含明文密码——这正是「日志作为凭据泄露通道」那一类
  （CVE-2024 系列里 `str(engine.URL())` 的用法）。新增 `memory.db.redacted_db_url()`
  （`make_url(...).render_as_string(hide_password=True)`，解析失败则用正则剥去 userinfo），
  两处都改走它；SQLite 路径无凭据、保持不变。测试 +2（正常 URL 脱敏、畸形 URL 兜底脱敏）。
- **归档解压（已成立，只补说明）**：插件安装不使用 `extractall`：逐成员 `_safe_parts`
  拒绝绝对路径/`..`、拒绝符号链接条目、剥前缀后再做一次 `resolve()` containment、
  解压总量有上限；备份恢复同样逐成员校验前缀与遍历，写到临时目录后再安装，符号链接
  元数据不会被沿用。CVE-2007-4559 / CVE-2024-12718 的「filter 不等于完全受限」在这里
  不是唯一防线。
- **移动端（不适用）**：Flutter 客户端没有文件选择/上传路径（无 file_picker/image_picker），
  `Uri.parse` 只用于拼接运营者配置的 `baseUrl` 与固定路径，不做基于 URL 的安全决策，
  因此 image_picker 文件名覆盖与 Dart 反斜杠解析差异都没有作用对象。
- **MCP 传输（不适用）**：本仓的 MCP 客户端只有 **stdio** 传输（换行分隔 JSON-RPC），
  没有 HTTP+SSE，所以「SSE 长连接缺少逐消息认证」不成立；描述处理与工具暴露已在 #215。
- **Pydantic（已修复版本）**：锁文件固定 `pydantic==2.14.3`，早于 2.4 的 `EmailStr` ReDoS
  不在依赖里。

### 安全：WS「accept 前拒绝」变成回归门禁；data/ 粘滞位与 journal 切换的边界写明

- **WS 双平面**：三个宿主侧 WS 服务在 #211 已在 `process_request`（握手阶段、101 之前）
  拒绝未鉴权连接；FastAPI 侧没有任何 WS 路由，HTTP 中间件不覆盖 WS 这一点在本仓没有
  作用对象。新增**结构性回归门禁**：扫描所有 import `websockets.asyncio.server` 的模块，
  必须出现 `ws_auth.reject_handshake`；唯一豁免是 `adapters/mock_onebot.py`（测试用
  平台替身，不部署，理由写在测试里）。第四个 WS 服务如果忘了这一步，测试会红。
- **data/ 的粘滞位与 journal 模式**：本仓的 mitigations 是 `0700`（属主专用）+ 安装器
  显式 chmod；`0700` 下非属主无法 rename/unlink 旁路文件，所以不需要粘滞位，也不存在
  「先粘滞再降级」的顺序问题。**不切换到 `journal_mode=DELETE`**：面板读与管线写并发，
  `DELETE` 让读阻塞写。本仓也从不做运行时 journal 模式切换——只在 `Database.init()`
  里设置一次（与「并发写入者活跃时降级会销毁已提交但未 checkpoint 的事务」那条正好相反：
  我们没有降级路径可触发）。
- **复核不适用**：委派衰减（无子 agent）、`weights_only` fail-open（无 torch/joblib，
  s03 已禁）、MCP 描述（#215 与用户消息同一处理且命中不暴露）、Tauri ACL（#213）。

### 安全/文档：Ollama 自身姿态、记忆「先判后写」确认、描述投毒与 fail-open 复核

- **Ollama（CVE-2026-103663，`/api/pull` 路径遍历 → 重启 root RCE）**：本仓只做客户端，
  所有预设地址都是 `127.0.0.1`。`docs/model-providers.md` 新增「Ollama 自身的安全姿态」：
  版本 ≥ 0.35.0、不要监听 `0.0.0.0`（API 无认证）、服务账户不得对 `/usr/lib/ollama`
  可写、不要以 root 运行。明确写「这是部署者的责任，本仓不启动/不打包/不升级 Ollama，
  `doctor` 也不探测远端版本」。
- **记忆写入顺序（LateGate 模式）**：核实为**先判后写**——抽取的记忆与折叠摘要都在
  `add_memory`/`save_summary` 之前过 `vet_memory`，被拒候选 `continue`，不产生行、不推进
  水印、不写向量；`test_poisoned_memory_is_not_persisted` 断言零行，fold 用例断言旧摘要
  保留。不是「先落盘再回滚」，因此不存在「回滚前对下一轮可见」的窗口。组合式/休眠投毒
  仍不在单记录门禁射程内，残余风险已列。
- **MCP 描述投毒**：与用户消息走同一套不可信输入处理（`scrub_tool_text` → 命中即标记 →
  #215 起不进 `schemas()`、`call()` 直接拒），不是只筛查用户消息。
- **pickle fail-open**：仍是 #218 的结论——本仓无 torch/joblib，s03 五条禁止
  `pickle`/`allow_pickle`/`torch.load`/`joblib.load`，没有「安全加载失败后回退」的对象。

### 安全/文档：MCP 工具「组合」策略仍是缺口；反序列化 fail-open 与外部 SQLite 导入面复核

外部材料（Stanza CVE-2026-54499 的 `weights_only=True` fail-open 回退、CrewAI/Kimi Code 的
委派约束不传递、MCP 描述投毒与组合攻击、FTS5 `secure_delete` 悖论）逐条核对后的结果：

- **反序列化 fail-open（不适用，且已有门禁）**：本仓没有 PyTorch/joblib 依赖，也不加载
  `.pt/.pth/.pkl`；`check_security_boundaries.py` 的 s03 五条门禁禁止
  `import pickle`、`pickle.loads`、`allow_pickle=True`、`torch.load(`、`joblib.load(`。
  「安全加载失败后回退到不安全加载」在本仓没有可回退的对象——没有安全加载器，也没有
  不安全加载器。优先格式是 JSON/YAML（`yaml.safe_load` 由另一条 gating 规则约束）。
- **外部 SQLite 文件（不适用）**：知识库端点只接受 JSON 正文（`content` 字符串），插件
  安装只接受 zip 且走源码审计；没有「上传 .db 并打开」的入口，因此不需要为不可信
  FTS5 文件另加隔离进程。FTS5/3.54.0 的部分已在 #215 记录（doctor WARN）。
- **MCP 工具「组合」（当时登记为缺口；已由 #232 按轮跨类审批关闭）**：描述投毒已由 #215 收紧
  （命中即不暴露、不可调）；记录本节时只有逐调用控制（`vet_arguments` 的来源/污点/出站、
  能力授权，以及 #204 的工具返回污染后下一轮拒绝出站）。随后用户拍板「按轮跨类」，
  #232 增加按轮跨类审批（同轮读取类 + 出站类需 owner 确认，参数值不入审批载荷），
  见本段上方条目与 `docs/security-model.md`。
- **委派衰减（不适用）**：本仓没有子 agent/委派链，单模型单调用链；若未来引入多 agent，
  必须在委派入口校验「子任务权限 ⊆ 父任务权限」，并按调用点重新授权——已写进残余风险。

### 安全：插件源码审计补齐帧链与 `__getattribute__` 逃逸属性

PYSEC-2026-486 的根因是**两套 blocklist**：主执行路径禁用 30+ 个属性，子进程包装器只
禁用 11 个，恰好漏了 `__traceback__`/`tb_frame`/`f_back`/`f_builtins`——从异常出发
走帧链就能拿到真实 builtins。CVE-2026-40158 是同一张表的另一个洞：`type.__getattribute__`
是属性访问，被禁的 `__subclasses__` 只是字符串常量，AST 检查只盯 `ast.Attribute` 的
`.attr` 就漏掉了这个跳板。

本仓没有第二份列表可漂移：`code.run` 不靠 Python 级 blocklist，靠容器（无网络、只读根、
tmpfs、非 root、资源上限）；插件源码审计只有 `BANNED_ATTRIBUTES` 这一份。本次把这
一份补齐：

- 新增 `__traceback__`、`tb_frame`、`tb_next`、`f_builtins`、`f_code`、`__self__`、
  `__getattribute__`；原有 `__class__`/`__subclasses__`/`f_back` 等不动。
- 两个用例：完整帧链 `exc.__traceback__.tb_frame.f_back.f_builtins['exec']` 必须
  同时命中四个属性；`type(()).__getattribute__(…, '__subclasses__')` 必须命中
  `__getattribute__`。
- 边界照旧：静态审计挡「源码里写出来的名字」，计算出来的名字（`getattr(x, name)`）
  由导入钩子与进程边界兜底——文档写明，不声称静态审计能枚举所有绕过。

### 安全：记忆归属结构解析；SQLite 不用共享缓存；取消语义复核；投毒 MCP 工具不暴露

外部 CVE 分析（CVE-2026-116575 分隔符注入、CVE-2026-54519 认证但无归属校验、
CVE-2026-51290 共享缓存锁管理 UAF、CVE-2026-54140 MCP 描述投毒、
GHSA-7P8G-6C6G-H9W7 装饰性租户参数）逐条核对后的结果：

- **记忆作用域键**：键固定为 `adapter:scene:target` 三段，`adapter` 来自注册表、
  `scene` 是字面量，两个不同的 `(adapter, scene, id)` 元组不可能拼出同一个键；
  技能目录名用可逆百分号编码（`group:1` 与 `group_1` 不共享目录）。
- **归属检查（真缺陷，已修）**：`_owns_scope` 原来用 `scope.endswith(":private:<uid>")`
  判断「是不是这个用户的私聊记忆」。群号里若含 `:private:<uid>`，群作用域也会
  命中该后缀，从而允许群成员删除该用户的私聊记忆。改为按字段解析：中间段必须是
  `private`、目标段必须等于 `user_id`。做了红绿验证：旧逻辑下新用例失败，新逻辑通过。
- **删除语句带上授权谓词**：`/forget` 先查记录再校验归属，随后却只按主键删除——
  两条语句不是一次决定。`MemoryStore.delete_memory` 新增 `scopes=`，把授权写成
  `DELETE ... WHERE id = ? AND scope IN (...)`；空集合直接拒绝，绝不退化成「任意
  scope」。面板的运维路径仍按 id 删除（它有自己的 `MANAGE_CONFIG` 门）。
- **对象级归属**：`/forget` 先查记录再校验归属，「不存在」与「不是你的」返回同一句话
  （不可当存在性探针）；面板 `/api/memory/*` 是 `MANAGE_CONFIG` 运维面，普通成员没有
  任何按 id 读写他人记忆的路径。
- **SQLite**：全仓没有 `PRAGMA read_uncommitted`、没有 `cache=shared`/共享缓存
  （`Database` 用 URI 打开独立连接 + WAL + 单写锁）。新增回归测试：运行时
  `PRAGMA read_uncommitted` 必须为 0，且源码扫描不得出现这两个开关——这样以后加
  「性能优化」时会被测试拦住，而不是靠记得。
- **投毒 MCP 工具不再暴露（行为收紧）**：描述与 `inputSchema` 的 `description` 原本
  清洗后仍转发给模型，只记一条 `block` 审计。描述是模型**每轮**都会评估的指令位置，
  清洗不等于它不再引导调用。现在命中的工具不进 `schemas()`、按名字调用也直接
  `McpError`（拒绝发生在 `call()`，不依赖模型「没看见」）；运营者仍能在
  `/status` 的 `suspicious_tools` 与审计里看到它，面板不会静默丢一个工具。
- **SQLite 版本（检测，不是修复）**：`doctor` 新增 `db.sqlite_version`。低于 3.54.0 时
  WARN：`secure_delete=ON` 仍会在 `%_idx` 的活行里留下被删词项的前缀（SQLite 2026-11-17
  的 check-in 才修），同一版本界线还包含 `fts5DoSecureDelete` 的堆越界（CVE-2026-119374）。
  本机解释器自带 **3.49.1**，所以这条现在是 WARN；升级 SQLite 只能靠换解释器/系统库，
  在此之前「/forget」对 FTS 词项是逻辑删除，文档已如实写明。
- **取消语义（复核结论，未改代码）**：24 处 `CancelledError`/`suppress` 站点逐条看过，
  业务路径全部 re-raise（`providers/base.py` 显式先判类型再抛）；`suppress` 只出现在
  `stop()`/关闭 socket/等待已取消任务的 teardown 里，不存在「吞掉取消后继续执行」的
  路径，因此不需要 `uncancel()`。唯一的 `__aenter__`（`BilibiliClient`）不申请资源，
  HTTP 客户端是惰性创建，取消不会留下半初始化句柄。
- 测试：记忆归属 4 项、带作用域的删除 1 项、SQLite 隔离 1 项、MCP 工具隐藏/拒调 2 项、
  SQLite 版本检查 3 项。

### 安全：WS 认证收敛为一个共享函数，默认不接受 URL 里的 token

外部分析（PYSEC-2026-3642 / CVE-2026-53869 的同类结构）指出：WebSocket 路径若各自内联
实现认证，检查会漂移；HTTP 中间件也不覆盖 WS 升级。本仓核实后：

- 三个 WS 服务（OneBot 网关、反向监听、`soapbot.protocol` 协议端）原本各自解析头/查询串
  并比较 token。现在统一走 `src/soapbot/core/ws_auth.py`：头解析、查询串策略、常量时间
  比较、握手拒绝只存在一份；新增 `tests/test_ws_auth.py` 12 项钉住规则。
- **鉴权提前到握手阶段**：`process_request` 返回 `401`，对端拿不到 101、不进消息循环；
  handler 里的检查保留为纵深。
- **默认不接受 `?access_token=`**：完整 URL 会进代理日志、CDN 缓存与历史记录。确实无法
  设置请求头的 OneBot 实现由操作者显式开启——网关/桥共用
  `SOAPBOT_ONEBOT_ALLOW_QUERY_TOKEN`，`adapters.yaml` 可用 `allow_query_token: true`。
- 这些是**服务令牌**（无 `exp`、无角色行），连接期间没有可复查的过期/角色状态；用户令牌
  的 HTTP/SSE 路径仍在 `api/auth.py`，两者不混用——文档已写明。
- 本仓没有 MCP OAuth 流程、没有 PyTorch 依赖，对应两条 CVE 不适用；`filelock` 不在依赖里。

### 安全：数据目录必须只有服务账户可写（SQLite 侧车文件篡改）

SQLite 把 `-wal` / `-journal` 当作**数据库的一部分**：能写数据库所在目录的本地用户
可以换掉侧车文件，下次打开时那些页会被当作已提交事务重放（CVE-2026-112940 的同类结构）。
本仓的处置是限制目录写权限，而不是改 `journal_mode=DELETE`——面板读与管线写是并发的，
`DELETE` 会让读阻塞写，是产品回退。

- 安装器（`scripts/bootstrap.py`，Windows 共用）在 POSIX 上把 `data/` 与 `config/`
  设为 `0700`；此前只依赖默认 umask，遇到 `0002` 或共享父组时目录是组可写的。
- 新增部署姿态检查 `deploy.data_dir_mode`（`soapbot doctor` / `make doctor`）：
  **world-writable 判 FAIL（HIGH）**、group-writable 判 WARN（MEDIUM）、只有属主可写
  判 PASS，缺失/Windows 判 UNKNOWN（不冒充已验证）。
- 检查是**递归**的：`data/` 下的子目录与文件逐个看（上限 5000 项）。侧车替换要的是
  数据库所在目录的 rename 权限，而 config、备份与协议端 env 都在子目录里；world-writable
  的子目录或文件同样判 FAIL，group 判 WARN。这对应外部建议里的
  `find data -type d -perm /o+w` 审计，而不是只看顶层目录。
- 本仓不依赖 `filelock`，也没有 SQLite 锁文件可校验；单实例用的是启动时检查的 pid 文件。
  对应建议中的这一条不适用，已写明而不是"看起来做过"。
- 测试：`tests/test_posture.py` 新增 8 项（top world/group/owner-only、子目录 world、
  文件 world、子目录 group、缺失、报告接线）。

### 安全：桌面壳 IPC 面收窄（全局 API 关闭，命令按窗口授权）

Tauri 的 capability/ACL 只覆盖 **plugin** 权限；通过 `generate_handler!` 注册的 app
command 对壳里任意一个 webview 都可调用。此前 `withGlobalTauri` 是开的，等于把整个
IPC API 挂到 `window.__TAURI__` 上——注入进页面的脚本不需要找能用的命令，`update_install`
就在那里。

- `tauri.conf.json` 的 `withGlobalTauri` 改为 `false`；新增 `desktop/ui/tauri-api.js`，
  只暴露页面真正用到的 `invoke` 与 `listen`（都在 `__TAURI_INTERNALS__` 之上），两个页面
  先加载 shim 再加载自己的脚本。
- 8 个 app command 全部加 `require_window(&window, &[...])`：`probe_panel`/`panel_url`/
  `restart_hint`/`open_updater` 只接受 main，`update_check`/`update_install`/`update_cancel`
  只接受 updater，`update_status` 两者都接受（主页面要显示版本行）。
- 桌面壳门禁新增三项：`ipc.windows`（每个命令必须声明调用窗口，且辅助函数存在）、
  `ipc.global_api`（全局 API 必须关、页面必须先加载 shim）、`ipc.remote_origins`
  （capability 的 `remote` 块与 v1 的 `dangerousRemoteDomainIpcAccess` 都拒绝）；
  现有 capability 仍只授予 `core:event`。
- 验证：`cargo check --locked`、`cargo test`（19 项，新增窗口白名单 1 项）、
  `check_desktop.py` 32/32、`tests/test_desktop_config.py` 46 项（新增 5 项反向用例）。

### 文档：全量基线回到「本机 Windows」口径（3225 / 25）

数据目录权限那批新增了 3 项 POSIX 文件模式用例（`chmod` 语义），它们在 Windows 上
按 `skipif` 跳过。此前把看板与三份文档写成 Ubuntu 的 3228/22，而「本机基线」四个字
在这台机器上跑出来是 **3225 passed / 25 skipped**。现在看板与 live 文档统一写本机
数字，并在同一句里注明 Ubuntu CI 跑满 3228/22、差的就是那 3 项——不再让文档暗示一个
本机跑不出来的数。历史轮次记录不动。

### 依赖：面板开发依赖的 CVE 修复（12 → 5，critical 清零）

全量依赖审计结果（`npm audit` / `pip-audit` / `cargo audit`，2026-12-13）：

- **面板（webui）**：12 条（11 moderate、1 critical），全部在开发/测试工具链，未进入运行时
  bundle。`npm audit fix`（非破坏）把 `@vue/test-utils` 升到 2.6.0、`js-beautify` 升到
  2.0.3，**critical（cross-spawn 经 editorconfig 传递）清零**；剩余 5 条 moderate 全在
  `editorconfig/glob/minimatch` 这条链上，npm 只给 `--force` 降级方案（会把
  `@vue/test-utils` 降回更旧的版本），故保留并在此登记：只影响 `npm test` 工具链，
  不进入发布产物。
- **运行时**：Python `requirements.lock`、updatepilot 的 `constraints.txt`、桌面壳
  `Cargo.lock`、`desktop/package-lock.json` 均为 **0 条已知漏洞**。
- **本机 venv**（非仓库）：审计发现 32 条（filelock 4.2.4、opentelemetry-api 1.45.1、
  dnspython 2.9.1），已升级到修复版本并复扫为 0。
- `webui/package-lock.json` 随本条目更新；`vitest 69 项`、`eslint`、`vue-tsc` 通过。

### 新增：控制面第三增量的只读部分——UIA 控件树（`soapbot uia`）

用户拍板「只做只读控件树」，不做注入、不做窗口绑定、不做浏览器通道。

- `soapbot uia list` / `soapbot uia tree <序号>`：输出有界控件树（角色/名称/
  AutomationId/坐标），序号是**白名单过滤后**的下标，不能指名被排除的窗口。
- 三道门与抓屏同构但开关独立：`SOAPBOT_UIA_ENABLED`、
  `SOAPBOT_SCREEN_DEDICATED_MACHINE`（同一份物理隔离声明）、
  `SOAPBOT_UIA_WINDOW_ALLOWLIST`（标题或 exe 子串，空 = 全拒）。
- 固定上限 depth 4 / 200 节点 / 名称 120 字符；控制字符折叠、名称无法伪造多行；
  句柄消失时拒绝而不是顶替。
- 可选依赖 `soapbot[uia]`（comtypes，Windows only）；测试用假树覆盖门/白名单/上限/
  名称净化，不启动真实 UIA。

### 新增：协议端示例骨架（`examples/protocol_backend/`）

用户拍板「我出示例骨架」。给个人号协议端一份**可运行、不含登录实现**的
`ProtocolBackend`：内存假平台 + 四个契约方法 + 事件翻译，`--backend
examples.protocol_backend.example_backend:ExampleBackend` 直接启动，随后可用
`check_protocol_conformance.py` 跑一致性套件。

- 只声明真能发的段类型（`send.text` + 三个读动作），不承诺 `image/at/reply/record/file`；
- 事件必须经 `end.publish_message`（由服务做校验与 `seq`），后端不碰 socket；
- 放在主仓库而非插件仓：它 `import soapbot.protocol`、运行在协议端进程里，与插件宿主
  不是同一个信任边界；
- `tests/test_protocol_example_backend.py` 用服务自己的 `module:Class` 加载方式钉住示例，
  文档 `docs/protocol-end.md` 给出启动与验收命令。

### 新增：备份归档的可选静态加密（`SOAPBOT_BACKUP_PASSPHRASE`）

备份归档里有 `secret.key`、`jwt.key` 与 `.env`——它是主密钥，不是普通数据。以前只有
0600/0700 与本地存储，副本离开主机（U 盘、rsync 目标、网盘目录）就没有保护。

- 设置 `SOAPBOT_BACKUP_PASSPHRASE`（≥12 字符）后，`backup create` 写
  `soapbot-backup-<时间戳>.zip.enc`：scrypt 派生密钥 + AES-256-GCM 分块加密，带结束
  记录（截断、重排、改字节、尾随数据都会拒绝，且不会产出一个「更短但合法」的归档）。
- 口令只从环境变量读，不写进归档、manifest、sidecar 或日志；`backup restore` /
  `backup verify` 需要同一口令，缺口令时明确报「这是加密备份」。
- `.sha256` 边车对**密文**校验（副本在盘上就是密文）；manifest 与逐文件摘要对解密后的
  明文校验；轮换与 `backup list` 同时认 `.zip` 与 `.zip.enc`。
- 默认不设 = 行为完全不变（明文 zip）；仍然是本地备份，**不内置上传**。
- 边界：保护静态副本，不保护已攻陷的运行中主机（口令在其环境变量里）；归档仍含
  `secret.key`，能解开插件加密存储。

### 文档：自主能力设计稿与实现对齐（挑音色早已实现、控制面第二阶段已落地）

`docs/autonomous-capabilities-design.md` 的抬头仍写着「挑音色管线未实现、控制面未开工」，
`docs/qq-autonomy-design.md` 也说 `voice_self_select` 只是配置开关——两处都与代码不符：

- **挑音色**：`voice/picker.py` + `core/stages.py` 的 `ReplyStage` 早已接线（#56）：
  `voice_self_select` 开启且操作者未手动指定音色时，按人格+会话挑一次并缓存，结果写
  `voice_pick` 进 trace；候选表宿主固定、模型不能捏造。新增 §2.4 落地记录。
- **控制面第二阶段**（键鼠注入）2026-11-18 已落地（§1.8，默认关、三重门），抬头同步改正；
  真正未开工的是**第三增量**（UIA 控件树/窗口绑定/浏览器通道）。
- `qq-autonomy-design.md` 顺带更新：NapCat 已弃用（个人号走自备协议端/OneBot 11 桥）；
  B 站字幕已有真实接口验证（#59），未做的只剩 dsh-bili-humanism 完整改编。

### 新增：工具返回内容的来源降级（`model_tainted`）

参数来源标记此前只区分「宿主构造 / 模型输出 / 日志遥测」：模型输出的资源要过宿主检查，
但在**看过工具返回内容之后**发出的下一次工具调用与普通模型输出没有任何区别——被污染的
网页、文件或 MCP 结果可以推动模型去发送、发布或操作本机。

- 新来源 `model_tainted`：一轮里只要某个工具真的执行并返回了内容，后续轮次的参数就带这个
  标记（`ai/stages.py`）。
- 动作边界（`plugins/dispatch.py`）据此把**出站/有副作用**的工具拒绝掉
  （`tainted_egress`）：归属插件获批 `send` / `send_media` / `http` / `browse` /
  `qzone_read` / `qzone_write` / `bilibili` / `bilibili_write` / `control` 的工具，宿主内置
  工具（默认出站，`code.run` 在内）与 MCP 外部工具（第三方进程，无法判断）。
- 只读工具仍可用，检索链不受影响；新的一条用户消息重新开始，不带污染。
- 审计：拒绝写 `parameter provenance: tainted_egress`，与被拒绝的工具调用同一股流。

### 新增：模型花费的每日硬熔断（`MODEL_DAILY_TOKEN_BUDGET`）

此前只有「单会话 token 上限」（内存里、换会话就重新开始）与消费审批（申请/批准），
**没有部署级的硬停**：新开一个会话、或者重启进程，成本就能重新跑。补上：

- `SOAPBOT_MODEL_DAILY_TOKEN_BUDGET`（默认 `0` = 不限）：整个部署每天累计的模型
  token 上限，**落盘在 `data/llm-usage.json`**，换会话、重启、崩溃都不重置。
- 每轮模型调用前检查、调用后按同一近似口径（provider 报的用量 / 流式按长度估算）
  计入；超限即不再调用模型，回固定话术「今天的模型额度已经用完」，并写审计
  `budget / model_tokens_daily / deny`。
- `GET /api/llm/usage`（MANAGE_CONFIG）返回 `{enabled, limit, used, remaining, date}`；
  面板「额度」页新增「今日模型用量」卡片（仅在上限非 0 时出现）。
- 台账不可读时从当日起始计数并记 warning，而不是因为一个坏文件让所有模型调用失败。

### 新增：B 站写面（`bilibili_write`）——评论 / 动态 / 点赞 / 投币

用户拍板做完整写面，按 `docs/reference-batch9-evaluation.md` 的 bili-cli 护栏清单落地。

- **新能力位 `bilibili_write`**，与只读的 `bilibili` 分开审批；宿主开关
  `SOAPBOT_BILI_WRITE_ENABLED`（默认 false）再加一道；Cookie 必须同时含 `SESSDATA`
  与 `bili_jct`（CSRF），缺后者会直接说「Cookie 里没有 bili_jct」而不是平台的 `-111`。
- **surface `bilibili.write`**：四个动词。每次真正写要 `confirm=true`；`dry_run=true`
  只回预览（动作、目标、字数、今日余量），不发请求也不计预算。
- **护栏是结构性的**：每动词最小间隔与每小时上限（评论 10s/30、动态 60s/5、点赞 2s/30、
  投币 5s/10）；每日硬上限持久化在 `data/bilibili-write.json`（评论 30、动态 5、点赞 40、
  投币 5 个），重启不重置；单次投币 ≤2。`-412`/`-352`/HTTP 412 风控立即停，不重试。
- **审计只记动作、目标与字数**，正文与 Cookie 不进审计、日志或报错。
- 主机白名单：`api.bilibili.com`，动态唯一的 `api.vc.bilibili.com`；不跟随重定向，
  固定 UA，`trust_env=False`。bvid/av 号/链接先经 view 端点解析成 `aid`。
- `ctx.bili_write(...)` 在进程内与隔离 worker 同名同形（`test_bilibili_write.py` 25 项）。
  **真实账号联调未做**：需要操作者本机配置自己的 Cookie；本批只到「wire 与护栏可测」。

## [0.1.2] - 2026-12-13

**替代 v0.1.1 的桌面包。** v0.1.1 的壳点「检查更新」没有反馈、自托管安装上更新卡在
安装器、启动探测会卡死（#197、#198）。从 v0.1.1 升级直接运行安装包即可，旧版开着也行。

### 修复：「检查更新」只有托盘一个入口，而且点了没有任何反应

- **窗口里没有更新按钮**。「检查更新」只存在于托盘菜单，而它的全部反馈是往**壳自己的
  页面**推一行状态。壳的窗口一打开面板就换成了面板（远程页面，拿不到壳的 IPC），那个页面
  连同它的监听器已经不存在——所以在最常见的情况下，点「检查更新」要么毫无反应，要么应用
  突然关闭。
- **自托管安装上更新必然卡住**：安装器就地覆盖文件，而壳自己拉起的
  `binaries\soapbot-backend.exe` 还在运行；运行中的 exe 无法被打开写入，NSIS 停在
  「Error opening file for writing」，此时主程序已被替换——点「忽略」是新壳配旧后端，
  点「中止」是壳已退出且不会重启。安装器只结束主程序（`CheckIfAppIsRunning`），不碰后端。
  手动重装、以及由旧壳发起的应用内更新，同样卡在这一步。
- **检查和下载没有超时**：更新插件默认永不超时，连接被接受后不再回话，就永远停在
  「正在检查…」。
- **连点两次会并发两次下载和安装**；验签失败显示的是插件英文报错的前 40 个字符，而不是
  「签名校验未通过」。
- **`requireSignedVersion` 没开**：清单本身不签名，改写清单可以做到「新版本号 + 旧包的
  合法签名」——一次能通过校验的降级。
- `check_desktop.py` 的「更新面」检查只看事件名是否同时出现在 `main.rs` 和 `ui/main.js`：
  两条都满足、检查通过，而功能不可用。

修复：

- **更新界面做成独立的本地窗口**（`ui/updater.html`）。壳页面上的「检查更新」按钮、窗口
  菜单栏「帮助 → 检查更新」、托盘菜单项，三处打开同一个窗口、走同一个函数。
- 流程改成一个带锁的状态机：检查 → 发现新版本（停下等人点「下载并安装」）→ 进度 → 校验
  签名 → 安装。安装必须在窗口里再点一次，没有任何入口会自己开始下载可执行文件。
- 安装器启动前在 `on_before_exit` 钩子里停掉壳自己拉起的后端；安装器没能启动则把后端
  拉回来。检查 20 秒总超时；下载连接 10 秒、单次读 30 秒超时（慢链路不会被整体打断）。
- 安装器自己也会结束后端（`desktop/src-tauri/windows/installer-hooks.nsh`，`PREINSTALL` /
  `PREUNINSTALL` 两个钩子），所以手动重装、以及旧壳发起的应用内更新也装得完。用的是原版检查
  对主程序用的那套办法：把后端的 exe 登记进 Restart Manager 会话，关掉占着这个文件的进程
  （onefile sidecar 的引导进程和解释器，映像都是它），不波及别的安装。只是不带提示——主程序
  仍然先由原版那一句提示问过；在那一句上取消安装，后端不动。
- 防重入；下载可取消，取消与「开始安装」在同一把锁上互斥。
- 错误全部归类为壳自己的中文标签，不再回显插件报错（里面可能带下载地址和本机路径）。
- `requireSignedVersion: true`（v0.1.1 的签名已带版本号，已发布的包不受影响）。
- 壳页面显示自己的版本号（面板页脚那个是后端的）；安装器把壳重新拉起后提示
  「已从 X 更新到 Y」或「上次更新没有完成，仍是 X」。
- 门禁：`updater.surface` 改为结构性检查（独立窗口 + 列入 capability + 有页面监听）；
  新增 `updater.entry`（壳页必须有按钮）、`updater.signed_version`、`updater.timeouts`、
  `updater.backend_release`、`updater.window_thread`（创建窗口只能在 `spawn_blocking` 线程里：
  Windows 上在主线程创建 webview 会死锁——窗口出现、页面永远空白）、`updater.fallback`
  （更新页面只有在 `listen` 真的交回订阅时才算「在听」，否则轮询：事件 API 缺失时可选链
  不报错）、`updater.installer_hooks`（安装器的两个钩子必须先问主程序、再用 Restart Manager 结束后端）、
  `capabilities.windows`（capability 必须覆盖每个窗口）。
- 测试：Rust 7 → 18 项；`test_desktop_config.py` 22 → 41 项（其中一条就是把
  「监听器放回壳页面、不开独立窗口」的原状喂给门禁，必须变红）。

### 修复：一次合并静默撤销了发版 0.1.1 的两处文档

PR #196 的分支是从 #194（发版 0.1.1）之前的基线重组出来的，它的 diff 里因此带着
「删除 #194 新增的行」：`CHANGELOG.md` 的 `[0.1.1]` 段和 `docs/desktop-signing.md`
发版命令里的版本号，被 squash 合并原样应用回了 0.1.0。没有任何门禁比较文档与声明的
版本，master 上 0.1.1 一度没有留档。

- 两处恢复；发版命令改为 `VERSION=` 变量，其余引用它，并把「先重建 sidecar」写进步骤
  （安装包里的面板是冻进去的那一份，不是仓库里的）。
- `check_version_consistency.py` 同时读这两份文档：声明的版本必须在 CHANGELOG 里有
  `## [x.y.z]` 段，发版命令的 `VERSION=` 必须等于声明的版本（+3 条用例）。

### 面板：NapCat 文案退场、loopback 凭据边界说清楚、调度器「已到期」改词

- **首次运行检查第 ② 步还在教用户装 NapCat**（`napcat.napneko.icu`，并去它的「网络配置」
  开 WebSocket）。那个上游仓库已被清空、社区镜像不可信，这条指引等于把人引向不可信来源。
  改为：官方机器人（q.qq.com 申请 AppID/Secret）或自备 `soapbot.protocol` / OneBot 11 桥；
  可复制的地址保留，但改称「OneBot 11 桥的默认出站地址」。「已配置但未连上」的排查提示同步改词。
- **协议端卡片加来源警告**：`napcat.hint` 明确「只适用于你自建的可信 NapCat，社区镜像不可信，
  推荐官方机器人或自备协议端」——功能保留，但不再被读成推荐。
- **安全审计页把服务端英文 401 原文贴成红条**（`a credential is required`）。loopback 会话
  按设计是只读 member，这一页对它是不可读而非故障：现在按 401/403 显示本地化卡片
  「这一页需要令牌凭据」+ `soapbot token`，真实错误（5xx）仍走错误条。`useAsync` 增加
  `errorStatus` 以区分二者（原先只有消息字符串）。
- **运行状态页「已到期」改为「已到点，等待执行」**：上一轮 tick 仍在执行时 APScheduler 的
  `next_run` 就停在到期点，这是调度行为，不是故障；「已到期」读起来像挂了。
- 测试 +2（`SecurityView.spec.ts`：401 显示凭据卡片且不出现英文原文、500 仍显示错误条）；
  webui 69 项通过，`typecheck`/`lint`/`build` 全绿并重建 dist。

### 修复：桌面壳没有 capability 文件，页面停在「正在检查本机服务…」

Tauri 2 在**没有任何 capability 文件**时不给 webview 任何 `core:` 权限——它不会退回到
`core:default`。本仓一直以为「没有权限文件 = 只有默认 core 集合」，于是：

- `shell.json` 不存在 → `tauri.event.listen('soapbot://update')` 被拒；
- 那两行 `listen` 不在 `try` 里 → `init()` 直接中断，**`probe()` 从未执行**；
- 窗口永远停在静态文案「正在检查本机服务…」，即使 6185 上的后端完全健康；
- 托盘「检查更新」发出的事件没有订阅者，状态行也永远不出现。

这是真机上跑出来才发现的（本地端点演示）：壳页面整个生命周期从未走过第一次探测。

修复：
- 新增最小 capability `capabilities/shell.json`：只授 **`core:event:default`**（页面
  唯一的 IPC 需求），不授 fs/shell/http，也不给 `core:default`。
- `init()` 里两处 `listen` 各自包 `try/catch`：将来权限再回退时，退化的是「没有更新
  状态行」，而不是整个壳卡死。
- 「打开面板」改为**点击时重新探测**：页面加载时的结论可能已经过时，端口被别的进程
  抢走后再导航，等于把受信窗口交给它（S-FE-07 的原始形状）。
- `probe_panel` 改为 async + `spawn_blocking`：它是阻塞 socket，原来跑在 IPC 线程上，
  一个「连上但不回话」的端口能把所有命令卡住 3 秒。
- Windows 上 `Update::install()` 会 `process::exit(0)` 再让安装器重启我们，原来在其后
  的「已安装，正在重启」+`app.restart()` 是**不可达的死代码**；改为仅非 Windows 编译，
  状态行最后一句如实写成「下载完成，正在校验签名并启动安装程序…」。
- `check_desktop.py` 的能力面门禁从「没有文件也算过」改为：**必须有 capability 文件**、
  必须授予 `core:event`、且每条权限都必须是 `core:event:*`（加权限必须走审核）。
  新增 3 条反向用例（缺文件 / 缺 event / 放宽到 core:default）。

测试 +3（`tests/test_desktop_config.py`），Rust 7 项不变。

### CI：删掉永远跑不到的 `release` job（tag 从不触发 ci）

`on.push` 只列了 `branches`，**tag push 不匹配任何触发器**，所以 `desktop-bundle` 与
`release` 里的 `startsWith(github.ref, 'refs/tags/v')` 永远为假——文档三处却写着「tag 会
触发并发布」。

而且它即使跑起来也是错的：更新签名私钥不进 CI，CI 只能产出未签名包；一个未签名的
release 会成为 `releases/latest`，客户端在其下找不到 `latest.json`（404），会被当作
「没有更新」——签名发版反而被顶掉。

- 删除 `release` job；`desktop-bundle` 改为只在 `workflow_dispatch` 触发（保留验证构建）。
- 顶层 `permissions` 仍是 `contents: read`，并新增断言：`ci.yml` 里**不得**出现
  `contents: write` 或 `gh release create`——发布只在本机签名后手工做。
- `delivery-readiness-v2` / `desktop-signing` / `deploy-quickstart` / `CONTRIBUTING`
  四处改为同一口径；`test_required_checks_doc` 的「非必需 job」清单去掉 `release`。

## [0.1.1] - 2026-12-12

**首个带更新签名的桌面包。** Windows 安装包用发布者本机的 minisign 私钥签名
（`TAURI_SIGNING_PRIVATE_KEY`，私钥不入库、不入 CI、不进备份），`latest.json` 由
`scripts/build_update_manifest.py` 生成并校验（缺 `.sig` / 版本不符 / 非 PE / 降级
一律拒绝）。这一版的内容：审计队列 T3–T6 收口（轨迹持久化 / 安装器 `.pth` /
依赖哈希锁 / 插件 worker 审计钩子）、四个自查缺陷、停用账号即时吊销令牌、
09 页历史摘要——条目见本节下面各小节。

安装包仍**没有** Authenticode 签名——那是 S-FE-10 的既定决策（需要证书），与本节的
更新签名是两套东西：前者决定 Windows 是否弹「未知发布者」，后者决定已安装的
客户端会不会接受一个更新包。

> 这一版带的壳有缺陷：「检查更新」只有托盘入口、点了没有反馈，自托管安装上更新会卡在
> 安装器。修复见 `[0.1.2]`。

### 面板：09 页展示落库的历史摘要（#188 的读侧）

轨迹持久化落了库，但只有 API——运营者在面板里看不到。09 页新增「历史摘要」区：

- 只在**能读到**的时候出现：需要 token 会话（ADMIN/OWNER）且运行时真的挂了持久化。
  成员或 loopback 会话看到表格再吃 403/401，只会把页面读成坏的，而不是读成权限边界。
- 不随页面加载而请求：这个端点跨会话过滤，给每个打开页面的人打一次查询是没人要的。
- 表格列：时间 / 会话 / 总耗时 / 中止原因 / 最慢环节 / 环节数，并写明「仅摘要」与保留天数。
- 徽标「保留 N 条 · 重启即清空」在启用持久化后改为「内存保留 N 条 · 历史摘要已落库」——
  原来的文案在 #188 之后已经不准确。

测试 +4（`webui/src/views/PipelineView.spec.ts`）；`npm run typecheck/lint/test/build` 全绿并重建 dist。

### 安全：停用账号立即吊销其既有令牌（S-AUTH-06 残项收口）

账号与存档入口每次按 subject 回查账号状态，但**只按角色判定**的 MEMBER 端点
（`/api/pipeline` 的 traces/metrics 一类）从不看账号行——被停用的成员在这类端点上
仍能用到令牌自然过期，最长 72 小时。

- `security/revocation.py` 新增 **per-subject 截止时间**（`revoke_subject`）：写一条
  `subject -> issued_before`，令牌校验时按 `sub` 比对，`iat` 不晚于截止时间即拒绝。
  文件已有原子写与 0600 语义，新键随 `subjects` 一起持久化。
- 停用账号时写入截止时间；**重新启用不清除**——旧会话要重新登录换来，清除等于把它们复活。
  截止时间单调（重复停用不会往回退），整秒对齐（否则同秒签发的替换令牌也会被误杀）。
- `TokenService.verify` 把 `subject` 传给吊销查询；`/api/auth/revocations` 的快照多一份
  `subjects`，面板能回答「这个成员的会话为什么停了」。

测试 +7（5 项 subject 吊销语义：停用即失效/重登可用/只影响该 subject/重启后仍失效/单调；
2 项路由接线：停用写截止时间、启用不清除）。

### CI：哈希锁在 Linux 上实装 + 索引里两个文件不授予任何东西

- **CI 的 ubuntu backend 把 `requirements.lock` 装进一次性 venv**（`--require-hashes`），
  逐件验哈希。此前只有 `--generate-hashes` 的解析结果与 Windows 本机 dry-run，
  「Linux 能不能装」只是推断；现在部署目标平台每次 CI 都真的装一遍。
- `docs/plugin-index-signing.md` 写明：宿主与面板**都不读取** `plugin_details.json` /
  `trusted_developers.json`（索引仓自己的评审流程在用），出现在信任名单里的作者名
  **不对 soapbot 授予任何东西**——安装门槛只有签名覆盖的目录、版本钉住与逐能力审批。
  「trusted」这个词很容易被读成授权名单，所以把这条写成文档而不是靠读者推断。

### 安全：依赖哈希锁（`requirements.lock` + `--require-hashes`）

`requirements.txt` 只钉直接依赖、不带哈希：`pip install -r` 会接受 PyPI 当时提供的
`anyio`/`httpcore`/`certifi` 等传递依赖（也是依赖混淆与「同名包重新上传」的落点）。

- 新增 `requirements.lock`：uv 以 **universal** 模式解析整个闭包，38 个依赖逐条带 sha256；
  Windows 专属与 Linux 专属（如 `uvloop`）用环境 marker 分开，一份锁两端可用。生成命令写在
  文件头；`requirements.in` 是它唯一的输入。
- 新增 `scripts/check_requirements_lock.py`（进 `make check` 与 CI backend）：
  `requirements.txt` 的每个 pin 必须出现在锁里且版本一致、每条依赖必须恰好钉住且带哈希、
  不接受范围与重复项。它**不重新解析**——那会把确定性门禁变成 PyPI 可用性检查。
- 安装器新增 `--require-hashes`：先 `pip install --require-hashes -r requirements.lock`，
  再 `pip install --no-deps -e .`。与 `--extra` 同时使用会明确报错（锁不覆盖 extras），
  而不是悄悄忽略这个开关。
- `SECURITY.md` 里「不防供应链」那条改写：锁挡的是「工件被换掉」，挡不住依赖源码里的
  后门，也不挡锁生成那一刻对 PyPI 的信任。

测试 +12（`tests/test_requirements_lock.py`：缺项/版本漂移/无哈希/范围/重复、extras 不影响
包名、安装器三条路径）。

### 修复：畸形 Origin 变成 500、插件源码审计阻塞事件循环

两条都是自查发现的缺陷，不是新功能。

1. **`_origin_allowed` 对畸形 `Origin` 抛 `ValueError`**：`urlsplit("http://[::1")`
   会抛，于是「拒绝」变成 500——虽然仍是 fail-closed，但调用方可以随手触发、日志里
   记成服务端故障而不是被拒绝的请求。改为捕获后返回 False（拒绝）。
2. **插件源码审计在事件循环上同步读文件 + AST 解析**：加载可达panel，大插件会把聊天
   和界面卡住。`_enforce_source_audit` 改成 async，审计体走 `asyncio.to_thread`
   （与 integrity 的 `digest_tree` 同一处理）。
3. **`ProtocolEndService.start()` 绑端口失败时不回收已启动的 backend**：`backend.start()`
   在前、`serve()` 在后，后者抛异常（端口被占、权限不足）就留下一个仍在运行的 backend；
   而调用方只会对「启动成功」的服务调 `stop()`，等于把它变成不可达的孤儿。改为失败时
   尽力 `await self.backend.stop()` 再抛出。
4. **reverse 模式下运行时断开后 `_connected` 仍为真**：这个事件的意思是「有个运行时接上了」,
   reverse 启动正是等它；读循环结束时只清了 `_ws`，于是下一个等待者会对着 `None` 的
   连接发动作，报错还报在错的地方。读循环的 finally 里按 `self._ws is ws` 一并清掉。

测试 +3：畸形 Origin 得到 403 而不是 500；绑端口失败后 backend 已被停止；运行时断开后
`_connected` 自行落下（三条都红绿验证：撤掉修复对应用例失败）。


### 功能：轨迹元数据落库 + 保留策略（SECURITY.md 里那条「本轮没有做」）

原来的轨迹只有进程内环：回答「刚才哪个阶段慢」够用，回答「三周前谁被拒了」不行——
重启即丢，也没有保留策略。现在多一张 `trace_log` 表（schema v6 → v7）：

- 每条处理完的消息写一行**摘要**：`trace_id`、事件时间、会话键、总耗时、是否 halted、
  halt 原因、最慢阶段与耗时、阶段数、`boot_id`。**不写正文、回复分片、`extras`、
  逐阶段列表**——正文已经在 messages 表里，把它复制进诊断表只是让暴露面翻倍。
- 批量异步写：`on_processed` 只入队（有界 deque，满则丢最旧并计数），后台每 2 秒或
  50 行刷一次盘。消息路径不等磁盘；代价是硬崩溃会丢最后几秒的行，`summary()` 的
  `recoverable` 仍是 false。
- 保留：默认 180 天（`SOAPBOT_TRACE_RETENTION_DAYS`），启动时与每 6 小时按
  `created_at` 删除。删除键是写入时间而不是事件时间，单个时钟漂移的事件不会永久留存。
- 读取：`GET /api/pipeline/traces/history`（admin + 凭据，可按时间/会话/halted 过滤，
  上限 500）。`SOAPBOT_TRACE_PERSISTENCE=0` 退回纯内存模式，该端点回 503 而不是空历史。
- 迁移步骤的 DDL 与 ORM 列由测试比对（从 v6 库升级时 `create_all` 也会建表，两边
  一旦漂移就是诊断路径上的运行时错误）。

测试 +14（13 项新文件 + 1 项迁移一致性），`SECURITY.md` 的「轨迹没有持久化」改写为
「已实现 + 边界」，`test_security_claims.py` 同步改为要求摘要边界句，反向用例改为把
「摘要」篡改成「完整轨迹」必须被抓到。

### 安全：常驻插件 worker 的 PEP 578 审计钩子（观察态）

静态 AST 审计拒绝的是**写法**；运行时钩子记录的是**实际发生的事**——包括 AST 看不到的
`__import__("sub" + "process")`、`eval` 一段字符串、连到一个没在代码里出现过的地址。

- 在常驻 worker 里装 `sys.addaudithook`，覆盖 `os.system` / `os.exec` / `os.fork` /
  `subprocess.Popen` / `socket.connect` / `socket.getaddrinfo` / `ctypes.*` /
  `pickle.find_class`，以及 `subprocess`/`ctypes`/`pickle`/`marshal`/`pty`/`mmap`/
  `multiprocessing`/`tempfile` 的导入。
- 每个事件**首次**出现时发一条 `plugin audit: <event>` 警告帧（宿主日志可见）；计数留在
  worker 内，重复事件不再刷屏。
- **只记录、不阻断**：从审计钩子里抛异常会取消被审计的操作，分类器还没调好之前，阻断会
  弄坏能用的插件。阶段二（阻断）单独做，带自己的误报预算。
- `exec` 只计数不记录：stdlib 自己就用 `eval` 生成代码（`namedtuple`/`enum`/`dataclasses`），
  任何一次 `import socket` 都会触发；记录它等于训练运维忽略这条通道。
- `os`/`socket`/`signal` 的导入不在报告集合里：httpx 及其依赖会导入它们，报它等于给每个
  发出站请求的插件贴标签。

测试 +5（`tests/test_plugin_audit_hook.py`：钩子在插件加载前安装、动态导入被报告、`exec`
计数而不记录、钩子不打断被审计操作、普通导入不报告）。

### 安全：安装器对 venv 跑 `.pth` 审计（CI 门禁扫不到的那一步）

CI 已经有 `.pth` 执行检测，但它审计的是 runner 上那个 venv，说明不了 `pip install` 刚刚
往**这台机器**里加了什么。而 `.pth` 在每次解释器启动时运行，早于 soapbot 自己的任何代码。

- `bootstrap.py` 在 venv 建好、服务启动之前，让**服务实际使用的解释器**报出自己的
  site-packages（`site.getsitepackages()`），再用与 CI 同一份规则扫描；允许项来自
  `check_site_packages.ALLOWED_EXECUTABLE`，不复制第二份。
- 命中即中止安装，并给出正确处置：删文件不够，先按 `SECURITY.md`「怀疑被入侵时的顺序」
  在干净设备上轮换凭据。
- `--check` 也跑这一项；有命中时退出码为 1（与「面板不应答」同一语义）。
- 解析不到 site-packages 算**问题**而不是通过：最不可信的状态不能拿到最安全的结论。

测试 +8（`tests/test_bootstrap_pth.py`）。

### 功能：轨迹元数据落库 + 保留策略（SECURITY.md 里那条「本轮没有做」）

原来的轨迹只有进程内环：回答「刚才哪个阶段慢」够用，回答「三周前谁被拒了」不行——
重启即丢，也没有保留策略。现在多一张 `trace_log` 表（schema v6 → v7）：

- 每条处理完的消息写一行**摘要**：`trace_id`、事件时间、会话键、总耗时、是否 halted、
  halt 原因、最慢阶段与耗时、阶段数、`boot_id`。**不写正文、回复分片、`extras`、
  逐阶段列表**——正文已经在 messages 表里，把它复制进诊断表只是让暴露面翻倍。
- 批量异步写：`on_processed` 只入队（有界 deque，满则丢最旧并计数），后台每 2 秒或
  50 行刷一次盘。消息路径不等磁盘；代价是硬崩溃会丢最后几秒的行，`summary()` 的
  `recoverable` 仍是 false。
- 保留：默认 180 天（`SOAPBOT_TRACE_RETENTION_DAYS`），启动时与每 6 小时按
  `created_at` 删除。删除键是写入时间而不是事件时间，单个时钟漂移的事件不会永久留存。
- 读取：`GET /api/pipeline/traces/history`（admin + 凭据，可按时间/会话/halted 过滤，
  上限 500）。`SOAPBOT_TRACE_PERSISTENCE=0` 退回纯内存模式，该端点回 503 而不是空历史。
- 迁移步骤的 DDL 与 ORM 列由测试比对（从 v6 库升级时 `create_all` 也会建表，两边
  一旦漂移就是诊断路径上的运行时错误）。

测试 +14（13 项新文件 + 1 项迁移一致性），`SECURITY.md` 的「轨迹没有持久化」改写为
「已实现 + 边界」，`test_security_claims.py` 同步改为要求摘要边界句，反向用例改为把
「摘要」篡改成「完整轨迹」必须被抓到。

### OneBot 桥：支持 reverse WS，并修掉 start() 重复连接

两个改动都在同一个后端里：

1. **`SOAPBOT_ONEBOT_REVERSE_PORT`**：设成端口就由我们监听 `127.0.0.1:<port>`、运行时
   连进来。很多 OneBot 实现只做 reverse 方向，此前「用 OneBot」等于「找一个会出站拨号
   的实现」。约束写死：**永远只绑回环**；token 支持 header 与 `?access_token=`（reverse
   模式下客户端的通行写法），两者都走 `hmac.compare_digest`；**单连接**，第二个连接
   1013（两个连接会争同一张 echo 表）；启动时等运行时接入，超过动作超时即启动失败，
   而不是带着空身份起来。设了它就不再使用 `SOAPBOT_ONEBOT_URL` 出站拨号，也**不创建
   出站重连循环**——那是反向模式下多出来的一条没人配置的连接。
2. **修 `start()` 里重复的 `_connect()`**：两次调用等于连上后立刻关掉重连一遍，注释还
   读起来像只有一次。这条在 master 上存在，属于浪费一次握手并留一个竞态窗口的缺陷。

测试 +4（其中一条是 CI 在 Ubuntu 上抓到的竞态：监听未绑定就连接 → 统一等 `_listening`
事件），覆盖错/缺 token 1008、query token 动作往返、第二连接 1013、reverse 不启动出站
重连。

### 安全：会话级模型 token 上限（SECURITY.md 里那条「本轮没有做」）

钱包攻击不需要任何漏洞：一场长对话本身就是开销，而此前 `max_tokens` 只约束一次回复、
压缩器只约束一次 prompt，没有「这场对话一共能花多少」的路径。

- `SOAPBOT_MODEL_SESSION_TOKEN_BUDGET`（默认 `0` = 不限，与其它网络/执行开关的默认
  一致）：按会话累计 prompt+completion token，**超限时在调用模型之前**拒绝，回一句降级
  话术并写审计（`kind=budget action=model_tokens`）。
- 计数是近似值：prompt 用压缩器的估算，completion 用 provider 报的用量，流式无用量时
  按长度估算（`CHARS_PER_TOKEN=4`）。文档写明它是「花费护栏，不是账单核对」。
- 会话表有上限（默认 2000，LRU 逐出），避免攻击者用新会话键撑大内存。
- 边界同样写进 SECURITY.md：**换一个会话就重新开始一份预算**，所以它约束一次对话而
  不是整个部署；按天/按月的硬上限需要落库计数，仍未做。

测试 8 项：0=不限、恰好到上限、会话隔离、LRU 上限、估算随长度增长、耗尽后不调用模型、
跨轮累计后拒绝、无预算时不计数。


### 安全：路由鉴权枚举门禁——「默认受保护」变成可验证的事实

FastAPI 的 `include_router` 不要求 `dependencies=`，所以一个新路由（甚至一整个新
`APIRouter()`）在有人给它加鉴权之前就是公开的——CVE-2026-50027 就是整个路由器没有
认证。本仓此前是「97 处逐路由 `Depends` + `admin.py` 一处路由器级」，没有任何测试
保证新增路由默认受保护。

新增 `tests/test_route_auth.py`（4 项）：遍历 `app.routes`（**必须展开
`_IncludedRouter.original_router`**，否则只看得到 5 条），对每条 `APIRoute` 递归检查
依赖树里是否出现 `soapbot.api.auth` 的 `require_*` / `authenticate`。现状：**124 条
路由，9 条公开**，每条公开路由都在 `PUBLIC` 表里带理由（登录、注册、状态、健康探针、
`/api/chat/surfaces`、SPA 兜底）。三条断言：扫描至少看到 100 条（防空转）、非豁免
路由必须鉴权、豁免表不得有已不存在的路由。第 4 条是反向用例——同一检测函数对一个
无依赖路由必须返回 False。

### 安全：`.pth` 启动执行检查（`make check` + CI）

`site-packages` 里的 `.pth` 在**每次解释器启动时**执行，早于应用代码，且与「包是否被
import」无关；删除包也不会删除它（LiteLLM 事件的持久化机制）。新增
`scripts/check_site_packages.py`：一个文件要么是纯路径（editable/命名空间包的正常形态），
要么含 `import`/`exec`/`subprocess` 形态——后者只有 setuptools 的
`distutils-precedence.pth` 在白名单里（带理由），其余一律报 `file:line` 并给出结论：
「删文件不够，按 SECURITY.md 的顺序先轮换凭据」。接进 `make check` 与 CI backend
（位置在依赖安装之后）。6 项测试覆盖纯路径/import/子进程/白名单/注释/多文件。

### CI：每周 pip-audit（`audit.yml`）

`ci.yml` 只在有人推东西时跑，所以没人动的仓库就停止被审计，而 advisory 库继续增长——
三月的绿勾是「三月安全」。新增带 `schedule`（周一 03:00 UTC）与 `workflow_dispatch`
的 `audit.yml`：只装 `pip_audit`（不装项目，不执行仓库代码），对
`requirements.txt` 用 `-r` 审计（不需要安装，审计的正是裸 `pip install -r` 会装的
集合）。已知盲区写在注释里：Git URL / 本地路径的 wheel 无法匹配 advisory——本仓没有
这类依赖。

### 安全：插件加载前的源码审计（escape primitive 在 import 之前就被拒）

digest 链路回答的是「这是我批准的那个包吗」，回答不了「这段代码能做什么」。今天
的答案是「它的 OS 用户能做什么」：能力审批管住的是**宿主**面（send/http/storage…），
而 `os.system` 或 `().__class__.__base__.__subclasses__()` 这类写法根本不向宿主申请
任何东西。

新增 `plugins/audit.py`，在 `_enforce_integrity` 之后、两条加载路径（进程内 import /
worker spawn）**之前**运行，命中即 `PluginLoadError` + 审计：

- 禁 import 根名：`os`、`sys`、`subprocess`、`socket`、`ctypes`、`importlib`、`pickle`、
  `marshal`、`shutil`、`pathlib`、`pty`、`signal`、`resource`、`mmap`、`multiprocessing`、
  `tempfile`；以及单独危险的 `asyncio.subprocess`（`asyncio` 本身允许）；
- 禁调用：`eval` / `exec` / `compile` / `__import__` / `open`；
- 禁魔术属性：`__class__` / `__subclasses__` / `__mro__` / `__base__` / `__bases__` /
  `__globals__` / `__builtins__` / `__code__` / `__loader__` / `__spec__` 与
  frame/gi_frame 系列；`getattr(x, "__…")` 的**字面量**形式同样拒（名字藏在字符串里
  是同一扇门）。MRO 那三个是 PraisonAI 那条 PoC 的形状：`type(()).__mro__[1]
  .__subclasses__()`——只禁 `__subclasses__` 会留下前半句，禁掉入口更直接。

不做 `force` / trust / integrity-mode 例外——审批说的是「这些字节可以运行」，不是
「这些字节可以够到 `os.system`」。**边界**：它不是沙箱。拼出来的名字（`getattr(x, name)`）
要等运行时层；真正的边界仍是进程 + UID。副作用是两条既有测试的前提变了，已改写：
「插件自己改源码」现在在审计就被拒，S-PLUG-06 那个竞态测试改成由外部在验证与导入之间
改文件（这才是该层要测的东西）。

10 项测试，含「8 个示例插件全部通过」（否则这条规则没人会留）与 loader 端到端拒绝。

同批补了桌面壳的 IPC 命令 allowlist：`check_desktop.py` 新增 `ipc.surface`，解析
`tauri::generate_handler!` 的注册表并与允许清单（`panel_url` / `restart_hint` /
`probe_panel`）比对。Tauri 的 capability ACL 只覆盖 `plugin:` 前缀的命令，**app command
完全不过 ACL**；这个壳又开着 `withGlobalTauri`（UI 没有打包器），所以新增一条命令
必须在这里被看见。三条命令都只读、无参数——不是「我们小心」，是清单只允许这些。

### 安全：CSRF 的 Origin 校验不再拿 Host 头当信任锚

原来错在哪：`_origin_allowed` 的最后一条是 `host == request.url.hostname`。而
`request.url` 是从**未校验的 Host 头**重建的（CVE-2026-48710 的形状），所以一个解析到
本机的域名会让 `https://evil.example` 与它自己相等——攻击者把等号两边都写好了。今天
它不可利用，因为会话 Cookie 与 CSRF Cookie 都按主机名作用域，伪造 Host 的页面拿不到
凭据；但这是一条锚在攻击者输入上的授权判断。

现在信任集合是封闭的：回环源，加上可选的 `SOAPBOT_PUBLIC_ORIGIN`（精确匹配
scheme://host[:port]，启动时校验形状，带路径/查询直接拒绝）。反代部署必须显式配这一项，
否则写请求一律 403——这与「生产必须反代 + TLS」的既有要求一致，并且写在
`.env.example` 与 `docs/configuration.md` 里。

测试 5 项：Host 与 Origin 同为攻击者域名 → 403（旧实现会 200）；配置的公共源 → 200；
相似域名/换 scheme/换端口 → 403；`Origin: null` 仍拒绝；`public_origin` 形状校验。

### 安全：删除是物理的——`secure_delete` + WAL checkpoint

原来错在哪：`journal_mode=WAL` 开着，但 `secure_delete` 是**编译期默认**（CPython 的
SQLite 未启用 `SQLITE_SECURE_DELETE`，实测 `PRAGMA secure_delete` 返回 0），且全仓
没有任何 `wal_checkpoint`。`/forget` 之后行从查询里消失了，字节仍在空闲页与 `-wal` 里。

现在：连接初始化加 `PRAGMA secure_delete=ON`；`delete_memory` / `delete_document`
提交后执行 `PRAGMA wal_checkpoint(TRUNCATE)`（用一个新增的 `Database.checkpoint()`，
失败只告警——不能因为 checkpoint 忙就把用户的删除操作判失败）。知识库的两条删除语句
统一改成 `text(...)` + 绑定参数。

测试 2 项，用**字节搜索**而不是查询断言：写入唯一 sentinel → 删除 → 断言 db/wal/shm
里都不含该字符串。已做红绿验证——撤掉源码改动后两条都失败，说明测的是这个修复而不是
SQL 可见性。

### 安全：API 请求模型全部拒绝未知字段（含枚举门禁）

`extra='ignore'` 是 pydantic 的默认值，不是本项目的选择。之前只有未认证入口设了
`extra="forbid"`；现在 `soapbot.api` 下每个 `BaseModel` 都设了（约 27 个），唯一例外是
`AdapterEntry`——适配器选项本身就是透传袋，`extra="allow"` 是设计，并且门禁要求它
**必须**显式写 `allow`，否则这条豁免会变成静默放行。

新增 `tests/test_api_model_strictness.py`（36 项）：用 `pkgutil` 遍历 `soapbot.api.*`，
对每个在该模块里定义的 `BaseModel` 断言 `extra == "forbid"`；先断言「至少扫到 20 个
模型」，避免门禁空转；豁免表带理由。定向回归 165 项通过。

### 安全：PR 上不注入升级签名密钥 + checkout 不持久化令牌

原来错在哪：`desktop-bundle` job 里 `pip install -e ".[dev,sidecar]"` 会执行 PR 的
`pyproject.toml` 构建后端，同一个 job 的 `npm ci` 会执行 PR 的安装脚本，而后面两个
step 的 env 里有 `TAURI_SIGNING_PRIVATE_KEY`。今天密钥是**故意留空**的（私钥只在
维护者机器上），所以暴露是零；但这是一条已经接好的线——哪天按注释把 secret 填上，
一个 PR 就能把它偷走。现在两个 key 改成
`github.event_name != 'pull_request' && secrets.X || ''`：PR 上一律为空，构建照旧
产出未签名包并打印「未签名构建」提示，签名只在 push/tag 时发生。

同一批给 8 个 `actions/checkout` 加了 `persist-credentials: false`：默认会把 job
令牌写进 `.git/config` 的 extraheader，随后执行 PR 代码的步骤能读到它（`contents:
read` 限制的是能做什么，不是能不能拿到）。

`check_workflows.py` 新增两条规则并配 3 项测试：出现 `pull_request_target:` 即失败；
`ref` 指向 `github.event.pull_request.head.sha|ref` 即失败（`head.repo.full_name`
是**拒绝** fork 的比较，不在此列——第一版正则误伤了它，由测试钉住边界）。

### 安全：钉住 starlette（Windows StaticFiles 的 UNC/NTLM 下限）

FastAPI 只声明 `starlette>=0.46.0`，所以既有 venv（包括桌面 sidecar 冻结出的那份）
可能停在 CVE-2026-48818 修复前的版本：Windows 上 `StaticFiles` 处理 UNC 路径会在
404 之前发起 SMB 连接，泄露服务账户的 NTLM 凭证。面板用 `StaticFiles` 服务静态资源，
而 Windows 是受支持的部署目标。`pyproject.toml` 与 `requirements.txt` 双边钉
`starlette==1.10.0`（`check_deps` 保证两边一致）。

### 安全：未认证入口的请求体拒绝未知字段

Pydantic v2 的默认 `extra='ignore'` 会把未声明字段静默丢掉。本仓库的处理函数只读
模型属性，所以这不构成提权路径（`role: owner` 这类字段今天不会生效）；但「被忽略」
与「被接受」在客户端看来必须不一样，否则一次字段拼错会被当成服务端行为。先从不需
凭据就能打到的入口收紧：`LoginRequest`、`Credentials`/`RegisterRequest`、
`InviteRequest`、`GrantRequest`、`StatusRequest` 全部 `extra="forbid"`。测试：
带 `role` 的登录体返回 422（API 级 + 模型级各一条）。

**其余 API 模型仍是默认值**，它们都在 `require_api_auth` + 角色门槛之后；这一批不
顺手动，是因为一次跨 20 个类的机械改动要配一个「枚举 api/ 里所有 BaseModel，断言
extra=forbid」的门禁才有意义，否则只是把一半模型改成严格、另一半继续静默。
`model_construct` / `model_copy(update=…)` 全库零命中（绕过校验的构造路径不存在）。

### 安全：反序列化契约补齐「换名字的同一个 loader」

原来错在哪：s03 契约只禁 `yaml.load(`、`import pickle`、`pickle.loads`。全库确实
零 pickle、所有 YAML 都是 `yaml.safe_load`——但 `yaml.unsafe_load`（官方文档里
「我知道我在做什么」的写法）和 `yaml.full_load`（同一个 loader 换个名字）都不匹配
那条子串，`numpy.load(..., allow_pickle=True)` / `torch.load` / `joblib.load` 也
一样。契约漏的不是当前代码，而是「下一次有人图省事」的入口。

现在 s03 增加五条：两个 YAML 变体、`allow_pickle`、`torch.load(`、`joblib.load(`。
注意写法——这些 needle 在 `check_security_boundaries.py` 里由片段拼成，因为外部
静态扫描会把**门禁里**的字面危险名报成漏洞（本轮被拦两次，逐条确认是误报后改写法，
不是改行为）。反例测试：`unsafe_load` / `full_load` / `allow_pickle` 各一条。

### 安全：CI 供应链门禁（动作钉 SHA + 声明 permissions）

tag 是可移动的引用：2026 年 3 月一次扫描类 Action 供应链事件里，攻击者强推了 77 个
tag 中的 76 个指向窃取凭据的代码，只有 commit SHA 还指着真正的 head。当前两个
workflow 的动作**已经全部钉到 40 位 SHA**，顶层 `permissions:` 也都在（`ci.yml` 只有
`contents: read`）——缺的是不让人退回 `@v7`。

新增 `scripts/check_workflows.py`：每个 `uses:` 必须是本地路径、`docker://…@sha256:…`
或 `owner/repo@<40 hex>`，并检查顶层 `permissions:` 存在（不限定具体值——要评论 PR 的
job 需要 `pull-requests: write`，规则是「声明可见」而不是「猜测默认」）。接进
`make check` 与 CI backend job；`tests/test_workflow_gate.py`（8 项）覆盖 tag / 分支 /
短 SHA / 本地动作 / docker 摘要 / 缺 permissions 六种形态。

### 安全：桌面壳能力面门禁（capabilities）

Tauri 的能力面就是 WebView 与系统之间的全部边界：前端碰不到插件就调不到它。当前外壳
只依赖 `single-instance` 与 `updater`，没有 fs/shell/http 插件，也没有
`capabilities/` 目录——能力面就是默认 `core` 集合，所以「通配 scope」这类问题在这里
不成立。缺的是**不让人以后加回来**：`check_desktop.py` 新增
`capabilities.no_shell_fs`，既查 Cargo 依赖（三个插件任一出现即失败），也查
`capabilities/*.json` 里的 `shell:`/`fs:`/`http:` 授权并打印文件名与权限串。
反例测试各一条：加插件依赖被拒、加 `fs:allow-read-text-file` 被拒。

**没有**把 sidecar 通信从 `127.0.0.1:6185` 换成 Unix socket / 命名管道：那个端口不是
无认证的私有 IPC，而是面板的 HTTP API（回环绑定 + bootstrap 令牌换 Cookie + CSRF +
会话撤销），浏览器与手机端也用它；换成 socket 等于给同一份能力再造一套传输和一套
鉴权，边界没有变强，只是变多。

### 安全：OneBot 桥的封禁动作集合（唯一出口，发帧前拦截）

桥的每个动作名目前都是本模块里的字面量，所以这些调用今天不可达。但「名字是字面量」
是当前代码的性质，不是边界：一旦有人加一条通用透传（调试端点、插件面、「模型要什么
就转发什么」），下面这些名字马上可达，而后果不是改配置能挽回的。新增
`BLOCKED_ACTIONS` 与 `blocked_action()`，在唯一出站出口 `_call()` 里、**发帧之前**
判定，命中即 `RuntimeError`：

- 六项凭据：`get_cookies` / `get_credentials` / `get_csrf_token` /
  `get_clientkey` / `get_rkey_server` / `request_decrypt_key`（拿到一项就等于账号被接管）；
- 在线状态与生命周期：`bot_exit` / `set_online_status` / `set_diy_online_status` /
  `set_input_status`；
- 以账号主人身份做的公开操作：`send_like` / `set_qzone_ban` / `delete_qzone_msg`。

厂商前缀不算权限（`napcat.get_cookies` 同样拒绝），大小写不敏感。测试断言两件事：
六个凭据动作全部命中，且封禁动作**一帧都没发出去**。

### 安全：备份时跑 `PRAGMA integrity_check`，失败不留归档

在线备份 API（`Connection.backup`）保证拷贝一致，但**会忠实拷贝一个已经损坏的源**；
下游的 sidecar 与 manifest 摘要校验的也是同一份坏字节。原来 `integrity_check` 只在
恢复时跑，于是「备份是否可用」到恢复那一刻才有答案。现在 `create_backup()` 在归档前
对快照执行 `_assert_sqlite_ok()`，失败即 `BackupError`（退出非零），临时文件被删除，
不留下一个看起来正常的坏归档。新增一项测试：快照校验失败时 `create_backup` 抛错且
输出目录没有 `*.zip`。

### 安全：移动端静态门禁（发布期自伤三类）

App 是「发出去就收不回」的二进制，而下面三件事都能通过编译、`flutter analyze` 和
widget 测试：

1. 令牌进 `SharedPreferences`（iOS 未加密 plist / Android 明文 XML，root 或越狱
   直接读）；
2. `badCertificateCallback` 让它通过——等于把 HTTPS 变成未认证通道；
3. webview 上注册 `JavaScriptChannel`——等于把 Dart 回调交给页面内容。

现状核对：App 用的是 `flutter_secure_storage`（Keychain / Keystore），没有
`shared_preferences`、没有 `badCertificateCallback`、没有 webview。缺的是**没有东西
阻止以后加回来**。新增 `scripts/check_mobile.py`：扫描 `mobile/lib/**/*.dart` 与
`pubspec.yaml`，命中即 `file:line` 报错退出非零；注释里的提及不算（App 自己的注释
解释了为什么禁用，门禁不能因此把人逼去删注释）。已接进 `make check` 与 CI backend
job，`tests/test_mobile_gate.py`（6 项）正反两面都钉住——包括「只写在 pubspec 里、
还没 import」也算。

**没做**：`minifyEnabled/shrinkResources` 与 `--obfuscate --split-debug-info` 没改。
release 构建需要操作者本机的 keystore，我在这里无法验证混淆后 App 是否能跑；不做
验证就打开是拿「发布包能不能用」换一个未测的加固项。已登记。

### 安全：钉住「工具输出是不可信输入」的三个不变量

框架本身已经做了两件事，但**没有任何测试钉住**，改一行路由就可能静默退化成「把工具
返回原样拼进提示词」：`engine._system_prompt` 用 `wrap_untrusted(kind="tool")` 包裹
工具结果，`_run_tools` 把每条结果截到 1200 字符。新增
`tests/test_tool_output_framing.py`（3 项）断言的是**模型最终读到的提示词**：

- 工具文本必须落在 `begin/end` 帧内，且帧在载荷之前；
- 工具文本里自带帧标记时会被替换成 `[boundary-marker-removed]`，整段提示词里
  canary 只允许出现两次——否则工具可以提前闭合「这是数据」的区域，把后续文本放到
  受信任的位置；
- 5000 字符的结果进入提示词时只剩 1200 字符。

同时补一条 SECURITY.md 的事实：记忆向量由消息文本生成，向量库与原文同级敏感
（从向量重构原文是已知攻击），不按「脱敏派生数据」处理。

### 安全：登录限流补上跨 IP 的账号维度，限流器加键上限

原来错在哪：`/api/accounts/login` 的两层预算都按客户端地址取键（`address` 与
`address|username`）。换一台机器就换一份预算，所以「同一个账号从很多 IP 各试几次」
完全不受约束——那正是凭证填充的形状。另一处：限流器的 `_hits` 键里含**未认证调用方
自选的用户名**，且没有任何清理，发一个从没见过的用户名就多一个永久桶，是一条无界的
内存增长路径（`prune()` 写了但没人调用）。

现在：
- 第三层 `account_name_limiter`，键为归一化用户名，10 次 / 10 分钟，在校验密码**之前**
  检查并写审计（`scope=account`）。代价写进代码注释与文档：知道用户名的人可以让该账号
  等最多 10 分钟，因此阈值远高于人打错密码的量级，且成功登录会清掉该层与
  `address|username` 层的计数。
- `SlidingWindowLimiter` 增加 `max_keys`（默认 5000）与 LRU 逐出：新键到来前先
  `prune` 再按最近最少使用丢弃。逐出顺序测试钉住了一个实测坑——先插入再逐出会把
  「空桶」当成过期桶删掉新键，之后所有命中写进无人持有的 deque，限流静默失效。
- `test_one_account_is_capped_across_many_addresses`：10 个不同地址各试一次全部 401，
  第 11 个新地址 429；另一个账号名不受影响。

验证：`tests/test_accounts_api.py`（21 项）、`tests/test_security_authz.py`（52 项）、
`ruff` 全绿。

### 安全：本地模型 digest 钉住 + v-html 安全依据修正

原来错在哪：Ollama 按名字调用（`model: llama3.1`）意味着「registry 当时给的是什么
就用什么」，tag 被重新推送或仓库被投毒时，换成哪份权重没有任何检查。`ProtocolEnd.vue`
里那处 `v-html` 的注释还写着「never from a server response body」，而实际来源正是
`body.url`——注释给出了一个错误的安全依据，下一个人会照着它判断别处。

现在：`providers.yaml` 的 Ollama 条目可用 `extra: model_digest` 钉住本地模型
（值取 `ollama list` 的 DIGEST 列）。配置后第一次调用前请求 `GET /api/tags` 核对：
一致才继续（按进程缓存），不一致/模型不存在/daemon 不可达都**拒绝调用**，错误只带
两个 digest，不带提示词或正文。留空表示显式选择不钉住，文档写明这不是默认安全。
`v-html` 注释改为真实原因：`createSvgTag` 只输出二维码矩阵的数字坐标，不插值被编码
的文本，所以 URL 里的标记不会变成标记。

验证：新增 `tests/test_ollama_digest.py`（5 项）；`ruff` 全绿；`mypy src` 70 errors
（与本轮前一致，未升）。

### 协议面：可部署的 end 骨架（Backend 接口 + systemd 单元 + 文档）

原来错在哪：上一轮的参考端是一个测试夹具——握手、动作、事件注入都在，但它是单文件
demo，没有后端接口、没有部署形态，想接真实平台只能改参考端源码；"协议端可替换"停
在纸面上。

现在：把服务端拆成 `protocol/end_service.py`（认证/握手/动作校验与分派/事件序号/
单客户端规则）与 `ProtocolBackend` 抽象（`send_message`/`get_login_info`/
`get_group_info`/`get_group_member_info` + 可选的 start/stop），后端通过
`publish_message` 把平台事件送上线。参考端改为该服务 + `ReferenceBackend`
（内存假实现，不登录、不出网），公开 API 保持兼容。新增 `--backend module:Class`
显式加载操作者后端（默认 reference）、`deploy/soapbot-protocol-end.service`
（soapbot 账户 + 同款沙箱 + EnvironmentFile 令牌）与 `docs/protocol-end.md`
（如何写自己的后端、systemd 安装、一致性套件）。后端异常映射为
`unsupported_capability`/`internal`（正文不回显）；日志只记动作名、场景与段数量，
不记目标 id，后端异常也只记类名（异常文本可能带正文）。服务端拒绝非回环监听，
单客户端槽在握手前就占位（并发的两个客户端不会都收到 `hello_ok`），心跳在没有客户端
时跳过而不是让任务死掉。实测还发现一处兼容性坑：`Settings` 的未知 `SOAPBOT_*` 校验把
`SOAPBOT_PROTOCOL_TOKEN` 当成拼写错误，end 一启动就在 import 阶段失败；该键现在登记为
env-only（不是 Settings 字段，避免令牌随模型被 dump），`.env` 文件审计同步放行。
新增 `tests/test_protocol_end_service.py`（14 项）与 1 条配置回归。
**仍不提供任何真实个人号后端**。

### 安全门禁: surface 能力地板 + digest 覆盖能力声明

把“审批能力 = 运行时能力”从文档承诺变成会失败的测试：

- `tests/test_security_invariants.py`：逐个 surface 用**零授予**的 guard 调用，除
  `log.write`（有意不设能力门，但有审计与限频）外必须 `CapabilityDeniedError`；
  参数校验在 guard 之前的 surface 用最小合法参数，避免 ValueError 掩盖漏授权。
- 同一文件：改 `plugin.yaml` 的 `capabilities` 必须改变 `digest_tree`——证明审批
  字节包含权限声明；否则“批准 command、digest 不变、manifest 却要求 http”成立。
- `SECURITY.md` 增加“引入新执行能力前的四条硬约束”：单一沙箱入口、不可用即
  fail-closed、网络默认阻断、加载源=校验源；并注明插件是进程边界而非容器边界。

### 新增: 模型代码执行沙箱（`code.run`）+ 工具超时预算 + 权限矩阵

- **`code.run`（默认关闭）**：模型可在一次性容器里跑 python/bash。容器参数：
  无网络、只读根、64 MiB tmpfs（唯一可写）、`--cap-drop ALL`、
  `no-new-privileges`、非 root uid、memory/cpu/pids 上限；入口用 argv（不经宿主
  shell）。镜像必须由操作者显式指定（`SOAPBOT_CODE_EXEC_IMAGE`，无默认值），
  未指定时进程启动失败；工具最低角色 ADMIN。输出各截断 64 KiB，审计只记
  language/exit/duration，不记代码与正文。**不防容器逃逸/内核漏洞**，文档写明。
- **工具超时预算**：单次工具调用 15s、单轮总计 45s（此前只有单轮 8 次上限）；
  超时/异常/预算耗尽都向模型明说「未完成或未执行」，不重试、不把部分结果当成功。
- **权限矩阵**：`docs/permission-matrix.md` 汇总角色→permission→HTTP 接口组→
  插件能力→surface 的完整对照，并从 `security-model.md` 挂链；`docs/code-execution.md`
  写明容器参数、威胁模型与不防什么；`.env.example` 增加 code-exec 变量。
- 测试 +10：容器 argv/隔离参数、镜像必填、角色拒绝、运行时缺失 fail closed、
  完成态返回元数据、注册表过滤与分派、单次超时、单轮预算、配置校验。

### 增强: 一致性套件扩展到 14 项检查

给"自研整个服务端"的检查单补上此前只靠人工的 4 项，套件现在自动覆盖：

- `auth.missing_token_rejected`：不带 `Authorization` 也必须 1008（不能有回环免鉴权）；
- `transport.deep_frame_rejected`：20 层嵌套必须在解析前被拒（1008/1009）；
- `transport.single_client_enforced`：第二个连接 1013，第一个仍能正常动作；
- `handshake.action_before_hello_rejected`：hello 前发动作必须从未收到 hello_ok；
- `actions.segment_path_rejected`：段里带 `path` 必须 `bad_segment`/`bad_request`，
  不读宿主文件。

`--verbose` 对 14 项都打印 expected/observed；`docs/protocol-server-checklist.md`
的 T3/T5/H1/H5/E3 已改为引用对应 check（不再是"人工"）。

### 文档: 服务端实现检查单 + 一致性套件 --verbose

给"自研整个协议端服务端"补两份可操作的东西：

- `docs/protocol-server-checklist.md`：传输/握手/动作/事件/稳定性逐项检查单，每项
  给出必须行为、构造帧、期望结果与对应一致性 check，并列出语言/框架常见坑
  （多写字段、id 类型、关闭码、时间单位、文本帧、常量时间比较、先 hello_ok 后鉴权、
  背压）与验收顺序；
- `check_protocol_conformance.py --verbose`：每个 check 把 `expected` 与 `observed`
  打到 stderr（JSON 仍在 stdout），失败时直接区分"没关连接 / 关错码 / 帧形状不对 /
  字段多余"。报告里每个 check 也带 `expected` 字段。

### 新增: OneBot 11 桥接后端（外部运行时，不含 QQ 登录）

原来协议端骨架只有 `reference` 假后端：想接真实账号只能自己写 `ProtocolBackend`。
新增 `protocol/onebot_backend.py`——把本地安装的 OneBot 11 运行时（forward WS）桥接
到 soapbot.protocol v1：

- 事件/动作双向翻译（text/at/image/record/reply/face/file；本地路径与未知段类型
  丢弃，不硬塞给契约）；`send_group_msg`/`send_private_msg`/`get_login_info`/
  `get_group_info`/`get_group_member_info`；
- 凭据：`SOAPBOT_ONEBOT_BRIDGE_TOKEN` 必填（无"回环免鉴权"模式），URL 默认回环，
  非回环必须 `wss://` 且显式 `SOAPBOT_ONEBOT_ALLOW_REMOTE=1`；
- 启动先 `get_login_info`（失败即启动失败，不出现"能握手但永远答不了"的状态），
  断线指数退避重连，动作按 echo 关联、20s 超时，帧深度/大小受契约上限；
- 日志只记场景与段数量；正文/媒体 URL/目标 id 不进日志；
- CLI：`--backend onebot11`。**不包含任何 QQ 登录**——登录、风控与媒体上传都在
  外部运行时；本仓库不捆绑、不下载、不启动它。

`docs/protocol-end.md` 增加该后端的配置与"自研 WS 要解决的问题"清单。新增
`tests/test_protocol_onebot_backend.py`（7 项：段翻译双向、路径/未知段丢弃、
token 必填、非回环规则、端到端事件、动作往返）。

### 依赖与决策：Tauri 升级到 2.13，安装包保持未签名（S-SEC-03、S-FE-10）

- **Tauri 依赖升级**：`cargo update` 把 tauri 2.12.5 → 2.13.0、wry 0.57.1 → 0.58.2、
  webkit2gtk 2.0 → 3.1，glib 0.18.5 → 0.22.11（RUSTSEC-2024-0429 unsound 修复），
  `proc-macro-error`（RUSTSEC-2024-0370）已从树中移除。`cargo check --locked`、
  `cargo test`（7 项）、`check_desktop.py`（20/20）通过。
- **剩余 advisory 登记接受**：`chrono` 0.4.45、`zbus_names` 4.3.5、`zvariant` 5.15.1
  已是 crates.io 上的最新版本，上游标记 deprecated/unmaintained，无修复版本可升；
  三者只出现在 Tauri 的 Linux/GTK 传递依赖里（Windows 构建不编译）。升级平台大版本
  时再一并替换。
- **S-FE-10 决策：保持未签名**。Authenticode 需要代码签名证书/服务；当前分发只走本仓
  release 与 CI artifact（附 SHA-256），Windows 的"未知发布者"提示是该取舍的已知代价。
  决策写入 `docs/desktop-signing.md`，证书到位后按该文两处接入即可。

### 审计 Low 批：桌面壳先证明 6185 上是 soapbot 再导航（S-FE-07）

原来错在哪：壳判定"后端在线"只做了两件不看身份的事——Rust 侧 `port_open` 只
`TcpStream::connect`，壳页面用 `fetch(..., {mode:'no-cors'})` 只看"有没有响应"。本机任何
进程（真后端未启动/崩溃时）抢先绑定 6185，就能让受信窗口加载一个完全伪造的面板登录页；
审计未发现由此获得 RCE 或数据读取的路径，但这是可信窗口里的凭据钓鱼面。

现在：`/api/health` 返回 `X-Soapbot-Panel: soapbot`；壳新增 `probe_panel` 命令，用带超时
的原始 HTTP 请求读取响应，要求 `200` + 上述头 + 含 `"status"` 的 body，形状不符则**不导航**
并在离线卡片上显示"6185 端口有响应，但它不是 soapbot 面板，已拒绝加载"。这台检查是形状
而不是秘密（回环响应任何本机进程都能读，假 nonce 只会是安全剧场），目标是把成本从
"随便 bind 一个端口"抬到"刻意仿造这个 API"。新增 2 项 Rust 测试与 1 项 Python 头测试。

### 审计 Info 文档批：网关 path 强制/信任模型，插件存储如实描述（S-MSG-13、S-PLUG-15）

原来错在哪：OneBot 网关监听任意 WebSocket 路径，配置里的 `SOAPBOT_ONEBOT_GATEWAY_PATH`
只出现在日志里——路径不是鉴权，但"文档写了"与"代码执行"不该是两回事；同时"所有已鉴权
客户端收到所有事件"这一广播语义没有任何文档说明（S-MSG-13）。插件存储被文档描述成
"加密落库、数据库 dump 拿不到明文、主机侧持有明文"，实际是进程内 dict 里的 `enc:v1:`
密文——既没有落盘，主机侧也不是明文（S-PLUG-15）。

现在：网关在鉴权前校验路径，非配置路径以 `1008 wrong path` 关闭并记审计；文档新增
"内部总线"一节，明说广播无订阅过滤、拿 token 等于拿到全部会话消息、只应交给同等可信
的桥接进程。插件存储文档改为"加密（内存态）"，明说不跨重启保留，持久化登记为后续；
隔离文档与安全评审里的相反/过宽表述同步更正，测试从 `encrypted_at_rest` 改名为
`ciphertext_in_the_backend`（它证明的正是这一点）。新增 1 项网关路径测试。

### 审计 Info 批：登录限流分层，413 响应补安全头（S-AUTH-13、S-AUTH-14）

原来错在哪：账号登录与 bootstrap 登录**共用**按客户端地址计数的限流器——同一出口
NAT 后五个同事输错密码，所有人一起被锁五分钟；而账号登录其实需要两种预算（防单账号
猜测、防换用户名喷洒），一种键做不到（S-AUTH-13）。413 由 body-size 中间件在外层
短路返回，绕过内层的安全头中间件，于是被拒绝的请求拿到的是没有 CSP/nosniff/
frame 保护的响应；HTTPS 部署也没有 HSTS（S-AUTH-14，CSP 的 `connect-src 'self'`
此前已收紧，审计该子项已过时）。

现在：bootstrap 保留按地址的预算；账号登录改为两级——按地址 20 次/5 分钟（限制换
用户名喷洒）+ 按（地址，用户名）5 次/5 分钟（单账号猜测预算），成功只清后者。
`_apply_security_headers` 成为唯一出口，安全头中间件与两处 413 都走它；新增
`X-Frame-Options: DENY`；`cookie_secure=true`（已声明 HTTPS）时附加 HSTS，纯回环
HTTP 不加（否则浏览器被钉到本服务不说的协议）。新增 4 项测试（跨账号不连坐、
喷洒上限、413 头、HSTS 开关）。

### 审计 Low 第十七批：worker 崩溃自愈接线，cwd 移出数据树（S-PLUG-13、S-PLUG-14）

原来错在哪：`ensure_running`/`reset_circuit` 写好了但 **`src/` 里没有调用方**——worker
崩溃后命令、工具、cron、消息钩子继续往死管道里转发，直到整个机器人重启；文档承诺的
"指数退避重启 + 熔断开闸"从未发生（S-PLUG-13）。worker 的 cwd 是
`data/plugins/<name>`，看着比宿主 cwd 收敛，但它的 `../..` 就是 `data/`——
`secret.key`、`jwt.key`、`.env`、数据库、审批文件都在那里，`open("../../secret.key")`
解析到真密钥（S-PLUG-14）。

现在：loader 给命令/工具/cron/钩子注册的转发器改持 `RestartingWorker` 代理——下次调用
前若发现 worker 已死，先走 `ensure_running`（退避与熔断照旧）；**当前这次调用不重试**
（可能已产生部分副作用，重放会重复）；熔断开闸后调用得到明确错误。`load()` 视为显式
重载，启动前 `reset_circuit`，"重新加载以重试"从此真的可用。两种 worker 的 cwd 都改为
按插件哈希命名的系统临时 scratch 目录（0700），相对 `../..` 不再落到数据树；绝对路径/
共享祖先的残余风险与"独立 uid 或容器才是真边界"写进隔离文档。新增 5 项测试（重启代理
两条、loader 注册转发器真实杀进程后再调用、cwd 位置、相对路径读不到 secret.key）。

### 审计 Low 第十六批：隔离开放面接线与 worker façade 对齐（S-PLUG-12 余项）

原来错在哪：`http.request` surface 的处理器调用 `client.request`，而 `SafeHttpClient`
只有 `fetch`，且 `SurfaceRouter` 的两个构造点都没传 `http_client`——`http` 能力批了也
永远报"宿主没装客户端"；worker 的 `ctx.http` / `ctx.bilibili` 是方法，进程内是属性，
`ctx.http.fetch()` / `ctx.bilibili.get_json()` 这份唯一可移植的写法在隔离模式直接
`AttributeError`；`observe_images()` 在 worker 返回 `{"images": [...]}`、进程内返回
`list`。

现在：surface 处理器改调 `SafeHttpClient.fetch`，两种参数形状（`{method,url}` 与旧
位置参数）都接受；`dispatch.attach_surface_router` 与 `context._surface_router` 都注入
同一客户端；worker façade 的 `http` / `bilibili` 改为属性，`http.fetch(...)` 与
`bilibili.get_json(...)` 两种模式同一份代码，旧的 `ctx.http("GET", url)` 仍可用；
`observe_images()` 在 worker 侧解包成 `list`。新增
`tests/test_plugin_worker_http.py`（6 项：surface 调 fetch、位置参数、无能力拒绝、
router 构造带客户端、facade 形状、真实 worker 往返）。

### 审计 Low 第十五批：部署脚本默认校验主机密钥，隔离文档澄清 SIGKILL 边界（S-DEP-21、S-PLUG-10）

原来错在哪：`deploy_remote.py` 以 root 在目标机执行命令，却默认
`StrictHostKeyChecking=accept-new`——首次连接遇到哪个主机密钥就永久信任哪个，而这
一次连接正是携带部署凭据的那一次，路径上的攻击者只需赢一次（S-DEP-21）。隔离文档
的 I4 表格写着 `os.kill(getppid(), SIGKILL)` 后「主机存活」，但那只对**一次性
runner**成立：常驻 worker 的父进程就是机器人本体，未配置 `PLUGIN_RUN_UID` 时同 uid
的子进程能直接杀死宿主；文档把"进程边界"说成了"恶意插件边界"（S-PLUG-10）。

现在：`deploy_remote.py` 默认 `StrictHostKeyChecking=yes`，对全新机器需显式
`--accept-new`（TOFU）并在 stderr 打印告警；`docs/plugin-isolation.md` 增加边界澄清
段并修正 A4 判据——一次性 runner 主机存活，常驻 worker 只有在 `PLUGIN_RUN_UID`
（POSIX）或容器下才成立，Windows 无等价机制。新增
`tests/test_deploy_remote_hostkey.py`（3 项：默认 strict、显式 TOFU、dry-run 只在
TOFU 时告警）。

### 审计 Low 第十四批：环境继承门禁补齐写法，安装层安全属性进门禁（S-DOC-03、S-DEP-25）

原来错在哪：禁止子进程继承宿主环境的 AST 门禁只认识四种写法（`os.environ`、
`.copy()`、`dict(os.environ)`、`{**os.environ}`）——`dict(**os.environ)`、字典并集、
字典推导和"先赋给局部变量再传"都能绕过；后者正是旧注释承认"需要数据流分析所以不覆盖"
的那一种（S-DOC-03）。安装/部署层的安全属性则完全没有门禁：Linux unit 是否以专用账户
运行、是否读 `data/.env`、数据目录是否 700、Windows 任务 principal 与 ACL 继承，都靠
零散字符串断言，本轮部署时暴露的 `User=`/`EnvironmentFile` 缺失没有任何门禁会拦
（S-DEP-25）。

现在：`check_security_boundaries.py` 的环境继承检查增加上述四种写法，并加入**按模块的
别名收集**（`host = os.environ` / `host = os.environ.copy()` 迭代到不动点，流不敏感，
宁可多报）；`check_deploy.py` 新增 `check_installation_hardening`：Linux 单元
`User=`/`Group=`/`EnvironmentFile`/`chmod 700`/属主交接/`NoNewPrivileges`/
`ProtectSystem=strict`/`UMask=0077`，Windows `-Account`/`New-ScheduledTaskPrincipal`/
`-RunLevel Limited`/`OICI` ACL 继承，以及跨平台引导脚本的 `User=`，逐项打印证据行。
新增 4 条反向用例（新写法必须被抓、去掉 `User=`/`EnvironmentFile` 必须阻断）。

### 修复: Linux 一键安装的 systemd 单元——专用账户、EnvironmentFile 与沙箱（S-DEP-05 残留）

原来错在哪：审计把 S-DEP-05 记为已修，但修复只落到 `bootstrap.py`；`install.sh`
（Linux 一键安装、部署文档推荐路径）写的 unit **没有 `User=`**，面板照样以 root 运行，
也没有沙箱指令。同一文件里还有一个更隐蔽的缺口：安装器写了 `data/.env`，unit 却
**没有 `EnvironmentFile`**，服务根本不读它——默认 `127.0.0.1:6185` 恰好与内置默认相同，
所以只有 `--port` 安装会表现为“起不来”。新机部署时两处都实测到。

现在：安装器在写 unit 前创建 `soapbot` 系统账户并 `chown` 数据/配置目录、`.env` 收成
0640（systemd 以 root 读、服务以 soapbot 读）；unit 增加 `User=`/`Group=`/
`Environment=PYTHONUNBUFFERED=1`/`EnvironmentFile=$ENV_FILE` 与 `bootstrap.py` 同款
沙箱（`NoNewPrivileges`/`ProtectSystem=strict` 等），`ReadWritePaths` 用 `-` 容忍
首次安装时尚不存在的 `config/`；`useradd` 不可用时明确告警并回退 root。
`tests/test_install_scripts.py` 新增 3 项（专用账户与属主交接、ENV 文件、沙箱指令），
`bash -n` 通过。

### 新增: soapbot.protocol v1——可替换的协议端契约与一致性套件

原来错在哪：QQ 接入被写死在第三方协议端上（go-cqhttp 归档、SnowLuma 消失、NapCat
上游被清空、社区镜像无法验证），每一次上游变化都要改适配器，而"能不能信任某个协议端"
只能靠读它的源码——项目自己没有一条可以独立验证的边界。

现在：新增 `docs/protocol-contract.md` 定义版本化契约（WebSocket 文本帧、固定 `/v1`、
强制 Bearer 令牌、握手版本校验、封闭的能力名/错误码/段格式），`protocol/contract.py`
是严格的模型与解析层，`adapters/protocol_v1.py` 是客户端适配器（kind
`soapbot_protocol`：仅回环、令牌必填、非回环必须显式 `allow_remote` 且 `wss://`、
重连退避、按 `message_id` 去重、序列单调、90 秒静默判死），
`protocol/reference_end.py` 是完整的内存参考端（不登录任何账号、不出网），
`protocol/conformance.py` + `scripts/check_protocol_conformance.py` 是操作员与 CI
共用的一致性套件（错误令牌/路径/版本/未知动作/超长帧逐项检查；发送与事件投递默认
skip，避免对真实端产生副作用）。CI 的 backend job 与 `make check` 都加了这一步。
新增 `tests/test_protocol_contract.py`（25 项）、`test_protocol_adapter.py`（11 项）、
`test_protocol_conformance.py`（6 项，含四个故意坏掉的端，证明套件不是永远绿）。

**非目标**：不做 QQ 协议逆向、不捆绑任何第三方协议端；个人号登录由部署者自备协议端，
官方机器人仍走既有 OpenAPI 适配器。

### 审计 Low 第十三批：购买建议的价格标出来源（S-MSG-12）

原来错在哪：`browse.propose` 的价格优先取页面 meta `product:price:amount`，否则取可见
文本里第一个 `¥数字`；这个值直接参与单笔/周期上限判断，并写进审批 purpose。允许抓取
的域名下若有第三方可影响的页面（商城用户页、UGC 商品页、被篡改的店铺页），把价格标成
`¥0.01` 就能让一笔超限消费看起来「合规」，而审批人只看到 `title | url` 和一个数字。

现在：`PageSnapshot` 记录 `price_source`（meta 标签 / 可见文本）与 `price_evidence`
（≤80 字符的原文片段，随快照白名单一起序列化）；提案 purpose 显式写「站点声明价
（未验证）」并附证据片段，操作者用 `amount_minor` 覆盖时写「操作者确认价」。限额
判断不变（仍是同一个数字，页面仍可能低报），但审批通知不再把一个页面声明呈现成事实。
新增 4 条测试：meta 来源、文本来源、两种标注、白名单键集。

### 审计 Low 第十二批：单轮工具调用与单消息图片的上限（S-AIM-11）

原来错在哪：工具循环对模型返回的 `calls` 不计数——被注入的模型或恶意中继可以一次返回
数百个调用，每个都是「最多 8 秒 handler + 一条 1200 字符的 note 进 system prompt」，
而压缩器从不裁 system 消息，最终把请求撑过上下文、该会话直接 400（S-AIM-11）。图片
路径同样无界：单条消息最多 64 段、每段 base64 10MB，每张未缓存图片一次视觉模型调用，
而配额只按消息计一次；Pillow 的 `MAX_IMAGE_PIXELS` 默认只**告警**（阈值约 178 MP），
高压缩比 PNG 仍可解出数百 MB 的 RGB 缓冲。

现在：单轮最多执行 **8** 个工具调用（`MAX_TOOL_CALLS_PER_TURN`），超出部分在工具
note 里明说「其余 N 个未执行」——不告诉模型，它就会汇报自己从未拿到过的结果；单条
消息最多处理 **8** 张图片（`MAX_IMAGES_PER_MESSAGE`），其余在 parts 里附注；解码前按
头部像素数拒绝 **>40 MP**（`ImageTooLargeError`），单图超限/解码失败降级为「跳过 +
附注」，不再让整轮回复失败。新增 `test_ai_resource_limits.py` 4 项：工具上限、像素
上限（猴补丁调小）、图片数量上限、超大图跳过。

### 交叉审查修复：适配器探测的引用旁路、内部 surface 调用、人格 ID 兼容性

交叉审查（攻击者/建设者双视角）在已提交的七–十一批上又抓出三处：

1. **S-MSG-07 的旁路**：上一批只挡住了「保存的令牌发往新地址」，手输 `env:NAME` /
   `enc:v1:` 仍会被 `resolve_secret` 解析成宿主真实密钥并发往请求里的任意地址——
   provider 探测从第一版就拒绝这种引用，适配器探测没有。现在两侧规则一致：手输引用
   不解析、不发送，已保存行的引用只向已保存地址解析。
2. **第十批自己引入的回归**：`_bilibili_subtitle` 增加 `caller` 参数后，`bilibili.request`
   里 `kind=subtitle` 的内部两参调用点没有同步——直接 surface 修好了，聚合面仍
   TypeError。补了经 `bilibili.request` 的派发用例，两条入口都被钉住。
3. **兼容性**：人格 ID 校验上一批收成了 ASCII slug，会把文档允许「技术上可行」的中文
   ID 一并拒掉。规则改为只禁真正破坏行/对格式的字符（换行、空白、`,` `;` `:` `/`
   `\`、控制字符，≤64），中文 ID 继续可绑定。

### 审计 Low 第十一批：release APK 没有网络权限，存档草稿按会话而不是账号隔离

原来错在哪：Flutter 模板把 `INTERNET` 权限只放在 `src/debug` 与 `src/profile`——开发
时热重载能连，**release 包没有任何网络权限**，所有请求以 socket 错误失败（S-FE-08）。
同一份清单也没有网络安全策略，Android 9+ 默认禁止明文 HTTP，而自建面板在局域网上
通常就是 `http://`。存档页的草稿键是 `soapbot.draft.<session>`，同一个浏览器配置下
两个账号互相读得到未发送的文字（S-FE-06）。

现在：主清单声明 `INTERNET` 并指向 `res/xml/network_security_config.xml`；策略文件把
「允许明文」写成显式取舍（自建 LAN 面板没有证书可配；信任锚仍只认系统集，不静默加
私有 CA）。草稿键改为 `soapbot.draft.<account-id>.<session>`，登出仍清掉全部
`soapbot.draft.*`（共享配置下这是正确行为）。新增 `test_mobile_manifest.py` 三项
（含拒绝 DTD/实体扩展的读取封装）与 ChatView 一条「草稿键含账号 id」用例。

### 审计 Low 第十批：配置写入的审批哈希变成强制，隔离开放面两处签名 bug

原来错在哪：provider / adapter 的 apply 把 `approved_hash` 当可选——传了就比对，没传
就完全跳过，于是「读过 diff 再写」只是面板的习惯，不是 API 的性质（MCP 早已强制，
S-AUTH-05）。隔离模式（默认部署）还有两处可证签名错误：`_bilibili_subtitle` 定义成
`(self, args)`，而 surface 表统一按 `(args, caller)` 调用，每次调用都 TypeError；
子进程 `ctx.tool` 不接受 `min_role`，用这个公开参数的插件在隔离模式下 **setup 直接
TypeError → 加载失败**（S-PLUG-12）。

现在：providers / adapters 在结果非空时要求 `approved_hash`，缺失即 409 并记
`providers_missing_approval` / `adapters_missing_approval`（空 patch 仍返回
`written:false`，不打扰无改动保存）；`_bilibili_subtitle` 补上 `caller`；子进程
`ctx.tool(..., min_role=...)` 接受并随 ready 帧转发，宿主继续按自己的 Role 解析、
未知值升级为 ADMIN（声明只会更严）。新增 providers/adapters「不带审批哈希被拒」各
一条、`bilibili.subtitle` 经 router 的真实派发用例、子进程 tool 门面形状断言。
**S-PLUG-12 余下部分仍开放**：`http.request` 在隔离模式未接线（需要先把子端 kwargs
从「一律字符串化」改成可结构化，再把 SafeHttpClient 接进 SurfaceRouter），
`ctx.http`/`ctx.bilibili` 的 property-vs-方法差异也未统一。

### 审计 Low 第九批：人格绑定写 .env 的换行注入、适配器探测的令牌外带、移动端登出撤销

原来错在哪：`POST /api/admin/personas/binding` 把「群号:人格ID」拼进
`SOAPBOT_GROUP_PERSONAS`，而人格 ID 只有在**有卡可查**时才做成员校验——一张卡都没有
时任何字符串都写进 `.env`，包括 `x\nSOAPBOT_OWNER_IDS=<攻击者>`：行式格式里换行就是
新的一行设置（S-AIM-06）。适配器「测试连接」会把已保存的令牌（面板只以 `********`
显示）发往请求里填的任意 `ws_url`，于是任何 MANAGE_CONFIG 持有者一键就能把看不见的
密钥导出到自己的服务器（S-MSG-07）。移动端「退出登录」只删本地副本，JWT 与会话 Cookie
到过期前一直有效；`/me` 校验失败时也只清 Cookie、把 Bearer 留在安全存储里（S-FE-09）。

现在：写侧 `rewrite_env` 拒绝任何含 `\n`/`\r`/NUL 的值（所有运行时写入口共用这一
choke point，未来新增写入者默认 fail closed）；读取侧人格 ID 只接受
`[A-Za-z0-9][A-Za-z0-9_.-]{0,63}`，不合法给 400 并新增双语提示。适配器探测：保存的
令牌只发往已保存的地址（scheme+host+port 比对），测试新地址必须在 token 栏显式填写
——探测不再能当凭据导出器用（保存配置后改地址仍属 MANAGE_CONFIG 权限，但那是可见、
入审计、需重启的显式变更）。移动端 `ChatApi.logout()` 先向 `/api/auth/logout` 撤销
（失败也继续本地登出），`/me` 恢复失败时连 Bearer 一起清掉。新增
`test_env_value_injection.py`（9 例）、`test_config_probe.py` 三条令牌保管用例、
Flutter `ChatApi.logout` 用例；Flutter 23 项测试 + analyze 干净。

### 审计 Low 第八批：下载/索引的体积帽改成边读边挡，安装器的两个参数面补闸

原来错在哪：索引、签名、撤回清单、版本元数据与发布包都是 `response.content` 拿全量
再比较 `len()`——帽子的检查发生在整份响应已经进内存之后，对一个故意发 500 MB 的主机
没有约束（S-SUP-11）。Windows 侧还有两处「名字直接进命令解析」：`stop-panel.bat`
把每个 python 进程的命令行 `echo` 给 cmd 再 `findstr`，命令行里带 `&`/`|` 时后半段
会作为第二条命令执行（S-DEP-26）；`harden-windows.ps1` 注册的启动任务用裸
`cmd.exe`，解析成哪个二进制取决于服务账户的 PATH（S-DEP-22）。`bootstrap.py` 的
`--unit` 原样拼进 `/etc/systemd/system/<name>.service`，`--host` 绑非回环地址时不吭声
（S-DEP-24）。

现在：`IndexClient` 与 `_download_release` 一律走 `client.stream` + `read_capped`，
超限在读取循环里抛出（索引 4 MiB、签名独立上限、发布包 50 MiB），各调用方保留原有
的中文错误措辞；`stop-panel.bat` 的匹配搬进 PowerShell，只回固定 token 给 bat 比较，
命令行正文不再过 cmd 解析；启动任务改用
`Join-Path $env:SystemRoot 'System32\cmd.exe'`；`--unit` 只接受
`[A-Za-z0-9][A-Za-z0-9_.@-]{0,63}`（`../`、路径分隔符一律拒绝），`--host` 非回环
时在 stderr 提示 TLS/反代与令牌保管。新增 `test_bootstrap_args.py`（11 例）与
`test_windows_task_helpers.py`（2 例），索引/发布包各补一条「帽子在读取时生效」的
用例（把上限猴补丁调小后仍被拒）。

### 审计 Low 第七批：授权名单写入门槛升到 OWNER（admin 自升 owner 的通道封死）

原来错在哪：`POST /api/security/authority` 的门槛是 ADMIN。这不是「改配置顺带改访问
控制」，而是访问控制本身——一个 admin 可以把自己的 QQ 号写进 `owners`，重启后就是
owner。`docs/security-model.md` 一直写着 OWNER_IDS 是「唯一可改访问控制」的角色，
代码与文档分叉（审计 S-AUTH-11）。同一块页面上的两条读面也过宽：`GET /api/access`
把 owner/admin/member 的 QQ 号名单发给任何已登录成员，`/api/security/whoami` 让任何
成员拿任意号码做角色探测（S-AIM-07）——名单就是「谁能掌权」的目录，两者是定向社工
前的枚举步骤。`/api/settings` 里的 MCP `last_error` 带着子进程 stderr 尾部，握手失败
的服务端可能把环境里的密钥打印出来，同一份状态发给了 MEMBER（S-AIM-08）。另外
`config_seed` 用 `copyfile` 播种 `mcp.yaml`，默认 0644（S-AIM-09）；BilibiliClient 的
httpx 客户端没关 `trust_env`，代理环境变量会让它成为 B 站元数据的中间人（S-MSG-08）。

现在：新增 `Permission.MANAGE_AUTHORITY`（OWNER），`/authority` 写入按其执行，拒绝
入审计；`/whoami` 收紧到 ADMIN；`/api/access` 的权限地板仍对所有已登录者可见，但三份
名单在 ADMIN 以下返回空并带 `lists_restricted`，面板据此显示「需要 admin」而不是
「未配置」；`/api/settings` 的 MCP 错误文本对 ADMIN 以下置空并标 `error_restricted`
（「坏了」这件事仍然可见，「为什么」不再外泄）；播种文件一律 0600（chmod 失败只
告警，不为一个低危项换停机）；B 站客户端与其他出站路径统一 `trust_env=False`。
面板的 `canEditAuthority` 同步改为 owner，新增 `canReadAuthority`（admin+）。
`docs/security-model.md` 的审计查询清单标明各端点地板。

### 移除 Dependabot：依赖升级回归人工（钉版本 + pip-audit 门禁不变）

原来错在哪：四个 ecosystem × 每周 × 每项上限 5 的配置，每周最多产生 20 条
`dependabot/*` 分支和 PR——而本仓库的运行时依赖全部钉死精确版本，版本漂移本来就不
是威胁；bot 的提案把「升级」变成合并按钮，恰恰绕过了钉版本策略要保留的显式决策。

现在：删除 `.github/dependabot.yml`，升级路径回到 CONTRIBUTING「依赖更新」节的人工
顺序（pip-audit 报 CVE 或明确需要功能 → 小步 PR → major 先读 changelog → 合并后本地
全量）。安全网不变：CI 每次 push 的 pip-audit 是 blocking 门禁，钉住的依赖集出现
已知漏洞照样红。安全更新与漏洞告警此前就是关闭状态，无残留来源；`check_pr_title.py`
的 bot 前缀白名单保留（对任何机器生成标题仍然正确）。

### 键鼠控制面第二阶段：授权持有窗内的点击/键入/按键/滚轮（设计 §1.8）

原来错在哪：能力面只有「看」（A17 抓屏）没有「碰」——设计文档 §1.1 的三前置
（专用机双门 / 急停优先 / 运行时授权）早已写定，但注入动作本身缺席，控制面停在
「真的玩游戏」的承诺之外。

现在：`screen/control.py` 五类基础动作（click / double_click / type_text / key /
scroll）走 Windows ctypes SendInput（标准库零新依赖），完整门禁链逐项落地——
急停文件现读高于一切（kill.py 同一把闸，损坏仍算已停）→ `CONTROL_ENABLED` +
专用机主机名双门（与抓屏同构）→ 授权持有只存内存：owner 经面板或
`/act grant [分钟]` 签发（默认 15 分钟、上限 60），进程重启即失效，插件与模型
都无法延长窗口。`Capability.CONTROL` 入敏感类（30 次/分钟滑窗），surface
`control.act` 进 wire 白名单——插件可申请但受同一门禁链，拒绝记插件名。四端
`/act grant|revoke|click|type|key|scroll`（MANAGE_CONFIG）与面板安全页授权窗卡片。
审计纪律不变：SCREEN_OPS 与 audit 只记动作类型/坐标/文本**长度**，键入正文零进
任何记录（测试逐条钉住），拒绝也入日志（短 token only）。UIA 控件树、窗口绑定、
浏览器通道登记为第三增量。测试 +35（test_screen_control.py）。

### 记忆召回新鲜度衰减：淡忘 ≠ 删除（fish-memory/SeekMemory 设计输入落地）

原来错在哪：召回打分只有相似度 + 重要度微调——一条三个月前的低价值记忆和一条
今天的高相关记忆同相似度时同排位，长期部署里「旧细节浮在常用知识之上」。fish-memory
（淡忘半衰期）与 SeekMemory（R(t)=exp(-t/S)）两个设计输入指向同一机制。

现在：recall 打分循环加新鲜度因子 0.5^(age_days / S)，半衰期 S 按重要度分档
（30 + 150×importance 天：普通记忆 30 天半衰，重要记忆 180 天）——淡忘 ≠ 删除，
重要记忆衰减慢。时间戳缺位的行（夹具/旧行）不惩罚：无法判断 ≠ 伪造古老年龄。
不改 recall 签名与结果形状；RRF 有序性、scope 隔离、双通道融合用例不变。
测试 +3（test_wave3_memory.py）。

### 长任务登记与「未确认完成」（A15-t7，ops-handoff 吸收 2 落地）

原来错在哪：审批总线记录的是「操作者批了什么」，但没有识别「被批的任务真的做完
了吗」——一个插件跑的长任务（每夜同步、外部提醒）完成与否，面板上无处可见。
reference-ops-handoff.md 吸收 2 的设计增补：审批记录增加 `done_at`（插件标记完成，
面板可见），超时未标记的审批在面板标「未确认完成」。实现归属面板（本批）。

现在：

- **宿主任务登记**（`plugins/tasks.py`，`data/plugin-tasks.json`，仿 approvals 的
  原子替换 + 0o600）：`(plugin, task_id)` 隔离——插件名来自宿主绑定的调用方，
  插件不能碰别家的行；损坏文件降级为空表。
- **surface `tasks.update`**（wire 白名单 + ctx.task_update shim）：声明/标记完成
  二合一，`expected_within_hours` 是插件自报的软 SLA。审计只记 task_id 与 done
  布尔，不记 note 正文。
- **done_at 粘性**：一旦记录，后续 `done=False` 更新不能抹掉——未完成是谎报过去。
- **面板**：`GET /api/plugins/tasks`（ADMIN）聚合全量；已装插件表格加「长任务」列
  （✅ n 项已完成 / 🟡 n 项未确认完成 / n 项进行中）。
- 测试 +7（`test_plugin_tasks.py`：按插件隔离、超时判定、done 粘性、损坏降级、
  重启读回、surface 写穿透、返回形状）。

### Dream 记忆提炼：闲置边界「先写记忆、再压缩」（A15-t6，qq-dsh-bridge + SeekMemory 设计输入落地）

原来错在哪：闲置折叠把旧轮次从提示词里移除后，那些轮次的内容只剩摘要文本——细节
随每次再折叠逐级丢失（摘要的摘要）。qq-dsh-bridge 的实测链路是「先让模型写记忆、
再压缩」；SeekMemory 的 Dream 给了预算模板（calls ≤ 12/day、幂等断点续跑）。

现在（`DREAM_ENABLED`，默认关——成本 opt-in 立场）：

- 闲置折叠前对**将被折叠的候选轮次**（水印之上的 user/assistant 对，每会话每轮
  ≤6 对）跑 LIGHT 槽模型提炼（`MemoryExtractor(enable_model=True)`），蒸馏进 L2
  长期记忆（`scope=会话`）。
- 每条提炼过 `vet_memory`（毒记忆隔离+审计，同 MemoryWriteStage）；**当日预算**
  `DREAM_MAX_CALLS_PER_DAY`（默认 12，内存计数、重启清零），超限跳过提炼、折叠
  照旧——提炼是增强，不是折叠的前置。
- 水印协同：候选 = 水印之上的窗口消息（首次折叠 = 全部可折叠窗口）；Dream 不改
  折叠的水印与摘要写入。
- 测试 +6（`test_dream_extraction.py`：开关/提炼先于折叠/vet 隔离/预算上限/
  失败不阻断折叠/水印协同）。

### 闲置边界折叠接线：调度器第三单元（qq-dsh-bridge 设计输入落地）

原来错在哪：`memory/compaction.py` 的双门（闲置 ≥ 30 分钟 **且** 上下文 ≥ 阈值）
与 `compact_if_idle` **只有测试调用、零生产接线**——调度器 docstring 写着
「Nothing else」，而 settings、.env.example、configuration.md、memory-layers.md
四处都声称这两个旋钮生效。组件都在，线没接——本仓库最引用的故障形态。

同时它是第六批登记的设计输入（qq-dsh-bridge 实测：**永不压缩活跃会话**保 KV
cache 命中、折叠挪到闲置边界，单步耗时 45~55s → 3~4s）。

现在：

- **`IdleFoldRunner`**（`memory/idle_fold.py`）：每个调度 tick 枚举会话、过双门、
  把过门者跑一遍**引擎自己的增量折叠**——同 compressor（同 keep_recent_turns）、
  同 summariser（LIGHT 槽）、经 `save_summary` 的 vet + 行号水印写入。产物就是
  引擎折叠摘要本身，不产生第二套 L1 行。
- **为什么走引擎路径而不是旧 `compact_if_idle` 的写法**：旧路径经
  `layers.add_summary` 会把 **epoch 时间戳写进 `window_end` 水印列**（增量折叠的
  候选过滤从此永远为空——折叠被永久打死），且绕过 vet_memory。旧写路径已删除，
  门（`should_compact`）保留并被 runner 复用。
- 每轮全局上限 3 个会话（冷启动不全量折叠打爆预算）；单会话失败隔离；与活跃
  turn 竞争时 last-writer-wins（最坏重复一行摘要，L0 永不受影响）。
- 调度器 docstring「Nothing else」改为四件事；`purpose`/`does_not_handle` 同步。
- 测试 +10（`test_idle_fold.py`：门三态、水印落库读回「不是 epoch」的直接钉子、
  去重不重复写、失败隔离、每轮上限、调度器驱动与异常隔离）；旧 `compact_if_idle`
  的 3 个写语义用例随路径删除（职责由 runner 用例接管）。
- 顺带验证了一个探明事实：两处「会话摘要」并存是有意的（RecallStage 的 600 字
  【会话摘要】+ 引擎消息列表内的滚动摘要），builder 注释写明，未改动。

### 插件生态收口：一键安装 + 官方索引默认接入 + 升级徽标

原来错在哪：七批改编产出了包，但「怎么添加到机器人」这条链路有三个断点——
`PLUGIN_INDEX_URL` 默认空（全新部署连官方目录都看不到）；发现页刻意无安装按钮
（旧立场：索引是别人服务器上的 JSON，一键 = 交出审批权），安装是手动三段式；
已装插件没有升级提示。

现在：

- **一键安装**（`POST /api/plugins/install-from-index`）：从索引下载 release 包 →
  **校验索引声明的 SHA-256**（不一致硬拒绝，详情带两个哈希前缀供自查）→ 走与上传
  完全相同的安装器 → 落盘为未批准。信任链三段：索引决定「有什么」→ digest 决定
  「拿到的是不是声明的那个」→ 审批屏决定「能做什么」。占位 digest（草稿）与被封禁
  版本照旧拒绝；`approved: false` 语义不变（`test_plugin_installer.py` 钉住）。
  旧立场成立于「索引无 digest 校验」时期；digest 锚落地后，索引被篡改的后果从
  代码执行降级为「装不上」——三处旧注释（index_client / api/plugins /
  CommunityPlugins）按新立场改写并给出推理。
- **官方索引默认接入**：`PLUGIN_INDEX_URL` 默认指向 `Soa4P/soapbot-plugins` 的
  `plugins.json`；air-gapped 部署设空即恢复「不发现、不出站」。拉取失败照旧优雅
  降级（插件页显示「无法发现」，已装插件不受影响）。
- **升级徽标**：`list_plugins` 对比索引 `latest`（数字段元组比较，非法版本视为
  「无法判断」不渲染），已装列表标「有新版本」。
- IndexClient 同源拉取 `plugin_versions.json`（每版本 digest/download，解析经同一套
  防护；缺失/损坏 → 空表降级 + 面板警告「一键安装暂不可用」）。
- 测试 +10（`test_plugin_one_click.py`：信任链三段各一段 + 失败形状 + 默认 URL +
  徽标比较）；TTL/force 缓存测试的调用计数更新为「成对拉取」。测试里还修了一个
  真坑：`zipfile.writestr` 把当前分钟写进条目头——每次重建 zip 字节都不同，
  digest 锚必须对「只构建一次」的包计算。

### 极致压缩上下文：增量折叠 + 压缩指标上板

原来错在哪：折叠不是增量的——每次提示词超预算，压缩器把**整个旧窗口从零重新摘要**，
且新旧摘要靠字符串拼接无限增长；light 模型（摘要槽）每轮重复为它已经摘要过的文本
付费。`summaries` 表的 `window_start/window_end` 列（v4 迁移建的）在引擎路径上从未被
写。同时压缩数据死在 trace 边界：`AIResult.compression` 进了 `ctx.extras["ai_result"]`，
但 `MessageTrace.to_dict` 不序列化它——面板上没有任何一处显示「这轮压缩省了多少」。

现在：

- **增量折叠**：`memory.history()` 的每条历史带 `"_id"` 行号标记（compressor 既有
  的 `_` 前缀剥除机制保证它不进 provider 载荷）；折叠候选 = 超出保留窗口且**行号大于
  水印**的消息。候选为空 → **完全跳过摘要调用**（旧代码每轮超预算都要付一次）；有候选
  → 摘要 prompt = 旧摘要文本 + 仅新老化出的切片。水印随 `save_summary` 写进
  `window_end`（首次折叠写 `window_start`），`latest_summary_meta` 读回。
- **向后兼容**：消息无 `_id`（测试、无 store 的调用方）→ 旧的全窗口折叠，行为不变；
  engine 的 loader 同时接受新契约 `(summary, watermark)` 与旧的纯字符串。
- **指标上板**：`MessageTrace.compression`（白名单五键，同 stream 模式）进 `to_dict`；
  流水线页 trace 详情新增「上下文压缩」块——原始→压缩 tokens、压缩率、折叠轮数、
  策略列表。无压缩数据的 trace 渲染空（诚实缺省）。
- **运维旋钮**：`COMPRESSION_RESERVE_FOR_REPLY` / `COMPRESSION_EXTRACTION` /
  `COMPRESSION_IMAGE_SHRINK` 三个新 settings（builder 接线 + 面板第 12 页可写 +
  .env.example/configuration.md 同步）；死字段 `fold_batch_turns` 删除。
- 测试 +10（`test_incremental_fold.py`：二轮只付新切片、零候选零调用、无 _id 回退、
  摘要隔离仍推进水印、水印落库回读、trace 白名单、builder 接线）。

### 安全隔离：控制面急停开关 + 看屏幕操作日志

原来错在哪：设计（§1.1）要求控制面开工前落地「操作者一键断连」与「机器人操作日志
实时可见」——机器人要在专用机上动作，操作者手里必须有一个它自己掐不掉的停止开关，
和一份看得见它做了什么的日志。

现在：

- **急停开关**（`screen/kill.py`）：`data/control_kill.switch` 文件，门禁**每次现读**，
  无缓存窗口；损坏文件仍视为已停（fail closed）。急停**优先于一切 flag**——被劫持的
  运行时把 flag 改回来也救不活。拉闸两条路：四端 `/panic [原因]`（MANAGE_CONFIG）或
  面板安全页一键按钮；**恢复只有两条路**：owner + Token 凭据的面板 API、或操作者亲手
  删文件——命令、surface、模型可调用路径都不导入 revive，被劫持的聊天永远救不活它。
- **操作日志**（`screen/opslog.py`）：有界环（200 条）记录每次抓帧尝试（allow/deny）
  与急停/恢复——只有元数据（动作/结果/会话/帧数/字节/原因），永无画面内容；存储的是
  入参副本，调用方事后篡改不进环。`GET /api/screen/ops`（owner + Token）与面板安全页
  「看屏幕·安全隔离」卡片（5 秒轮询 + 急停/恢复按钮）实时可见。
- **对第二阶段的硬约束写进设计**：键鼠控制面开工时必须读同一把闸（同样现读、同样
  fail closed）——这是开工前置，不是惯例。
- 测试 +14（`test_screen_kill_switch.py`：现读非缓存、flag 无法复活、损坏 fail closed、
  API 权限/凭据门槛、/panic 幂等、ops 环有界与防事后注入）。

### 看屏幕（screen 能力面第一阶段）：机器人可以看它的专用工作机了——只看不碰

原来错在哪：路线图上「自助玩游戏」的第一块前置（`autonomous-capabilities-design.md` §1）
一直是纯设计——机器人既看不见屏幕，也就无从谈起在四端指挥下玩游戏、看着画面刷 B 站。

现在（五条硬边界逐条兑现，§1.5 落地附记）：

- **双门**：`SOAPBOT_SCREEN_ENABLED` + `SOAPBOT_SCREEN_DEDICATED_MACHINE`（显式声明
  专用工作机的主机名）。声明为空 = 没有机器被声明 = 永远拒绝；主机名不匹配拒绝；
  拒绝原因一律是短 token（`screen_disabled` / `screen_machine_undeclared` /
  `screen_machine_mismatch`），不携带任何画面信息。
- **画面单向进模型**：筛帧（16×16 亮度签名去近重帧）→ 拼成 ≤1024 网格图 → 宿主
  inbox → `ScreenFrameStage`（紧贴 ModelStage）写入 `clean_segments`——已归档的
  event.segments 零变化，像素不进 messages 表、不落盘、不进审计。测试钉住帧字节
  不出现在任何审计/日志/异常文本。
- **配额**：`Capability.SCREEN` 入敏感能力集——插件路径继承 30 次/分钟敏感滑窗；
  单次请求帧数被 `SCREEN_FRAMES_MAX`（≤6）钳制。
- **两个入口**：四端任一端 `/look [帧数]`（抓帧后不短路模型——模型带着图回答你的
  问题）；插件 `screen.capture` 能力（`ctx.screen_capture`），只拿 ref + 元数据，
  不到位图。
- **只看不碰**：无任何键鼠注入（控制面第二阶段三前置未齐，继续默认关闭）；抓屏
  依赖可选安装 `pip install 'soapbot[screen]'`（mss），无头服务器不受影响。
- 测试 +20（`test_screen_capability.py`）；`ai/vision.py` 的拼图/去重机件提升为公开
  函数，GIF 与屏幕两条路径共用同一阈值。

### 全端互通：统一会话（QQ 绑定）+ 发送状态语义

原来错在哪：四端里 App/网页共享同一会话，但 QQ 会话完全独立——「桌面端发的消息，
QQ 里接着聊」做不到；同时 `messages` 表没有任何投递状态列：发送失败时 assistant 行
根本不落库（客户端看到的是沉默，分不清「没回」还是「没送到」），管线拒绝时如果
发生在归档阶段之前则**一行不留**（发送方的时间线里消息凭空消失）；App 端没有乐观
发送，失败只弹 SnackBar，气泡本身消失。

现在：

- **统一会话**（`SOAPBOT_CHAT_UNIFIED_ENABLED`，默认关）：owner 在第 15 页把 QQ 号
  绑定到账号（`PUT/DELETE /api/accounts/<id>/binding`，唯一索引、双向一一对应），
  `SessionMapper` 在 `runtime.dispatch` 的会话锁**之前**把该 QQ 号的私聊改写到账号的
  `web:private:account-<id>` 会话——四端看到同一条时间线，模型上下文跨设备连续。
  信任链三重：owner 绑定 + 显式 flag + 既有 membership；缺一回到旧隔离。未绑定 QQ
  私聊的默认拒绝一字未动（对抗用例钉住）。回复仍只回来源端（事件 adapter 不变）。
- **消息状态**（schema v6：`state`/`reason` 两列，旧行 NULL 按 `ok` 读）：
  `send_failed`——模型回了但投递失败，回复照落库、四端渲染失败徽标；
  `rejected`——管线拒绝（Guard 限频等），对已认证的 talk 路径补写一行带短 token
  reason 的用户行（QQ 平台未验证文本被拒仍不留痕）。
- **客户端状态机**：网页端 429 时拉取服务端 rejected 行替代乐观气泡（各端状态一致），
  网络失败保留气泡并标「发送失败」；App 端新增乐观插入（发送中→成功/被拒/失败）、
  会话列表把统一会话标为「与机器人的对话」；桌面壳=webui，自动获得全部行为。
- 绑定/解绑会立即失效映射器的缓存（原来 TTL 内解绑不生效）。
- 测试：后端 +13（`test_unified_chat.py`）、网页 +3、App +4（含状态线格式与两条
  端到端拒绝/失败用例）。

### 轻任务模型槽（light）：摘要/压缩可走便宜模型

原来错在哪：压缩器的 docstring 一直承诺「摘要可以用便宜模型，贵的留给真正的回复」，
但 summariser 实际接在主聊链上——承诺没有任何配置面。全量部署等于用主聊模型的钱
付摘要的账。

现在：

- `CapabilitySlot.LIGHT`：轻任务槽（当前消费者是 `ai/engine.py` 的 summariser，
  即会话摘要/上下文压缩的模型调用）。
- 指派走 `providers.yaml` 的 `extra: {light: true}`，按实例而非按 kind——同一个
  kind 既可以是贵的主聊，也可以是指向便宜模型的轻任务实例。
- **指派是加选**：被标记的实例不会从主聊链摘出，单厂商部署不会因此坏掉；
- **没指派就回落主聊链**：默认部署行为与从前完全一致。
- 轻任务只由宿主挑选——模型与插件都无法把请求路由进这个槽。
- 测试 +8（`tests/test_provider_light_slot.py`：指派路由、不摘出、回落、多实例
  按 priority、真值判定、summarizer 槽位钉住）。

### 温度模型 v2：伤害不对称 + 日常值回归（longing 设计输入落地）

原来错在哪：温度衰减无条件把分数推向 0——长期冷落的会话被模型读成「关系归零」；
正向与负向事件权重相同。dsh-longing 复核（第二批改编 §6）登记的两个机制没有落地：
伤害不对称（说错话掉得比涨得快）与日常值回归（时间推得到日常，推不到 0）。

现在：

- **负向通道**：`WarmthParams.penalty_decay`（0.05）+ `WarmthTracker.record_penalty`
  ——道歉按对数衰减计入，第一次伤害最大、边际递减，与正向 log1p 对称。触发点是
  `memory/stages.py` PersistStage 的确定性词表（对不起/抱歉/我的错/说错话了），
  硬编码不配置化（判定标准悄悄可改=温度悄悄可改）。命中不写审计/日志。
- **日常值回归**：有过交互史的会话闲置衰减**推得到 baseline、推不到 0**；从未
  交互过的会话仍读 0——「日常」只属于有过交流的关系。
- 测试 +4（不对称、惩罚出窗、闲置下限、零交互），全部 warmth/autonomy 61 项通过。

### 三端体验优化：草稿持久化、连接状态徽标、桌面壳启动进度

原来错在哪（三处，全部来自实际使用路径）：

1. **网页对话端切会话/刷新即丢草稿**——写到一半的备注/对话在切换会话或刷新页面后
   消失，长草稿的损失最痛。
2. **SSE 断连无感知**——连接中断时页面静默停止更新，用户以为机器人没回。
3. **桌面壳后端启动期只有一次探测**——壳拉起后端要几秒到几十秒，期间只有一张
   离线卡片加一个手动按钮。

现在：

- **草稿持久化**：NoteComposer 改 v-model，ChatView 按 session_key 存 localStorage
  （切换/刷新后恢复）；storage 异常按 degraded 静默降级。
- **连接状态徽标**：SSE onerror/onopen 驱动「连接中断，重连中…」徽标（i18n 双语），
  EventSource 自动重连语义保留。
- **桌面壳自动轮询**：离线时每 2 秒重探、最多 90 秒并显示「后端启动中…（已等待
  N 秒）」，超时停回手动模式；服务就绪即自动跳转就绪态。

### 代码层全面审计（160 文件 47,801 行，只读）

云鼎三层扫描 + AST 结构分析 + code-vuln-crossreview 双视角覆盖 src/soapbot 全部：
**0 P0 / 0 P1**。危险模式命中（md5/sha1/verify=False）逐处核实均为协议要求、
文件名摘要或防御声明；循环内 execute 全部为启动期 PRAGMA/迁移；索引覆盖完整。
报告在 docs/code-audit-2026-11.md，含 P2/P3 维护清单（装配函数拆分时机、插件
生命周期编排、长会话交接语义）与明确不做项（create_app 纯结构搬移回归风险大于
收益）。

### 流畅度与部署优化：面板 KeepAlive、pinned 安装变体

原来错在哪：十五个面板页没有 KeepAlive——每次切换都整页重挂载，滚动位置、筛选
状态、展开的面板全部丢失；useAsync 的缓存只解决数据，不解决组件状态。另外部署
只有「跟随 master」一种远程安装方式，分支一变下载内容就变，想要可复现安装没有
选项（安全审查 P2-1）。

现在：

- **面板 KeepAlive**：AppShell 用 KeepAlive 包裹 RouterView，十五页切换零重挂载。
  带连接与定时器的三个视图配对 onActivated 与 onDeactivated：ChatView 离开时关
  SSE 与会话轮询、回来重建；LogsView 清防抖定时器、回来刷一次；PipelineView
  恢复 live 轮询（同 LIVE_INTERVAL_MS）。
- **pinned 安装变体**：install.ps1 加 -Tag 参数、install.sh 加 --tag 参数——从
  refs/tags/<tag> 下载，tag 不可变所以安装可复现；格式校验拒绝分支名伪装
  （v[0-9]* 才放行）。deploy-quickstart.md 两种命令各加一条。
- install.ps1 PowerShell 语法解析验证通过。

### 项目定位随主体方向更新（多端 AI 陪伴框架）

原来错在哪：README 第一行还是「QQ 群里的 AI 机器人」，pyproject 简介、mobile 的
pubspec 描述同理——但主体方向自2026-11 起已经是「网页/手机/桌面三端为主力、QQ 保
部署能力不着急优化」（见 MEMORY 与多轮交付）。定位句与新现实相反。

现在：

- **README 定位段重写**：「多端 AI 陪伴框架——同一个记忆与人格核心，接 QQ、网页、
  手机 app、桌面壳四类客户端，后三类是当前主力方向」；QQ 不再是默认入口的表述
  写进正文；文档表补插件生态一行（指向 soapbot-plugins）。
- **pyproject 描述**改为 multi-platform AI companion framework（含插件沙箱、温度
  模型、Bilibili 等关键词）。
- **mobile/pubspec.yaml 描述**去掉「Read-only」旧口径（手机端已可对话与写备注）。
- desktop/package.json 描述同步。QQ 定位改写为「部署能力保留的接入渠道之一」，
  与 SECURITY.md / chat-archive.md 的既有口径一致。

### 修复: 手机端在 MuMu 模拟器实测暴露的 CSRF 403——Bearer 优先认证

原来错在哪：手机端只靠会话 Cookie 过鉴权，写请求还要回显 CSRF Cookie。而 CSRF 值
只在登录时下发、旧版本 app 从不保存——**升级安装后旧会话仍有效但 csrf 缺失，
写备注永远 403**（MuMu 模拟器实测截图复现：「CSRF token missing or mismatched」）。

现在：

- **Bearer 优先**：登录返回的 access_token 持久化到安全 storage，后续请求带
  `Authorization: Bearer`。服务端对 Bearer 请求豁免 CSRF（自己的注释写明「跨站
  页面 attach 不了 bearer header」），原生客户端从此不被 double-submit 卡死。
  Cookie/CSRF 保留为降级路径。
- 模拟器实测（MuMu + adb reverse + 隔离数据目录真服务器）：登录 → 会话列表 →
  聊天页 → 写备注 → 气泡落库渲染，全链路通过。

### 修复: subtitle 端点需要 aid/cid（真实视频实测发现）

原来错在哪：`BilibiliClient.subtitle()` 对 `/x/player/wbi/v2` 只传 `bvid`——实测六条
真实视频全部 `-400`。player 端点要求 `aid` + `cid` + `bvid` 三件齐。

现在：subtitle() 先走 view 端点解析 aid 与 cid（pages[0]），再带全三件打签名端点。
测试同步更新为两段请求断言（view → signed player），六条真实视频实测返回空轨
（AI 字幕需登录态，与文档边界一致；UP 上传的 CC 轨不受影响）。

### 两份外部参考评估：ops-handoff 十六篇与 dsh-cua 数据边界

- **docs/reference-ops-handoff.md**：kira905/ops-handoff-design 十六篇运维设计记录
  的逐篇对照。十四篇在 soapbot 已有同源落地（只读巡检、capability 阶梯、文档一致性
  门禁、受控动词……）；三项吸收登记：长会话交接的 worker 重启语义（auto-chat 0.3.0
  行为说明）、假完成识别（审批记录加 done_at，归属面板下批）、批量改文件纪律
  （写面为零暂不需要，记给未来）。
- **autonomous-capabilities-design.md §1.4**：dsh-cua（Windows 桌面自动化，UIA+OCR+
  窗口绑定）作为「自助玩游戏」控制面的技术参考——四条数据边界纪律（截屏只落本地、
  caption 是唯一画面出机点、CDP 端口自认不是隔离、明文 token 的文件化替代）与
  技术选型（UIA 优先于纯视觉 OCR、窗口绑定细化专用机器边界）。控制面开工三前置
  不变，默认关闭立场不变。

### 字幕能力面（bilibili.subtitle）：dsh-bili-humanism 的核心思想在边界内落地

原来错在哪：第一批改编把 dsh-bili-humanism 的字幕学习列为「待宿主能力」——wbi 签名
与 hdslb 字幕正文抓取都是宿主职责，插件面当时只有 get_json。#52 交付了宿主 L2 client
的 subtitle()，但插件面（ctx.bilibili / bilibili.request surface）没有接上，插件依然
拿不到字幕。

现在：

- **宿主 `BilibiliClient.subtitle_text(bvid)`**：字幕列表 → 取第一轨 → 校验 URL 必须
  在 `*.hdslb.com`（https only）→ 宿主代抓正文 → 拼接限长 8000 字。播放地址、账号
  状态等 player 包内容照旧不过边界。
- **插件面两种形态同一契约**：进程内 `ctx.bilibili.subtitle(bvid)`（沙箱 client 委托
  宿主注入的 L2 client）；隔离模式 `ctx.bilibili().subtitle(bvid)` 经新 surface
  `bilibili.subtitle`（宿主侧重新校验能力 + host client 代抓）。
- 测试：bilibili/send_media/events 24 项全过；IPC 67 项、安全边界 89/89。
- 插件仓库同批：fishtalk-lite 0.2.0（collect 升级字幕语料）、bili-scroll 0.2.0
  （whale 克制机制）已发版。

### 自主挑音色实现：人格卡 `voice_self_select` 从字段变成能力

原来错在哪：autonomous-capabilities-design.md §2 把挑音色写成设计（「决策在管线内、
候选集宿主给、挑一次缓存、手动指定优先」），#52 只落了人格卡字段
`voice_self_select`——字段是死的，管线里没有任何代码读它——autonomous-capabilities-design.md §2 的四条验收门槛全部未达成。

现在：

- **`voice/picker.py`**：离线精选的 10 项 zh-CN edge-tts 候选表（每项带一句「气质」，
  不联网拉全量表——数百项会把挑选变成大上下文调用）；模型只能从表里挑，表外音色
  与非 JSON 输出抛 `VoicePickError`；按 (persona_id, session_key) 缓存，一次挑选
  成本 ≤ 200 tokens 的轻量调用。
- **ReplyStage 接线**：人格卡 `voice_self_select: true` 且操作者的
  `voice_tts_voice` 仍是出厂默认时，管线在合成前向 picker 要一次音色；失败回退
  默认音色、回复照常发出（挑选失败不能让回复消失）。手动指定永远优先。
- **决策可见**：`ctx.extras["voice_pick"]` 记「音色:来源:理由」，trace 可查。
- **EdgeTts.synthesize(text, voice=)**：每次调用的音色覆盖，None = 操作者配置。
- 测试 8 项：picker 契约（缓存/表外拒绝/非 JSON/单人失效）+ ReplyStage 四决策
  路径（自选生效/操作者优先/失败回退且回复照发/无人格回退）。

### 全库安全审查报告（只读，结论 0 恶意 / 0 可疑必须处理 / 2 项 P2）

按云鼎三层审查流程（关键词扫描 → 深度分析 → 供应链溯源）对主仓库、插件仓库六包、
CI 与部署命令面做了一轮只读审查；同时用双视角复核 #49–#53 的安全敏感面（WBI 字幕、
温度写入权、审批 feed、qzone 网关）。报告在 docs/security-review-2026-11.md：
逐面判定表 + 2 项 P2 建议（pinned tag 安装变体、失效 docker 镜像标注）。
审查全程未执行任何被审代码。

### 三份外部参考的核实与适配，以及本仓库的去 AI 味写作规范

原来错在哪：图片里给的三个链接，两个 404、一个名字写错，直接照抄会写出凭空的分析；
而「加一个去 ai 味 skill」在仓库里既没有 skill 目录，也没有任何与本仓库文档口径相关的
规则。全盘照抄第三方 SKILL.md 会带进一套「门检 / 终稿 / 打磨报告」的发布稿模板，
与本仓库 CHANGELOG「写清原来错在哪」的写法完全不搭。

现在：

- **先核实地址**：`zuho-kai/bothouse` → 实为 `zuiho-kai/bothouse`；
  `mearihaka/dsh-linging` → 该用户唯一公开仓库实为 `mearihaka/dsh-longing`（`longing`）；
  `github.com/Fangi8` 的 GitHub API 返回 404，**登记为待用户提供正确地址，不编造内容**。
- `docs/reference-external-2026-11.md`：延续既有 `reference-*.md` 的口径（只读评估、
  不引入源码/依赖/运行时、每条对照落到一处改动或一条「不改」）。bothouse 的
  「只有需要人的决策回到聊天 / 规则草稿需人批准」与本仓库审批事件总线是同一治理目标，
  **不移植**多 CLI 团队与派单；dsh-longing 的「被算出来的角色状态」与本仓库温度模型
  写入权相反，**不移植**七维状态机。
- `src/soapbot/examples/plugins/warmth-observer/`：把它适配成只读观察者，用
  `ctx.session.warmth` 报告温度与阈值，只声明 `command` + `session`，不申请
  `send` / `cron` / `storage`，也不写状态。
- `docs/writing-style.md`：把 `qu-ai-wei` 的三条**约束**（敏感信息门检、冻结信息账本、
  不鉴定作者）按本仓库口径改写，附上「原来错在哪 / 不假装修了 / 未实测标未验证 /
  数字同步 / README 四块」等具体规矩；没抄它的八族模式目录与三段式输出契约。
- `scripts/ai_flavor_scan.py`：纯标准库、只读、不默认进 CI 的可选自查工具。单次
  「不是 X 而是 Y」不报，同文件出现三次才算信号——只凭一个句式就鉴 AI 正是参考 skill
  明确反对的做法。`ai_flavor_scan.py` 在本仓库只报 1 处，是既有技术文档里的固定措辞。

`tests/test_ai_flavor_check.py`（7 项）。孤儿基线 11 → 12（`warmth-observer` 与既有
示例插件同等对待），mypy 排除扩到带连字符的示例插件目录，避免 duplicate module 掩盖基线。

### 人格卡自主字段、宿主温度模型与 WBI 字幕

原来错在哪：`qq-autonomy-design.md` §4 把 `autonomy` / `warmth` / `voice_self_select`
写成「下一批实现」，`§5` 把 WBI 字幕列为待办，但三者**零实现**；而且人格卡版本快照
`persona_to_payload` 根本不带 `extra`——就算把新字段写进 front matter，面板保存能留住，
一次回滚也会全部丢掉。`autonomous-capabilities-design.md` 的挑音色仍是设计，本文没有
假装实现它。

现在：

- `ai/autonomy.py`：三个可选配置从人格卡 `extra` 读取并校验（会话白名单、每日上限、
  温度参数、`voice_self_select`），非法值回退保守默认而不是放宽。刻意**不**新增
  `Persona` 已知字段——面板编辑器只认九字段，新增已知字段会让每次面板保存把三字段
  悄悄重置。`voice_self_select` 目前只是配置开关，挑音色的执行器仍按设计文档未实现。
- 修 `persona_to_payload` / `persona_from_payload` 带上 `extra`，回滚不再丢手写字段。
- 宿主温度模型：`WarmthTracker` 只在**回复成功归档后**记一次交互，7 天窗口、纯内存、
  有界；`compute_warmth` 是对数归一减线性衰减的确定性函数，不由模型或插件写入。
  `SessionView` / `session.view` 显式字典增加 `warmth` 标量，插件只读。
- WBI 字幕：`BilibiliClient.subtitle(bvid)` 走 `/x/player/wbi/v2` + `wbi.sign`（L2 公开
  签名，**不注入 SESSDATA**），只返回 `lan` / `lan_doc` / `url` 三个字段，不交整个
  player 包；`GET /api/bilibili/subtitle` 是宿主固定路径，插件不能自选 endpoint。
  L1 档位明确拒绝，坏 BV id 不触网。

`tests/test_persona_autonomy_warmth.py`（13 项），另有人格卡 / session.view /
B 站既有用例一并回归。**未做**自主挑音色的管线环节与真实 B 站字幕联调。

### QQ 空间能力面落地：默认完全关闭，读写分开，写要三次确认

原来错在哪：`qq-autonomy-design.md` §2 早就写清了风险与形态——官方机器人开放平台
**没有**空间/说说接口，只有个人号协议端一条路，个人号自动化可能触发平台风控甚至
冻结账号——但结论一直停在「本批未实现，先要操作者确认接受风险」。能力面、两个
示例插件、审批提示都不存在，所以「等你拍板」其实没有可拍的东西。

现在（用户已拍板，风险声明全部保留）：

- `qzone.py` 是 **fail-closed** 网关：`SOAPBOT_QZONE_VIA_PROTOCOL=false` 时任何调用
  直接抛「已禁用」，不会静默降级，也不会去发现端点。只转发四个白名单协议动作
  （读 `get_friend_feeds` / `get_user_feeds`，写 `send_qzone_post`），猜测其它动作
  一律拒绝——有 `qzone_read` 的插件拿不到写路径。
- 端点由操作者点名（`QZONE_API_URL`），Bearer token 用 `SecretStr` 留在宿主，
  插件既拿不到也看不到；审计只记动作与文本长度，不记正文、token、端点 URL；
  非 200 只报状态码，不回显响应体。
- 写要过三道：宿主总开关、`qzone_write` 能力单独批准、插件侧二次命令确认；
  能力面还要求每次调用都带 `confirm=true`，插件写错也跳不过最后一道。
- 两个示例插件：`qzone-diary`（起草→`/qzone-diary-confirm` 才发，草稿存自己的
  加密 storage，发布成功即删）、`qzone-watch`（只读，只申请 `qzone_read`）。
- 面板审批页新增中英风险提示：明确写出「可能触发平台风控甚至冻结账号」。

`tests/test_qzone_surface.py`（15 项）。**未做**与真实 NapCat / Lagrange 部署的联调
（协议端动作名以各实现为准），也未发布到插件仓库；风险自负这条没有变。

### 手机上能点审批了，安装也能直接下载

原来错在哪：上一阶段做出了 `/api/approvals/feed` 与面板批准按钮，但手机端只有四屏
（登录/会话/聊天/备注），没有任何审批入口；`mobile/README.md` 虽然写着本机
`flutter build apk --debug` 实测通过，仓库和 CI 里**都没有可下载的产物**——
`ci.yml` 的 mobile job 只有 `analyze` + `test`，注释还写着「APK 按需本地构建」。
想在实体手机或虚拟机里测，得自己装整套 Flutter + Android SDK。

现在：

- 第五屏 `approvals_screen.dart`：5 秒轮询 `/api/approvals/feed` 游标，按申请号只保留
  最新状态（批准事件替换申请行，不新增第二行），显示金额 / 用途 / 状态，pending 行
  可批准或驳回；`degraded` 降级状态用红字标出。会话页右上角加入口。
- 复用**同一套凭据**：账号登录签发的 Cookie 与面板 token 是同一个 `TokenService`，
  所以 owner 账号能直接调 `/api/budget/{id}/approve|deny`，member 收到 403 并显示
  错误横幅。App 只改状态，不执行支付，批准后仍需人去官方渠道购买。
- CI 的 `mobile` job 现在装 JDK 17、`flutter build apk --debug`，并把
  `app-debug.apk` 上传为 artifact `soapbot-debug-apk`（保留 14 天）——打开 Actions
  run 的 Artifacts 就能下载装到实体手机或模拟器。
- `mobile/README.md` 补「可下载的安装包」与审批页说明；修正三处过期口径
  （`architecture.md` 的「只交付源码，未在真机构建」、`verification-matrix.md` 两处
  「Flutter 无 SDK / 未构建验证」）。

`mobile/test/approval_test.dart`（5 项）覆盖 feed 白名单解析、缺省值降级、degraded
可见、游标保序与未启用时的空 feed。**未做**真机 / 模拟器端到端实测，release 签名与
上架仍不做。

### 审批事件终于能通知到人了：QQ / Webhook / 手机三通道

原来错在哪：`APPROVAL_BUS` 有发布者、**零生产订阅者**（全仓 `subscribe` 只出现在测试里）。
申请提交后除了命令回复里那句被动提醒，没人知道有事要批；额度页要人工打开才看得到。
上一阶段把面板按钮做出来了，但「通知我」这件事依然是空的。

现在（`ApprovalNotifier` 是唯一订阅点，`app.py` lifespan 装配）：

- **QQ**：`SOAPBOT_NOTIFY_SESSION_KEY` 指向操作者指定的会话，宿主走
  `BotRuntime._send_via_adapter` 发送（与插件 send 同一条投递路径，密钥形状由宿主复核）；
  文本截断 500 字，末尾明确「本机器人不执行任何支付」。
- **Webhook**：`SOAPBOT_NOTIFY_WEBHOOK_URL` + `SOAPBOT_NOTIFY_WEBHOOK_SECRET`，
  HMAC-SHA256 签 `timestamp.nonce.body`，带时间戳与 nonce 抗重放；走共享出站客户端
  （禁重定向、TLS 校验、忽略代理环境变量）。密钥用 `SecretStr`，**不进请求头、不进日志、
  不进审计**；审计只记 host 与状态码，连完整 URL 与用途正文都不记。
- **手机**：`GET /api/approvals/feed?after=<cursor>` 返回有界游标 feed，供下一阶段 Flutter
  审批页轮询。刻意复用手机端已有的 2 秒轮询范式，不新造 SSE 会话，也不把审批通知
  伪装成聊天归档消息污染存档。
- **幂等**：以 `(request_id, kind)` 为键的有界 LRU，重放回调、重试 POST、通道被调用两次
  都只投递一次；不同状态（申请/批准）不会互相压制。进程重启可能重通知一次——这是
  明确记录的取舍，漏通知比重复更糟。
- 三条通道互不阻塞：单个通道抛异常或超时只记异常类型，账本已经提交，通知失败绝不
  把成功审批变成 500 然后被重试成二次决策。

`tests/test_approval_notifications.py`（13 项）覆盖三通道、签名可验证、密钥零泄漏、
失败隔离、幂等、游标增量、feed 有界与端点权限。

### 公开网页浏览与消费提案：AI 能自己找，但不能自己买

原来错在哪：`qq-autonomy-design.md` 想让 bot 自主上网挑东西，但仓库里**没有任何
浏览能力**——`Capability` 全表没有 BROWSER，全仓 `playwright|selenium|爬虫` 零命中；
`SafeHttpClient` 有完备的 SSRF / 白名单 / 禁重定向 / 拒 Cookie 防护，却只服务
`ctx.http`，且没有可配置的目的地白名单。于是「自主上网抉择」只能停在纸面，而直接给
插件一个能访问任意 URL 的 HTTP 能力等于把 SSRF 原语交出去。

现在（宿主先有受审能力面，与 `bilibili` / `media_observe` 同模式）：

- 新能力 `browse`，与 `http` **分开审批**；敏感能力，面板审批页有中英提示。
  `SafeHttpClient` 增加 `capability` 参数，浏览请求消耗 `browse` 而不是 `http`，
  其余 SSRF / DNS pinning / 禁重定向 / 头白名单全部复用同一套实现。
- `browse_allow_hosts` **默认空 = 拒绝一切**（fail closed），运维必须点名商店域名；
  遵守 robots.txt（stdlib `RobotFileParser`，带 TTL 缓存；5xx / 网络错误一律拒绝，
  404 视为无限制）；只用可识别的 `User-Agent`，无 Cookie / Authorization，只 GET，
  不跟重定向，不提交表单，不执行 JS；响应体积、正文长度、图片数都有上限。
- `browse.read` 返回**文本白名单快照**（标题 / 描述 / 正文 / ¥ 价格 / 图片引用），
  `browse.propose` 先做限额预检再写账本：没有价格、超单笔上限、超本期剩余额度，
  都直接返回原因，**不创建申请、不预留额度、不发通知**。金额来自页面上的确定性
  提取（`product:price:amount` 或 ¥ 数字），不是模型自由生成的数字——模型编造的
  金额不能成为授权输入。通过后创建 pending 申请并发布 `REQUESTED` 事件，人仍要在
  面板/QQ 里批准，实际购买由人在官方渠道完成。
- 进程内 `PluginContext` 与隔离 `_RemoteCtx` 都走同一个 `SurfaceRouter`，检查点单一。

**明确未做**：无头浏览器 / 模拟手机的 JS 渲染（当前 renderer 是静态 HTTP，页面若靠 JS
才有内容会返回空正文并标记 `static_only`，不假装看到了）；未做真机网页实测；
未做代付链接、电商登录态与支付 API。`tests/test_browse_proposal.py`（21 项）覆盖
白名单、robots 四种情形、上限、能力门控、wire scope 键、审计口径与限额预检。

### 额度审批从「只能敲命令」变成「面板能点、事件能订阅」

原来错在哪：`Permission.APPROVE_PAYMENT`、状态机、原子预留、禁止自批、日/周/月上限都
已经写好，但**没有任何办法从面板决策**：`GET /api/budget` 是只读的，`/budget approve`
只能在 QQ 群里敲；`enable_budget` 默认关闭；单 owner 部署因为「不能自批」根本走不完流程；
申请提交后除了命令回复里的被动提醒，没有任何通知。也就是说：账本是对的，但审批这件事
在实际部署里几乎不会发生。

现在：

- `POST /api/budget/{id}/approve` / `/deny`：要求 `APPROVE_PAYMENT` + 真实凭据
  （回环只读不能 POST 两下就批准），`session_key` 只是定位参数，账本自己复核归属。
  第 10 页增加批准/驳回按钮，不可逆动作先过确认框；策略表显示「第二审批人要求」状态。
- `budget/events.py`：`APPROVAL_BUS` 是唯一订阅点。QQ 命令的申请/批准/驳回/撤回与面板
  的两个端点发布**同一份** `ApprovalEvent`；下一阶段的 QQ / Webhook / 手机三条通道各自
  订阅。通道挂掉、超时、抛异常都只记异常类型——账本已经提交，通知失败绝不能把一个
  成功的审批变成 500 然后被重试成二次决策。事件是显式字段白名单，不携带任何凭据。
- **默认开启**：面板能操作之后，账本不再是「没人能用的管控」，而 ¥500/期、¥100/笔本来
  就是显式整数上限。`SOAPBOT_ENABLE_BUDGET=false` 仍可完全移除命令族；`.env.example`
  与 `docs/configuration.md` 同步。
- **单 owner 没有被悄悄降级**：新增 `budget_require_distinct_approver`（默认 `true`）。
  运维可以显式关掉并接受「审批退化成确认框」，但面板会显示这个状态，每次决策的事件与
  审计都带 `degraded` 标记。没有做「检测到只有一个 owner 就自动放宽」这种自作主张。
- 支付边界未动：表里依然没有 `paid_at` / `payment_token` / `executed`，批准回复依然是
  「本机器人不执行任何支付，请按既有渠道人工完成」。

`tests/test_budget_events.py`（9 项）与 `tests/test_budget_approval_api.py`（10 项）覆盖
权限、凭据、作用域、重放、自批拒绝、降级标记、通道失败不破坏决策，以及命令路径与面板
路径发布同一种事件。

### 消息钩子暴露图片段：做成按需能力面，而不是广播

原来错在哪：`docs/qq-autonomy-design.md` §3 和 §5 都写了「从聊天里顺手收藏」需要宿主
暴露消息里的图片段，宿主内部其实**早就有完整段结构**（OneBot 数组段、QQ 官方附件都产出
`MessageSegment.image(url=...)`），但插件侧从没见到过——`PluginMessageHookStage` 把消息
压成 `text[:500]`，`message_received` payload 只有文本与 session_key。同时，隔离模式
（默认形态）的 worker façade 根本不转发命名事件：`message_hook` 是空实现，loader 只注册
proxied command/tool。也就是说，就算给事件 payload 加一个 `images` 字段，默认形态的插件
依然一个都收不到——「未接线的能力等于不存在」。

现在的形态（与 `bilibili` / `send_media` 同模式：宿主持有受审能力面，插件按需申请）：

- 新能力 `media_observe`，与 `message` **分开审批**：能读「说了什么」不等于能拿走附件。
  列入 `SENSITIVE_CAPABILITIES`，面板审批页新增一条中英提示。
- 新 surface `media.observe`：插件调 `ctx.observe_images()`，不带任何参数。会话键来自宿主
  绑定的 caller（进程内是 contextvar，隔离模式是父进程发出的 invoke 帧），插件写不出
  「读 B 群那张图」这行代码；`arg_violation` 也在 wire 上拒绝 scope-bearing 键。
- `MediaInbox`：纯内存、按会话分桶、TTL 120 秒、**取一次即消费**、单条消息最多 16 个引用。
  只交出 http(s) 引用；本地路径是远端适配器的攻击者输入，内联 base64 是图像内容而不是
  引用，两者都不越过边界。文本消息不清空槽位，因为「先发图、再发 `/meme-save`」是两条
  消息——由 TTL 而不是下一条文本结束窗口。
- 隐私：URL 不进日志、不进审计（只记 `count=N`）、不进 trace、不进 messages 表；
  `_Slot` 用 `repr=False` 防止异常字符串把它带出去。插件被要求立刻存进自己的加密
  storage，且不要传给 `ctx.log`——这是插件侧的责任，宿主不假装能替它兜住。
- 两种形态各有一条真实路径，检查点等价但不在同一处：进程内 `PluginContext.observe_images()`
  用本插件的 `CapabilityGuard` + contextvar 里的 caller；隔离 worker 的
  `_RemoteCtx.observe_images()` 走 `SurfaceRouter._media_observe`，由父进程的 guard 和
  invoke 帧里的 caller 判定。两条都只交出本会话的一次性引用，审计口径一致（只记数量）。

`tests/test_plugin_media_observe.py`（16 项）里最后一条是接线测试：真的从
`IncomingMessage.segments` 跑一遍 `PluginMessageHookStage`，再取到那个 URL。

顺带修正一处文档漂移：本轮之前 `verification-matrix.md` / `architecture.md` /
`delivery-readiness-v2.md` / `progress.json` 都写着 `2145 passed, 12 skipped`，
但本机全量实测基线其实是 **2169** ——前几轮的用例数没同步进这几处。以实测为准，
加上本轮 16 项后是 **2185 passed / 12 skipped**，四处一并改正。

### 插件能发图片了（`send_media` 能力面）+ 修复隔离模式 send 永远被拒的潜在缺陷

原来错在哪（两件，第二件更严重）：

1. 插件只能说文字——表情包/照片即使存下来也发不出去，`ctx.send` 只走
   `scrub_plugin_output` 的文本路径。
2. **隔离模式（默认形态）下插件的 send 从来没有通过过**：子进程 shim 必须携带
   `session_key`（发送目标本身就是请求），而父侧一刀切的 `_FORBIDDEN_ARG_KEYS`
   检查把 `session_key` 拒在 ledger 看到帧之前。两行探针在 master 上复现
   （`forbidden keys hit: {'session_key'}`）；进程内模式不受影响，所以既有测试全绿，
   缺陷一直没暴露。所有依赖 send 的插件（self-nudge 等）在隔离部署上都是哑的。

现在：

- **`arg_violation(surface, args)`**：forbidden-key 检查按 surface 豁免——
  `send.message` / `send_media.request` 合法携带 `session_key`（真边界是宿主的
  observed-session ledger），其余 surface 一律照拒；`scope` 等键在 send 上也照拒。
- **`Capability.SEND_MEDIA`**（敏感 + 限频 30/分）：`ctx.send_media(session_key,
  image_b64, caption)`，与 send 同一套 ledger；解码 + 4 MiB 上限在**两处边界都
  强制**（进程内 context 与隔离模式的 `SurfaceRouter._send_media`——隔离是默认
  形态，只有一个路径有的上限等于没有）；载荷校验先于基础设施检查，报错不泄露
  宿主是否装了媒体发送。审计只记 base64 字符数，图片字节不进任何日志。
- **runtime 新增 `_send_media_via_adapter`**：与 `_send_via_adapter` 同一套会话键
  解析与 `OutgoingMessage` 构造（IMAGE 段 + 可选 caption），适配器按各自能力
  上传或降级。
- 测试 7 项：参数规则（send 豁免/memory 照拒/scope 在 send 上也拒）、路由表接线、
  ledger 拒绝、无能力拒绝、超限拒绝、runtime 段构造。
- 设计文档 `docs/qq-autonomy-design.md`：主动对话（插件，本批随插件仓库发布）、
  QQ 空间读写（**官方 API 无此接口，只能走个人号协议端——默认关、读写分开审批、
  风险自负**）、表情包相册、人格卡 `autonomy`/`warmth` 字段与温度模型。

### B 站 L3 落地：`bilibili` 插件能力（登录态由宿主持有）与示例插件

原来错在哪：能力矩阵写着「L3 登录态未实现」。而沙箱明确拒绝插件发送 `Cookie` 头
（`SafeHttpClient._sanitize_headers`）——任何插件能*持有*的凭据，都是它能*泄露*的凭据。
所以 L3 的正确形态不是「让插件带 Cookie」，而是新增一个受审的宿主能力面。

现在：

- **`Capability.BILIBILI`**（`manifest.py`）：敏感 + 限频（30 次/分钟滑窗）。插件申请它
  之后能做的只有一件事：向**宿主钉死的** `api.bilibili.com` 发 GET（路径由插件选，
  scheme/host 由宿主管——路径必须形如 `/x/...`，带 scheme 或 `//` 直接拒绝）。
- **`BilibiliClient`**（`sandbox.py`）：Cookie 由 `SOAPBOT_BILI_COOKIE`（`SecretStr`，
  默认空）在请求时注入；无 Cookie 抛专门的 `BilibiliUnavailableError`（区别于能力被拒），
  插件作者能分清「没批准」和「没配置」。无重定向、2 MiB 响应上限、15 秒超时、每次请求
  重跑 SSRF 校验；非 200 只报状态码不回显响应体（响应体可能回显凭据）。审计 detail 只含
  路径，Cookie 值不进日志、审计、异常文本中的任何一处。
- **双模可用**：进程内走 `ctx.bilibili`；隔离模式经 `bilibili.request` surface
  （`ALLOWED_SURFACES` + `_SURFACE_TABLE` + 子进程 shim 同步接线），宿主侧
  `SurfaceRouter._bilibili` **重新校验能力**——子进程没有 guard，路由器就是边界。
- **示例插件 `examples/plugins/bili/`**：`/bili-history`（登录态看历史）、
  `/bili-look`（公开元数据摘要）、`/bili-forget`（清空加密 storage 里的去重列表）。
  manifest 按社区仓库要求写明「读了什么、发到哪里、留不留副本」；只声明
  `command`/`bilibili`/`storage` 三项。
- 测试 8 项：未授权拒绝、Cookie 只上钉死主机的线且不进审计、未配置的专属报错、
  路径逃逸全部拒绝、非 200 不回显响应体、子进程 shim 只发 path/params 且不含
  Cookie 字样、路由表接线。插件 IPC（66 项）与安全边界（89/89）门禁保持全绿。
### 可测试安装包落地：Android APK 与 Windows 桌面安装包

原来错在哪：手机端交付的只有 Dart 源码——连 `android/` 平台目录都没有，「装到手机上
试一试」这件事不存在；桌面端有构建链但产物从未在本轮代码上重打。测试版落地需要的是
能直接安装的二进制。

现在：

- **`mobile/android/` 平台骨架进仓库**（`flutter create` 生成，applicationId 定制为
  `dev.soapbot.archive`，应用名「Soapbot 存档」；`local.properties` 由生成的
  `.gitignore` 覆盖不进库）。`flutter build apk --debug` 实测通过（Gradle 536s，
  JDK 17 + Android SDK 36），产物 `app-debug.apk` 直接 `adb install` 或传机安装。
  release 签名仍不做，见 mobile/README「不做什么」。
- **桌面端 `soapbot_0.1.0_x64-setup.exe`（47.5 MiB）在本轮代码上重打**：PyInstaller
  sidecar 重建（包含多端对话端点）→ Tauri NSIS 出包。未签名，SmartScreen 会提示一次，
  已有[桌面端签名](docs/desktop-signing.md)解释。
- **CI 新增 `mobile` job**（非必需检查）：`flutter analyze` + `flutter test`，把手机端
  的 Dart 层质量纳入每次推送；APK 构建仍按需在本地跑，理由写在 job 注释里。
### AI PR 审查升级：确定性影响面分析进评论与提示词

原来错在哪：审查评论只给「verdict + 关注点」，维护者要自己从几百行 diff 里看出
「这次改的是审批授权点」；模型哪次调用失败了，PR 上就只剩一条没有影响面信息的降级意见。

现在：

- **影响面由文件名统计，不经过模型**（`scripts/ai_review.py` 的 `analyse_impact`）：
  23 个子系统前缀归类 + 13 处安全关键面（鉴权、插件审批点、CI、部署配置等）逐文件点名。
  它随「Ask the model」步骤的输入一起生成，**模型调用失败时评论里照样有这一节**——
  这是把「影响面」从模型判断里拆出来的全部原因。
- **PR 评论新增两节**：影响面（含 ⚠ 安全关键面命中）与提交标题列表；末尾措辞从
  「只作参考」改为「只作辅助审批的参考意见，不构成批准」，写明这个 bot 的定位。
- **模型提示词拿到影响面与提交标题**，并附一句「由文件名统计得出，供你交叉核对」——
  声称改文档实际改鉴权的 PR，提示词里现在有直接弹药。
- **workflow** 新增两个纯文本读取（`gh pr diff --name-only`、`gh pr view --json commits`），
  不引入任何安装步骤，`tests/test_ai_review_workflow.py` 的既有门禁（无 pip/npm、
  checkout 钉 base、Enforce 顺序）全部保持通过。
- 测试：`tests/test_ai_review_impact.py` 8 项（前缀归类、未知路径计数、安全命中点名、
  缺 Key 时评论仍带影响面、提示词/评论渲染）。

### 手机端首次真机链路验证与模型接入文档补全

- **mobile/ 过了本机 Flutter 验证**：Flutter 3.50.0 下 `flutter analyze` 0 错误（剩 7 条
  `material.dart` 弃用提示：新 SDK 把 Material 挪进 `package:material_ui`，但 pubspec
  下限仍是 3.22，换 import 之前旧 SDK 装不上，保留并记录）、`flutter test` 12 项全过
  （`mobile/test/client_test.dart` 模型解析与会话标签、`mobile/test/screens_test.dart`
  翻页参数映射、对话发送不携带 session_key、两屏的备注/对话模式切换）。`flutter build apk`
  仍需 Android SDK，是遗留的未验证项。`mobile/README.md` 的「从未构建验证」状态与
  「不实现发送」的只读表述一并改写。
- **docs/model-providers.md 扩充**：新增「原生协议」一节（四种 kind 的端点拼接与鉴权头
  来自 providers 实现）与九家厂商接入表（MiniMax 国内外双域名、腾讯混元、火山方舟/豆包、
  百度千帆、硅基流动、OpenRouter、Groq、Mistral、Moonshot/DashScope 国际版），每个端点
  逐一核实于 2026-11 并附官方来源链接，本地推理服务列出默认端口。

### 多端对话：网页/手机端可以和机器人真正说话了

原来错在哪：存档端点做完后，「多端」只有读的能力——网页和手机上的输入框写的是备注，
永远发不出一条能让机器人回答的消息。原本在 QQ 里完成的「和机器人对话」这件事，在
主力使用的网页端/手机端上不存在；而会话列表还有两个伴随缺陷：首屏加载的是**最早的**
100 条（老会话的中间历史永远看不到），列表拉一次就不再更新（新会话不出现、计数不涨）。

现在：

- **`POST /api/chat/messages`**：构造进程内消息交给 `runtime.dispatch`，与 QQ 消息过
  同一条管线（Guard → 注入检测 → 白名单 → 限频 → 人格 → 模型 → 回复落库）。端点不持有
  适配器引用，回复由 `PersistReplyStage` 在 `send_ok` 后落库，SSE 自动送达客户端。
  session_key 由服务端推导为 `web:private:account-<id>`，请求体里没有身份字段；
  `account-` 前缀保证永不与 owner/admin 名单里的纯数字 QQ 号撞车
  （`normalize_id` 对字母前缀保形）。
- **逐个授权**：账号必须有自己的 membership 行（owner 豁免），无授权与读路径一样 404。
  `WhitelistStage` 的 web 分支锚定在进程内适配器名上，QQ 私聊默认拒绝原样保留，
  `tests/test_chat_talk.py` 有 QQ 侧仍然拒绝的对抗用例。
- **开关 `SOAPBOT_CHAT_TALK_ENABLED`**（默认 false，改后需重启——web 适配器启动时注册），
  关闭时发送端点 404；`/api/chat/surfaces` 新增 `talk` 键。
- **新适配器 `adapters/web.py`**：capabilities 只有 TEXT/REPLY（语音自动降级为文本），
  `send()` 不写库（`PersistReplyStage` 会写，写两次等于每条回复存两行）。
- **历史翻页**：`GET /api/chat/messages` 新增 `latest`（最新一页）与 `before_id`（向前
  翻）两种模式，响应带服务端探测的 `has_older`；三种模式互斥，同时给返回 400，
  `after_id` 原语义不动。网页端与手机端首屏改为最新一页，消息区顶部有「加载更早」，
  空白消息在端点被 400 拒绝（POST 直进 dispatch，绕过了 `_on_event` 的 blank 检查，
  这条是补上的）。
- **会话列表自动刷新**：网页端 30 秒轮询（保留选中态），手机端 30 秒定时器 + 从聊天页
  返回时刷新。
- **第 15 页「账号与邀请」**：账号列表、停用/启用、签邀请码（明文一次性显示 + 复制）、
  授权会话——「与机器人对话」按钮一键预填 `web:private:account-<id>`。此前这些操作
  只有 API，文档自己承认「面板上还没有这一层按钮」。页面编号按「只追加、永不重排」
  规则落到 15（14 已被存档登录页占用），面板页数口径 13 → 15。
- **手机端**：`sendMessage`/`talkEnabled`/翻页参数进 `client.dart`，聊天屏对自己的
  web 会话显示发送框（其余会话仍是备注按钮），列表屏 30 秒刷新。**仍未在真机构建验证**
  ——本机没有 Flutter SDK，这是本轮已知未验证项。
- **测试**：`tests/test_chat_talk.py` 10 项（flag 404、无适配器 503、无授权 404、
  owner/成员对话、halted 429、内容边界、白名单对抗）、`tests/test_chat_api.py` 6 项
  翻页用例、webui `ChatView.spec.ts` 5 项 + `AccountsView.spec.ts` 4 项。

### 接入层只有一个身份：拿到令牌的人能看到一切

原来错在哪：前 41 轮把机器人本体做完了，接入层却始终是「一条 `init_token` 就是 operator」。
`TokenService.issue("operator")` 固定签发同一个角色，`messages` 表有会话列和两个索引，却
**没有任何按会话授权的查询，也没有 `/api/chat/*` 端点**。于是「网页优先、手机只读」这件事
没有落脚点：想给第二个人只看某个群，唯一的办法是把面板令牌给他，而他随即能看到全部。

现在：

- **三张表**：`accounts` / `account_invites` / `chat_memberships`。密码用标准库
  `hashlib.scrypt(n=2**14, r=8, p=1)`，salt 与 hash 分列，比较走 `hmac.compare_digest`；
  邀请码只存 SHA-256，明文仅在创建响应里出现一次，一次性、默认 72 小时过期（`hours` 可调，上限 30 天）。三张表声明为
  ORM 模型随 `create_all` 落库，所以是纯增量加表，`SCHEMA_VERSION` 仍是 5。
- **首个所有者必须带 bootstrap token**：`POST /api/accounts/owner`，账号表非空后固定 409。
  「账号表为空」的检查放在写事务**内部**——原先放在外面，两个并发 bootstrap 会都读到 0。
- **会话隔离在 SQL 里**，不是取完 200 条再在 Python 里筛：后者会让只被授权一个冷清群号的
  成员看到空列表，而页面上写的是「还没有被授权的会话」——一个权限问题被伪装成了没数据。
  越权访问未授权会话返回 404 而不是 403，因为 403 会确认「这个会话存在」。
- **消息按 `after_id` 游标增量拉**，不用 offset：归档只在尾部增长，offset 在并发写入时会
  重复或漏行。SSE 是 1.5 秒轮询同一游标的 async generator。
- **输入只写备注**：落库 `role=note`、`adapter=web`、`delivered=false`，整条路径不 import
  适配器——「不发送」由调用图保证，不由注释和提示语保证。
- **端开关**：`SOAPBOT_CHAT_{WEB,APP,DESKTOP}_ENABLED`，默认只有 web 开；全关时
  `/api/chat/*` 返回 404 而不是 403。
- 网页端第 13 页（登录、会话、消息流、备注，移动优先 / 桌面三栏），`mobile/` 只有 Flutter
  源码骨架与构建说明，**未在真机构建**。

同一轮里被打回的三处，都是「测试先绿、真机上无效」的形状：

1. 三个端开关最初用 `os.getenv` 读，而 `.env` 是 pydantic-settings 消费的、**从不写进
   `os.environ`**——运维改 `.env` 会静默无效，测试因为 `monkeypatch.setenv` 反而通过。改为
   读 `Settings`，默认值用例改成构造真实 `Settings(_env_file=None)`。
2. `check_security_boundaries.py` 的 s11 抓住 `detail=str(exc)`：即使当下消息是手写的，这条
   写法会让下一次「把 `repr(exc)` 塞进去」变成零成本。`AccountError` 增加 `.message`，备注的
   `ValueError` 改成固定文案 + 服务端日志。
3. 部署文档写了不存在的 `soapbot serve`（CLI 只有 start/token/doctor/setup/migrate/version），
   `tests/test_cli_documented_commands.py` 直接把这条漂移报了出来。

### 两条「已经写好」的契约，其实都没生效

原来错在哪：两处都是上一轮自己写的，两处都没测到自己写的那句话。

**一、`review()` 承诺不抛异常，实际会抛。** `_extract_json()` 把 `json.loads` 的结果原样返回，
于是 `"[]"`、`"[1, 2]"`、`"\"safe\""`、`"null"`、`"42"` 这些**能解析但不是对象**的响应一路走到
`normalise()`，在 `payload.get(...)` 上抛 `AttributeError`。用改动前的脚本喂这六种载荷，六次全部
`RAISED AttributeError`；照常调 `main()` 则是 `comment.md` 与 `GITHUB_OUTPUT` 一个都没写出来。
后果不只是「少一条评论」：`ai-review.yml` 的步骤顺序是 `Ask the model` → `Comment` → `Label` →
`Enforce`，第一步崩掉后面全跳过，PR 上只剩一个没有解释的红叉；而 `review` 是必需检查，这个红叉
直接卡住合并。`Enforce` 被刻意放到最后就是为了避免这种情形，结果被一个模型很容易产出的返回形状
绕过去了。`README.md` 当时写着「返回非法 JSON 一律降级」——`[]` 是合法 JSON，这句话不成立。

**二、文档门禁查的是「这个词在全文出现过」。** 从 `CONTRIBUTING.md` 的真实名单里逐个删掉名字：
在上一轮合并的那一版（旧门禁 + 旧文档）上，`frontend`、`desktop`、`review` 三项删掉之后仍然报
`NO PROBLEM`，只有两个 `backend` 和 `package` 被抓到——`package` 被抓到纯粹因为它当时全文只出现
一次。而本轮把 225 行改对、让那句也提到 `package` 之后，同一个旧门禁对 `package` 也失去了反应：
四个删除项全部通过。也就是说上一轮「门禁能挡住漂移」只对「整行删掉」成立，对「清单里少一项」不
成立——而后者才是真实事故的形状；更糟的是它的命中依赖「这个词碰巧只出现一次」这种与意图无关的
巧合，改好一句别处的文案就能把最后一个偶然的拦截点也拆掉。同一文件 225 行还躺着第三份更旧的
名单：「`backend` 两个平台 + `frontend` + `types` + `desktop` 全绿」，既把咨询性的 `types` 当成
合并条件，又漏掉 `package` 与 `review`；它不含数量词，旧规则根本看不到它（返回空列表）。

现在：

- `_extract_json()` 解析成功后校验必须是对象，失败抛 `ReviewError`，消息区分「不是 JSON」与
  「是 JSON 但不是对象」——两者修法不同，前者是加 token 预算，后者是让 prompt 说清返回对象。
  `normalise()` 同样加了守卫，供直接调用方使用。任意形状的响应现在都是 `needs_review`，
  `comment.md` 与 `GITHUB_OUTPUT` 照常写出。
- `concerns` 不再是「可迭代就当列表」：`for item in "no concerns found"` 会迭代字符，产出 17 条
  单字符关注点，渲染成一串噪音。抽出的 `_normalise_concerns()` 把字符串当成一条保留（那是人写的
  抱怨，只是不合 schema），dict 当一条，上限仍是 20。
- `main()` 在 `review()` 外面留了最后一道网：意外异常也降级成 `needs_review`，并把异常类型写进
  评论。理由和上面一样——这个步骤红掉等于 PR 上只有一个不说话的红叉；写下 `KeyError` 至少让日志
  指得回真正的 bug。
- 门禁改成三条段落级规则：①必须有某一段同时写下数量和完整名单，失败时点名缺哪一项；②每处写下的
  数量都必须是 6；③含「全绿」的句子若点名了 job，就必须正好是那五个 job 名，多一个 `types` 也报。
  `CONTRIBUTING.md` 225 行据此改写：点名六个必需检查，`types` 单独一句「红了也要修，但咨询性、
  不拦合并」。
- 用例：`tests/test_ai_review.py` 19 → 24 项，`tests/test_required_checks_doc.py` 6 → 9 项。
  两处都补的是「改坏必须红」的用例——`git show HEAD:` 喂同样输入可复现旧行为（6 种载荷全抛、
  6 个删除项漏 4 项、225 行原句返回 `[]`），这是新用例有效的证据，而不再是「跑过了」。

实现被两件事打回，值得记下来：门禁的句子切分原本把换行也当边界，而 225 行恰好在 `desktop` 后
换行，含「全绿」的半句只剩三个名字，误报「漏了 `package`、`review`」；改成先把续行拼回逻辑行
再按句号切。token 原本直接与 job 短名比较，写完整 context 的文档（`` `backend (ubuntu-latest, 3.12)` ``）
匹配不上；改成取 `(` 之前的部分归一。两处都是「规则写对了但切分错了」，靠真实文档才暴露。

### 必需检查的数量只剩一种说法

原来错在哪：`review` 在 2026-11-10 成为第六个必需检查，同一个事实随即在仓库里分裂成三种
写法——`CONTRIBUTING.md` 开头写「6 个必需状态检查」，同一文件里 `--admin` 那段又写「5 个
检查全绿」；`.github/copilot-instructions.md` 告诉 AI 助手「等 5 个必需检查」；`CHANGELOG`
把它描述成「五道必需检查」。第三处是历史条目，写的是当时的事实；前两处描述的是今天，却是
错的，而它们恰好是人和 AI 助手判断「能不能合」的依据。

现有门禁一条都看不见：`scripts/check_test_gaps.py` 只扫 `README.md` 与 `docs/**` 里的
`N passed`，`tests/test_doc_test_counts.py` 扫同一批文件里的按文件计数；`CHANGELOG.md` 与
`.github/*.md` 从来不在扫描范围内——这是既有盲区，不是这一轮新引入的。

现在：三处改成六个并把 `review` 点名（AI 助手的规则里多一句「它变红同样合不了」），
`CHANGELOG` 的历史段改为不写具体数字、只写「名单读自 `branches/master/protection`，`review`
在后续一轮加入」。新增 `tests/test_required_checks_doc.py`（6 项，下一轮补到 9 项——那一轮发现
这 6 项只查「词是否出现在全文」，见本节上方）：`REQUIRED_CHECKS` 六项
是 `gh api` 只读回读的快照，`required_check_doc_problems()` 检查两份当前态文档是否逐项点到、
数量是否写成 6；反向用例用构造文本证明删掉 `review`、写回「5 个」、或干脆一行都不写数量都会
失败。`CHANGELOG.md` 有意排除在外——把「当时只有五道」改写成不含数字的措辞以迎合门禁，方向
是反的，和上一轮给轮次记录加豁免是同一个理由；那条用例同时断言规则确实会拒绝这种历史写法，
否则「被排除」与「本来就通不过」无法区分。

顺带把 `CONTRIBUTING.md` 里「`PUT` 会先读一次，读不到就 404」降级为「实测返回 404，原因
未查明」：前半句是推测，不是证据。可复验的部分（`PATCH` 可用、整体替换、写完回读）保留。

### AI 审查不再「每次都在、每次都说不出话」

原来错在哪：`review` job 一直是绿的，评论却固定是同一段降级文案。PR #24 与 #25 的评论
逐字相同：`finish_reason=length, reasoning_tokens=3000, completion_tokens=3000`。
`deepseek-flash` 是 reasoning 模型，`completion_tokens` 包含隐藏推理，脚本里硬编码的
`max_tokens: 3000` 全被推理吃光，`content` 为空；`review()` 按 fail-closed 降级成
`needs_review`。于是「job 通过」和「审查发生」变成了两件事，而 PR 页面只看得出前者。

现在：单次预算提到 8000；只在「`finish_reason=length` 且内容为空」时用 16000 重试一次。
这是唯一值得重试的失败——HTTP 401/403/429、超时、响应体不是 JSON、JSON 字段非法，重试
只会重复同一个错误并多花一分钟。两次都空时评论写明「已用 8000 与 16000 两次预算，均被
推理耗尽」，附 `reasoning_tokens`，下次是改模型还是继续加预算有数据可依。判断不了一律
仍是 `needs_review`，重试不会让结论变成 `safe`。

### `AI_REVIEW_MODE` 从死变量变成真开关

原来错在哪：仓库变量 `AI_REVIEW_MODE=observe` 存在，但 `ai-review.yml` 从未引用它。
一个没人读的开关比没有开关更糟——它让人以为改了就生效。

现在：`observe`（默认）只评论、只打标签，job 恒通过；`block` 在 verdict 非 `safe` 或
评论是降级结论时让 job 失败。判定步骤 `Enforce review mode` 是**最后一个** step：放在
评论之前的话，block 模式下 job 一失败就没有评论，PR 上只剩一个没有原因的红叉。

### 工作流与 PR 模板变成可校验项

原来错在哪：2026-11-09 有一次 `startup_failure`（0 秒、无日志），`make check` 完全看不
见；模板改了也可能不生效，因为 `CONTRIBUTING.md` 教的是 `gh pr create --fill`，而
`--fill` 用 commit message 填 body、直接覆盖模板。

现在：`tests/test_ai_review_workflow.py`（16 项）。前 7 项解析 YAML，钉住 checkout 必须是
`pull_request.base.sha`、持有密钥的 job 里不得出现 `pip install`/`npm install`/`npm ci`、
`AI_REVIEW_MODE` 被读取且 observe 是默认、`Enforce` 排在 Comment/Label 之后且为最后一步、
未知模式值（`MODE=Block` 这类拼写）也 fail-closed 而不是静默落进 observe。后 9 项不是
「再读一遍 YAML」——读 YAML 只能证明文本里有 `block` 这个词，证明不了退出码对。它们用
真实 bash 执行 `Enforce` 的 `run:` 块本身，参数化断言 8 种 mode/verdict/degraded 组合的
退出码（observe 恒 0；block 下 needs_review/malicious/degraded 为 1；`Block` 与空串这类
拼写错误也为 1），外加一条断言失败时必然先打印 `mode=/verdict=/degraded=` 与 `::error::`。
`tests/test_pr_template.py`（12 项）钉住模板九个小节（改了什么/为什么/影响面/验证/数字
基线/AI 审查/安全影响/回滚/检查），逐节删除都会失败，并禁止 `--fill` 回归。

一个曾经成立、现在已被现实推翻的限制：这一轮的 PR 自己的 `ai-review` 跑的是 master 上的
旧脚本（工作流按设计 checkout `base.sha`，这正是安全模型要的），所以当时把端到端证据记为
**未验证**。合并后的第一个 PR（#27）推翻了这个结论：它的评论第一次给出真实结论
（`未发现问题`、risk `low`），8000 那一档就够，没有用到 16000 重试。`checkout base.sha`
这条约束本身仍然成立——改脚本的 PR 仍然跑旧脚本，只有合并后的下一个 PR 才是验收对象。

### 数字门禁不再把轮次记录钉到今天

原来错在哪：`check_test_gaps.py` 的 `stale_totals()` 逐行扫 `N passed`，而
`verification-matrix.md`（被列为 `LIVE_DOCUMENTS`，因为它的头部数字确实是当前态）里同时
记着每轮的增量，例如「全量 1884 → 1892 passed / 12 skipped」。看板一前进到 1902，这条
上一轮的记录就变红；上一轮只能把句子改写成不含 `passed` 的措辞来绕过门禁——为了让
检查通过而去改历史记录，方向是反的。

现在：`ROUND_CHANGE` 只豁免「整数 → 整数 + `passed` / `项通过`」这一种明确的轮次变化
写法。裸的当前态声明（`1902 passed, 12 skipped`）没有箭头、基准数据
（`39.7ms → 19.6ms`）两边带单位，都继续被检查；`round_report_lines()` 把每条被豁免的
行以 `文件:行号` 打印出来，避免规则静默失配。`stale_totals(root)` 支持注入目录，错误
路径也不再用 `Path.relative_to`（在 `tmp_path` 下会抛异常而不是报问题）。上一轮被迫改掉
的 ph35 轮次行已恢复成自然写法，成为真实覆盖点。

新增 `tests/test_gate_round_reports.py`（6 项）：历史行豁免生效、当前态总数与跳过数失真
仍报、裸旧数字与基准箭头不被豁免、真实文档里至少匹配到一条轮次记录。另在真实文件上做
了端到端改错复验：把 `architecture.md` 的 `1902 项通过` 临时改成 `1901`，`--strict`
返回 1 并精确指出 `docs/architecture.md:234`，随后字节级还原、diff 为空。

### 记忆与 RAG 向量检索批量化

原来错在哪：两个召回通道（`MemoryStore._vector_search` 与 `KnowledgeBase.search`）都把
所有带向量的行用 `select(MemoryRow)` / `select(KnowledgeRow)` 取成完整 ORM 对象——包括
永远不会被读到的 `content` / `keywords` 文本——再在 Python 循环里逐行做
`np.frombuffer` + `np.linalg.norm` + `np.dot`。3000 行就是 3000 次 Python→C 往返，每次
recall 都要付一遍。更麻烦的是两处防护不一致：`MemoryStore` 查 NaN/inf，
`KnowledgeBase` 完全没查，一个坏向量就能让 RRF 排名变成任意顺序；而 `MemoryStore` 把
「余弦 ≤ 0 的正常不相关行」也算进 `dropped` 打 warning，随机语料一次 recall 能刷上千
行日志，真正的坏向量反而被淹没。

现在：`memory/vectors.py` 把打分收敛成一次矩阵乘，两个调用点改成两阶段查询——先只取
`(id, blob, dim)`，算出 top-N 后再按 id 回查展示列；NaN/inf/零范数/维度/blob 长度校验
与稳定排序集中在一处，`KnowledgeBase` 因此自动获得此前缺失的防护。`dropped` 只计坏行，
不相关的正常行单独计 `non_positive`，不再触发告警。`db.py` 里「brute-force 余弦胜过
向量库」的设计决策没有变：仍是全量扫描、同样的余弦、同样的 RRF 排名。

实测（临时基准，3000 行 / 128 维 / limit=24 / 5 轮，同库同数据与旧写法对比）：
median 39.7ms → 19.6ms（约 2x），top-24 结果逐项一致，日志噪音归零。新增
`tests/test_vector_ranking.py`（10 项）：以旧循环为 oracle 逐项比对分数与顺序、并列保持
扫描顺序、坏行与不相关行分开计数、非有限 query、limit 边界、两处接线静态断言，以及
两阶段查询确实回取了完整字段。

一个未归因、但不隐藏的观察：本机本轮三次全量耗时稳定在 680–702s，明显高于上一轮的
236s。加 `--durations=15` 复核后，最慢 15 项合计约 110s 且均不在检索路径，新增 10 项
单独 0.51s，去掉顶层 numpy 导入后总耗时也没有变化；判断是宿主层面的整体变慢，未声称
由本次改动造成，也没有据此放宽任何断言或超时。

### 类型检查门禁的当前态描述对齐

原来错在哪：`check_mypy_baseline.py` 早已接进 `make check` 和 CI 的 `backend` /
`types` 两个 job，是**阻断**门禁，基线也因本地与 CI 差一个错误而从 79 抬到 80；但
`deployment.md` 仍写着「`types` job 里只报告不阻断、降到 0 再改阻断」，`CONTRIBUTING.md`
写「基线 79、尚未作为阻断项」，`operations.md` 的门禁清单整条漏掉它，
`verification-matrix.md` 的复现命令还是原始 mypy 加旧基线。最矛盾的是 `ci.yml`：同一个
`backend` job 上面是阻断的 `Type check (ratchet)`，下面的注释却写着
「mypy is deliberately *not* a gate here ... 79 errors across 31 files」。

现在：这些当前态描述统一改为「棘轮只比较总数、基线取本地与 CI 中较大的 80、两个 job
都阻断」；Makefile 的 help 区分「查看用的 typecheck」与「进 check 的 mypy-baseline」，
注释不再写死错误数；CI 里那段自相矛盾的注释删掉。带轮次语境的历史记录（本文件旧条目、
`progress.json` 的 ph32 note、门禁脚本的 Why-this-exists 段）按既有边界保持原样。

新增 `tests/test_type_gate_docs.py`：把基线值、`make check` 与 CI 两个 job 的接线、以及
四份当前态文档里的过时短语一起变成可失败门禁，逐条反向复验。

### 首次登录令牌指引：从「给个路径」改成「能照着做」

原来错在哪：文档只写 `data/init_token.txt` 或写死 `C:\soapbot\data\init_token.txt`，
`deployment.md` 甚至写着「打印取令牌的命令」却根本没给命令；两个服务化脚本收尾只留
一句英文 `open it on this machine; it is not printed here`，云服务器用户分不清指的是
哪台机器；`start-panel.bat` 反而把令牌值 `type` 出来，这条差异只用「有意保留」一笔
带过。最要紧的是全库没有写「兑换后文件即删除、重启不会重新发放」，于是重启后找不到
文件被当成故障，反复重启也不会变出新令牌。

现在：`docs/deploy-quickstart.md` 的「第一次登录」以 `GET /api/auth/status` 开头，用
服务自己算出的 `bootstrap_path` 与 `bootstrap_state` 区分 available / redeemed，再给
`Get-Content`、一次性兑换、以及 `token --reset` 加 `schtasks` 重启的完整可复制命令；
README / guide / deployment / operations 都指向它，operations 另加「重启后找不到
`init_token.txt`」排障条目。两个服务化脚本改成明确写出 `ON THIS SERVER` 并给出可直接
粘贴的 `notepad "<完整路径>"`，同时说明已兑换后重启不会重发；脚本保持纯 ASCII，避免
Windows PowerShell 5.1 按 ANSI 解析造成中文乱码。`start-panel.bat` 保留打印值，但在
同一屏解释两条路径为何不同、文件不在时意味着什么。

新增 `tests/test_bootstrap_token_docs.py`：把「指引可操作」变成可失败门禁，逐条删掉
状态自查、读取命令、恢复命令、脚本提示或文档指针都会红。

### 安全边界与错误日志治理

运营者提出 18 项风险。逐条核实后：6 项已经解决或不适用（`shell=True`、pickle /
`yaml.load`、`v-html` 渲染用户内容、CORS 通配带凭证、Jinja 渲染用户内容、上传体积
校验），1 项属实（token 存 `localStorage`），其余部分属实。口径是**全量加固**：
18 项每项都要有一条能验证的防线，已解决项用负向静态断言锁住不许退回去，不重复
写第二套实现。

原来错在哪：

- 认证：浏览器把签名 token 存在 `localStorage`，页面里任何脚本都能读走并长期复用；
  `api/auth.py` 对回环请求无条件给 `owner`，77 个管理路由只有「要不要认证」没有
  「谁可以改」。现在会话是 `HttpOnly` + `SameSite` Cookie，写操作另需 CSRF 双提交与
  同源 `Origin`；回环只读降为 `MEMBER`，写操作要凭据；配置写入要求 `ADMIN`，
  撤销全部仍要求 `OWNER`。Bearer 保留给脚本和 CLI。
- 错误：二十多处 `HTTPException(..., detail=str(exc))` 把配置解析错误、插件异常文本
  甚至路径回显到浏览器。现在统一异常分层与状态码映射，响应只给稳定短句加白名单
  类别标签（如 `traversal`、`YAML`、未设置的环境变量名），完整异常进服务端日志。
- 日志：`logging_setup.py` 手工拼 JSON 字符串，用户内容里的换行能伪造出第二行日志；
  日志环存原文；Provider 响应正文经 `last_error` 被管理 API 返回并写进日志环。
  现在用 `json.dumps` 序列化、出口剥离控制字符、`ContextVar` 贯穿 `trace_id` 等定位
  字段、慢调用按阈值告警；Provider 异常只带 `kind + HTTP status`。
- 输入：正则跑在用户可控文本上，执行前没有统一长度上限；上传只查 zip 结构不查
  文件类型；`doc_id` 有四处入口，两处漏了校验。现在分别补上 `bounded_scan()`、
  zip 魔数与后缀白名单、`_require_doc_id()`。标准库 `re` 没有超时参数，长度上限是
  不加依赖时唯一可验证的替代，文档里如实写明它不是硬超时。
- 异常吞没：三处 `except ...: pass` 有注释说明但没有任何动作，改成显式降级日志。

新增 `scripts/check_security_boundaries.py`（84 条不变量，接进 CI 双矩阵与
`make check`）、`docs/security-boundaries.md`（18 项逐条证据）、
`tests/test_security_boundaries.py`、`tests/test_auth_cookie.py`、
`tests/test_logging_hardening.py`、`tests/test_error_mapping.py`。
`deploy/backup.sh` 把命令字符串拼接改成显式函数与引号路径。

参考了 SnowLuma / NapCatQQ / MaiBot 等 23 个仓库，按 5 类生态抽样。学的是把边界
写在哪、把校验放在哪、把恢复写成显式动作，没有搬任何功能、源码或依赖。逐条
「改什么、为什么、不改什么」在 `docs/reference-ecosystem.md`。

README 按四块重写（定位 / 启动 / 边界 / 门禁），安装细节迁到 `docs/guide.md`，
排障与部署迁到 `docs/operations.md`。删掉宣传语，只写事实、命令和取舍。
`tests/test_readme_claims.py` 的环境变量表仍在 `docs/configuration.md`，断言保持。

### 插件进程与 IPC 边界加固

对运营者提出的十项风险做了**逐项核实**，其中六项在当前代码中已经解决，本轮只修真实缺口，
并把「不得回退」固化成 CI 门禁。核实结论：

| 提出的风险 | 核实结果 |
|---|---|
| IPC 用 pickle | 不符：长度前缀 JSON，全仓无 pickle 原语 |
| 能力授权在插件进程内自查 | 不符：父进程 `_handle_callback` + `surfaces.py` + `sandbox.py` 单一授权点 |
| 崩溃无重启/熔断 | 不符：指数退避、窗口内重启预算、熔断且需显式重置 |
| 子进程继承全部环境变量 | 不符：`sanitize_env()` 白名单，仅转发 `SOAPBOT_PLUGIN_*` 前缀 |
| 插件加载路径未校验 | 基本不符：symlink、`resolve().parents`、zip slip、名称正则、manifest digest 均已有 |
| correlation id + 超时 / stdout drain / 进程数 / 僵尸回收 / 消息大小上限 | **部分属实**，见下 |

真实缺口与修复：

- **请求串台**：父端 `invoke()` 收到 `result` 时完全不校验 `id`（子端其实一直回带了 id），
  `call` 帧也不绑定当前请求。现在每次调用生成随机 `rid`，`result.id` 与 `call.rid`
  都要强校验，不匹配即丢弃并计数；未绑定的回调在查 capability 之前就被拒绝。
  `invoke()` 全程持锁，杜绝两个调用交错读同一条管道。
- **帧预算漂移**：父端入站 4 MiB、子端入站硬编码 8 MiB、出站不限。现在
  `isolation.MAX_FRAME_BYTES` 是唯一常量源，以字面量注入两个 `-I` 子脚本；
  父/子入站与出站、一次性 runner 的请求与回包统一受限，错误带「上限 + 实际字节」。
- **stdout 只在调用期间读**：空闲期插件写满管道会把自己阻塞。现在一个常驻 reader
  独占 stdout，帧进入 `asyncio.Queue(maxsize=4)`；队列 0.5 秒无人消费即判定帧洪水并
  杀进程树。
- **进程数无上限**：新增 `SOAPBOT_MAX_PLUGIN_WORKERS`（默认 16，`1..64`，`0` 非法），
  注册与启动双重 fail-closed；容器的 `pids_limit` 退居最后一道兜底。
- **回收不统一**：新增 `proc.wait()` 退出看护（带进程代际守卫），`stop()` 取消并 await
  三个任务，`loader.unload_all()` 与 `app._shutdown()` 都调用幂等 `stop_all()`。
- **子端纵深校验**：两个子脚本都对 boot/请求里的 `plugin_dir` 做 `realpath`、目录存在、
  `main.py` 普通文件且未逃逸根目录、`attr` 合法标识符的复核。
- **一次性 runner 的静默失效**：`_CHILD_BOOTSTRAP._apply_limits()` 引用只存在于宿主模块的
  `DEFAULT_PLUGIN_MEMORY_BYTES`，`NameError` 被裸 `except: pass` 吞掉，资源限制从未生效。
  现在默认值是字面量，其它异常打印到 stderr。

并发交叉审查后追加修复：帧洪水/协议错误时 reader **同步**杀进程并关闭队列（此前
`await self._abort()` → `proc.wait()` 会与 stdout EOF 形成循环依赖，持锁的 `invoke()` 永久挂死）；
所有 `proc.wait()` 加上界；`stop()` 在 `finally` 中无条件回收三个任务；
`PluginSupervisor` 增加生命周期锁使容量检查与建进程原子化，并新增 `unregister()` 在卸载时
释放容量；同一 worker 重入 `start()` 时杀掉旧进程并重置全部代际状态；
一次性 runner 不再用无上限的 `communicate()`，改为按帧有界读取；
启动期回调立即拒绝而不是让 shutdown 等满超时。这些不变量也写进了 `check_plugin_ipc.py`。

新增运维与门禁：`scripts/check_plugin_ipc.py`（离线静态审计，挂进 CI 与 `make check`）、
`scripts/plugin_worker_guard.py`（**只读**巡检，绝不重启）、
`deploy/plugin-worker-guard.{service,timer}`（每 5 分钟）、
`tests/test_plugin_ipc_hardening.py`。

参考 [surfcore](https://github.com/Mieksido/surfcore)、
[qq-dsh-bridge](https://github.com/NoMindSama/qq-dsh-bridge)、
[dsh-bili-humanism](https://github.com/InariNGT-Ofiicial/dsh-bili-humanism) 的治理机制
已落地；人格分层、四层记忆与 selfNote、闲置边界压缩等业务设计**评估后不移植**，
理由见 [DSH 生态参考评估](docs/reference-dsh-ecosystem.md)。

### 新增

- **Windows 双击启动器**：`start-panel.bat`（本地起面板并自动开浏览器）、`stop-panel.bat`、
  `open-remote-panel.bat`（SSH 隧道看服务器上那个实例）。此前"看界面"只能靠手敲
  `python -m soapbot.cli start` 再自己输网址，README 里也只有一行字——面板一直存在，但没有
  任何可点的入口。
- **真实 MCP 服务端接上了**（`tests/test_mcp_live.py`，opt-in：`SOAPBOT_LIVE_MCP=1`）。
  之前所有 MCP 结论都来自一个照着客户端写的假服务端，它能证明的只有「客户端和自己谈得拢」。
  现在接的是第三方的 `@modelcontextprotocol/server-filesystem`：14 个工具、`tools/call`
  真的读回了文件内容。默认不进 CI——它要联网装 npm 包，一个会因为 npm 打嗝变红的门禁，
  最后会被人标成 flaky，而 flaky 的门禁比窄门禁更糟。
- **MCP 首次配置不再需要重启**。这条是实测查出来的：我按「面板新增 → 热加载」的路径走，
  表格一直显示「状态未知（运行时未启动）」——而运行时明明在跑。原因是
  `core/builder.py` 只在 `mcp.yaml` 已有服务器时才创建 `McpManager`，于是**最该热加载的
  那一次**（从零到一台）恰好没有任何东西可加载，面板只能回一句「重启后生效」。现在管理器
  总是创建，空列表只是它的初始状态。
- **MCP 握手改为版本协商**。客户端原来硬编码 `2024-11-05` 并把 `initialize` 的结果丢掉。
  现在发自己最新的版本、采纳服务端回的版本（实测对方回 `2025-06-18`），遇到没见过的版本
  按 INFO/WARN 记录而不是拒绝——三个调用在已发布的各版本里报文没变过，为一个不认识的
  字符串把一台能用的服务器停掉是更差的交易。
- **握手失败与启动失败不再长得一样**。以前子进程 `stderr=DEVNULL`，npx 下载 404 和协议谈崩
  都只表现为「connection closed」。现在保留 stderr 尾部 2 KB，握手期崩溃会写成
  `exited during the handshake (exit code 9); stderr: npm error 404 ...`。
- **三家 Provider 的报文映射补测**（`tests/test_providers_mapping.py`）。Anthropic、Gemini、
  Ollama 此前**没有任何测试提到过**——它们是三个把我们的结构翻译成别人 schema 的地方，
  而写错字段名不会抛异常，只会安静地少一半信息。
- **两个新的静态门禁**：`scripts/check_test_gaps.py`（孤儿模块 + 文档数字与看板一致性，
  带 `scripts/test_gaps_baseline.txt` 基线）与 `scripts/check_a11y.py`（按钮名称、点击目标
  可聚焦、img alt、对话框语义）。都挂进 `make check` 与 CI 既有作业，不新增作业。
- **09 页流式观察**。`trace.chunks` 与 `trace.stream` 从第一天就写进了环形缓冲，前端
  一个字段都没读——「有数据」和「看得见」之间隔着一次渲染。现在详情区有三段耗时阶梯
  （首 token / 首句送达 / 整条回复，共用同一刻度，所以「首句比整条短多少」是几何可见的）、
  实际发出的分句序列、中断与额度截断角标。
  **顺手修掉一个谎**：`MessageTrace` 在 TypeScript 里声明了 `extras`，而 `to_dict` 从不
  序列化它。第一版用 `extras.send_ok` 判断「回发环节是否跑过」，页面永远渲染不出区块——
  改成读 `stages`，并把这个字段从类型里删掉。
- **面板内编辑 MCP 服务器**（`/api/config/mcp` 的 read / diff / apply）。
  以前只能看状态和重连，增删要 SSH 上去改 `config/mcp.yaml`。三个决定值得记：
  ① **OWNER 权限**，高于 providers 的 ADMIN——新增一台服务器等于开放一条子进程执行通道，
  并把它的工具交给模型调用，与改一个 base_url 不是一个量级；
  ② **`env` 只写不读**，接口只回键名，提交时不带 `env` 就保留磁盘原值——`providers.yaml`
  里那个「把 `***` 存回真实密钥」的坑在这里由结构排除，而不是靠记得检查掩码；
  ③ **diff 用指纹而不是 `***`**：扁平占位符会让「换了 token」渲染成「没有改动」，操作者
  会对着一张空 diff 点确认。改用带进程内盐的 `redacted:xxxxxxxx`，变了看得见，值读不出来。
  写入后热重载（`McpManager.reload` 原地更新，不换对象——工具注册表持有的是这个实例），
  并逐个 server 报告「N 个工具」或「启动失败·原因」。
- **上游连通性自检**（`provider.upstream`）与 `doctor --probe`。
  `providers: []` 以前不产生任何 finding，`doctor` 对着一个答不出任何消息的机器人打印
  PASS。现在空配置是 `[warn]`（MEDIUM，不拉红门禁——只跑面板的机器是合法部署），
  坏 YAML 是 `[fail]`，指向本机或明文 http 会单独点名。
  `--probe` 是可选网络探测，**不发 API Key**：打 `/models`，把 401/403 当作「服务器回答了」。
- **验证矩阵** `docs/verification-matrix.md`：把「有实现 / 有测试 / 真能用」分开写，
  结论只有「自动+实测 / 仅自动 / 未验证」三种，并写明容器、真实 STT、真实云端 Provider
  各自的缺口。
- **看板契约测试** `tests/test_progress_board.py`。`docs/progress/README.md` 里写了四条
  规则（状态枚举、blocked 必须写原因、current 指向真实任务、updated_at 决定可信度），
  此前没有一条被执行——看板因此停在 10-28、`current` 还写着「首次提交待确认 git 身份」。
  规则文件只有人读就会腐烂，这 8 条断言是让它不腐烂的部分。

- 为了上面这条，两处既有代码被拆开而不是复制：
  `core/config_write.build_patch` 原来把 providers 的合并与脱敏规则写死，现在注入
  `apply_fn` / `validate_fn` / `diff_render` / `filename`，默认值保持 providers 行为，既有
  调用点零改动；`mcp/config.py` 把校验从 `load_config` 拆成 `parse_servers`，让面板校验
  候选文档与启动解析是**同一份代码**——两份解析器迟早会分叉，分叉的样子就是「面板保存
  成功、进程起不来」。
- **配置写入 API**（`POST /api/config/providers/{diff,apply}` + `GET /api/config/providers`）。
  三步而非一个 PUT：读取（密钥脱敏 + `base_hash`）→ diff（用**与启动同一套解析器**
  校验候选文档，**不写盘**）→ apply（校验 `base_hash` 未变、`approved_hash` 与确认内容
  一致，再原子写）。
  **这推翻了 `docs/architecture.md §6` 原来的「配置类写入一律不做 API」**：那条规则的
  前提是「文件在版本管理里、改动可被评审」，而单机部署里文件从未进过 git，评审从未
  发生。diff 才是第一次真正生效的评审面。原条目已标注修订并补 §6.1 说明理由。
  三条硬约束各有测试：字段级合并（不整文件覆盖）、候选必须通过启动解析器、不热重载。
- **09 流水线追踪页** + **10 运行指标页**（追加编号，不重排 01–08）。
  追踪数据此前不存在：`ctx.timings` 每条消息算完即丢。新增 `core/trace.py`
  有界环形缓冲（500 条，重启即失，不采样），通过已有的
  `Pipeline.observe` 与 `message.processed` 订阅接入，未改 `Pipeline` 内部。
  指标序列 5 秒一点、保留 720 点（约 1 小时）。
- **手写 SVG 图表组件** `components/charts/{LineChart,BarChart,Sparkline}.vue`。
  不引图表库：依赖清单是审计面（刚移除 4 个未用包），且 canvas 对读屏是不透明位图，
  做 WCAG AA 需再叠一层 DOM。每个图都带可展开的数据表。
- **`components/StageGraph.vue`**：纵向链路 + 逐环节耗时条 + 「在此中止」标记，
  以及**换序沙箱**——可拖拽试排，页面指出破坏了哪条具体约束，但不写回任何地方。
- **07 页 Provider 可视化编辑**：表格内增改、只发被编辑的行、改动行高亮、
  diff 预览 → 二次确认 → 写入，「需重启生效」常驻横幅。
- **`components/DiffEditor.vue`**：行级 diff，带新旧行号与 `+`/`−` 标记，
  不只靠颜色区分增删。
- **`soapbot migrate` 子命令**（`cli_migrate.py`，`--status` / `--dry-run` / `--target`）。
  `UPDATING.md` 从 v0.x 起就让人「升级后跑一次数据库迁移」，而仓库里**没有这个命令**——
  文档承诺了一个不存在的入口，读者只能去翻 `memory/migrations.py` 猜怎么调。
  现在 `--status` 是**只读**的：用 `mode=ro` URI 连库，不触发 `current_version()` 里那句
  `CREATE TABLE`，所以对着一个生产库执行它不会留下任何痕迹。
  探测分五态而不是三态，因为把不同故障压成同一个词会给出错误建议：
  `missing`（文件不存在）、`empty`（0 字节，典型是挂载了空卷）、`unreadable`（损坏或权限不足）、
  `legacy`（有表无版本记录）、`versioned`。前两态提示「先启动一次服务让它建表」，
  `unreadable` 提示「从备份恢复」——把损坏文件说成空库，会让人去启动服务，然后覆盖掉唯一
  的备份线索。
  `legacy` 库先盖章 v1 再顺序跑 v2–v5，与首步同事务：失败回滚后版本表不存在，所以失败
  提示会**重新探测**再措辞，而不是照着进函数时的快照宣称「仍停在 version 1」。
- **`core/proc_env.py`**：插件与 MCP 服务共用的子进程环境白名单。此前 MCP 侧传的是
  `{**os.environ, **server.env}`，于是 `npx -y <某个包>` 起的服务能直接读到
  `SOAPBOT_MASTER_KEY` 与全部 provider 密钥——而 `SECURITY.md` 把 MCP 定级为「不可信」。
  一个被实现否定的定级比没有定级更糟，因为它请读者去依赖它。两侧共用一个模块而不是各写
  一份：两份白名单迟早分叉，而往这个方向分叉是 fail-open。
- **`tests/test_cli_documented_commands.py`**：扫描文档里出现的 `soapbot <子命令>`，断言
  解析器真的接受它。`migrate` 缺失这件事能活到被发现，是因为没有任何东西把「文档说了」
  和「代码有」连起来。同类的下一个缺陷现在会在 CI 里红。

### 修复

- **`SOAPBOT_ENV_FILE` 指定的 `.env` 从来没被读进 `os.environ`**。`load_dotenv_if_present`
  按 `__file__` 推到源码树根的 `.env`（容器里是只读的 `/app/.env`），而且**这个函数一次都没被
  调用过**。自定义键（如 `DEEPSEEK_API_KEY`）只存在于数据卷的 `/data/.env`，而 `api_key: env:NAME`
  是从 `os.environ` 解析的——密钥放在文档说的那个位置，启动会直接报 `references unset
  environment variable`，看起来像密钥文件坏了。现在按 `SOAPBOT_ENV_FILE` 解析，并在解析
  provider 之前调用。
- **`doctor --probe` 的 5 秒超时把能用的 Provider 判成不可达**。容器内实测：DNS 0.03 s、
  到 `api.deepseek.com` 的 TCP **4.0 s**、TLS 与 401 再 1.3 s。5 秒预算一擦边就是
  `ConnectTimeout`，会把人送去查防火墙，而真正的原因是路由距离。默认改为 15 秒。
- **MCP 子进程关闭时打印 `Exception ignored in BaseSubprocessTransport.__del__`**。
  `close()` 只 terminate + wait，没有收掉管道，于是传输对象被回收时 CPython 打一段
  traceback——部署日志里看起来像崩溃，其实是正常关机。
- **两张表格的行只能鼠标点**。人格表与会话表的 `<tr @click>` 没有 `tabindex`，键盘用户
  根本到不了，且按 Enter 什么也不会发生。补上焦点与 Enter/Space；`@click.self` 的遮罩层
  是例外，它不该成为 tab 停靠点（Esc 已经负责关闭）。
- **`Pipeline.observe` 的回调是 async 的**。首版传入同步函数，`await None` 抛错被
  pipeline 当作 observer 错误吞掉，导致所有耗时静默丢失、端点仍返回 200 空列表。
  现由 `_observe_stage` 适配，并有测试断言它是协程函数。
- **流水线崩溃的消息不留痕迹**。`_on_event` 的 except 分支直接 return，既不发布也不
  计数，`failed` 永远为 0。现在记录一条 `halt_reason=pipeline_error` 的 trace。
- **`file_hash` 与 `build_patch` 用了不同的哈希口径**：前者对原始文本、后者对规范化
  后渲染的内容，导致读取端点发出的 `base_hash` 永远无法通过写入校验。现统一走
  `render`。
- **只读文件无法被 `os.replace` 覆盖**（Windows WinError 5）。现在写入期间临时解除
  只读位、写后恢复，文件最终仍是只读。
- **`STAGE_ORDER` 与 `build_pipeline` 不一致**：插件环节实际名为
  `plugin_message_hooks`。漂移测试立刻抓到了它。
- **`make check` 与 CI `backend` 不是同一组命令**，而 `Makefile` 文件头就写着它们是。
  实测差集：`check_deps.py`、`check_console_encoding.py`、`check_deploy.py` 只在 CI 跑。
  三个都是离线、确定性、一秒内跑完的静态扫描——正是最该在本机跑的那类门禁，它们的缺席
  意味着同一份提交可以本地全绿、CI 全红。现在补进 `check`，并新增
  `tests/test_gate_parity.py` 解析两边文件、断言差集恰好是两项（`check_secrets
  --committed` 要 git 历史，`pip-audit` 要联网）。注释里的承诺不是门禁，这个测试是。
- **Windows 上 `.env` 的跨进程锁有 10 秒硬上限**。`msvcrt.LK_LOCK` 是「重试 10 次 × 1 秒
  后抛 `OSError`」，预算由系统决定且无法观测。4 个进程各写 20 次同一个文件时，全量跑
  大约每轮失败一次——看起来像锁的竞态 bug，实际是重试策略的超时。改用 `LK_NBLCK`
  非阻塞加指数退避（5 ms 起、上限 250 ms），预算 30 秒由我们定；超时抛
  `EnvLockError`（`TimeoutError` 子类，仍是 `OSError`，四个 API 写入点的
  `except OSError` 映射不变），日志能说清「另一个写入者正持有它」而不是「磁盘坏了」。
  睡眠不超过剩余预算，所以超时是真正的上界而不是「上界加一个退避间隔」。


- **开发进度看板** `docs/progress/`：`index.html` + `board.css` + `board.js` +
  `progress.json` + `README.md`。零依赖、零构建、无 CDN、无 webfont，
  用 `make progress` 起静态服务查看（`file://` 下 fetch 会被 CORS 拦截）。
  百分比由文件清单复算（子任务权重 = 文件数，完成比 = 已完成/总数），
  **没有手工填写入口**——手填的百分比没有可信度。
  防「看板撒谎」三项：`updated_at` 超 10 分钟标黄、fetch 失败显式报错且保留上次
  渲染结果、只陈述四态（未启动/进行中/已完成/受阻）。
- **`scripts/check_contrast.py`**：解析 `base.css` 与 `board.css` 的 `:root` token，
  按 WCAG 相对亮度公式断言对比度，并检查 `:root` 之外无硬编码颜色。
  已接入 `make check`（`check: lint contrast test`）与
  `tests/test_a11y_tokens.py`（5 项）。
- **`webui/src/lib/useFocusTrap.ts`**：焦点陷阱 + Esc + 关闭后归还焦点。
  抽出而非各写一遍，因为登录框与确认框都需要且都不能做错。
- **`webui/src/components/ConfirmDialog.vue`**：`role="alertdialog"` + `aria-modal`，
  用 `tone` 与 `irreversible` 区分「可逆」与「不可逆」的措辞——
  统一的「确定吗？」会训练人闭眼点过。

### 变更

- **控制台整体改为浅色企业风**。8 个既有视图全部换肤。
  原因：这套面板实际是在客服通话中、笔记本上、和聊天窗口并排打开的，
  白底与其他窗口读作同一份文档，黑底读作另一个应用。
  保留的部分：衬线标题（运维工具里罕见，是主要识别度）、等宽数据列、
  01–08 编号导航（稳定标识符，重排会让过去沟通里的「05 页」失去指向）。
- **状态色全部重新取值**。深色主题的 `#5ec98a` 在白底上只有 1.9:1，
  不满足 AA。现值是 700 档（`--ok: #047857` 等），并新增 `--ok-soft` 等浅底配对。
- **控件边界从 `#cbd5e4` 改为 `#7c8aa3`**：前者在白底上 1.48:1，
  远低于 WCAG 对表单控件边界要求的 3:1；后者 3.49:1。
  这个值是校验脚本算出来的，不是目测调的。
- **散落的硬编码颜色收进 token**（`--ok-line` / `--warn-line` / `--danger-line` /
  `--brand-line` / `--on-brand`）。此前有 16 处绕过 token 直接写色值，
  其中 4 处引用了换肤后已不存在的变量（`var(--lamp)` / `var(--paper)` /
  `var(--ink-900)` / `var(--ink-600)`），会静默失效。
- **表格语义**：81 个 `<th>` 补 `scope="col"`；有 `<thead>` 的表加
  `.visually-hidden` 的 `<caption>`（面板标题已在屏幕上说明同一件事，
  重复显示只是噪音，但无名称的表会被读屏播报成「表格」）；
  键值表（配置文件、累计计数、策略）的首列改为 `<th scope="row">`，
  加 caption 解决不了这类表的实际问题——读屏无法判断哪个值属于哪个标签。

### 上下文连续性：滚动摘要不再每轮丢失

原来错在哪：`ContextCompressor.compress()` 早就接受 `prior_summary` 并返回更新后的
`summary`，`MemoryStore` 也有 `latest_summary` / `save_summary`，`MemoryStage` 会注入
「【会话摘要】」——但 `AIEngine._prepare` 既不传也不存，装配处也没接线。结果是 L1 摘要
表恒空、每轮从零重压缩、折叠掉的历史只活一个请求。

现在 `AIEngine` 注入 `summary_loader` / `summary_saver` 两个 callable：压缩前读，
在**模型调用之前**写（折叠已经把这些轮次从请求里移走，摘要是唯一副本）。读写失败只记
日志、绝不抛——摘要是上下文的改进，不是回答的前置条件。

### 特权操作的安全边界

原来错在哪：出站 URL 只做 deny-list（拦私网），任何公网主机都放行；记忆检索只按
`scope` 过滤，把过滤器当成了授权边界；`revoke-all` 撤销全部后立刻重签一枚 72h 完整
会话，使撤销只停留在审计日志里；工具参数从模型 JSON 直接进注册表，没有来源标记；
插件加载只有字节摘要，没有能带走的执行凭据；MCP 只协商线协议，不记录第三方实现的
版本。

现在六道确定性边界，每道都配了改错复验（去掉规则则测试必须失败）：

| 能力 | 落点 | 拒绝时的行为 |
|---|---|---|
| 出站目标预允许列表 | `plugins/sandbox.py` | 未列入的主机在 deny-list 之前被拒；空列表 fail-closed |
| 记忆 handoff 反单调准入 | `memory/handoff.py` | 受众被放宽、数据-only 来源、低置信度记录不进 prompt；残余不安全率是实测值 |
| 撤销达到闭合终态 | `api/auth.py`、`security/tokens.py` | 不签发会话；轮换一次性引导凭据并验证终态，任一不成立返回 500 |
| 参数级信息流溯源 | `security/provenance.py` | 来源标记放在 dict 属性上，模型 JSON 无法伪造；资源参数须过宿主注入的校验 |
| 可移植运行时证明 | `plugins/attestation.py` | 工件哈希 + 策略指纹 + 执行证据；签名边界如实标为空，未声称已签名 |
| MCP 实现版本 pin | `mcp/client.py`、`mcp/config.py` | 版本不匹配拒绝并清理子进程；不 pin 也记录身份与协议版本 |

### Windows 双端与桌面端

原来错在哪：三条 Windows 入口注册三个不同的计划任务名（`SoapbotBot` /
`SoapbotPanel` / `soapbot-panel`），触发器和令牌策略还相反；桌面端只是一个连接 6185 的
Tauri 托盘壳，不携带后端、不产安装包，CI 在 Ubuntu 上只做 `cargo check`。

现在：

- 两条安装路径注册**同一个** `SoapbotBot`（SYSTEM、开机启动），令牌只给
  `data\init_token.txt` 的路径；`start-panel.bat` 作为前台本地路径显式豁免并写进测试。
- 后端可冻结成 46.3 MiB onefile（`desktop/sidecar/build.py`），壳先探测 6185、端口空才
  spawn、退出用 `taskkill /T` 杀整棵进程树（`desktop/src-tauri/src/main.rs`）。
- NSIS 安装包本地实测 47.48 MiB，`installer.nsi` 把后端写进 `$INSTDIR\binaries\`。
- CI 新增按需的 `desktop-bundle`（Windows runner），首次真实运行 9m2s、产物 46.9 MiB。
- **签名未做**：`docs/desktop-signing.md` 写明未签名的具体代价（SmartScreen 两次点击、
  杀软误报、企业 AppLocker 可能直拦）与两条开源通道，没有写成「已支持」。

### 发布与协作流程

原来错在哪：`master` 有分支保护，但仓库里没有任何地方写这件事，一次直推绕过了它
（GitHub 回 «Bypassed rule violations»）；Releases 页是空的，唯一产物是 7 天过期的
artifact；AI 助手拿不到仓库的硬性规则。

现在 `CONTRIBUTING.md` 写出五步流程与必需检查名单——名单读自
`branches/master/protection`（`backend` 两个平台、`frontend`、`desktop`、`package`；
`review` 在后续一轮加入，当前为六道），并说明单人维护时 `gh pr merge --admin` 只跳过
人工 approve，与直推不是一回事。
`.github/pull_request_template.md` 把接线测试、文档优先、未验证要标注变成 PR 必答项；
`.github/copilot-instructions.md` 给 AI 助手同一套规则；`ci.yml` 新增 tag 触发的
`release` job，把 wheel 与安装包挂到 GitHub Release。

### 类型检查棘轮、查询效率与分包

`mypy` 一直以 `continue-on-error` 运行：79 个错误躺在没人打开的日志里，第 80 个也不会
被拦——和当初 `pip-audit` 的毛病一样，能失败才算门禁。新增
`scripts/check_mypy_baseline.py`：基线写在同一目录的 `mypy_baseline.txt`，只允许降不允许
升，不要求修那 79 个，只拒绝新增。一次约 1.7 秒，已进 `make check` 与 CI 的 `backend`
job（`tests/test_gate_parity.py` 保证两边一致）。

三处结构问题：

- `memory_stats` 对每个 layer 单独 `COUNT`，一屏 4–5 次往返，且每次可能读到不同快照，
  于是「总数」和「各部分之和」在负载下能对不上。改为一次 `GROUP BY`
  （`MemoryStore.count_by_layer`）；`-1` 仍表示「这一屏读不到」，与「零行」区分开。
- 技能列表的目录遍历和保存时的 `mkdir + write_text` 原来直接在事件循环上跑。改用
  `asyncio.to_thread`——同文件里 `api/napcat.py` 早就是这个写法，只是没推广。
- 面板没有 vendor 分包：`vue`/`vue-router`/`pinia` 与视图代码打进同一个入口 chunk。
  加 `manualChunks` 后实测 `vendor` 104.28 kB、`index` 143.69 kB（gzip 40.60 / 52.69），
  面板更新时只有视图 chunk 失效。

删掉 3 项未接线代码：`SceneMemory.drop_portrait`、`content_fingerprint`、
`charts/Sparkline.vue`（134 行，从未被 import）。`check_secret_resolvable` **没有删**：
它的注释明确写着「Unused, and deliberately kept」，理由是替代做法会在 API 层长出第二套
密钥解析——注释里写明的取舍不该被当成死代码清理。

### 破坏性操作的确认统一走组件

面板里 5 处删除/撤销用的是原生 `window.confirm`：它阻塞事件循环、渲染在焦点陷阱之外
（键盘还留在背后那一页上）、且只能显示一个字符串——所以记忆页三种不同的删除，在「确定
不可逆」那一刻看起来完全一样。

现在统一用 `ConfirmDialog`，目标自带类型（记忆 / 知识文档 / 技能 / 撤销审批 / 删除插件），
对话框据此显示正确的标题与后果；请求进行中按钮禁用，**失败时对话框不关闭**——先关再失败
会让人以为已经删掉了。

`scripts/check_a11y.py` 增加第五条规则禁止 `window.confirm`，配套
`tests/test_a11y_gates.py` 三条用例：真实调用必须被抓到、注释里的提及不能误报、仓库当前
干净。规则按行判断并跳过注释行，这是近似做法，写在函数的 docstring 里。

## [0.1.0] - 2026-10-28

首个可 clone、可构建、可部署的版本。

### 新增

- `LICENSE`（MIT）、`.env.example`、`CHANGELOG.md`、`Makefile`、
  `.github/workflows/ci.yml`、`scripts/check_deps.py`。
  此前仓库声明 MIT 但没有许可证文件，且没有任何自动化检查。
- 示例插件移入包内 `src/soapbot/examples/plugins/`（`admin` / `echo` / `help` /
  `remind`），通过 `soapbot.examples.bundled_plugins_dir()` 访问。
  此前它们在 `data/plugins/`，而 `data/` 被 `.gitignore` 排除：全新克隆没有任何
  插件，五个测试模块直接 `FileNotFoundError`。
- 插件批准状态持久化到 `data/plugin-approvals.json`
  （`soapbot.plugins.approvals.ApprovalStore`），并在启动时自动加载已批准的插件。
- 插件工具调用全链路：`AIRequest.tools` / `tool_note`、`ModelStage` 有界工具循环、
  隔离模式下的 `register_proxied_tool`。
- notice 链路：`OneBot11Adapter._to_notice`、`Adapter.emit` 放行 `NOTICE`、
  `BotRuntime._on_notice`。
- 群管命令 `/mute` `/unmute` `/kick` `/recall-msg`，以及
  `Permission.MODERATE_GROUP`。
- 适配器群管动作契约：`recall` / `set_group_ban` / `set_group_kick` /
  `get_group_list`，OneBot 端完整实现。
- 知识库写入 API：`POST /api/knowledge`、`DELETE /api/knowledge/{doc_id}`、
  `GET /api/knowledge/{doc_id}`，以及 `KnowledgeBase.ingest_document`（覆盖语义）。
- 管理面板新增「模型与人格」(07)、「运行日志」(08) 两页；记忆页补齐知识库上传与删除；
  插件页补齐「撤销批准」「删除」。
- `MemoryStore.find_message`：按会话 + 平台消息 ID 查询，供撤回命令做归属校验。

### 修复

- **QQ 官方适配器在群里完全不应答**。`_strip_at_prefix` 把 `<@bot>` 抹掉后不产生
  AT 段，而 `WakePolicy` 在群里先找 AT 段、再找唤醒词，两者都没有 → 所有正确
  @机器人 的消息被静默丢弃。现改为 `split_leading_at` 返回 `(mentioned, body)`，
  调用方据此补一个 AT 段。OneBot 端不受影响，因为它原生携带 AT 段——这正是缺陷
  长期不可见的原因：两个适配器对「谁来判断是否被呼叫」没有共识。
- **私聊在任何配置下都不可用**。`build_runtime` 接收 `allow_unknown_private` 却从未
  使用，`AccessPolicy()` 无参构造，因此 `SOAPBOT_ALLOW_UNKNOWN_PRIVATE=true` 无效。
  新增 `build_access_policy()`，并把 `private_allowlist` / `group_allowlist` /
  `group_blacklist` / `user_blacklist` 一并接入配置。
- **插件批准在重启后全部丢失**。`_approved` 是纯内存字典，导致：重启后没有插件在跑、
  WebUI 显示「已启用」却加载失败、无头部署根本无法授权。
- **模型永远看不到插件工具**。`PluginToolRegistry.available_for` 零调用方，
  `AIRequest` 无 `tools` 字段，Provider 层虽已支持 `tools` 却收不到。
- **隔离模式下工具被注册成了命令**。worker 用同一帧上报命令与工具，宿主把两者都按
  命令注册，于是工具变成 `/tool-name` 斜杠命令，模型反而看不到。
- **`on_notice` 永远收不到通知**。三处同时断开：OneBot 丢弃 `post_type != "message"`、
  `Adapter.emit` 对非 MESSAGE 直接 return、`PluginManager.on_notice` 无调用方。
- **群管能力只有声明没有实现**。OneBot 声明了 `RECALL`/`MUTE`/`KICK`/`GROUP_LIST`，
  四个方法一个都没有。
- **知识库只读**。`add_document` 等写入路径实现完整且被检索侧消费，但服务内没有任何
  调用方，知识库页面只能是空的。
- **`list[str]` 配置项用逗号分隔会导致启动失败**。pydantic-settings 对复杂类型先做
  `json.loads`，`SOAPBOT_OWNER_IDS=123,456` 抛 `SettingsError` 且不说明正确写法——
  而文档写的正是逗号分隔。现支持 `a,b` / `a;b` / `["a","b"]` 三种。
- **声明了四个从未使用的依赖**：`structlog`、`watchdog`、`python-multipart`、
  `edge-tts`。依赖清单会扩大审计面，并让评审者以为项目具备实际不存在的功能。

### 变更

- 插件启动行为从「只发现、永不加载」改为「发现 + 加载已批准项」。区别在于选择来源：
  前者不会执行任何东西，后者执行的是**曾经由人做出的持久决定**。未获批准的目录仍然
  被 `load()` 拒绝，这条规则没有放宽。
- `/recall` 保持「检索记忆」语义，撤回消息命名为 `/recall-msg`。复用 `/recall` 会让
  既有部署的命令静默变成另一种行为。

### 已知限制

见 `docs/delivery-readiness-assessment.md` 与 `docs/wave6-10-runtime-auth-webui.md`。
简要列出：

- 插件之间不互相调用（设计如此：插件 A 不能借插件 B 提权），也没有插件市场。
- 无 MCP、无 STT/TTS、无流式输出、无 i18n。
- QQ 官方适配器的群管能力未实现（平台侧限制）。
- 额度审批、B 站浏览默认关闭，需显式开启。
- 清单摘要漂移只报告不阻断（在 `GET /api/plugins` 的 `approval.manifest_changed` 里）。

[Unreleased]: https://example.invalid/soapbot/compare/0.1.3...HEAD
[0.1.3]: https://example.invalid/soapbot/compare/0.1.2...0.1.3
[0.1.2]: https://example.invalid/soapbot/compare/0.1.1...0.1.2
[0.1.1]: https://example.invalid/soapbot/compare/0.1.0...0.1.1
[0.1.0]: https://example.invalid/soapbot/releases/tag/0.1.0
