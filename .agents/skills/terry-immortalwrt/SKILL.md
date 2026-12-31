---
name: terry-immortalwrt
description: 在 terrytyc/Terry-s-immortalwrt 维护 ImmortalWrt 固件，处理离线自检、云端打包、运行查询、产物校验及新固件上传。也用于路由器 SSH 检查、文件传输、明确授权的刷机和首启自动还原验收。
---

# Terry 的 ImmortalWrt

用中文回复。先确认当前仓库和目标，再按任务选择下述流程。普通维护、自检和单纯查询构建均不连接设备。

## 核对工作区

1. Git、测试、下载、GitHub CLI 等非 SSH 操作均移除 `ID_RSA`。可用 `env -u ID_RSA -u VPS_SSH -u VPS_SSH_PASSPHRASE bash` 启动干净的维护子进程。不要打印环境变量、含认证信息的 URL 或原始日志。
2. 核对 `origin` 属于 `terrytyc/Terry-s-immortalwrt`。执行 `git fetch --no-tags origin main`，核对 `origin/main` 与远端 `refs/heads/main` 的 SHA。先看 `git status --short --branch` 和 `git worktree list`。
3. 直接在本地 `main` 维护，不创建备份分支。首次检出为干净的 `work`、没有本地 `main` 且 `git merge-base --is-ancestor HEAD origin/main` 成功时，执行 `git branch -m main` 和 `git branch --set-upstream-to=origin/main main`。已有本地 `main` 时在干净的工作区切到它。只在干净的 `main` 确认能快进后执行 `git merge --ff-only origin/main`。有未提交修改、分叉或独立提交时保留用户工作，不强制切换或重置。
4. 阅读远端最新 [AGENTS.md](../../../AGENTS.md) 和 [README.md](../../../README.md)。本地版本不同时用 `git show origin/main:AGENTS.md` 和 `git show origin/main:README.md`。保留用户未提交的修改和本地提交。
5. 在此仓库为所有者提交时使用 GitHub 隐私邮箱 `62924565+terrytyc@users.noreply.github.com`。提交前核对实际作者与提交者，不在输出中显示个人邮箱。不改全局 Git 身份。

## 按意图执行

- **日常维护**　完成修改后运行下方自检，检查 `git diff --check` 和 `git diff --cached --check`。通过后默认将本次任务的改动提交到本地 `main`，保留用户其他改动。用户明确要求暂不提交时跳过提交。仅在明确要求推送时推送。仅操作本仓库。
- **询问、查进度、测试**　查进度时同时查看 `build.yml` 和 `build-router.yml` 的运行与作业，返回对应链接和当前阶段。只有明确要求“验证云端入口”时使用 AGENTS.md 的预检分支。不要因提到“打包”、收到授权或同步代码而启动编译。
- **明确要求打包**　按 AGENTS.md 核对已合入的 SHA、两个正式入口的活动任务和一次性请求分支。已有任务就复用链接。默认只调度一次通用固件，详见下文。明确要求不预置拨号时仍使用一次性请求分支，上传时保留原包。
- **同步设备配置**　仅当明确要求从设备同步指定文件时，按[单文件同步说明](references/router.md#同步还原配置)处理。日常打包和上传不写配置仓库。
- **验收和上传**　给出正式运行链接，跟进打包到结束。核对工作流、提交、事件、运行编号和尝试次数。成功后按[新固件上传](references/router.md#新固件上传)执行，无需再次确认。只用本次 Release 或备用 Actions 产物，核对远端 SHA-256。若用户要求不上传则只核对原包，不连接设备。失败、取消、只查进度和仅验证入口均不上传，不回退到旧固件。默认上传后停止，不刷机、不重启。
- **明确要求刷机**　仅当用户要求实际刷入目标设备时，按[刷机与自动还原验收](references/flash.md)核对设备、分区和已交付镜像。预检通过后在路由器直接执行一次 `sysupgrade -u -p -n "$image"`，跟踪首启、还原和重启，回连验收。询问命令、修改技能、要求打包或上传均不授权刷机。

依赖缺失时先运行 `env -u ID_RSA bash scripts/setup-cloud.sh`，再从仓库根目录运行自检。

```bash
export PATH="$HOME/.local/bin:$PATH"
env -u ID_RSA -u VPS_SSH -u VPS_SSH_PASSPHRASE -u GH_DEBUG PYTHON=/usr/bin/python3 bash scripts/test-firmware-fixes.sh
```

## 设备与拨号

1. 排除已有任务和待处理请求后，默认用下列命令调度一次 `main` 的 `build-router.yml`。参数为已核实的 40 位提交 SHA。唯一输入是 `expected_sha`。不得读取或提交拨号信息，不把它放入命令行、日志、环境变量或回复。

   ```bash
   env -u ID_RSA -u VPS_SSH -u VPS_SSH_PASSPHRASE -u GH_DEBUG python3 -I .agents/skills/terry-immortalwrt/scripts/dispatch_firmware.py "$HEAD_SHA"
   ```

2. 核实返回链接的运行编号、时间、`workflow_dispatch` 事件和提交。响应不明确先查询记录，禁止自动重试。用户明确要求不预置时按 AGENTS.md 走 `codex-cloud/request-firmware`，不用上面的命令。两条路径生成的公开固件均不含拨号凭据。
3. 仅当本次固件验收通过且需要上传时，才按[连接与传输说明](references/router.md)调用上传助手。默认由助手验证原包、读取当前路由器 WAN、在本地临时副本加入 PPPoE 并校验后上传。以私库中的完整域名目录匹配唯一短名或完整域名。未匹配时停止，只有明确要求仅预置拨号时才使用 `--pppoe-only`。已登记设备还要加入首启还原程序和私有配置，临时 IP 交付用 `--restore-profile` 显式指定原设备代号。专用副本只发往该路由器，不上传到 GitHub 或其他服务。读取、注入或传输失败时分别报告，不自动降级为通用固件。
4. 用户直接从 GitHub Actions 或 Windows 手动打包时只用本次表单。双空不预置，仅填一项停止，双填会保存在运行输入中并写进公开固件。定时预编译和清理由 GitHub 负责，均不连接设备。
