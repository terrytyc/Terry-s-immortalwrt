# Terry's immortalwrt

用于自动化编译 ImmortalWrt 固件的个人项目。

- 目标设备：x86_64 软路由
- 仓库名称：`Terry-s-immortalwrt`
- 仓库可见性：私有

## 目录

```text
.github/workflows/  GitHub Actions 源码编译工作流
configs/           固件编译配置
scripts/           源码准备与固件配置脚本
files/             固件根文件系统覆盖文件
```

## 首次启动网络

新安装时，`eth0` 为 PPPoE WAN。首次启动加载网卡驱动后，系统会把识别到的 `eth1`、`eth2` 及后续编号的网口加入 `br-lan`。管理地址为 `192.168.1.254`，WAN 和 LAN 默认禁用 IPv6。

LAN 的权威 DHCPv4 从 `192.168.1.100` 到 `192.168.1.199` 顺序分配 100 个地址，租期 24 小时。dnsmasq 为本地网络提供 DNS 服务，本地域名为 `.lan`，关闭 DNS 缓存和 DNS 重绑定保护。DHCP 租约记录在 `/tmp/dhcp.leases`。

IPv4 启用 Full Cone NAT，`packet_steering` 为 `2`，软件和硬件流量卸载均关闭。保留配置的升级会沿用原有设置。

首次启动时，拨号配置会将凭据写入 `/etc/config/network`。本地文件 `files/etc/uci-defaults/99-terry-pppoe-local` 由 Git 忽略，GitHub Actions 从仓库 Secret `PPPOE_PROVISIONING_SCRIPT` 注入同一份配置。包含拨号凭据的固件仅保存在私有产物中。

## 编译固件

在仓库的 Actions 页面手动运行编译工作流。标准 Ubuntu Runner 会先清理可用空间并检查构建环境，然后从源码编译 x86/64 UEFI ext4 固件。编译使用官方 ImmortalWrt 25.12.2 固件基线、对应稳定 APK 源的官方软件包源码及指定的独立上游项目。

启动分区为 500 MiB，根分区为 8 GiB，`/tmp` 沿用系统按内存计算的 tmpfs 默认值。系统发行描述追加 `by Terry`。编译成功后，在该次运行的 Artifacts 中下载固件、校验文件和软件包清单。
