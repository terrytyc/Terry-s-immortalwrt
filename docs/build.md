# 构建与维护

[返回首页](../README.md) · [构建记录](https://github.com/terrytyc/Terry-s-immortalwrt/actions) · [固件配置](../configs/x86-64.config) · [离线自检](#离线自检)

## 选择打包方式

> [!WARNING]
> GitHub Actions 的 PPPoE 输入框是普通文本参数。手动打包时将两项留空，刷机后在 LuCI 设置拨号。只填一项会在编译前停止。

| 入口 | 操作 |
| --- | --- |
| [一键更新源码并编译](https://github.com/terrytyc/Terry-s-immortalwrt/actions/workflows/build-router.yml) | 选择 `main`，留空拨号和提交校验栏 |
| [Windows 启动脚本](../Start-Build.cmd) | 安装 GitHub CLI 并登录有写入权限的账户。脚本先查询在途任务，已有任务时返回链接 |
| 已配置的 Codex Cloud 环境 | 「打包，不上传」只生成并核对通用固件。「打包」在验收通过后准备并上传专用副本。只有明确要求刷机时才继续[刷入和验收](../.agents/skills/terry-immortalwrt/references/flash.md)。「查打包进度」只查询现有任务 |

如需在自己的仓库运行工作流，请先配置 Actions Secret `PACKAGE_CHECKPOINT_KEY`。使用 32 个随机字节的十六进制表示，供软件包检查点加密与验证使用。密钥只保存在 Secrets 中。

## 构建与验收

正式打包先查询 [ImmortalWrt 最新稳定版](https://downloads.immortalwrt.org/.versions.json) 和第三方上游，再按输入指纹判断哪些阶段可以复用。

| 阶段 | 主要内容 |
| --- | --- |
| 工具链与内核 | 固定源码、依赖和内核版本，构建主机工具、交叉工具链和内核 |
| LLVM | 构建 Rust 需要的 x86 后端。直接复用 Rust 时可跳过 |
| Rust | 构建编译器、Cargo 和 musl 标准库 |
| 软件包与固件 | 恢复或编译软件包，校验 APK 来源和依赖，更新 Geo 文件及 Intel 微码，组装镜像 |

内核模块与内核一起构建。LuCI 运行时使用同一稳定 feed 提交。中文包由上游根据语言选项自动选择，验收时按实际配置核对固件清单。

- AdGuard Home 管理器没有其他编译目标依赖时，检查点只保存两包的安装清单和依赖信息。组装和预编译验收时直接使用本次锁定的签名主包和中文包。仅版本或应用内容更新可以复用整套编译结果，仍须校验签名、摘要、版本、架构和依赖。
- 其他符合条件的独立 LuCI 应用更新翻译、静态资源或已有的启动脚本、后台文件时，只重编对应源码包。依赖关系、构建选项或 ABI 不兼容时重新编译。**版本号相同也要核对输入。**

发布前检查 GPT、EFI 和 ext4。单口、双口、四口 UEFI 虚拟机都验证启动和网络。双口额外检查 LuCI、软件源、翻译和应用，四口测试大盘 GPT 迁移。每次通用镜像验收还会使用两份隔离副本，一份验证模拟拨号和重启后的配置保留，另一份验证首启还原。验收失败会停止发布。

## 下载与核对

从正式运行的摘要打开下载链接，或在 [Releases](https://github.com/terrytyc/Terry-s-immortalwrt/releases?q=terry-ci-firmware) 中查找 `terry-ci-firmware-` 开头的发布。固件和编译检查点都可能标为 Pre-release，请按名称区分。

| ZIP 内的文件 | 用途 |
| --- | --- |
| `terry-immortalwrt-<版本>-x86_64_ext4_efi-<日期>.img.gz` | 压缩磁盘镜像，日期按北京时间计算 |
| `SHA256SUMS` | 解压 ZIP 后，在该目录运行 `sha256sum -c SHA256SUMS` |
| `source-versions.txt`、`apk-origins.json` | 核对源码提交、第三方组件及 APK 版本与来源 |
| `component-changes.md`、`intel-ucode.tsv` | 查看与上次发布的差异及微码覆盖范围 |

正式固件仅保留最新一份验证通过的 Release。请保留对应的 Actions 运行记录。删除记录后，ZIP 仍可下载，但组件对比和自动清理都会跳过这份发布。发布失败时，保留上一份有效 Release，备用 Actions 产物由 GitHub 在 7 天后自动清理。专用镜像另算 SHA-256，以交付时的校验值为准。

## 定时任务与检查点

以下时间均为北京时间。定时任务由 GitHub Actions 执行。

| 时间 | 行为 |
| --- | --- |
| 每周五 03:17 | [检查上游并预编译](https://github.com/terrytyc/Terry-s-immortalwrt/actions/workflows/prebuild.yml)，按需更新四项长期检查点 |
| 其他日期 03:17 | 盘点检查点。周五漏跑、检查点缺失或满 25 天时补查或补编 |
| 每天 11:23 和正式构建成功后 | [清理存储](https://github.com/terrytyc/Terry-s-immortalwrt/actions/workflows/cleanup-storage.yml)，手动运行可选择仅预览 |

正式任务运行或排队时，预编译让行。预编译只验证检查点和软件包，不组装或发布固件。

- 源码快照用于同一轮构建，最多保留 **7 天**。工具链与内核、LLVM、Rust、软件包各保留最近一份有效检查点，**满 25 天安排刷新，最长保留 30 天**。复用不延长有效期。
- 盘点、轮换和每周验收仅认可当前提交或其兼容的祖先提交。工作流按阶段核对保存作业、提交、运行编号、尝试次数和 SHA-256。各阶段可以来自不同运行。未过期只代表仍可参与匹配，实际命中以运行摘要为准。
- 后续成功构建保存并确认替代产物后，才会提前清理已确认无法复用的失败缓存。仍支持重试的产物会保留。清单不完整或来源不明时暂停清理。
- 每次删除 Actions 产物或一组 Release 与标签前，清理任务都会确认远端 `main` 仍指向本次检出的提交。分支变化或查询失败时，停止余下的删除，等待下一次清理重新盘点。仅预览时不执行这项复核，也不删除任何内容。
- 预编译失败或源码快照已失效时，选 **Re-run all jobs**。正式组装遇到 APK 或 Geo 下载中断，若已保存可复用的软件包，可在下载源恢复后重试同一次运行的失败作业。

## 离线自检

离线串联测试使用虚构数据，覆盖首次登录、拨号、网络默认值、还原服务、证书验证和重启后的防重复执行。服务和设备操作由模拟程序代替。正式构建的 QEMU 还原验收会在无外网的虚拟机中运行镜像自带的 UCI 和 procd，检查虚构登录数据、拨号信息、LAN、DHCP 和防火墙，确认还原程序进入等待 WAN 的阶段。测试不读取私库、不申请真实证书，也不将测试磁盘放入发布包。

[固件修复脚本自检](https://github.com/terrytyc/Terry-s-immortalwrt/actions/workflows/check-fixes.yml) 可单独运行，不生成固件。云端 Linux 环境缺少依赖时先运行 [setup-cloud.sh](../scripts/setup-cloud.sh)，准备好依赖后在仓库根目录执行以下命令。

```bash
PATH="$HOME/.local/bin:$PATH" env -u ID_RSA -u VPS_SSH -u VPS_SSH_PASSPHRASE -u GH_DEBUG \
  PYTHON=/usr/bin/python3 bash scripts/test-firmware-fixes.sh
```

部分用例需要 apk-tools v3、干净的 apk-tools 3.0.5 源码或 PowerShell。可用 `TERRY_TEST_APK_SOURCE` 指向已解压的源码目录。缺少这些依赖时，对应用例会标为跳过。
