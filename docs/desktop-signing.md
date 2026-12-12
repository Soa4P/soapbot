# 桌面端签名：Windows 代码签名证书怎么解决

先说结论：**没有证书不等于不能发安装包，只等于 Windows 会弹一次警告。** 这一页说明警告是怎么来的、有哪几条路、每条的真实门槛，以及仓库现在做到哪一步。

## 一、为什么会有警告

Windows 用 Authenticode 给可执行文件签名。没签名或签名不受信时，SmartScreen 会显示「Windows 已保护你的电脑」→「未知发布者」，用户必须点「更多信息」→「仍要运行」。

这与代码质量无关，只看两件事：**文件有没有签名**、**这个签名在微软的声誉库里够不够**。新证书即使有效，前几周也可能继续警告——声誉是按签名累计的。

## 二、五条路，按门槛从低到高

| 方案 | 费用 | 能消除警告吗 | 适用场景 |
|---|---|---|---|
| 不签名 | 0 | 不能，用户点两次 | 内测、自己用、源码分发 |
| 自签名证书 | 0 | 不能。除非用户手动把你的根证书装进「受信任的根证书颁发机构」，外部分发不现实 | 企业内部可控终端 |
| OV 代码签名 | 约 ¥1500–3000/年 | 需要声誉积累，新证书初期仍警告 | 有公司主体、能等几周 |
| EV 代码签名 | 约 ¥3000–6000/年 | 即时信任 | 面向公众下载的产品 |
| Azure Trusted Signing | 约 $10/月 | 即时信任（微软云签名） | 有 3 年以上营业执照的组织 |

价格随渠道和年限浮动，以证书商官网为准；这里给区间是为了说明量级，不是报价。

### 开源项目有两条免费/低价通道

这个仓库是公开的，可以走专门给开源项目的计划：

- **SignPath Foundation** —— 给通过审核的开源项目免费提供代码签名（含 EV），与 GitHub Actions 集成，签名在云端完成。需要项目公开、许可证合规、提交申请并等待审核。
- **Certum Open Source Code Signing** —— 约 €29 一次性（硬件介质）+ 免费证书，需要提供开源证明。

这两条的共同点是**都不需要在 CI 里放 USB 令牌**，这是关键，见下一节。

## 三、CI 上真正的卡点：硬件令牌

OV/EV 证书通常以 **USB 硬件令牌**形式发放，私钥不可导出。GitHub Actions 的 runner 是虚拟机，**无法插入 USB 令牌**。所以在 CI 里签名只有三种可能：

1. **云 HSM**：证书商提供的云签名服务（如 DigiCert KeyLocker、Azure Key Vault 托管），CI 用 API 调用签名；
2. **云端签名服务**：SignPath 这类，把文件传上去签完取回；
3. **不在 CI 签**：CI 产出未签名安装包作为构建产物，发布时在本地机器用 USB 令牌手工签名再上传。

第 3 条最省事，代价是发布流程多一步人工。

## 四、Tauri 2 里怎么接

Tauri 有两套完全不同的签名，**不要混**：

| 用途 | 配置位置 | 作用 |
|---|---|---|
| Windows 代码签名（Authenticode） | `bundle.windows.certificateThumbprint` 或 `bundle.windows.signCommand` | 消除 SmartScreen 警告 |
| 应用更新签名（updater） | 环境变量 `TAURI_SIGNING_PRIVATE_KEY` | 让已安装的客户端信任自动更新包，与 Windows 警告无关 |

**`TAURI_SIGNING_PRIVATE_KEY` 不能消除 SmartScreen 警告**，这一点经常被搞混。

代码签名有两种接法：

```jsonc
// 方式 A：证书装在 runner 的证书存储里（云 HSM 或已导入的 pfx）
"bundle": {
  "windows": {
    "certificateThumbprint": "<证书指纹>",
    "digestAlgorithm": "sha256",
    "timestampUrl": "http://timestamp.digicert.com"
  }
}
```

```jsonc
// 方式 B：外部签名命令（SignPath、Azure Trusted Signing、自定义脚本都走这条）
"bundle": {
  "windows": {
    "signCommand": { "cmd": "signpath-sign", "args": ["%1"] }
  }
}
```

`%1` 由 Tauri 替换成待签文件路径。

## 五、这个仓库现在的状态

**未签名，但安装包已经能出。**

> **2026-12-10 决策（S-FE-10）**：**保持未签名**，Authenticode 作为"证书到位再做"
> 的后续项关闭，不再计入待修审计项。缓解：安装包只从本仓 release / CI artifact
> 分发，分发时附 SHA-256；Windows 会显示"未知发布者"，这是本决策的已知代价。
> 应用更新另有 minisign 校验（见第六节），与本项无关。

- `desktop/src-tauri/tauri.conf.json` 里没有 `certificateThumbprint` / `signCommand`；
- 本机 Windows 实测 `cd desktop && npm run build` 产出
  `soapbot_0.1.0_x64-setup.exe`（47.48 MiB），`installer.nsi` 把冻结后的后端写进
  `$INSTDIR\binaries\soapbot-backend.exe`；
- CI 有 `desktop-bundle` job（Windows runner，`workflow_dispatch` 触发；**tag 不会触发它，发布也不在 CI**），
  产出未签名安装包并上传 artifact。

**证书到位后要改的地方只有两处**，不需要动业务代码：

1. `tauri.conf.json` 的 `bundle.windows` 增加 `certificateThumbprint` 或 `signCommand`；
2. `desktop-bundle` job 增加「导入证书 / 调用签名服务」一步，密码放进 repository secret。

## 六、应用更新通道（minisign，与证书无关）

应用更新走的是**另一套**签名：Tauri updater 用 minisign 密钥验证更新包，与 Authenticode、SmartScreen 完全无关。它的作用是「已安装的客户端只接受自己签出的包」——没有它，任何能改 `latest.json` 的人都能让所有客户端装上一个任意程序。

### 密钥在哪里

| 东西 | 位置 | 是否入库 |
|---|---|---|
| 私钥 | `~/.soapbot/desktop-updater.key`（权限 0600） | **永不**。不进仓库、不进 CI secret、不进备份 |
| 公钥 | `desktop/src-tauri/tauri.conf.json` → `plugins.updater.pubkey` | 是，它本来就是公开的 |
| 签名 | 打包器产出的 `*.exe.sig`，随安装包一起发布 | 是，附加在 release 上 |

这条分工是刻意的：私钥只在发布者本机，CI 拿到一份仓库代码并不能伪造更新包。代价是**发布必须在本机做**，或者接受 CI 产物只是未签名的构建件。

### 本机发一版更新的步骤

版本号只写一次。`scripts/check_version_consistency.py` 会核对这个 `VERSION=` 与
`pyproject.toml` 等六处声明、以及 `CHANGELOG.md` 里对应的段落是否一致——它曾经不一致过
（一次合并把这里的命令悄悄改回了 0.1.0），所以照抄下面的命令不会再发出一个版本号对不
上的 `latest.json`。

```bash
# 0. 与 pyproject.toml 等六处声明一致
VERSION=0.1.2

# 1. 先把后端冻进安装包。安装包里的面板是 PyInstaller 打进去的那一份，不是仓库里
#    的——跳过这一步，发出去的就是上一版的面板配这一版的壳。
python desktop/sidecar/build.py

# 2. 带私钥打包（overlay 打开 createUpdaterArtifacts，缺密钥会直接失败而不是产出半套）
export TAURI_SIGNING_PRIVATE_KEY="$(cat ~/.soapbot/desktop-updater.key)"
cd desktop && npm run build -- --bundles nsis --config src-tauri/tauri.release.json && cd ..

# 3. 生成 latest.json（缺 .sig、版本对不上、包被截断都会拒绝生成）
python scripts/build_update_manifest.py \
  --artifact "desktop/src-tauri/target/release/bundle/nsis/soapbot_${VERSION}_x64-setup.exe" \
  --version "$VERSION" --notes "这一版改了什么"

# 4. 三个文件附加到同一个 release：安装包、.sig、latest.json
gh release create "v${VERSION}" \
  "desktop/src-tauri/target/release/bundle/nsis/soapbot_${VERSION}_x64-setup.exe" \
  "desktop/src-tauri/target/release/bundle/nsis/soapbot_${VERSION}_x64-setup.exe.sig" \
  "desktop/src-tauri/target/release/bundle/nsis/latest.json"
```

入口有三处，打开的是同一个独立的「更新」窗口：壳页面上的「检查更新」按钮、窗口菜单栏
的「帮助 → 检查更新」、托盘菜单项。**没有定时轮询**，而且检查只读取清单——要安装必须在
窗口里再点一次「下载并安装」。下载、校验签名、安装的每一步都显示在那个窗口里；它不会随
主窗口导航到面板而消失（更新界面曾经是壳页面上的一行状态，而壳的窗口一打开面板就换成
了远程页面，那一行没有人看得见）。验签失败停在「签名校验未通过」，不会安装。

`requireSignedVersion: true`：清单本身不签名，只有包签。这个开关要求签名里的版本号与
清单一致，否则改写清单就能做到「新版本号 + 旧包的合法签名」——一次能通过校验的降级。
它同时意味着**每个要发布的包都必须带版本号签名**：上面的 `npm run build` 会自动带上；
用别的工具手工签名时要加 `--app-version`。

自托管安装（安装包自带后端、由壳拉起）更新时，壳会在安装器启动前停掉自己拉起的后端：
安装器就地覆盖文件，而运行中的 exe 无法被打开写入，不停掉就会停在「Error opening file
for writing」。托管的安装（计划任务 / systemd）不受影响——壳不拥有那个后端。

这一步只有**壳自己发起**的更新才有。手动重装、以及由旧壳发起的应用内更新没有，所以安装器
也做同一件事：`src-tauri/windows/installer-hooks.nsh`（`bundle.windows.nsis.installerHooks`）
在 `PREINSTALL` 和 `PREUNINSTALL` 里结束后端。用的是原版安装器对主程序用的那套办法——把
`binaries\soapbot-backend.exe` 登记进 Restart Manager 会话，关掉占着这个文件的进程（onefile
sidecar 的引导进程和解释器，映像都是这个文件），不波及别的安装；按映像名结束则会波及。区别
只有一个：这一步不带提示。主程序仍然先由原版那句提示问过；在那一句上取消，后端不动。

### CI 没有私钥时会怎样

`desktop-bundle` job 检查 `TAURI_SIGNING_PRIVATE_KEY` 是否存在：没有就**不叠加** `tauri.release.json` 打包（产物可安装、可手动分发，但不是更新源），也不生成 `latest.json`，job 保持绿色。

**这个仓库不会把私钥放进 CI secret**——项目规则是凭据不入库、不上传，而一份能签更新包的私钥进了 CI，等于任何一次 workflow 改动都能伪造更新。代码里的环境变量分支只是让「将来换成独立发布账号」成为一次配置决定而不是改代码；真要走那条路，需要先改这条规则，并且接受上面的风险。

`scripts/check_desktop.py` 会检查公钥不是占位符、端点必须是 `https://github.com/Soa4P/soapbot/releases/…/latest.json`、`requireSignedVersion` 已开启、检查与下载设有超时、安装前会释放壳自己拉起的后端，所以「端点指到别人的仓库」「退回 http」「公钥忘配」都是红灯，不会拖到发布日才发现。

### 换密钥的约束

公钥写进了客户端，所以**换钥必须先发一版用旧钥签的新客户端**：那一版客户端认的是旧公钥，只能靠旧钥的包来更新到「认新公钥」的版本；换完再发用新钥签的下一版。顺序反了，老客户端会一直停在「下载失败」。

## 七、先不签名会怎样

可以接受。代价是具体的，不是抽象的：

| 影响 | 具体表现 |
| --- | --- |
| 用户第一次运行 | SmartScreen 全屏提示「Windows 已保护你的电脑」，要点「更多信息」→「仍要运行」 |
| 浏览器下载 | Edge/Chrome 可能提示「不常下载，可能有危险」，需要手动保留文件 |
| 某些杀软 | 未签名 + PyInstaller 打包的 exe 被误报的概率更高，可能需要加白 |
| 企业环境 | AppLocker / WDAC 组策略可能直接拦未签名 exe，这种情况必须先签名才能部署 |

不受影响：程序功能、面板访问、自动更新（见第六节，用独立密钥，与 Authenticode
无关）、CI 是否变绿、源码部署与 Docker 部署。

所以「先不申请证书」是合理的选择：先把安装包和双端链路跑通，等分发量上来再补签名。
届时代价不变——只改两处配置，不用重构。

## 八、如果只能选一条

按这个项目的形态（开源、无公司主体、要双端一键）：

1. **先申请 SignPath Foundation**（免费、云端、无需硬件令牌），审核通过后接 `signCommand`；
2. 审核不通过再考虑 **Certum 开源证书 + 本地人工签名**；
3. 两者都没有之前，保持「未签名 + 文档明示」，不要用自签名证书假装解决了问题——那只是把两次点击转移到「安装根证书」上，而且教用户信任任意根证书是更坏的安全习惯。
