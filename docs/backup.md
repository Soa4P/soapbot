# 备份与恢复

两条互补的备份路径：**应用层**（`soapbot backup`，本文档）与**部署层卷快照**
（`scripts/deploy_remote.py --backup`，整卷 tar，见 deploy-layer.md §8）。日常用
应用层；迁移整台机器用卷快照。

## 应用层备份（`soapbot backup`）

```bash
# 创建（默认输出 <data>/backups/，保留最近 7 份）
soapbot backup create
soapbot backup create --out /mnt/backup --keep 14

# 列出（名字、大小、摘要前 16 位）
soapbot backup list

# 校验 + 演练（不落盘）
soapbot backup restore <data>/backups/soapbot-backup-20261121-120000-123.zip --dry-run

# 恢复（先停服务；恢复前自动快照当前状态）
docker compose stop    # 或 systemd stop
soapbot backup restore <归档路径>
```

每份归档 = **zip + `manifest.json`**（逐文件 sha256、`schema_version`）加一
`.sha256` 边车。校验分三层，各挡一种：

| 层 | 挡什么 |
|---|---|
| 边车的 sha256 行（`sha256sum -c` 兼容） | 损坏、截断 |
| **边车的 `hmac-sha256:` 行** | 被**替换**：能写备份目录的人可以把归档和摘要一起重写，但拿不出用主密钥算出的 MAC（审计 S-DEP-13）。密钥不存在时（例如刚装好还没起过）只写摘要行 |
| manifest 的逐文件摘要 | 恢复时真正写下去的内容 |

MAC 不匹配时恢复被拒绝，消息里同时列出「被改写」与「主密钥已轮换」两种可能——从校验
这一侧看它们长得一样。确认来源后 `--allow-unverified` 可以跳过这一步。**缺少边车、边车
没有 HMAC 行（MAC 出现之前的旧归档，或被改写成仅摘要），或主密钥不可用时，恢复默认
拒绝**：如果只是警告，攻击者删掉 MAC 行就能绕过来源校验。确认来源后加
`--allow-unverified` 可以恢复，这时只打一条「完整性已验、真实性未验」的警告，旧数据
仍然能取回。

**数据库走 SQLite 在线备份 API**——服务运行中创建的备份也是一致快照。

> 格式历史（S-DEP-12）：曾经有两套实现（CLI 的 `tar.gz`+边车、部署定时器的
> `zip`+manifest）。现统一为 **zip+manifest**——那是生产归档既有的格式，换写入端
> 等于同时改定时器的轮换、`chmod 600` 与恢复手册。`scripts/backup.py` /
> `scripts/restore.py` 现在是同一实现的薄入口，`deploy/backup.sh` 的命令行不变。
> 收敛前的 `tar.gz` 归档需用旧版程序恢复（当前读取端会明确拒绝并说明原因）。

**恢复的安全语义**：

* 恢复前自动给当前状态打一份快照（标 pre-restore，进同一轮换）——恢复失败本身可逆；
* 归档成员逐一检查：绝对路径、`..`、非 `data/`/`config/` 前缀一律拒绝（与插件安装器
  同一套穿越纪律）；解包到暂存目录并跑 `PRAGMA integrity_check`，通过了才动现库；
* 旧库不覆盖而是改名成 `soapbot.db.pre-restore-<时间戳>`，恢复错了改回来即可；
* 恢复运行中的活库是危险的（WAL 会打架）——先停服务；忘了停，恢复完重启服务加载。

**备份里有什么**：`data/` 全部——数据库、`config/`（providers/adapters/personas）、
插件、上传与存档，以及 `secret.key`/`jwt.key`。**钥匙在备份里**意味着备份文件
本身就是敏感物（能解密插件加密存储）——存放位置要与主机同级防护。与 dsh-backup
「凭据默认脱敏」相反，这里默认全量：不能解密存储的备份对 soapbot 没有恢复价值；
需要脱敏场景手动删掉两个 key 文件再打包。

**不内置任何网络上传**：备份只写本地盘（`<data>/backups/` 或 `--out` 指定的本地
目录）。异地保存需要用户自己手动传输——自动上传意味着密钥材料离开主机，这是有意
不做的能力。

**可选的口令加密（静态）**：设置 `SOAPBOT_BACKUP_PASSPHRASE`（至少 12 个字符）后，
`backup create` 写出 `soapbot-backup-<时间戳>.zip.enc`：scrypt 派生密钥 + AES-256-GCM
分块加密，带结束记录（截断/重排/改字节都会拒绝）。口令只从环境变量读，**不写进**归档、
manifest、sidecar 或任何日志；`backup restore` / `backup verify` 需要同一口令。默认不设
= 保持原来的明文 zip。它保护的是**离开主机的副本**（U 盘、rsync 目标、网盘目录），不保护
已被攻陷的运行中主机（口令在其环境变量里），也不改变「归档仍含 `secret.key`」这一事实。
轮换与 `.sha256` 边车对两种后缀一视同仁；`--out` 模式请自己把文件名写成 `.enc`。

**轮换**：`--keep N` 保留最近 N 份（默认 7），旧归档与边车一并删除。

Docker 部署下命令在容器内执行：
`docker exec deploy-soapbot-1 python -m soapbot.cli backup create`。
