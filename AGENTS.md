# Terry's immortalwrt

本仓库是 `terrytyc/Terry-s-immortalwrt`。使用中文回复。云环境可能同时包含其他项目，先确认操作的是本仓库。

## 日常修改

- 若云机检出的是旧版，在工作区干净、当前分支为 main 且能快进时同步最新 main。保留其他分支和未提交改动。
- 默认只改代码和自检。Ubuntu CI 依赖见 `.github/workflows/check-fixes.yml`。云机缺少依赖时执行 `bash scripts/setup-cloud.sh`，再用 `PATH="$HOME/.local/bin:$PATH" PYTHON=/usr/bin/python3 bash scripts/test-firmware-fixes.sh` 自检。用户询问打包、查看状态、要求测试或明确不编译时，都不要发起正式编译。
- 不把本机文件、路由器配置、SSH 私钥、拨号信息写入 Git、分支名、日志或回复。云端任务无需连接个人电脑和路由器。

## 用户明确说“打包”或要求正式编译时

1. 使用 GitHub 连接器读取本仓库当前 `main` 的 SHA。只打包已合入的提交。如果用户要求包含尚未合入的修改，先说明待合入的内容，不要打旧版、擅自合并或用临时分支的代码发布。
2. 检查 `build.yml` 和 `build-router.yml` 是否已有运行中或排队的正式任务。有则返回原链接。只发起一次请求，优先通过 GitHub 的创建分支工具在该 SHA 上创建 `codex-cloud/request-firmware`。无需提交文件或填写密码。已有请求分支时只查状态，不覆盖、不重建。
3. 仅在没有创建分支工具且确认尚未提交请求时，可在已授权的本仓库用 Git 创建同名分支。先核对 origin 和远端 main，再执行 `git push --force-with-lease=refs/heads/codex-cloud/request-firmware: origin <已核实的main完整SHA>:refs/heads/codex-cloud/request-firmware`，空租约只允许新建。禁止用普通强推或其他分支触发。
4. 在该 SHA 的 `create` 事件中核对 `cloud-request.yml`，再查 `workflow_dispatch` 的 `build.yml`。按本次请求的时间和运行编号对应，给用户正式运行链接。请求成功仅代表已调度。若响应不明先查现有任务，不自动重试。验收成功后给出对应的固件下载链接和 SHA-256，发布失败时核对 Actions 产物。

仅在用户要求**验证云端入口**时，可以用相同的创建分支工具创建 `codex-cloud/check-firmware`。它只做构建设置预检和 `check-fixes.yml` 自检。两个名字都保留给一次性请求，不在上面开发。
