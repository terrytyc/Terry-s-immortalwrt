# Terry's immortalwrt

用于自动化编译 ImmortalWrt 固件的个人项目。

- 目标设备：x86_64 软路由
- 仓库名称：`Terry-s-immortalwrt`
- 仓库可见性：公开

## 手机使用 Codex Cloud

在手机的 Codex 中选择云环境 **Terry-s-immortalwrt**，新建任务并指定本仓库。电脑可以关机。

通过项目技能 [`$terry-immortalwrt`](.agents/skills/terry-immortalwrt/SKILL.md) 打包时，Codex Cloud 在验收成功后默认将本次 `.img.gz` 镜像上传到路由器 `/root/`，核对 SHA-256 后停止，不刷机、不重启。需要跳过传输时说「打包，不上传」。直接在 GitHub 启动工作流只发布产物，不接触路由器或 SSH 私钥。

| 发给 Codex 的指令 | 执行内容 |
| --- | --- |
| 调整配置并自检 | 修改代码，运行测试。PR 和主分支代码变更只触发自检。 |
| 验证云端入口 | 检查软件包检查点密钥格式，调度自检，不出包。 |
| 打包 | 使用已合入 `main` 的版本，通过 VPS 读取路由器当前 WAN 的 PPPoE 账号和密码，调度一次「一键更新源码并编译」。读取失败就停止。 |
| 打包，不预置拨号账号和密码 | 通过一次性请求分支调度 Build ImmortalWrt，不读取路由器拨号设置。 |
| 查打包进度 | 返回已有运行链接和当前阶段，不重复调度或上传。 |

默认打包直接返回[一键编译](https://github.com/terrytyc/Terry-s-immortalwrt/actions/workflows/build-router.yml)的正式运行链接。上传时若同名文件内容相同则跳过，内容不同则给新文件加上运行编号和尝试次数，保留旧文件。

[云端请求](https://github.com/terrytyc/Terry-s-immortalwrt/actions/workflows/cloud-request.yml)仅用于验证入口或明确要求不预置拨号的打包。仓库所有者从当前主分支创建专用临时分支，GitHub Actions 校验身份和提交后调度，随后删除未被改动的请求分支。如果请求因主分支前进而失败、超时或被取消，清理工作流会复核原请求、最近一次同名运行和分支提交，仅回收仍指向原提交的请求分支。正式进度见 [Build ImmortalWrt](https://github.com/terrytyc/Terry-s-immortalwrt/actions/workflows/build.yml)。详见 [Codex 操作说明](AGENTS.md)。

## 一键更新源码并编译

有仓库写入权限的用户可打开 [GitHub 一键编译](https://github.com/terrytyc/Terry-s-immortalwrt/actions/workflows/build-router.yml) 或 **Build ImmortalWrt**，选择 **Run workflow** 和 `main`，手动运行时将可选的提交校验栏留空。验收成功后从运行摘要下载固件。成品优先发布到 GitHub Release，发布失败时才上传 Actions 产物。

两个正式打包入口共用并发组，新的请求排队等待，正在运行的构建不会被中断。两个表单均只用当次输入。**PPPoE 账号和密码都留空时不预置凭据**，WAN 仍使用 PPPoE。只填一项会在编译前报错。不会读取旧仓库拨号设置。**填写的值会随运行记录保存，并写入可公开下载的固件。** 这也适用于 Codex Cloud 传入的路由器配置。

在本机也可以双击 [Start-Build.cmd](Start-Build.cmd)。窗口调用同一个工作流，提交后可打开本次运行链接。Windows 入口可复用已登录的 GitHub CLI 或 Git 凭据管理器。在新电脑上使用此窗口，需先安装 GitHub CLI 并登录有权运行该工作流的账户。

每次点击都会重新读取 ImmortalWrt 官方公布的最新稳定版、该版发布的 APK 和对应的源码提交。指定的第三方项目按已发布的版本选择 APK 和源码。固件包里的 `source-versions.txt` 记录源码版本与提交。[官方版本信息](https://downloads.immortalwrt.org/.versions.json)

组装固件时优先采用官方稳定仓库和指定上游 Release 中兼容的 APK。流程按带 ABI 后缀的实际包名核对依赖，校验官方签名索引、文件哈希和架构。离线求解时优先满足已选的 PassWall 发布包和 AdGuard Home 管理器，冲突的可选升级保留本地版本。镜像验收会读取 ext4 分区里的 APK 安装数据库，归档中的 `apk-origins.json` 列出每个已安装包的版本、来源和 SHA-256。

| 组件 | 选择和校验规则 |
| --- | --- |
| 内核、kmod、工具链、定制系统包 | 内核来自 ImmortalWrt 稳定标签，模块与内核一起构建。保留本次构建的 `base-files`、`libc` 和密钥包。 |
| LuCI 运行环境 | `luci-base`、`luci-mod-*`、`luci-lib-*`、协议模块、兼容层、Lua 运行时和基础翻译使用同一次稳定 feed 提交。官方 APK 必须与各自配方版本、架构、依赖一致，缺少匹配包时使用当前源码包。选包和镜像验收都会检查提交号。 |
| 其他基础组件 | ubus、rpcd、ucode、uhttpd、BusyBox、OpenSSL 和 dnsmasq 等优先采用兼容的稳定 APK。需要本地补丁的模块单独处理。 |
| AdGuard Home 管理器 | 固件选择[稳定发布](https://github.com/terrytyc/luci-app-adguardhome/releases/latest)中的 x86_64 完整版和同版本独立中文包，核对固件专用签名索引、两个 APK 签名及 GitHub 摘要。设备端只配置普通升级源，两个包均不锁源、不锁版本。 |
| AdGuard Home 核心 | 完整版内置官方归档。首次开机由管理器验签、安装并默认停用。保留已有可信核心，固件中不装发行版核心 APK。 |
| Xray 核心 | 优先采用 [Xray-core](https://github.com/XTLS/Xray-core/releases/latest) 正式版的 Linux x86_64 程序，沿用发行版 APK 配方、配置、依赖和启动脚本。缺少合格资产、上游版本较旧、配方变更无法确认或存在发行版补丁时保留发行版方案。 |

对上游 Xray 程序核验 GitHub 资产摘要、项目发布的校验和、静态 ELF 架构、程序版本和离线配置，从成品镜像读回程序并比对 SHA-256。下载重试耗尽、签名或内容校验失败会中止。

**首次启用 AdGuard Home** 时，进入「服务 → AdGuard Home → 核心管理」核对核心，修改初始密码并设置 DNS 集成方式后启用。首次开机不依赖 GitHub。

固件已预置[普通升级源](files/etc/apk/repositories.d/terrytyc-adguardhome.list)和签名公钥，分别位于 `/etc/apk/repositories.d/terrytyc-adguardhome.list` 和 `/etc/apk/keys/terrytyc-adguardhome.pem`。刷机后在 LuCI 更新软件列表即可，无需再次导入公钥或在 `customfeeds.list` 中重复添加。日常升级使用轻量主包和中文包，保留现有核心，核心由管理器单独更新。

PushBot 随固件预装 [pushbot-bark-crypto](https://github.com/zzsj0928/pushbot-bark-crypto)。加密组件独立跟随上游稳定版，优先使用同版本的 x86_64 APK，缺少兼容包时使用该发布标签的源码构建。虚拟机验收会用测试数据离线检查加密输出，不发送 Bark 通知。

编译时会在发行版补丁应用后检查 [ucode 的 uloop.task() 回调引用修复](https://github.com/ucode-lang/ucode/commit/1294001ec6cbeea038b15d3a023efd7a6293e81d)。仍有多余引用时，只为 `ucode-mod-uloop` 保留本次修复后的源码包，避免同版本官方 APK 覆盖。上游已修复时恢复正常选包，无法识别的代码会停止编译并提示复核。虚拟机验收会检查回调能否正常执行并及时释放持有的文件。固件不锁定这个包，刷机后手动重装旧版官方 APK 可能丢失修复。

OpenAppFilter 随固件更新。组装镜像时，流程将 [destan19/OpenAppFilter](https://github.com/destan19/OpenAppFilter) 的 `appfilter`、`kmod-oaf`、`luci-app-oaf` 和中文翻译包按本次实际版本锁入 `/etc/apk/world`，避免日常 `apk upgrade` 用官方源中按日期编号的旧版覆盖。首次启动测试会逐一核对版本锁。

预编译验收和正式组装时都会重新查询 [PassWall 最新正式版](https://github.com/Openwrt-Passwall/openwrt-passwall/releases/latest)，即使复用编译缓存也会重新选包。25.12 及以上版本优先使用同一正式版的 `luci-app-passwall` 和 `luci-i18n-passwall-zh-cn`，逐一核对下载地址、大小和 GitHub 提供的 SHA-256。GitHub 缺少配套 APK 或[签名稳定源](https://sourceforge.net/projects/openwrt-passwall-build/files/releases/)版本更新时，改用签名源中配套的两个包。以主包版本防止降级，成品验收会核对两个包的来源和版本。

**刷机后的 PassWall 更新**。LuCI 软件包页面和 `apk upgrade` 共用固件内的 APK 升级计划，可用 `apk --simulate upgrade` 预览。固件在 `/etc/apk/world` 记录两包的已装版本，防止 ImmortalWrt 日期编号的中文包单独覆盖翻译。只要预置的 PassWall 签名源提供更新的主包及配套中文包（例如 `26.12.27-r1` 和 `26.12.27`），且依赖可满足，升级任一包就会同步更新两包及版本记录。签名源可能晚于 GitHub。缺包、版本不配套、依赖冲突或指定忽略其中一包时，保留当前组合，其他软件包照常升级。

默认缓存模式下会先下载并验证两包，下载失败就中止该次安装。APK 在解包或运行安装脚本时出错仍需手动处理。手动指定版本或安装本地文件沿用 APK 自身规则。软件包管理器本身可以正常更新，若被上游原版替换，现有版本约束仍有效，自动配对功能需随本项目固件恢复。

每次正式组装都从 PassWall「规则管理」中的两个来源获取最新正式版，原样预置到 `/usr/share/v2ray/`，刷机后即可使用。定时预编译跳过这一步，复用软件包检查点时也会获取新数据。PassWall 的更新开关保持原设置。

| PassWall 选项 | 发布项目 | 文件 |
| --- | --- | --- |
| Loyalsoldier/geoip | [Loyalsoldier/geoip](https://github.com/Loyalsoldier/geoip/releases/latest) | `geoip.dat` |
| Loyalsoldier/geosite | [Loyalsoldier/v2ray-rules-dat](https://github.com/Loyalsoldier/v2ray-rules-dat/releases/latest) | `geosite.dat` |

构建时分别固定发布标签，核对下载地址、大小、GitHub SHA-256 和上游 `.sha256sum`，并从成品 ext4 分区读回比对。双网口虚拟机还会用固件内的 Xray 离线加载 `geoip:cn` 和 `geosite:cn`。任一文件缺失或校验失败都会停止发布。下载地址、标签和摘要见 `source-versions.txt`。

`sing-box`、`v2ray-plugin`、`shadowsocks-rust-sslocal`、`simple-obfs-client`、`ipt2socks` 和 `dns2socks` 继续按固件主次版本和 x86_64 架构从 PassWall 签名稳定源选包，保留较新的现有候选。下载重试耗尽，或签名索引、摘要、包内容、接口和依赖校验失败时停止。

对当前稳定源中的旧版 Argon 和 `msd_lite` 做两处定向更新。Argon 使用 ImmortalWrt [3.2.3 的主题目录](https://github.com/immortalwrt/luci/tree/d350e7c51abb1a82488bc9c90ba65e4c5604e8b9/themes/luci-theme-argon)，保留内置配置页和对应中文翻译。多播服务 `msd_lite` 使用[包含崩溃修复的源码](https://github.com/rozhuk-im/msd_lite/commit/4543cb88e138af872b4aa57fcefc218149cde108)，核对含子模块的源码归档哈希，沿用现有启动脚本和配置。两处更新都会写入 `source-versions.txt`，参与软件包检查点计算，组装时保留本次源码构建的包。

固件用一个独立的 [passwall.list 模板](files/etc/apk/repositories.d/passwall.list) 管理 `passwall_luci`、`passwall_packages` 和 `passwall2` 三个稳定源。构建时读取 `make defconfig` 生成的 `CONFIG_VERSION_NUMBER` 和 `CONFIG_TARGET_ARCH_PACKAGES`，用主次版本和目标 APK 架构替换 `@SERIES@`、`@ARCH@`，写入 `/etc/apk/repositories.d/passwall.list`。默认只安装 PassWall，PassWall 2 可按需安装。刷机后可直接在 LuCI 更新软件列表，无需恢复 `customfeeds.list`。

配置固件时从 [PassWall 官方发布站](https://sourceforge.net/projects/openwrt-passwall-build/files/apk.pub) 下载一次共用的 APK 公钥，核对预设的 SHA-256 后用于编译选包和固件内的 `/etc/apk/keys/openwrt-passwall-build.pem`。公钥改变时停止构建，确认上游换钥后再更新构建和首启验收中的指纹。镜像验收会读回源文件和公钥，首次启动时按系统报告的架构复核三个地址并检查重复源。

PassWall 默认保留 Shadowsocks 客户端，关闭 SmartDNS、HAProxy 和 Shadowsocks 服务端的编译选项。构建时同时检查最终镜像的包清单，避免预编译包通过依赖重新引入这些组件。

网络诊断使用 `ethtool-full`、`ss`、`tcpdump` 和 `drill`。可用 `htop` 查看进程和 CPU 负载。固件提供 `fstrim` 命令，默认不自动执行 TRIM，也不添加定时任务。

## LuCI 页面

LuCI 使用 `uhttpd-mod-ucode` 和官方入口 `/usr/share/ucode/luci/uhttpd.uc`。请求进入 `dispatch()` 后才连接 ubus，同一次请求内的跳转会复用该连接。首次启动时如果无法确认调度器已修复，则使用独立入口 `/usr/share/terry-luci/uhttpd.uc`。已有的自定义入口保持不变。固件验收检查实际入口、登录和并发访问。

需要恢复 CGI 时，用 SSH 执行以下命令。只有管理页面会短暂断开。

```sh
uci -q del_list uhttpd.main.ucode_prefix='/cgi-bin/luci=/usr/share/ucode/luci/uhttpd.uc' || :
uci -q del_list uhttpd.main.ucode_prefix='/cgi-bin/luci=/usr/share/terry-luci/uhttpd.uc' || :
uci commit uhttpd
/etc/init.d/uhttpd restart
```

- 「状态 → 在线设备」每 5 秒读取 `br-lan` 的 IPv4 邻居表，按 MAC 合并地址。页面在最近 5 分钟内观察到 `REACHABLE` 时显示「在线」，其余设备处于 `PROBE` 时显示「探测中」，否则显示「空闲」。没有有效邻居记录的设备在下次刷新列表时立即移除。状态历史仅保存在当前页面，重新打开后清空。页面不主动发包探测。
  名称优先使用 DHCP 静态绑定名称，缺少别名时使用租约主机名。列表显示观测到的 IP、绑定地址和剩余租约。永久绑定没有活动租约时也标明「永久」。地址不一致只作提示，页面没有写入权限。
- 「服务 → 带宽监控」按同一套规则识别静态绑定名称，厂商表在后台加载。读取失败时仍可查看流量。
  为规避 [Full Cone 导致连接事件丢失的问题](https://github.com/immortalwrt/immortalwrt/issues/2496)，固件在防火墙启动后、带宽监控启动前运行一次 `S59terry_nlbwmon`。仅在 ImmortalWrt 25.12.2 x86/64、内核 6.12.103 和已核实的旧版 Full Cone 模块组合下，启用 Full Cone 时才尝试重载 `nf_conntrack_netlink`。检测到[上游内核修复](https://github.com/immortalwrt/immortalwrt/commit/ae5a064f132b6476d1094fbb7fe2066db272c7d4)、模块被占用或服务已运行时跳过。恢复个人配置和日常重启带宽监控均不会触发该操作。可用 `logread -e terry-nlbwmon` 查看重载结果。
  重载前会检查模块文件、加载工具和显式模块参数。重载后按内核实际状态确认，若 `modprobe` 未恢复模块，才尝试使用对应的 `.ko` 文件执行 `insmod`。
- OAF 首页每 2 秒采样 WAN 的三层设备（拨号时为 `pppoe-wan`），显示最近 60 个采样点。首页活跃设备及用户列表按 `br-lan` 网关收发的单播 IP 流量分 MAC 计数，覆盖 PassWall 透明代理。LAN 统计包含访问路由器本机的流量，不含交换机内部直连流量。OAF 仍负责应用识别和分设备累计。
  页面可见时每 2 秒刷新实时数据，每 3 秒刷新报表。同一地址只保留一个请求，10 秒超时后允许重试。切到后台时停止轮询并取消未完成的请求，返回页面后立即刷新。路由器上的流量采样始终独立运行。实时图按峰值的六分之一选择纵轴间距，容器尺寸变化时才调整图表布局。
  首页「今日流量」和「流量统计」共用 WAN 接口收发字节数，包含代理和路由器本机的外网流量。每小时按路由器本地时间汇总，午夜换日。启用当天从图上标出的时间算起，之前的流量不作估算。「近 30 天」优先显示有 WAN 记录的日期，较早的日期沿用 OAF 原始值。图表提示标明各日来源，不把两种统计相加。 即使原始列表缺少日期，图表也会补入当天已有的 WAN 记录。跨日刷新失败时保留已有数据，两次重试至少间隔 30 秒。
  WAN 记录在内存中更新，每 15 分钟、换日、接口切换和正常停服时保存到 `/etc/terry-oaf-traffic.json`。突然断电可能丢失最后一次保存后的数据。重拨后按新接口重新计数，间隔超过 60 秒且跨日时跳过无法准确拆分的增量。独立保存的统计不会覆盖 OAF 原始历史。
  `terry_oaf_rates` 维护独立的 `bridge terry_oaf` 计数表和内存中的速率快照，不改变放行、拦截和限速规则。快照超过 6 秒未更新时页面回退至 OAF 原始速率。可用 `/etc/init.d/terry_oaf_rates status` 检查服务。 采样器分别处理 WAN 与 LAN 异常。失去 ubus 连接时按 2、4、8、16、30 秒退避重连，恢复后的首次采样用于建立计数基准。
  OAF 用户列表、活跃设备、流量排行和详情按 MAC 补全名称。优先显示 OAF 手动备注，其次是 DHCP 静态绑定名称、已有主机名和有效租约名称。都没有时显示「未命名」和 MAC 后六位。页面只补充显示，不写回 OAF 或 DHCP。
- 「系统 → 软件包」使用 APK 模拟升级计划，遵守版本锁和仓库标签。页面会列出异常包、错误类型及对应的 `apk fix` 命令。先排除故障，再在终端修复该包并重新加载页面。刷新索引不会清除错误标记。
- 如果模拟结果完整且错误数与已安装的异常包数量一致，其他已核实的包仍可升级。异常包也会从推荐的翻译包中排除。实际升级返回非零时，页面会核对目标版本和异常状态，保留 APK 原始输出。遇到依赖冲突、计划不完整或状态不一致时，页面会注明原因并暂停显示无法确认的升级项。

## LuCI 升级后的自动修复

固件组装时生成离线修复规则。LuCI 和命令行通过 APK 安装、升级或重装后，`/lib/apk/commit_hooks.d/95-terry-luci` 会检查以下项目。禁用 APK 钩子或直接复制文件会绕过此步骤。

- LuCI 调度器按源码特征处理 [并发请求卡住的问题 #9091](https://github.com/openwrt/luci/issues/9091)。组装固件和 APK 交易后共用同一条规则。只修复已识别的模块加载时连接 ubus 的写法，识别到已修复的写法就跳过。安装后先编译检查临时文件，再原子替换并保留权限。遇到无法确认的新布局，组装时停止并提示检查，路由器上保留安装文件并记录日志。钩子不会重启 `uhttpd`，已加载的代码会在服务下次启动时更新。
- PushBot 使用本机 ucode 执行 Bark 地址正则测试。仅在小写 s 测试失败且匹配已知错误表达式时替换，重新测试通过才写入。不会读取推送凭据或发送通知。
- OAF 检查实时速率、累计图表、名称和用户列表的代码及模块。已包含修复的前端会跳过。兼容的原始文件按上下文修补，整组输出通过 SHA-256 核对后再写入。无法验证的新布局保留原样，并记录日志。版本锁仍然生效。
- 实时流量纵轴独立检查。固件组装和 APK 安装后使用同一条规则，已启用 `containLabel` 的图表保持原样。识别到实时图左侧预留 8% 且关闭标签自适应时，改为预留 8 像素并启用自适应。即使其他 OAF 功能已集成也会检查。兼容带引号的属性名。布局缺失或有歧义时保留原文件并记录 `OAF WAN axis skipped`。
- 软件包管理器分别判断升级计划和 URL 安装。识别到 [LuCI PR #9020](https://github.com/openwrt/luci/pull/9020) 的前后端实现时沿用上游逻辑，仅补缺失的安装处理和权限。升级列表、执行脚本和读取权限仍需联合校验。在「下载并安装软件包」中可填写单个 HTTP 或 HTTPS 链接。路由器将 APK 下载到独立临时目录，通过 `apk verify` 后按本地文件安装，结束时清理。下载限时 90 秒、上限 128 MiB，HTTPS 链接只允许跳转到 HTTPS。包名安装、本地上传和升级沿用原流程。
- 带宽监控在 `terryhosts.js` 可用时检查显示页面。构建时识别厂商表阻塞和后台加载两种实现，保证只加载一次，并补齐静态 DHCP 别名和错误处理。

各项独立判断。上游已修复时跳过对应操作。遇到无法确认的页面布局，构建时会停止并提示复核，设备上升级或重装时保留原文件并记入日志。每次修复独占执行，使用独立的临时文件名。再次执行时会核实中断后留下的文件，只清理可以确认的副本。若发生写入冲突，保留并发改动和无法确认的备份。

运行 `lua /usr/libexec/terry-luci-fixes --check` 只检查，不写入。运行 `logread -e terry-luci` 查看修复或跳过原因。OAF 代码检查不能代替接口流量对照测试。

## 首次启动磁盘检查

发布前校验保护性 MBR、主 GPT 和分区表校验值，补齐镜像末尾缺失的备用 GPT。写入更大的硬盘后，`98-terry-gpt` 在首次启动时检查系统盘，只处理这套 x86 固件的 500 MiB 启动分区和 8192 MiB 根分区，要求 512 字节逻辑扇区和不超过 2 TiB 的磁盘。

脚本先在稀疏副本上试修，再将原始元数据备份到 `/root/gpt-before-first-boot/` 并核实校验值。备份落盘后会重读分区表，确认磁盘未发生变化。仅在分区边界、启动代码及 GUID 保持不变时迁移备用 GPT。发现异常分区、GPT 保留区非空或无法识别的盘尾数据会跳过。可用 `logread -e terry-gpt` 查看结果。剩余空间保留未分配。

## 首次启动网络

新安装时，`eth0` 为 PPPoE WAN。首次启动加载网卡驱动后，系统会把识别到的 `eth1`、`eth2` 及后续编号的网口加入 `br-lan`。管理地址为 `192.168.1.254`，WAN 和 LAN 默认禁用 IPv6。

`br-lan` 开启 IGMP snooping，关闭 STP，允许创建空桥（`bridge_empty=1`）。静态 LAN 接口开启强制连接（`force_link=1`），无 LAN 端口连线时也会配置管理地址。

LAN 的权威 DHCPv4 从 `192.168.1.100` 到 `192.168.1.199` 顺序分配 100 个地址，租期 24 小时。dnsmasq 为本地网络提供 DNS 服务，本地域名为 `.lan`，关闭 DNS 缓存和 DNS 重绑定保护。DHCP 租约记录在 `/tmp/dhcp.leases`。

全新安装时，首次启动会注释掉 ImmortalWrt 写入 `/etc/dnsmasq.conf` 的 `log-facility=/dev/null`，让常规 DHCP 请求和续租记录进入系统日志。固件保留上游的日志详细程度。如需逐条记录 DNS 查询或额外 DHCP 明细，在本地恢复文件 `etc/config/dhcp` 的 dnsmasq 段分别设置 `logqueries` 或 `logdhcp`。

IPv4 启用 Full Cone NAT，`packet_steering` 为 `2`，软件和硬件流量卸载均关闭。保留配置的升级会沿用原有设置。

固件预装 WireGuard 内核模块、`wg` 命令和 LuCI 协议支持。全新安装时不创建隧道、不生成密钥，也不开放入站端口。需要时可在 LuCI 的「网络 → 接口 → 添加新接口」中选择 WireGuard VPN。

固件预装 `kmod-tcp-bbr`、`kmod-sched`、`kmod-sched-cake` 和 `kmod-ifb`。首次启动使用 CUBIC 和 FQ-CoDel，WAN 整形关闭。

针对 Intel N305，固件补齐 `i915-firmware-guc` 和 `i915-firmware-huc`，并在启动时依次加载 `kmod-i2c-i801` 和 `kmod-itco-wdt` 的驱动。硬件看门狗能否启用取决于主板和 BIOS，可在实机执行 `ubus call system watchdog` 查看状态。

编译前只校验表单。保存软件包检查点并选好 APK 后，组装镜像时才生成 `/etc/uci-defaults/99-terry-pppoe-local`。全新安装首次启动时，脚本把本次账号和密码一起暂存，两项均成功才提交至 `/etc/config/network`。没有填凭据时只清除系统默认的占位值。随后分别提交网络、DHCP 和防火墙配置。每项提交成功后更新进度标记。失败后下一次启动只重试未完成的步骤，避免覆盖已经生效的 LAN 端口和 DHCP 配置。保留现有网络配置的升级会沿用原有设置。

全新安装后，在 LAN 打开 `http://192.168.1.254`，使用 `root` 登录 LuCI，密码栏留空。保留配置升级会沿用已有管理密码。

## 网络性能优化

进入 LuCI 的「网络 → 网络性能优化」。先选择推荐搭配，再按需调整参数，点击「保存并应用」。选择「日常均衡」可恢复默认拥塞控制、队列和 WAN 整形。页面顶部每 5 秒刷新运行状态，修改中的表单会保留。

| 推荐搭配 | TCP 拥塞控制 | 默认队列 | WAN 整形 |
| --- | --- | --- | --- |
| 日常均衡 | CUBIC | FQ-CoDel | 关闭 |
| 代理优先 | BBR | FQ | 关闭 |
| 多人低延迟 | CUBIC | FQ-CoDel | CAKE，上传 110 Mbps，下载不限 |
| 代理与多人 | BBR | FQ | CAKE，上传 110 Mbps，下载不限 |

110 Mbps 是本线路的参考值。其他宽带可从实测稳定上行的 90% 左右开始调试。上传、下载分别填写整数 Mbps，填 0 表示该方向不限速。启用 CAKE、HTB 或 TBF 时，至少给一个方向设置正数。CAKE 在上传方向按内网源主机、下载方向按内网目标主机分配带宽。

「全局设置」中的六个缓冲区选项均支持「系统默认」和 2、4、8、16、32、64、128 MiB。发送和接收分别设置。仅在当前配置使用了旧档位时，对应选项才会额外显示该值并标注「原配置」。切换推荐搭配会保留六项选择，运行状态显示内核实际生效值。

| 选项 | 固件默认值 | 作用 |
| --- | --- | --- |
| TCP 发送、接收缓冲区上限 | 32 MiB | 仅修改 `net.ipv4.tcp_wmem` 和 `net.ipv4.tcp_rmem` 的第三项，保留最小值和初始值 |
| Core 发送、接收缓冲区上限 | 32 MiB | 调整 `net.core.wmem_max` 和 `net.core.rmem_max`，限制应用通常可为单个套接字申请的缓冲区大小 |
| Core 发送、接收缓冲区默认值 | 跟随上限 | 设置 `net.core.wmem_default` 和 `net.core.rmem_default`，影响新建且使用默认值的套接字，包括 UDP |

「跟随上限」会在同一次应用中使用对应方向的新 Core 上限。也可以将上限保留在 32 MiB，默认值选「系统默认」，让未自行指定缓冲区的应用沿用系统原值。固定默认值不能高于同方向的 Core 上限。已有套接字保持原值。容量增大有利于接收突发数据，拥堵时也可能增加排队延迟和内存占用。

「系统默认」会恢复本次启动中接管前的值。若其他服务已修改该值，则保留新值。性能服务在系统加载 sysctl 配置后应用设置，保留软件包提供的配置文件。旧配置中已指定的项继续生效，缺失项采用固件默认值。UCI 中四个上限使用 MiB，两个 Core 默认值沿用 KiB 以兼容旧配置。`auto` 表示「系统默认」，`max` 表示「跟随上限」。

TCP 自动调优按每条连接的需要分配缓冲区，适用于路由器本机和代理建立的连接。普通转发连接由两端控制。应用自行指定套接字缓冲区时，该方向的自动调优上限可能不适用。全局默认队列用于新建队列，保留已有物理网卡的 `mq` 根队列。WAN 整形跟随逻辑接口 `wan` 的实际拨号设备，掉线后等待重连。请避免与 SQM 等服务同时管理同一接口。

配置保存在 `/etc/config/terry_performance`。应用失败时，页面显示错误和当前运行参数，服务尝试恢复先前的运行设置。请排除冲突后重新应用，或选择「日常均衡」保存。

## Intel CPU 微码

每次组装固件时，工作流从 [Intel 最新正式版](https://github.com/intel/Intel-Linux-Processor-Microcode-Data-Files/releases/latest) 的 `intel-ucode` 目录读取全部生产微码。即使复用已编译的软件包，也会重新生成 EFI 启动分区中的 `/boot/intel-ucode.img`。无需在编译页面选择 CPU 型号。

正常启动时，GRUB 把未压缩的微码包交给 Linux。内核在启动早期按 CPU 签名、平台标识和当前修订版本选择更新。没有匹配的新版本时，系统沿用已有微码。此过程不会改写 BIOS。`failsafe` 启动项保留 `noinitrd`，可跳过该微码包。

成品中的 `intel-ucode.tsv` 列出本次发布覆盖的 CPUID、平台掩码和修订号。同一型号可能有不同步进，需按实际 CPU 核对。发布标签、提交和微码 SHA-256 记录在 `source-versions.txt`。实机启动后可用以下命令检查加载日志和各核心生效的版本。

```sh
dmesg | grep -i microcode
cat /sys/devices/system/cpu/cpu*/microcode/version | sort | uniq -c
```

## 编译前检查和成品验收

- 源码准备完毕后，在临时目录试用 OAF 页面补丁。没有独立 APK 且模板不兼容时提前停止。有独立 APK 时保留预警，最终按实际安装的页面验收。
- 检查点没有匹配时，Actions 摘要按阶段列出过期、输入变化或校验不通过等原因。原有的复用条件不变。
- 镜像组装阶段使用 Chrome 和固件自带的 ECharts，按 320、375、430 像素宽度检查实时图刻度和峰值变化。
- 两网口虚拟机首次启动时，模拟旧版实时图覆盖，连续执行两次 APK 安装后钩子，检查修复结果、权限和重复执行行为，再恢复原文件。无法安全模拟的上游布局会报告跳过原因。

## 修复脚本自检

更新 `main` 上的脚本、配置、固件文件、工作流或测试后，GitHub 会运行[固件修复脚本自检](https://github.com/terrytyc/Terry-s-immortalwrt/actions/workflows/check-fixes.yml)。也可以手动运行，不需要填写拨号信息，不会编译或发布固件。正式编译前会执行同一套检查。

在 Ubuntu 上准备好 Bash、Python 3.12、Python cryptography、BusyBox、Lua 5.1、Node.js、Git、jq、OpenSSL、zstd 和 bsdtar 后，运行 `bash scripts/test-firmware-fixes.sh` 即可离线复测。自检覆盖首次启动、LuCI 修复、流量统计、检查点、来源校验、发布和清理。缺少 apk-tools v3 时，对应的实包测试会跳过。组装阶段另用编译树中的 `apk` 验证安装求解，再验收实际安装的 LuCI 页面和 UEFI 虚拟机。

推送和 PR 自检还会按 ImmortalWrt 记录的 SHA-256 校验 apk-tools 3.0.5 源码，临时编译测试用的 APK 管理器，在本机临时软件源上验证配套升级、依赖冲突和下载失败。离线复测时可将 `TERRY_TEST_APK_SOURCE` 指向已解压的干净源码目录，需安装 GCC、Make、pkg-config、wget 以及 OpenSSL 和 zlib 开发包。

## 编译固件

各阶段使用 GitHub 标准 Ubuntu Runner。源码编译前会清理磁盘并确认至少有 25 GiB 可用空间。命中 Rust 或 LLVM 时，先验证原产物，再决定是否启用源码编译环境。

| 阶段 | 编译内容 | 传给下一阶段的内容 |
| --- | --- | --- |
| 工具链与内核 | 按最新稳定版和对应 APK 源解析软件包，下载源码，编译主机工具、交叉工具链和 x86/64 内核 | 本次解析的源码快照，以及可单独复用的工具链和内核 |
| LLVM | 从 Rust 发布源码编译 x86 后端 | 已安装的 LLVM 和编译完成标记 |
| Rust | 使用上述 LLVM 编译 Rust 编译器、Cargo 和 musl 标准库 | 已安装的 Rust 工具链和 OpenWrt 构建标记 |
| 软件包与固件 | 预检独立工具，编译其余包，校验并选用稳定 APK，注入拨号配置，组装 UEFI ext4 镜像 | 固件、SHA-256 校验文件、软件包清单、组件变更和源码版本记录 |

完整构建软件包时，先检查 `htop`、`arp-scan`、`smartmontools`、`tcping` 和 `geoview`。只有依赖图确认没有其他构建目标依赖、没有额外选中输出或开发文件，且签名仓库、版本、ABI、依赖和程序路径全部符合预期，才跳过相应工具的源码编译。其余包按原流程构建。复用检查点时仍核对 APK 身份，并用全套软件包离线模拟安装。

Actions 摘要和成品中的 `component-changes.md` 展示检查点、补丁状态以及对比上次成功发布的版本和来源变更。流程从上次 Release 的 `manifest.json` 读取精简清单，无需下载旧镜像。旧版没有清单时，本次建立基线。也可运行 `python3 scripts/component-report.py <解压后的成品目录> --previous <旧版的 apk-origins.json 或 components.json>` 手动对比。

发布前会从实际镜像的 EFI 分区读回并核对微码、许可证和两个 GRUB 启动项，执行 ext4 只读检查，再用单网口、双网口和四网口 UEFI 虚拟机分别做首次启动测试。单网口验证空桥和管理地址，双网口和四网口验证 LAN 成员。每种拓扑都会检查网桥设置、拨号配置、DHCP、IPv6、APK 源，并实际以 `root` 空密码登录 LuCI。关键服务在 90 秒内未就绪会判定失败。验收结束前还会复核 dnsmasq 进程、DHCPv4 监听端口以及本机 DNS 对 `localhost.` 的解析。任一验收失败，本次运行会停止发布。

## 定时预编译和按需复用

[定时预编译](https://github.com/terrytyc/Terry-s-immortalwrt/actions/workflows/prebuild.yml)计划在每天北京时间 03:17 检查。若有正式打包正在运行或排队，本轮跳过。

- 周一重新解析稳定版、第三方上游和依赖，按阶段指纹复用或重编。其余日子先检查工具链与内核、LLVM、Rust 和软件包的保存时间。四项齐全且都未满 25 天即结束。
- 缺失或已满 25 天的阶段在预编译时刷新。预编译执行自检、保存并验证检查点，校验可用 APK。它不读取拨号信息，不组装镜像，不发布固件，也不连接路由器。如果定时预编译失败，需要手动重试时请选择 **Re-run all jobs**，以便同一次尝试内校验产物。
- 正式打包仍根据当时的上游版本和依赖做判断，无需等到周一。符合条件时可以省去源码重编，仍会执行镜像组装和启动验收。

每次从官方稳定源解析版本和依赖后，流程会在本仓库的 `main` 编译记录中自动选取仍然有效的产物。不同阶段可以来自不同运行。工作流按运行编号、尝试次数、提交和 SHA-256 校验每个检查点。复用已有检查点不会刷新有效期。某一阶段过期或与当前输入不匹配时，其他符合条件的阶段仍可复用。

| 本次变化 | 处理方式 |
| --- | --- |
| 拨号凭据、首次启动网络配置、成品文件名 | 用当前配置组装镜像，再执行全部首次启动验收 |
| 已选软件包的源码、配方、依赖和实际构建版本相同 | 恢复经验证的 APK，沿用原产物的到期时间 |
| 仅改动符合条件的独立 LuCI 应用翻译或静态页面资源 | 检查依赖、内核 ABI、签名公钥和 APK 清单，从当前源码重编受影响的应用及翻译，并核对其余 APK 的哈希 |
| 软件包版本、原生依赖或 ABI 改变，或依赖信息不完整 | 重编相关阶段，继续使用能独立验证的工具链或编译器 |

软件包检查点在写入本次拨号凭据之前保存。正式打包须通过固件验收，定时预编译须成功完成检查点和 APK 校验，之后对应的软件包检查点才可供后续运行选用。因其中包含本地 APK 签名私钥，工作流使用仓库 Actions Secret `PACKAGE_CHECKPOINT_KEY`（32 个随机字节的十六进制表示）对该检查点做 AES-256-GCM 认证加密。局部重编成功后，工作流会根据当前源码生成新的签名加密检查点，供下次直接复用。完整命中时沿用已有检查点。

检查点查询最多尝试三次。选择 Release 前会核对 Git 标签和原始提交。标签丢失或改指时跳过该副本，继续查找可用的 Actions 产物或其他匹配的检查点。查询结果不完整且未取得需要的检查点时，流程会在运行摘要中标明原因并停止。只有确认未命中或在合并前判定软件包检查点损坏、不兼容时，才从源码重新编译软件包。组装、磁盘空间、LuCI 补丁和验收失败会直接报告错误。

组装时下载稳定 APK 使用临时文件，校验通过后才替换。遇到传输中断会自动重试。若下载重试耗尽并返回错误码 `75`，流程会报告失败。下载源恢复后，可在同一次正式运行中重试失败作业。若上一次已成功保存软件包且有下载中断记录，重试时可按相同提交和完整指纹恢复这些包，重新保存并验收。失败尝试的包不会供其他运行使用。签名、哈希和依赖检查继续生效。源码快照已失效时请选择 **Re-run all jobs**。

## 存储与恢复

源码快照、工具链与内核、LLVM、Rust、软件包五个阶段各保留**最新一份验证通过的检查点**。源码快照用于同一轮构建的作业间传递，最多保留 1 天，其他四项自发布起最多保留 30 天。优先存放在 Release，上传失败时改存为 Actions 产物。两个渠道一起轮换，同一次尝试的重复副本优先保留 Release。

正式打包成功后以及每天北京时间 11:23 定时清理时，流程会核对实际生成检查点的作业、保存步骤和文件信息。只有整轮成功且该阶段确实保存了新产物，才会替换该阶段的旧检查点。仅复用工具链时会继续保留原来的工具链。失败的构建不会挤掉上一份有效检查点。旧检查点清理后，回退旧源码可能需要重新编译。

手动运行 [各阶段保留最新检查点，长期固件保留一份](https://github.com/terrytyc/Terry-s-immortalwrt/actions/workflows/cleanup-storage.yml) 时，可勾选「仅预览清理清单」查看计划。预览不会删除 Release、标签或 Actions 产物。

固件统一命名为 `terry-immortalwrt-<版本>-x86_64_ext4_efi-<YYYYMMDD>.img.gz`，例如 `terry-immortalwrt-25.12.2-x86_64_ext4_efi-20261212.img.gz`。版本取自本次编译的稳定版，日期按打包时的北京时间计算。Release 下载包使用相同的主文件名和 `.zip` 扩展名。包内 `SHA256SUMS` 对应实际镜像文件名。

同一天编译同一版本时，镜像文件名相同，可通过 GitHub 运行记录和校验值区分。重试同一次运行时，仅 Actions 产物名追加 `-attempt-<尝试编号>`。

两个正式入口合计只保留**最近一次验证通过的长期固件 Release**。预编译产生的检查点单独轮换，不占固件名额。如果新固件发布失败，只上传到 Actions 的临时包保留最多 7 天，便于及时下载。临时包不会淘汰上一份长期固件。同一次构建有两个副本时优先保留 Release。下次成功发布后清理旧版和临时副本。如果旧版的标签已删除但 Release 删除失败，后续清理在确认有更新且完整的长期固件后会继续回收。清理前会重新核实保留项，避开正在运行的正式编译，跳过来源不明或已被改动的包。

GitHub 托管 Runner 在编译前不足 25 GiB 或制镜前不足 2 GiB 时，会额外清理未使用的预装工具并重新检查空间。若仍不足，流程会停止并报告失败。

启动分区为 500 MiB，根分区为 8 GiB，`/tmp` 沿用系统按内存计算的 tmpfs 默认值。系统发行描述追加 `by Terry`。
