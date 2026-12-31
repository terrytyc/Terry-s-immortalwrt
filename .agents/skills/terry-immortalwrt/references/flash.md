# 刷机与自动还原验收

**仅在用户明确要求实际刷机时执行。** 打包、上传、询问刷机方法或修改本技能都不触发刷写。已明确授权且预检通过就直接执行，无需重复确认。提前告知会断网、整盘写入且不保留旧配置。用户要求保留配置或保留额外分区时停止，此流程不能满足该要求。

## 刷前核对

1. 依据[上传验收](router.md#新固件上传)记录确定目标、构建运行与提交、镜像类型、远端绝对路径、字节数及完整 SHA-256。还原版还须核对私库版本，使用**上传后的专用镜像摘要**。不得按文件日期、名称前缀或公开原包摘要猜选。通用版和仅拨号版没有还原程序，不能替代还原版。
2. 按[连接规则](router.md)使用 `router_ssh.connection`，经 Tailscale 和 VPS 跳板连接，两端验证 `root`、`id -u` 为 `0`。还原版用交付时的完整域名和 `profile_store.verify_target` 核对 WAN、DDNS、ACME 和设备身份。仅在内存中保留刷前网卡标识用于回连比对。记录刷前启动时间、系统版本、证书和还原程序状态，供同版本重刷时区分新旧系统。
3. 由 `/proc/self/mountinfo`、`/sys/dev/block` 和升级脚本的 `export_bootdevice`、`export_partdevice` 交叉确认写入目标。核实 x86_64 UEFI、启动和根分区同盘、磁盘可写且容量足够。对照[镜像布局](../../../../scripts/normalize-image-gpt.py)核对主备 GPT、扇区、分区起止和类型。当前布局为 512 字节逻辑扇区、BIOS 引导区、500 MiB EFI 和 8 GiB ext4 根分区。允许磁盘尾部未分配空间。发现额外分区、交换区占用、布局异常或无法确认目标时停止。
4. 在同一连接中，把 `image` 设为核实过的 `/root/` 下单个 `.img.gz` 普通文件，拒绝符号链接。复查属主为 root、权限为 `0600`，核对长度、SHA-256 和 `gzip -t`，确认交付时 GPT 与 ext4 均已验收。确认没有其他升级任务，`/tmp` 有足够空间存放压缩镜像和升级工作文件，`/tmp/sysupgrade.img` 不存在（包括断链）。检查本机 `sysupgrade -h` 支持以下参数。上游有些版本要求 `-u` 时存在 `/rom/`，即使同时用了 `-n` 也会先检查。

## 预检和刷写

先在路由器执行试运行，检查退出码和诊断。任何校验失败、参数不支持、分区变化提示或异常警告都停止，不加 `-F`，不擅自删参数。

```sh
umask 077
sysupgrade -T -u -p -n "$image"
```

预检通过后复核源文件摘要及升级工具生成的 `/tmp/sysupgrade.img` 副本与交付记录一致。记录开始时间，在同一会话直接执行一次。

```sh
sysupgrade -u -p -n "$image"
```

- `-u` 跳过备份中与 `/rom` 相同的文件，`-p` 不沿用原分区表，`-n` 不保留配置。还原数据来自专用镜像。
- 让 `sysupgrade` 自行复制镜像、断开 SSH 和重启。不要另建临时镜像、设置退出清理钩子、手动断开或追加重启。SSH 退出后第二阶段仍要读取镜像，提前删除可能导致只重启、未刷入。
- 收到升级启动提示、SSH 返回 255 或超时均不能证明写入成功。交接后只读跟踪。断线、结果不明或旧系统重新上线时都不要自动重发命令。

## 跟踪首启

[还原程序](../restore/usr/libexec/terry-restore-worker)先恢复本地配置，待 WAN、DNS 和校时就绪后申请新证书，验证通过后依次启用 AdGuard Home 和 PassWall，清理一次性数据并再重启一次。启动就绪、网络、ACME、两个服务的等待上限分别为 3 分钟、5 分钟、40 分钟、60 秒、90 秒。另计写盘、配置复制和两次启动时间。

首启阶段 SSH 可能只在 LAN 可用。通过原跳板定期检查域名解析和管理入口，允许拨号地址变化和 DDNS 延迟。仅为验收建立新连接，重新验证两端身份及原设备标识。按[连接规则](router.md)处理主机公钥变化。不要因暂时离线就重启、修改防火墙或重复刷写。

## 回连验收

| 检查项 | 通过依据 |
| --- | --- |
| 新系统和磁盘 | 对照本次构建、启动时间和交付文件确认新系统，不能只看版本号。核对 UEFI、根分区可读写、主备 GPT 校验及分区边界。大盘发生备用 GPT 迁移时检查 `/root/gpt-before-first-boot/verified` 和盘尾备用表，允许保护性 MBR 和 GPT 位置字段变化。 |
| 自动还原 | 核对交付版本的 `terry-restore-early`、`terry-restore-files`、`terry-restore-worker` 摘要。确认 `/etc/terry-restore.bin`、`/etc/terry-restore.pending` 和 `/etc/rc.d/S99terry_restore`（包括断链）均已清除。确认新证书在刷机开始之后、本次启动之前落盘，结合启动记录核实二次重启。不要用可能回溯的证书生效时间代替落盘时间。 |
| 登录和网络 | 核实 SSH 登录、两名预期管理员的权限和密码哈希一致性，仅在设备内比较。核对实际 LAN 地址、`br-lan` 端口、PPPoE 在线、校时和 DDNS 解析与 WAN 一致。 |
| ACME 和 LuCI | 核对新证书落盘时间、域名、有效期、信任链、密钥匹配及 HTTPS 实际提供的证书。用域名和 LAN 地址验证 TLS。若返回 403，须同时确认 `X-LuCI-Login-Required` 和登录表单，不能将任意 403 当作成功。 |
| DNS 和代理 | 核对 AdGuard Home、PassWall 的启用和运行状态，检查 DNS 集成。按还原程序的 `both_ready` 逻辑，间隔 5 秒两次确认同一全局代理实例监听同一重定向端口，每次本地 DNS 能解析 `www.cloudflare.com` 或 `downloads.immortalwrt.org` 中的任一个即可。允许 FakeDNS，解析成功不能证明代理出口或远端 DoH 已验证。 |
| 规则和统计 | 确认 PassWall 使用 `/usr/share/v2ray/`，其中 `geoip.dat` 和 `geosite.dat` 非空。`/usr/share/passwall/rules/` 下的 `chnroute`、`chnroute6`、`gfwlist` 和 `chnlist` 均应非空。检查 OAF 规则和 `terry_oaf_rates` 的统计更新。 |

若用户指定其他镜像，只验收适用项目，不声称已自动还原。失败时保留现场，检查 `logread -e terry-restore` 和 `/etc/terry-restore.pending/failed`，早期校验失败可能只有日志。超过合理等待时间仍无法回连时报告最后可确认的阶段，必要时由 LAN 核实。不要自行重跑还原、重签或重启。

按北京时间分别汇报刷写、还原、重启和服务验收结果，注明实际账户、UID、未验证项及异常。区分实时观测与根据文件时间、`/proc/stat` 的 `btime` 或运行时长推断的时间。只报告脱敏结论，不输出原始日志、私有配置或凭据。
