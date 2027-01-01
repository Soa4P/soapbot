# soapbot.protocol v1：协议端契约

## 为什么有这份契约

QQ 接入依赖的第三方协议端已经换过三代：go-cqhttp 归档、SnowLuma 消失、NapCat 上游
被清空、社区镜像无法验证。把适配器写死在某一家上，等于把项目的可用性绑定在别人的
生命周期上。

这份契约规定 soapbot 与「协议端」之间的唯一接口。协议端负责登录与平台协议；soapbot
只认契约。换协议端不改代码，协议端也可以单独做一致性测试。

**非目标**：本契约不实现 QQ 协议逆向，也不绑定任何协议端。个人号登录由部署者自备
协议端完成（其许可、供应链与封号风险由部署者承担）；官方机器人走
[`qq-official-setup.md`](qq-official-setup.md) 的 OpenAPI 适配器，与本契约无关。

## 信任模型

协议端持有登录态，因此它和 OneBot 协议端一样是**身份信任根**：谁能完成握手，谁就能
声称任意 user_id / group_id。契约能做的是让信任条件结构化：

- soapbot 作为客户端，**主动连接**协议端（forward），协议端只监听回环；
- **access_token 必填**，放在 `Authorization: Bearer <token>`；没有「回环所以免鉴权」模式；
- 路径固定为 `/v1`，查询串不能携带令牌（会进代理日志）；
- 协议端在别的主机时，必须显式 `allow_remote: true` **且** 使用 `wss://`（不允许明文
  `ws://` 把令牌放上网络）；
- 事件只有在 `hello_ok` 通过版本校验之后才会进入流水线；在那之前的连接不产生事件。

## 传输

| 项 | 规则 |
|---|---|
| 协议 | WebSocket，文本帧，UTF-8 JSON 对象 |
| 地址 | `ws(s)://<host>:<port>/v1`（未写路径时自动补 `/v1`） |
| 鉴权 | `Authorization: Bearer <token>`，恒时比较，失败关闭 1008 |
| 帧上限 | 1 MiB（服务端 `max_size` 与解析器双重限制） |
| 嵌套深度 | 12 层（解析前检查，防递归耗尽） |
| 心跳 | 协议端可发 `heartbeat` 事件；soapbot 90 秒收不到任何帧视为断线并重连 |

## 握手

1. soapbot 连接后发送：

```json
{"type":"hello","protocol":"soapbot.protocol","version":1,
 "client":{"name":"soapbot","version":"0.1.0"},"capabilities":[]}
```

2. 协议端校验 `protocol`/`version` 后回复：

```json
{"type":"hello_ok","protocol":"soapbot.protocol","version":1,
 "capabilities":["events.group","events.private","send.text","action.get_login_info"],
 "self":{"user_id":"10000","nickname":"my-end"},
 "limits":{"max_frame_bytes":1048576,"max_segments":20,"max_segment_text":4096}}
```

3. 版本或协议名不符时，协议端可以回复
   `{"type":"error","code":"version_mismatch","message":"..."}` 并关闭 1008；soapbot
   同样拒绝继续。

能力名是封闭集合：`events.group`、`events.private`、`send.text|image|at|reply|face|record|file`、
`action.get_login_info|get_group_info|get_group_member_info`。未声明即不支持；新增能力
需要同时更新 `src/soapbot/protocol/contract.py` 与本文档。

## 事件（协议端 → soapbot）

### message

```json
{"type":"event","event":"message","seq":17,
 "message":{"message_id":"m-1","time":1765000000.0,"scene":"group",
  "self_id":"10000","sender":{"user_id":"20001","nickname":"bob","card":"","role":"member"},
  "group_id":"123456","group_name":"test",
  "segments":[{"type":"at","qq":"10000"},{"type":"text","text":" hello"}]}}
```

- `seq` 单调递增；同一连接内不回退。回退的帧被丢弃（重放不能二次触发模型）。`seq` 是
  协议端的进程内计数器，协议端重启后从 1 重新开始，所以 soapbot 按连接分别比较；跨连接的
  重放靠下面的 `message_id` 去重。
- `message_id` 用于去重（窗口 2048 条）与回复关联。
- `scene` 只有 `group` / `private`；群消息必须带 `group_id`。
- `role` 只用于展示与协议端角色提示；授权始终由宿主按 owner/admin/member 名单判定，
  且 `transport_authenticated` 只在握手成功后为真。

### heartbeat

```json
{"type":"event","event":"heartbeat","seq":18,"time":1765000030.0,
 "self":{"user_id":"10000","nickname":"my-end"}}
```

只用于存活与自我信息刷新，不进入流水线。

## 动作（soapbot → 协议端）

请求/响应按 `id` 关联，超时 20 秒。响应：

```json
{"type":"result","id":"a1","ok":true,"data":{"message_id":"m-2"}}
{"type":"result","id":"a2","ok":false,
 "error":{"code":"unsupported_action","message":"no such action","retryable":false}}
```

错误码是封闭集合：`bad_request`、`bad_json`、`bad_segment`、`payload_too_large`、
`too_deep`、`unsupported_action`、`unsupported_capability`、`not_authenticated`、
`rate_limited`、`internal`、`version_mismatch`。

### send_message

```json
{"type":"action","id":"a1","action":"send_message",
 "params":{"scene":"group","target":"123456",
  "segments":[{"type":"text","text":"pong"}],"reply_to":"m-1"}}
```

成功必须返回平台消息 id。失败返回错误码，soapbot 记为 `send_error` 并继续，不重试
（重试策略属于协议端，避免重复发送）。

`get_login_info` / `get_group_info` / `get_group_member_info` 的参数分别是
`{}` / `{"group_id":...}` / `{"group_id":...,"user_id":...}`；未声明对应 `action.*` 能力
时 soapbot 不会调用。

## 段格式

| type | 字段 | 说明 |
|---|---|---|
| text | `text` | 单段 ≤4096 字符，整条消息 ≤8000 |
| image | `url` **或** `base64` | 二选一；url 必须 http(s) |
| record | `url` **或** `base64` | 同上 |
| at | `qq` **或** `all:true` | 二选一 |
| reply | `id` | 回复目标消息 id |
| face | `id` | 平台表情 id |
| file | `name` + `url` 或 `base64` | name 必填 |

**本地路径永远不过线**：`path` 字段会被拒绝。路径应在协议端自己的机器上读取，而协议端
不一定是 bot 所在的那台。

## 安全不变量（实现方必须满足）

1. 令牌必填、恒时比较、失败关闭 1008，且不记录令牌原文。
2. 只有 `/v1` 路径、只有握手成功后的事件才被接受。
3. 帧大小与 JSON 深度双重限制；超限关闭 1009/1008。
4. 事件序列在**同一连接内**单调；重复 `message_id` 只投递一次（窗口 2048 条，跨重连
   也生效）。协议端重启后 `seq` 从 1 重新开始，因此比旧窗口更早的重放不会被 `seq`
   挡住；安全性依赖连接令牌与窗口。
5. 只发 `message`/`heartbeat`；`notice` 之类会绕过流水线的形态不在 v1 里。
6. 日志与审计只记动作名、结果、错误码；不记消息正文、媒体 URL、令牌。
7. 同一时刻只接受一个 soapbot 连接（多连接会导致动作响应串线）。

## 一致性套件

```bash
# CI 形态：对参考端跑（不需要任何外部进程）
python scripts/check_protocol_conformance.py

# 操作员形态：对真实协议端跑；send/event 检查按需开启
python scripts/check_protocol_conformance.py \
  --url ws://127.0.0.1:6701/v1 --token "$SOAPBOT_PROTOCOL_TOKEN" \
  --send-test group:123456 --wait-event 30
```

检查项：错误令牌拒绝、错误路径拒绝、握手版本与能力、版本不符拒绝、三个查询动作、
未知动作拒绝、超长帧拒绝；`send_message` 与事件投递默认 **skip**（前者会真的发消息，
后者需要有人在群里发言），显式参数开启。

套件独立于适配器实现：它自己说线协议，所以适配器与端共有的 bug 不会让检查通过。
`tests/test_protocol_conformance.py` 用四个故意坏掉的端证明套件不是永远绿。
逐项实现检查单（每项含构造帧、期望与对应 check）见
[`protocol-server-checklist.md`](protocol-server-checklist.md)。

## 参考协议端与可部署骨架

```bash
# 参考后端（内存假实现，不登录账号）
python -m soapbot.protocol.reference_end --token "$SOAPBOT_PROTOCOL_TOKEN" --port 6701

# 可部署的 end 骨架（自带 systemd 单元与后端接口）
python -m soapbot.protocol.end_service --token "$SOAPBOT_PROTOCOL_TOKEN" --port 6701
```

两者共用同一个服务端（认证/握手/动作分派/事件推送）；差别只在后端。**如何写自己的
后端、如何装成 systemd 服务**，见 [protocol-end.md](protocol-end.md)。生产环境用
`SOAPBOT_PROTOCOL_TOKEN` 环境变量传令牌（服务端默认读它）；`--token` 只适合临时调试。

## 配置

```yaml
adapters:
  - kind: soapbot_protocol
    account_id: "10000"
    ws_url: ws://127.0.0.1:6701/v1
    access_token: env:SOAPBOT_PROTOCOL_TOKEN
```

可选：`reconnect`（默认 true）、`allow_remote`（默认 false）、`host`/`port`（未写
`ws_url` 时的简写，默认 `127.0.0.1:6701`）。

## 版本演进

v1 的字段是封闭的：未知字段会被拒绝。新增字段/动作 = 新能力名 + 协议版本号提升；服务
端与参考端在 `contract.py` 里同时改，一致性套件在 CI 里钉住两边不漂移。不做「向后兼容
地悄悄放宽」——那会让一份契约在不同实现里含义不同。
