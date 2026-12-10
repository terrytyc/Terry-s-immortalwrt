# Terry's immortalwrt

用于自动化编译 ImmortalWrt 固件的个人项目。

- 目标设备：x86_64 软路由
- 仓库名称：`Terry-s-immortalwrt`
- 仓库可见性：私有

## 一键更新源码并编译

在 Windows 上双击 [Start-Build.cmd](Start-Build.cmd)，输入 **PPPoE 账号** 和 **PPPoE 密码**，点击 **更新源码并编译**。窗口会给出本次运行的链接。提交成功后可以关闭窗口，编译继续在 GitHub 上运行。成功后在运行页的 **Artifacts** 下载私有固件，有效期 7 天。

入口使用本机已登录的 GitHub CLI，或复用 Windows Git 凭据管理器中已有的 GitHub 登录。在新电脑上先安装 GitHub CLI，并用拥有该私有仓库 Actions 和 Secrets 写权限的账户执行一次 `gh auth login`。

每次点击都会重新读取 ImmortalWrt 官方公布的最新稳定版本及该版 APK 源对应的源码提交，并更新选定的第三方软件源码。固件包里的 `source-versions.txt` 记录本次使用的版本和提交。[官方版本信息](https://downloads.immortalwrt.org/.versions.json)

账号和密码通过 GitHub CLI 写入本次运行专用的 Actions Secret。工作流参数只传请求编号，多个构建可以使用不同的拨号账号。窗口在后续提交时清理超过 7 天且无活动运行的本工具凭据。固件本身含有拨号信息，请按私有文件保管。

## 首次启动网络

新安装时，`eth0` 为 PPPoE WAN。首次启动加载网卡驱动后，系统会把识别到的 `eth1`、`eth2` 及后续编号的网口加入 `br-lan`。管理地址为 `192.168.1.254`，WAN 和 LAN 默认禁用 IPv6。

LAN 的权威 DHCPv4 从 `192.168.1.100` 到 `192.168.1.199` 顺序分配 100 个地址，租期 24 小时。dnsmasq 为本地网络提供 DNS 服务，本地域名为 `.lan`，关闭 DNS 缓存和 DNS 重绑定保护。DHCP 租约记录在 `/tmp/dhcp.leases`。

IPv4 启用 Full Cone NAT，`packet_steering` 为 `2`，软件和硬件流量卸载均关闭。保留配置的升级会沿用原有设置。

首次启动时，拨号配置会将该次构建的凭据写入 `/etc/config/network`。保留现有网络配置的升级会沿用原有设置。

## 编译固件

每个编译阶段使用独立的 GitHub 标准 Ubuntu Runner，先清理磁盘，并检查至少有 25 GiB 可用空间。需要沿用仓库里预设的 `PPPOE_PROVISIONING_SCRIPT` 时，也可以在 **Actions → Build ImmortalWrt → Run workflow** 选择 `main`，留空请求编号。

| 阶段 | 编译内容 | 传给下一阶段的内容 |
| --- | --- | --- |
| 工具链与内核 | 按最新稳定版和对应 APK 源解析软件包，下载源码，编译主机工具、交叉工具链和 x86/64 内核 | 准备好的源码和构建目录 |
| LLVM | 从 Rust 发布源码编译 x86 后端 | 已安装的 LLVM 和编译完成标记 |
| Rust | 使用上述 LLVM 编译 Rust 编译器、Cargo 和 musl 标准库 | 已安装的 Rust 工具链和 OpenWrt 构建标记 |
| 软件包与固件 | 从源码编译选中的软件包，从 Actions Secret 注入拨号配置，组装 UEFI ext4 镜像 | 固件、SHA-256 校验文件、软件包清单和源码版本记录 |

发布前会对实际镜像执行 ext4 只读检查，再用双网口和四网口 UEFI 虚拟机分别做首次启动测试，检查网桥、拨号配置、DHCP、IPv6、APK 源等设置。一键提交的账号和密码会在虚拟机内核对。任一验收失败，本次运行会停止发布。

中间产物名称以 `checkpoint-` 开头，在私有仓库中保留 1 天。有效期内可在原运行页选择 **Re-run failed jobs**，继续使用已成功阶段的产物。若所需产物已过期，重新运行整个流程。最终固件产物名为 `immortalwrt-x86-64-uefi-<运行编号>`，保留 7 天。重跑生成的固件会追加 `-attempt-<尝试编号>`。

修复后续步骤时，可在 `main` 手动启动新运行，用先前运行的网址末尾数字指定中间产物。填写 `reuse-toolchain-run-id` 会复用那次解析的稳定源码、交叉工具链和内核。若那次运行也已编好 Rust，填写 `reuse-rust-run-id` 会同时复用两套工具链，跳过 LLVM 和 Rust 编译。工作流会核对来源、编译输入和产物有效期。两项均留空会从头编译。

启动分区为 500 MiB，根分区为 8 GiB，`/tmp` 沿用系统按内存计算的 tmpfs 默认值。系统发行描述追加 `by Terry`。编译成功后，可在该次运行的 **Artifacts** 中下载固件。
