# 固件设置

[返回首页](../README.md) · [首启自动还原](#首启自动还原) · [软件更新](#软件更新) · [网络性能](#网络性能) · [故障排查](#故障排查)

## 全新安装

| 项目 | 通用固件默认值 |
| --- | --- |
| 启动与磁盘 | x86_64 UEFI，启动分区 500 MiB，ext4 根分区 8 GiB |
| SSH | Dropbear 默认仅监听 LAN 的 `22` 端口。通用固件不额外创建管理员 |
| WAN | `eth0`，PPPoE。未预置账号时需自行填写 |
| LAN | `eth1` 及后续网口加入 `br-lan`，管理地址 `192.168.1.254` |
| DHCPv4 | `192.168.1.100` 至 `192.168.1.199`，租期 24 小时 |
| 网络 | 开启 Full Cone NAT 和 IGMP snooping，关闭 IPv6、STP 和流量卸载 |
| WireGuard | 已安装内核模块、命令和 LuCI 协议支持，默认无隧道和入站规则 |

首次启动会等待网卡就绪。单网口设备只有空的 LAN 网桥，请先准备本地控制台。保留配置升级时，原有网络设置优先。

写入更大的硬盘后，系统会检查备用 GPT 的位置。自动迁移仅适用于原始分区布局、512 字节逻辑扇区且不超过 2 TiB 的磁盘。系统先备份分区表，再移动备用 GPT，剩余空间保持未分配。分区表备份在 `/root/gpt-before-first-boot/`。

## 首启自动还原

公开通用镜像不含还原程序或私人配置。已登记设备可在上传前由本地工具另行生成专用副本。**请备份原配置，只在对应设备刷入专用副本，并取消「保留配置」。**

1. **上传前**，工具按唯一短名或完整域名匹配私库中的完整域名目录，核对设备身份、WAN 永久 MAC、UCI 语法、DDNS、HTTPS、DNS 和 PassWall 全局节点。专用副本单独计算 SHA-256，默认上传后停止。
   - 首个 DDNS 服务须明确启用。AdGuard Home 与 uHTTPd 的 HTTP、HTTPS 监听不得冲突。AdGuard Home 省略 `port_https` 时使用 443，设为 0 可关闭该监听。接管 DNS 时应避开 53 端口。作为 dnsmasq 上游时须监听 `127.0.0.1` 或通配地址，重定向模式须监听通配地址。若客户端规则明确排除本机 dnsmasq，交付前会告警并继续。
   - AdGuard Home 核心更新计划可省略，缺省时沿用管理器默认设置。导入时若有 `no-auto` 标记，系统会保留停用状态，即使旧计划仍在。
   - PassWall 只核对首个 `global_rules` 的 Geo 目录 `/usr/share/v2ray/`。交付副本会将路径末尾统一为一个斜杠。
   - 可停用 ttyd，启用的实例仍需匹配证书。OpenAppFilter 图标和每周 fstrim 任务可省略，提供时仍校验文件和命令。
   - 其他网桥不能占用 WAN 网口 `eth0`。首启会把 `eth1` 及后续网口加入 `br-lan`，若模板已将这些网口分给其他接口或网桥，交付会停止。显式 VLAN 的下层接口可以与网桥共用。单网口设备重建网桥后若无保留端口，模板须明确启用 `bridge_empty`。仅当内核确认当前 MAC 为永久地址时，才允许用它代替网卡查询结果。
2. **首次启动**，系统核对全新安装标记、数据摘要和网卡身份，再恢复管理员登录、拨号和本地配置。还原版的两个管理员账户均拥有 root 权限，沿用原设备的管理密码。SSH 登录策略、端口和公钥取自还原配置，重启后按该配置连接。
3. **网络就绪后**，系统确认 WAN 在线、DNS 可用且校时完成，重新申请 ACME 证书。首次申请和最多两次重试共用 40 分钟，含重试前的等待。只有本轮留下的申请文件可以继续使用，遇到旧签发目录、残留证书或异常链接时停止。
4. **证书验证通过后**，系统写入 Web 服务配置，依次尝试启用 AdGuard Home 和 PassWall，分别最多等待 60 秒和 90 秒。两个阶段使用不同的域名检查本地 DNS，各有一个备用域名。PassWall 还会间隔 5 秒两次核对同一代理进程及监听端口。支持 FakeDNS，此检查不能证明代理出口或远端 DoH 可用。
5. **配置还原完成后**，系统删除一次性启动项和临时数据，重启一次。AdGuard Home 和 PassWall 即使都启动失败或检查超时，也只记录告警。重启后请分别核实 DNS 和代理状态。身份核验、配置写入、证书验证等关键步骤失败时仍会停止，已写入的配置可能保留。登录文件安装失败时尝试恢复原账户和 SSH 公钥。若重启请求失败，失败阶段记为 `reboot`。

专用镜像含拨号凭据，还原版另含私人配置和管理员密码哈希。请勿上传至公开仓库、Release、工单或群聊。

## 软件更新

- **PassWall** 预装主包和简体中文包，两者都使用 `@passwall` 来源标签。主包和中文包都有更新时，在 LuCI 升级主包并保留默认勾选的翻译包即可。`apk upgrade --available` 可能造成降级。
- **Geo 数据** 取自 Loyalsoldier 的 [GeoIP](https://github.com/Loyalsoldier/geoip/releases/latest) 和 [GeoSite](https://github.com/Loyalsoldier/v2ray-rules-dat/releases/latest)。每次正式组装都会重新获取并校验，文件位于 `/usr/share/v2ray/`。组装时用同一份数据重建 PassWall 的中国 IPv4、IPv6、GFW 和中国域名列表，再从最终镜像逐一读回比对。个人规则目录 `/etc/passwall/rules/` 保持不变。
- **AdGuard Home** 在通用固件首启时离线安装核心，默认停用。首次启用前，在「服务 → AdGuard Home → 核心管理」确认核心、修改初始密码并设置 DNS 集成方式。管理器和中文包可从 LuCI 升级，核心单独更新。
- **OpenAppFilter** 的应用、内核模块和翻译包随固件更新。首页的总流量来自 WAN，分设备统计来自 LAN 网桥，两个口径不能直接相加。突然断电可能丢失最近 15 分钟的统计。
- **LuCI** 的「系统 → 软件包」根据 APK 模拟升级结果展示可更新项。APK 钩子比较安装前后的文件元数据，仅检查受影响的 LuCI 调度器、PushBot、OpenAppFilter、软件包管理或 nlbwmon。修复写入或输出校验失败时，下一次 APK 事务会对失败的组件补试一次。缺少可用的事务记录时执行完整检查，无法识别的新版本保留上游文件。可运行 `lua /usr/libexec/terry-luci-fixes --check` 只读检查所有修复。

### PassWall 软件源暂时不可用

如果其他软件包也无法更新，先运行 `terry-passwall-feed status`。需要暂停远程源时，运行 `terry-passwall-feed offline` 和 `apk update`。恢复后运行 `terry-passwall-feed online` 和 `apk update`。离线索引仅用于保留已安装包的来源信息，不能重装或升级 PassWall。

## 网络性能

在「网络 → 网络性能优化」选择搭配，点击「保存并应用」。建议从实测稳定上行带宽的 90% 开始调节 CAKE，避免与 SQM 同时管理同一接口。上传和下载分别设置，填 `0` 表示该方向不限速。

| 搭配 | 拥塞控制 | 默认队列 | WAN 整形 |
| --- | --- | --- | --- |
| 日常均衡（默认） | CUBIC | FQ-CoDel | 关闭 |
| 代理优先 | BBR | FQ | 关闭 |
| 多人低延迟 | CUBIC | FQ-CoDel | CAKE |
| 代理与多人 | BBR | FQ | CAKE |

TCP 和 Core 收发缓冲区上限默认 32 MiB，Core 默认值跟随上限。TCP 参数影响本机和代理建立的连接，普通转发连接由两端控制。应用失败时先排除队列冲突，或切回「日常均衡」。

## 故障排查

| 检查项 | 在设备上查看 |
| --- | --- |
| 自动还原失败阶段 | `logread -e terry-restore`，后台阶段另见 `/etc/terry-restore.pending/failed`。早期校验失败会等日志服务启动后记录 |
| 磁盘检查 | `logread -e terry-gpt` |
| LuCI 升级后页面异常 | `lua /usr/libexec/terry-luci-fixes --check` 和 `logread -e terry-luci` |
| OAF 实时流量 | `/etc/init.d/terry_oaf_rates status` |
| 带宽监控 | `logread -e terry-nlbwmon` |
| Intel CPU 微码 | `dmesg \| grep -i microcode`。启动时按型号加载，BIOS 保持不变 |
