# 可部署的协议端（soapbot.protocol v1 骨架）

`docs/protocol-contract.md` 定义线协议；**本文讲服务端怎么跑、后端怎么写**。

`src/soapbot/protocol/end_service.py` 是可部署的 end：回环监听、强制 Bearer、固定
`/v1`、握手/能力协商、动作校验与错误映射、事件序号、单客户端规则。它**不包含任何
QQ 登录**——那是 `ProtocolBackend` 子类的职责。本仓库只自带一个内存假后端
（`reference`），用于测试与起步；不捆绑任何第三方协议实现。

## 快速跑起来

```bash
SOAPBOT_PROTOCOL_TOKEN="$(python -c 'import secrets;print(secrets.token_urlsafe(32))')" \
  python -m soapbot.protocol.end_service --port 6701
```

令牌从环境变量读，不走命令行：`--token` 仅用于临时调试，`ps` 对同机其他用户可见。

```bash
python scripts/check_protocol_conformance.py --url ws://127.0.0.1:6701/v1 \
  --token "$SOAPBOT_PROTOCOL_TOKEN"
```

参考后端不会登录任何账号：它能完成握手、动作与事件注入，但 `send_message` 只写进
内存列表。它的价值是"线协议这一半已经可验收"，以及作为自研后端的起点。

## 写自己的后端

```python
from soapbot.protocol.end_service import ProtocolBackend, ProtocolEndService


class MyBackend(ProtocolBackend):
    capabilities = frozenset({"events.group", "events.private", "send.text"})

    async def start(self, end: ProtocolEndService) -> None:
        self._end = end          # keep this to publish inbound events
        self._platform = await login()   # your platform client goes here

    async def stop(self) -> None:
        await self._platform.close()

    async def send_message(self, *, scene, target, segments, reply_to) -> str:
        # `segments` is already contract-validated (url/base64 only, no host paths).
        return await self._platform.send(scene, target, segments, reply_to)

    async def get_login_info(self) -> dict:
        return {"user_id": str(self._platform.uin), "nickname": self._platform.name}

    async def get_group_info(self, group_id: str) -> dict:
        return await self._platform.group_info(group_id)

    async def get_group_member_info(self, group_id: str, user_id: str) -> dict:
        return await self._platform.member_info(group_id, user_id)

    async def on_platform_message(self, raw) -> None:
        # Inbound: turn your platform's event into the contract's wire segments.
        await self._end.publish_message(
            scene="group",
            group_id=raw.group_id,
            sender_id=raw.sender_id,
            sender_name=raw.sender_name,
            segments=[{"type": "text", "text": raw.text}],
        )
```

要点：

- `capabilities` 决定 `hello_ok` 里声明什么；适配器会按能力降级段类型。没实现的能力
  不要声明。
- 动作方法抛 `NotImplementedError` → 对端收到 `unsupported_capability`；抛其他异常 →
  `internal`（消息不回显，只记服务端日志）。
- `publish_message` 的段必须符合契约（`image` 只能 url/base64，`path` 会被拒绝）；
  序号由服务统一维护。
- 心跳由服务按 `--heartbeat` 秒数自动发；后端不需要自己发。

启动方式：

```bash
python -m soapbot.protocol.end_service \
  --token "$SOAPBOT_PROTOCOL_TOKEN" --port 6701 \
  --backend my_end:MyBackend
```

`--backend` 会 import 你指定的模块——这是执行操作者代码，属于自研后端的预期行为；
单元文件因此带了沙箱。

### 完整可运行示例

[`examples/protocol_backend/`](../examples/protocol_backend/README.md) 是一份能直接启动、
能跑一致性套件的骨架：内存假平台 + 四个契约方法 + 事件翻译，**不含任何 QQ 登录实现**，
也不捆绑第三方协议端。它演示了「要替换哪三处」与「哪些事不该在这里做」：

```bash
SOAPBOT_PROTOCOL_TOKEN=... \
  python -m soapbot.protocol.end_service --port 6701 \
  --backend examples.protocol_backend.example_backend:ExampleBackend
python scripts/check_protocol_conformance.py \
  --url ws://127.0.0.1:6701/v1 --token "$SOAPBOT_PROTOCOL_TOKEN"
```

`tests/test_protocol_example_backend.py` 用服务自己的 `module:Class` 加载方式钉住它：
示例能加载、四个方法返回文档形状、只声明真能发的段类型、发布必须经由 `end`。

## systemd 安装

```bash
install -m 600 /dev/null /opt/soapbot/data/protocol-end.env
printf 'SOAPBOT_PROTOCOL_TOKEN=%s\n' "$(python -c 'import secrets;print(secrets.token_urlsafe(32))')" \
  > /opt/soapbot/data/protocol-end.env
chown soapbot:soapbot /opt/soapbot/data/protocol-end.env
install -m 644 deploy/soapbot-protocol-end.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now soapbot-protocol-end
journalctl -u soapbot-protocol-end -f
```

单元以 `soapbot` 账户、`ProtectSystem=strict` 沙箱运行，只监听 `127.0.0.1`。要换成你的
后端，改 `ExecStart` 里的 `--backend`，`systemctl restart soapbot-protocol-end`。

## 对端配置（soapbot 侧）

```yaml
adapters:
  - kind: soapbot_protocol
    account_id: "10000"
    ws_url: ws://127.0.0.1:6701/v1
    access_token: env:SOAPBOT_PROTOCOL_TOKEN
```

## OneBot 11 后端（外部运行时桥）

如果你的协议运行时说的是 OneBot 11（forward WebSocket），不需要自己写
`ProtocolBackend`：仓库自带桥接后端，把 OneBot 事件/动作翻译成 soapbot.protocol。

```bash
SOAPBOT_PROTOCOL_TOKEN="$(python -c 'import secrets;print(secrets.token_urlsafe(32))')" \
SOAPBOT_ONEBOT_URL=ws://127.0.0.1:3001 \
SOAPBOT_ONEBOT_BRIDGE_TOKEN="<运行时启动时用的 token>" \
  python -m soapbot.protocol.end_service --backend onebot11 --port 6701
```

| 环境变量 | 必需 | 说明 |
|---|---|---|
| `SOAPBOT_ONEBOT_URL` | 否 | 默认 `ws://127.0.0.1:3001`；非回环必须 `wss://` 且显式 `SOAPBOT_ONEBOT_ALLOW_REMOTE=1` |
| `SOAPBOT_ONEBOT_BRIDGE_TOKEN` | **是** | 运行时配置的 access token；没有"回环所以免鉴权"模式 |
| `SOAPBOT_ONEBOT_ALLOW_REMOTE` | 否 | `1` 才允许非回环运行时（仍要求 `wss://`） |
| `SOAPBOT_ONEBOT_REVERSE_PORT` | 否 | 设成端口就走 **reverse WS**：我们监听 `127.0.0.1:<port>`，运行时连进来（很多 OneBot 实现只做这个方向）。**永远只绑回环**；token 默认只认 `Authorization` 头，握手阶段校验（失败 401），单连接、第二个连接 1013。只有无法设置头的实现才把 `SOAPBOT_ONEBOT_ALLOW_QUERY_TOKEN=true` 打开去接受 `?access_token=`（URL 会进日志与缓存）。设了它就不再用 `SOAPBOT_ONEBOT_URL` 出站拨号，启动时会等运行时接入（超过动作超时则启动失败） |

行为：

- 启动时先连运行时并 `get_login_info`；失败则 end 直接启动失败（systemd 会重试），
  不会出现"接受 soapbot 连接但永远答不了 hello"的状态；
- 断线后指数退避重连（1s → 30s）；动作请求按 `echo` 关联、20s 超时；
- OneBot 消息段 → 契约段：`text`/`at`/`image`/`record`/`reply`/`face`/`file`；
  **本地路径**（`/opt/...`、`file://`）不 translate、直接丢弃，未知段类型（`json`/
  `xml`/`mface`…）同样丢弃——契约表达不了的东西不硬塞；
- 日志只记场景与段数量；正文、媒体 URL、目标 id 不进日志；
- **封禁动作集合**：`get_cookies` / `get_credentials` / `get_csrf_token` /
  `get_clientkey` / `get_rkey_server` / `request_decrypt_key`（交出账号）、
  `bot_exit` / `set_online_status` / `set_diy_online_status` / `set_input_status`
  （弄掉或伪装机器人）、`send_like` / `set_qzone_ban` / `delete_qzone_msg`
  （以账号主人身份做公开且多半不可撤的操作）。检查在**唯一出站出口** `_call()`
  里、发帧之前：命中即 `RuntimeError`，运行时根本收不到请求。厂商前缀不算权限
  （`napcat.get_cookies` 同样拒绝），集合只增不减——放开任何一项都需要改代码并
  写明理由。

桥接**不包含任何 QQ 登录**：登录、风控、媒体上传都由你安装的那个运行时负责。运行时
的许可、供应链与封号风险由部署者承担；本仓库不捆绑、不下载、不启动它。

## 自研 WS 后端要解决的问题

如果你打算自己写协议运行时（或自研 WS 服务），逐项验收表见
[`protocol-server-checklist.md`](protocol-server-checklist.md)（每项含构造帧、期望与
对应的一致性 check；`--verbose` 打印 expected/observed）。按难度从高到低需要解决：

1. **登录与签名**：NTQQ 的登录包签名、`ticket`/`sign` 服务、设备指纹与版本上报。
   这是"能不能登录"的门槛，也是与平台条款冲突最直接的部分；自研等价于持续逆向，
   每次客户端大版本都可能失效。
2. **风控与稳定性**：异地登录、频繁重连、批量发送、媒体上传都会触发风控；需要
   退避、限速、异常码分类与人工介入路径。封号风险由账号所有者承担。
3. **协议版本演进**：事件字段、消息段、群成员角色、撤回/通知形态都会变。契约只覆盖
   `message`/`heartbeat`，运行时必须自己决定如何丢弃新形态而不是把未校验结构塞进来。
4. **媒体面**：图片/语音/文件的下载与上传、URL 过期、本地路径与 base64 的边界
   （契约只接受 `url`/`base64`，宿主路径永远不过线）。
5. **凭据与多账号**：登录态落盘加密、token 轮换、一个进程多账号时的隔离；运行时
   崩了不能让令牌进日志或 core dump。
6. **可观测性**：只记录动作名/结果/错误码；不记录正文、媒体 URL、对方 id；否则
   日志/issue 本身就是泄露面。
7. **测试**：没有官方测试环境，只能靠录制的帧 + 一致性套件。至少要覆盖错误 token、
   错误路径、版本/能力协商、超长帧、未知动作。

若这些工作不想自己做，优先顺序是：官方机器人（无逆向）→ OneBot 11 运行时 + 本桥
→ 自研 WS 运行时（成本最高）。

## 安全边界（实现后端时必须承认）

- 协议端持有平台登录态，**它就是身份信任根**：能完成握手的对端可以声称任意 user_id/
  group_id。soapbot 侧的 `transport_authenticated` 只表示"这个连接通过了握手"，不表示
  "这些身份经过平台验证"——后者由你的后端与平台保证。
- 服务端**拒绝非回环监听**（`--host 0.0.0.0` 直接启动失败）：它只说明文 `ws://`，把
  令牌放上网络等于公开凭据。soapbot 在另一台机器时，用 TLS 反向代理终止 `wss://` 再
  转发到本机回环；soapbot 侧同时要写 `allow_remote: true`。
- 令牌必填且全程只走 `Authorization` 头；不要把它放进 URL、日志或异常消息。
- 日志与审计只记动作名、结果、段数量；不记正文、媒体 URL、目标 id 以外的 PII。
- 同一时刻只接受一个 soapbot 连接：多连接会让动作响应串线。
- **不要**把未经审阅的第三方协议端代码复制进本项目；用 `--backend module:Class` 作为
  外部依赖或独立进程，由部署者自己承担其许可与供应链风险。

## 当前状态

- 已实现并通过一致性套件：握手/鉴权/路径/版本/动作/事件/超长帧。
- 已提供后端：`reference`（内存假实现）与 `onebot11`（桥接外部 OneBot 11 运行时）。
- 真实平台登录：**不提供**（官方机器人走 `qq_official` 适配器；个人号登录由部署者
  自备运行时完成，本仓库不逆向、不捆绑、不代为规避风控）。
