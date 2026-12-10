# 模型代码执行（`code.run`）

这是**唯一**允许模型输出变成进程的地方，默认关闭。边界是容器，不是同进程子进程。

## 开启

```bash
SOAPBOT_CODE_EXEC_ENABLED=true
SOAPBOT_CODE_EXEC_RUNTIME=docker        # 或 podman
SOAPBOT_CODE_EXEC_IMAGE=python:3.12-slim # 必须显式指定；没有默认镜像
SOAPBOT_CODE_EXEC_TIMEOUT_S=15           # 1..60
SOAPBOT_CODE_EXEC_MEMORY_MB=256          # 64..4096
SOAPBOT_CODE_EXEC_CPUS=1.0               # >0..4
```

**没有默认镜像是有意的**：有默认值就等于部署者在不知情时信任了某个 registry 当天的
内容。开启前请自行审阅镜像（或用内部 registry 的固定 digest，如
`registry.internal/python@sha256:...`）。

## 容器参数（每次调用一条一次性容器）

| 参数 | 值 | 作用 |
|---|---|---|
| `--network none` | 无网络 | 模型代码不能外传或扫描内网 |
| `--read-only` | 根只读 | 不能改镜像里的任何文件 |
| `--tmpfs /tmp:rw,noexec,nosuid,nodev,size=64m` | 唯一可写 | 无执行权限、64 MiB 上限 |
| `--memory/--memory-swap` | 同值（默认 256m） | 防内存炸弹 |
| `--cpus` | 1.0 | 防 CPU 占用 |
| `--pids-limit 64` | 64 | 防 fork 炸弹 |
| `--cap-drop ALL` | 全丢 | 无 capability |
| `--security-opt no-new-privileges` | — | 禁止提权 |
| `--user 65534:65534` | nobody | 非 root |

入口：`python3 -c <code>` 或 `bash -c <code>`；`stdin` 作为进程标准输入传入。参数以
argv 列表传递，**不经过宿主 shell**。

## 超时与输出

- 单次调用 `SOAPBOT_CODE_EXEC_TIMEOUT_S`（默认 15s）；超时先杀客户端进程，再
  `docker rm -f <name>` 兜底，返回 `exit_code=null` + `stderr` 说明超时。
- stdout/stderr 各截断 64 KiB，返回 `truncated=true`。
- 返回 JSON：`{exit_code, stdout, stderr, truncated, duration_ms}`。
- 审计只记 `tool:code.run`、language、exit、duration；**不记代码与输出正文**。

## 角色与开关

- 工具最低角色 **ADMIN**；MEMBER/GUEST 既看不到也调不动。
- 未开启 / 未命名镜像 / 运行时不存在 → 工具不注册或直接失败（fail closed）。
- `SOAPBOT_CODE_EXEC_ENABLED=true` 但镜像为空时，**进程启动失败**（不会带病运行）。

## 它不防什么

- **不防容器逃逸与内核漏洞**：需要宿主内核/运行时自身安全；
- **不防资源型侧信道**（CPU 缓存、计时）——单租户部署可接受；
- **不防镜像本身**：镜像由操作者选择与审阅，本仓不拉取、不验证、不签名；
- Windows 需 Docker Desktop/WSL2；`--network none` 等参数依赖该运行时实现。

## 与工具预算的关系

模型工具调用还有两层时间预算（与具体工具无关）：单次 15s、单轮 45s。`code.run`
自己的 15s 通常先触发；任何一层超时都返回「未完成/结果未知」，模型不得把未完成的
调用当成结果。
