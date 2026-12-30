# Terry's ImmortalWrt

基于 [ImmortalWrt 稳定版](https://downloads.immortalwrt.org/) 的 x86_64 软路由固件，采用 UEFI 启动和 ext4 根分区。预装 Argon、PassWall、AdGuard Home、OpenAppFilter 和 WireGuard。

[下载固件](https://github.com/terrytyc/Terry-s-immortalwrt/releases?q=terry-ci-firmware) · [手动编译](https://github.com/terrytyc/Terry-s-immortalwrt/actions/workflows/build-router.yml) · [固件设置](docs/firmware.md) · [构建与维护](docs/build.md)

## 下载与首次登录

1. 在 Releases 中选择 `terry-ci-firmware-` 开头的发布，下载 `terry-immortalwrt-*.zip`。解压后用 `SHA256SUMS` 校验 `.img.gz` 镜像。
2. 备份原配置，确认目标盘后写入镜像。写盘工具不支持 gzip 时先解压为 `.img`。
3. 全新安装后，`eth0` 接宽带，电脑接 `eth1` 或后续网口。打开 [192.168.1.254](http://192.168.1.254)，用 `root` 空密码登录 LuCI。**先设置管理密码**，再到「网络 → 接口 → WAN」填写 PPPoE 账号和密码。

保留配置升级会沿用原有地址和密码。已登记设备使用[自动还原版](docs/firmware.md#首启自动还原)时，请取消「保留配置」，还原成功后设备会自动重启一次。

## 手动编译

> [!WARNING]
> **公开仓库请将 PPPoE 两项留空。** 在 GitHub Actions 或 Windows 入口填写的账号和密码会保存在运行记录中，并写入公开固件。含私人配置的专用镜像请勿分享。

有仓库写入权限时，在「一键更新源码并编译」选择 `main`，将表单留空并点击 **Run workflow**。完成后从运行摘要下载固件。Windows 也可运行 [Start-Build.cmd](Start-Build.cmd)。
