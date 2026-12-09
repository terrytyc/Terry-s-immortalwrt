# Terry's immortalwrt

用于自动化编译 ImmortalWrt 固件的个人项目。

- 目标设备：x86_64 软路由
- 仓库名称：`Terry-s-immortalwrt`
- 计划可见性：私有
- 当前阶段：项目骨架，尚未配置或启用固件编译

## 目录

```text
.github/workflows/  GitHub Actions 工作流预留目录
configs/           固件编译配置预留目录
scripts/           构建与定制脚本预留目录
files/             固件根文件系统覆盖文件预留目录
```

## 后续配置

1. 确定 ImmortalWrt 源码分支或版本。
2. 配置 x86_64 固件格式、分区大小及软件包。
3. 添加 GitHub Actions 编译流程和产物上传。

当前不包含可刷写固件，也不会触发自动构建。
