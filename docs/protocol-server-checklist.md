# 服务端实现检查单（soapbot.protocol v1）

给"自己实现整个协议端服务端"（路线 B）用的逐项验收表。每一项都给出：必须行为、
narrow 的构造帧/操作、期望结果、对应的一致性 check。**行为有歧义时，以
`src/soapbot/protocol/end_service.py` 与 `scripts/check_protocol_conformance.py` 的实测
为准**，不以本文的文字推断为准。

```bash
# 全部自动项；失败项会打印期望/实际
python scripts/check_protocol_conformance.py \
  --url ws://127.0.0.1:6701/v1 --token "$SOAPBOT_PROTOCOL_TOKEN" --verbose

# 两个有副作用/需要真人发言的项
python scripts/check_protocol_conformance.py \
  --url ws://127.0.0.1:6701/v1 --token "$SOAPBOT_PROTOCOL_TOKEN" \
  --send-test group:123456 --wait-event 30 --verbose
```

`--verbose` 把每个 check 的 `expected` 与 `observed` 打到 stderr，JSON 仍在 stdout。
典型失败含义：`closed 1006` = 连接被直接断开（没按契约关）；`closed 1008` 于错误
token = 对；`closed 1013` = 单客户端槽被占用；`ContractError` = 帧形状/字段集合不符。

## 1. 传输与鉴权

| # | 必须行为 | 构造 | 期望 | 套件 check |
|---|---|---|---|---|
| T1 | 只监听回环（`--host 0.0.0.0` 拒绝启动或显式告警） | 启动参数 | 非回环不提供服务 | 人工 |
| T2 | 只接受 `/v1` 的 WebSocket 升级 | 连 `/not-v1` | 升级拒绝或 1008 关闭 | `transport.wrong_path_rejected` |
| T3 | `Authorization: Bearer <token>` 恒时比较；不接受查询串令牌；缺少头也拒绝 | 连错 token / 不带头 | 1008，且**不**先发 hello_ok | `auth.wrong_token_rejected`、`auth.missing_token_rejected` |
| T4 | 帧上限 1 MiB（`max_size`），超限 1009/1008 | 发 1 MiB+1 KiB 文本帧 | 连接关闭 1009/1008 | `transport.oversized_frame_rejected` |
| T5 | JSON 深度 ≤12，解析**之前**检查 | 发 20 层嵌套动作 | 关闭 1008/1009，不 OOM | `transport.deep_frame_rejected` |
| T6 | 只接受文本帧；二进制帧拒绝 | 发 binary | 1003 或 1008 | 人工 |

## 2. 握手

| # | 必须行为 | 构造 | 期望 | 套件 check |
|---|---|---|---|---|
| H1 | 首帧必须是 `hello`；校验 `protocol`/`version` | 先发 event/action | 丢弃或 1008，且从未发 hello_ok | `handshake.action_before_hello_rejected` |
| H2 | 合法 hello → `hello_ok`，字段**精确**：`type/protocol/version/capabilities/self/limits` | 合法 hello | 客户端 `parse_hello_ok` 通过 | `handshake.version_and_capabilities` |
| H3 | 能力是封闭集合，未实现的能力不声明 | 检查 hello_ok | 能力 ⊆ 契约集合 | 同上 |
| H4 | 版本不符 → `error code=version_mismatch` 后 1008 | version+1 | 先 error 帧再关闭 | `handshake.version_mismatch_rejected` |
| H5 | 单客户端：槽在**读 hello 之前**占位 | 两个连接并发 | 第二个 1013，第一个不受影响 | `transport.single_client_enforced` |
| H6 | hello 前不产生任何事件 | 连接后不发 hello | 无事件 | 人工 |

`hello_ok.limits` 必须是 `max_frame_bytes=1048576`、`max_segments=20`、
`max_segment_text=4096`；加字段会被客户端拒绝。

## 3. 动作

| # | 必须行为 | 构造 | 期望 | 套件 check |
|---|---|---|---|---|
| A1 | 解析 `{type,id,action,params}`；`id` 有界（≤128） | 合法四动作 | result 带同 id | `actions.login_and_group_lookup` |
| A2 | 动作集合封闭；未知动作 → `unsupported_action` | `action:"nope"` | `ok:false, code:"unsupported_action"`，连接可继续 | `actions.unknown_action_rejected` |
| A3 | `send_message` 参数校验：scene ∈ {group,private}，target 非空且有界，segments 过契约 | 合法发送 | `ok:true, data.message_id` 非空 | `actions.send_message`（opt-in） |
| A4 | 失败只回封闭错误码；不得回显异常文本 | 构造后端异常 | `code=internal`，message 固定 | 人工 |
| A5 | 查询动作参数：`{}` / `{group_id}` / `{group_id,user_id}` | 合法查询 | ok + 对应 data | A1 |
| A6 | `reply_to` 有界；不因超长 target 进入平台 API | target 129 字符 | `bad_request` | 人工（参考端测试） |

错误码封闭集合：`bad_request`、`bad_json`、`bad_segment`、`payload_too_large`、
`too_deep`、`unsupported_action`、`unsupported_capability`、`not_authenticated`、
`rate_limited`、`internal`、`version_mismatch`。

## 4. 事件

| # | 必须行为 | 构造 | 期望 | 套件 check |
|---|---|---|---|---|
| E1 | `message` 形状精确：`type/event/seq/message`，message 内字段见契约 | 收到一条群消息 | `parse_message_event` 通过 | `events.message_delivery`（opt-in） |
| E2 | `seq` 单调递增、不回退；允许跳号 | 连发多条 | seq 严格递增 | 同上 |
| E3 | 段封闭：text/at/image/record/reply/face/file；image/record 仅 url/base64 | 构造 `path` 段（发送侧） | 服务端拒绝或丢弃，绝不读宿主文件 | `actions.segment_path_rejected` |
| E4 | 段数 ≤20、单段 text ≤4096、整条 ≤8000 | 超限消息 | `bad_segment` 或明确截断 | 人工 |
| E5 | `heartbeat` 只用于存活/自我信息，不进流水线 | 发心跳 | 客户端收到但不触发模型 | 人工 |
| E6 | 事件只在握手成功后发 | 未握手连接 | 无事件 | 人工 |

## 5. 稳定性与运维

| # | 必须行为 | 期望 |
|---|---|---|
| O1 | 优雅关闭：停心跳、关 WS、清理媒体临时文件 | 无残留连接/文件 |
| O2 | 崩溃不落 core；令牌不进入异常/日志 | 日志 grep 不到 token/正文/媒体 URL |
| O3 | 有界队列/内存；媒体缓存 TTL 清理 | 24h 浸泡无增长 |
| O4 | systemd 专用用户 + 沙箱 + `UMask=0077` | 单元检查通过 |
| O5 | 日志只记动作名、结果、错误码、段数量 | 审计可读且无 PII |

## 6. 语言/框架常见坑

- **多写字段**：客户端对 `hello_ok`/`message`/`result` 是封闭解析，`timestamp`、
  `raw`、`sender.extra` 都会让合法帧变成 `bad_request`。
- **id 类型**：线上 id 一律字符串；把 int 塞进 `user_id`/`group_id` 会被拒绝
  （参考端只在内部构造时归一）。
- **关闭码**：鉴权/路径/版本/协议错误用 1008；超帧/超深用 1009/1008；单客户端 1013；
  正常关闭 1000/1001。用 1006 等于"没按契约关"。
- **时间**：`time` 是 epoch 秒（float 可），不是毫秒、不是字符串。
- **文本帧**：必须 UTF-8 文本帧；二进制会被客户端/契约拒绝。
- **常量时间比较**：token 用语言自带的 `compare_digest` 等价物；不要先 `==` 再补救。
- **不要先发 hello_ok 再鉴权**：错误 token 下先收到 hello_ok 的端在套件里直接失败。
- **背压**：向慢客户端写事件要有上限；无界内存是 DoS 面。

## 7. 验收顺序

1. `T2/T3/T4` + `H2/H4` 绿 → 传输与握手合格；
2. `A1/A2` + E1/E2 绿 → 动作与事件合格；
3. `--send-test` 与 `--wait-event` 人工项通过 → 真实收发合格；
4. 24h 浸泡 + 断线重连 + 负例（超深/超长/错误段） → 可上生产账号；
5. 升级协议基线后从 1 重跑（录制的旧帧只能当回归，不能当证书）。
