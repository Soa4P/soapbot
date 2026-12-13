# 协议端示例骨架（个人号，`ProtocolBackend`）

`docs/protocol-contract.md` 定义线协议，`docs/protocol-end.md` 讲服务端怎么跑。这里
给出一份**可运行、但不含任何登录实现**的后端骨架：契约这一半由本仓库负责，平台那一半
（怎么和 QQ 说话）由部署者自己实现。

> 为什么放在主仓库而不是插件仓：`ProtocolBackend` 运行在协议端进程里、`import
> soapbot.protocol`。插件仓的包是加载进 bot 宿主的插件，两者信任边界不同，不能混放。

## 跑起来

```bash
export SOAPBOT_PROTOCOL_TOKEN="$(python -c 'import secrets;print(secrets.token_urlsafe(32))')"
python -m soapbot.protocol.end_service --port 6701 \
  --backend examples.protocol_backend.example_backend:ExampleBackend

python scripts/check_protocol_conformance.py \
  --url ws://127.0.0.1:6701/v1 --token "$SOAPBOT_PROTOCOL_TOKEN"
```

- 令牌只从环境变量读（`--token` 仅供临时调试，`ps` 对同机其他用户可见）。
- 服务只监听回环；`hello_ok` 里的能力就是 `ExampleBackend.capabilities`。
- 一致性套件会验证握手、错误令牌、能力协商、三个读动作、`send_message` 与事件投递。

## 你要替换的三处

1. `ExamplePlatform`：换成你自己的平台客户端（登录、发送、群信息）。它**只**在这个
   进程里，不回到 bot 宿主。
2. `ExampleBackend.capabilities`：只声明你真正实现的段类型；声明了却发不出去，会在
   对端变成失败。
3. `on_platform_event`：从你的客户端回调里调用，把事件翻译成契约段。`publish_message`
   会做校验并维护 `seq`；`image`/`record`/`file` 只能带 `url` 或 `base64`。

## 不该做的事

- 不要在协议端里加载 bot 的插件系统：这个进程同时面对 QQ 和 bot，插件在这里等于站在
  信任边界内侧。
- 不要在段里放主机路径（`publish_message` 会拒绝）。
- 不要声明未实现的能力，也不要吞掉异常：动作方法抛 `NotImplementedError` 会映射为
  `unsupported_capability`，其他异常映射为 `internal`（消息不回显给对端）。
