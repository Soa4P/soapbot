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
- 真实平台后端：**未提供**（官方机器人走 `qq_official` 适配器；个人号由部署者自备）。
