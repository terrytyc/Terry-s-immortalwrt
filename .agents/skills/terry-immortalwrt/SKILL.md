---
name: terry-immortalwrt
description: 在 terrytyc/Terry-s-immortalwrt 维护 ImmortalWrt 固件，处理离线自检、云端打包、运行查询、产物校验及新固件上传。也用于本项目路由器的 SSH 检查及文件传输。
---

# Terry 的 ImmortalWrt

用中文回复。先确认当前仓库和目标，再按任务选择下述流程。普通维护、自检和单纯查询构建均不连接设备。

## 核对工作区

1. Git、测试、下载、GitHub CLI 等非 SSH 操作均移除 `ID_RSA`。可用 `env -u ID_RSA -u VPS_SSH -u VPS_SSH_PASSPHRASE bash` 启动干净的维护子进程。不要打印环境变量、含认证信息的 URL 或原始日志。
2. 核对 `origin` 属于 `terrytyc/Terry-s-immortalwrt`。执行 `git fetch --no-tags origin main`，核对 `origin/main` 与远端 `refs/heads/main` 的 SHA。先看 `git status --short --branch` 和 `git worktree list`。
3. 直接在本地 `main` 维护，不创建备份分支。首次检出为干净的 `work`、没有本地 `main` 且 `git merge-base --is-ancestor HEAD origin/main` 成功时，执行 `git branch -m main` 和 `git branch --set-upstream-to=origin/main main`。已有本地 `main` 时在干净的工作区切到它。只在干净的 `main` 确认能快进后执行 `git merge --ff-only origin/main`。有未提交修改、分叉或独立提交时保留用户工作，不强制切换或重置。
4. 阅读远端最新 [AGENTS.md](../../../AGENTS.md) 和 [README.md](../../../README.md)。本地版本不同时用 `git show origin/main:AGENTS.md` 和 `git show origin/main:README.md`。保留用户未提交的修改和本地提交。

## 按意图执行

- **日常维护**　完成修改后运行下方自检并检查 `git diff --check`。未要求推送时保留本地修改。仅操作本仓库。
- **询问、查进度、测试**　查进度时同时查看 `build.yml` 和 `build-router.yml` 的运行与作业，返回对应链接和当前阶段。只有明确要求“验证云端入口”时使用 AGENTS.md 的预检分支。不要因提到“打包”、收到授权或同步代码而启动编译。
- **明确要求打包**　按 AGENTS.md 核对已合入的 SHA、两个正式入口的活动任务和一次性请求分支。已有任务就复用链接。默认按下文使用路由器拨号配置。用户明确要求不预置时才使用无凭据请求分支。每次需求只调度一次，响应不明先查记录。
- **验收和上传**　给出正式运行链接，跟进本次打包到结束。核对工作流、提交、事件、运行编号和尝试次数。两个入口的新固件验收成功后，默认执行[新固件上传](references/router.md#新固件上传)，无需再次确认。只把本次 Release 或备用 Actions 产物中的 `.img.gz` 传到路由器 `/root/`，核对远端 SHA-256。若用户要求不上传则只核对产物。失败、取消、只查进度和仅验证入口均不上传，不回退到旧固件。

依赖缺失时先运行 `env -u ID_RSA bash scripts/setup-cloud.sh`，再从仓库根目录运行自检。

```bash
export PATH="$HOME/.local/bin:$PATH"
env -u ID_RSA PYTHON=/usr/bin/python3 bash scripts/test-firmware-fixes.sh
```

## 设备与拨号

按[连接与传输说明](references/router.md)执行 Codex 打包所需的读取、验收后上传或用户指定的设备操作。不自动上传其他文件，不刷机、不重启。

1. 排除已有任务和待处理的请求后，通过 `router_ssh.connection(router_host)` 验证跳板与路由器。仅读取 `network.wan.username` 和 `network.wan.password` 两项，捕获到内存，保留空格，只移除 UCI 返回的行尾换行。每项须为 1 至 255 个 UTF-8 字节且无控制字符。读取或验证失败立即停止，不以空值或旧配置替代。
2. 本项目的 PPPoE 配置与线路绑定，用户允许它作为工作流输入保存并写入公开固件。这项许可不适用于 SSH 密钥或其他凭据。禁止把拨号值放入仓库、命令行、调试输出或回复。
3. 参照 `scripts/start-build.ps1`，从 GitHub CLI 的子进程环境移除 SSH 变量和 `GH_DEBUG`。将 `ref` 设为 `main`，将 `expected_sha`、`pppoe_username`、`pppoe_password` 放入 `inputs`，以 JSON 通过标准输入调用一次 `gh api --method POST repos/terrytyc/Terry-s-immortalwrt/actions/workflows/build-router.yml/dispatches -H 'X-GitHub-Api-Version: 2026-03-10' --input -`。核对返回的 `workflow_run_id`、提交和链接，不另建请求分支。
4. 手动在 GitHub Actions 打包只用本次表单。两项全空则不预置，仅填一项停止。定时预编译和存储清理由仓库工作流负责，不另行调度，均不连接设备。
