# Terry's immortalwrt

用于自动化编译 ImmortalWrt 固件的个人项目。

- 目标设备：x86_64 软路由
- 仓库名称：`Terry-s-immortalwrt`
- 仓库可见性：私有

## 一键更新源码并编译

打开 [GitHub 一键编译](https://github.com/terrytyc/Terry-s-immortalwrt/actions/workflows/build-router.yml)，选择 **Run workflow**，在 `main` 下填写 **PPPoE 账号** 和 **PPPoE 密码**，点击运行。成功后在运行页的 **Artifacts** 下载私有固件，有效期 7 天。

在本机也可以双击 [Start-Build.cmd](Start-Build.cmd)。窗口调用同一个工作流，提交后可打开本次运行链接。Windows 入口可复用已登录的 GitHub CLI 或 Git 凭据管理器。在新电脑上使用此窗口，需先安装 GitHub CLI 并登录有权运行该工作流的账户。

每次点击都会重新读取 ImmortalWrt 官方公布的最新稳定版本及该版 APK 源对应的源码提交，并更新选定的第三方软件源码。固件包里的 `source-versions.txt` 记录本次使用的版本和提交。[官方版本信息](https://downloads.immortalwrt.org/.versions.json)

PPPoE 账号、密码作为本次私有工作流的普通输入随运行记录保存，固件也含有这组拨号信息。各次编译独立使用自己的输入。

## 首次启动网络

新安装时，`eth0` 为 PPPoE WAN。首次启动加载网卡驱动后，系统会把识别到的 `eth1`、`eth2` 及后续编号的网口加入 `br-lan`。管理地址为 `192.168.1.254`，WAN 和 LAN 默认禁用 IPv6。

`br-lan` 开启 IGMP snooping，关闭 STP，允许创建空桥（`bridge_empty=1`）。静态 LAN 接口开启强制连接（`force_link=1`），无 LAN 端口连线时也会配置管理地址。

LAN 的权威 DHCPv4 从 `192.168.1.100` 到 `192.168.1.199` 顺序分配 100 个地址，租期 24 小时。dnsmasq 为本地网络提供 DNS 服务，本地域名为 `.lan`，关闭 DNS 缓存和 DNS 重绑定保护。DHCP 租约记录在 `/tmp/dhcp.leases`。

IPv4 启用 Full Cone NAT，`packet_steering` 为 `2`，软件和硬件流量卸载均关闭。保留配置的升级会沿用原有设置。

首次启动时，拨号配置会将该次构建的凭据写入 `/etc/config/network`。保留现有网络配置的升级会沿用原有设置。

全新安装后，在 LAN 打开 `http://192.168.1.254`，使用 `root` 登录 LuCI，密码栏留空。保留配置升级会沿用已有管理密码。

## 编译固件

各阶段使用 GitHub 标准 Ubuntu Runner。源码编译前会清理磁盘并确认至少有 25 GiB 可用空间。恢复 Rust 或 LLVM 时，若 Runner 已有解压工具和至少 8 GiB 可用空间，就直接恢复。需要沿用仓库里预设的 `PPPOE_PROVISIONING_SCRIPT` 时，也可以在 **Actions → Build ImmortalWrt → Run workflow** 选择 `main`，直接运行。

| 阶段 | 编译内容 | 传给下一阶段的内容 |
| --- | --- | --- |
| 工具链与内核 | 按最新稳定版和对应 APK 源解析软件包，下载源码，编译主机工具、交叉工具链和 x86/64 内核 | 准备好的源码和构建目录 |
| LLVM | 从 Rust 发布源码编译 x86 后端 | 已安装的 LLVM 和编译完成标记 |
| Rust | 使用上述 LLVM 编译 Rust 编译器、Cargo 和 musl 标准库 | 已安装的 Rust 工具链和 OpenWrt 构建标记 |
| 软件包与固件 | 从源码编译选中的软件包，注入本次拨号配置，组装 UEFI ext4 镜像 | 固件、SHA-256 校验文件、软件包清单和源码版本记录 |

发布前会对实际镜像执行 ext4 只读检查，再用单网口、双网口和四网口 UEFI 虚拟机分别做首次启动测试。单网口验证空桥和管理地址，双网口和四网口验证 LAN 成员。每种拓扑都会检查网桥设置、拨号配置、DHCP、IPv6、APK 源，并实际以 `root` 空密码登录 LuCI。任一验收失败，本次运行会停止发布。

中间产物名称以 `checkpoint-` 开头，在私有仓库中保留 1 天。有效期内可在原运行页选择 **Re-run failed jobs**，继续使用已成功阶段的产物。若所需产物已过期，重新运行整个流程。最终产物名为 `immortalwrt-x86-64-uefi-<YYYY-MM-DD>-<运行编号>`，保留 7 天。日期取打包时的北京时间，压缩镜像文件名也包含同一天的日期，包内 `SHA256SUMS` 可直接校验。重跑生成的产物会追加 `-attempt-<尝试编号>`。

每次构建都会先解析最新源码并生成实际编译配置，再自动检查本仓库 `main` 上仍然有效的工具链、LLVM、Rust 和软件包。首次源码编译完成后，流程在写入拨号凭据前保存 APK 和镜像组装所需文件，生产该检查点的固件通过验收后，后续构建才会选用它。

仅更改拨号凭据或首次启动的网络默认参数时，可以复用已编译的软件包。流程会将本次输入写入新镜像，并重新执行全部验收。软件包检查点缺失时从源码编译。如果恢复、组装或验收失败，流程会从干净的工具链重编一次。已复用的软件包沿用原检查点的到期时间。

启动分区为 500 MiB，根分区为 8 GiB，`/tmp` 沿用系统按内存计算的 tmpfs 默认值。系统发行描述追加 `by Terry`。编译成功后，可在该次运行的 **Artifacts** 中下载固件。
