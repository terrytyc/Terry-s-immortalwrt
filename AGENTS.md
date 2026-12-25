# Terry's immortalwrt

默认维护 `terrytyc/Terry-s-immortalwrt`，使用中文回复。先确认当前仓库，按 [`$terry-immortalwrt` 项目技能](.agents/skills/terry-immortalwrt/SKILL.md) 操作。新固件通过验收后默认上传到路由器 `/root/`。不自动刷机、重启或改动其他仓库。

## 日常修改

- 先核对远端 `main`，阅读最新的 `AGENTS.md` 和 `README.md`。直接在本地 `main` 维护，只在工作区干净且可以快进时更新。保留用户改动和独立提交。
- 非 SSH 操作移除 `ID_RSA`。云机缺少依赖时执行 `env -u ID_RSA bash scripts/setup-cloud.sh`，再用 `PATH="$HOME/.local/bin:$PATH" env -u ID_RSA PYTHON=/usr/bin/python3 bash scripts/test-firmware-fixes.sh` 自检。询问打包、查看状态、修改代码或要求测试时均不自动编译。
- 不把私钥、环境变量值或凭据写入 Git、分支名、日志或回复。日常修改和查询不连接设备。读取拨号设置、上传新固件或按要求操作路由器时遵循[连接与传输说明](.agents/skills/terry-immortalwrt/references/router.md)，路由器指纹自动接受，VPS 指纹变化时停止并询问是否接受。

## 用户明确要求打包时

1. 使用 GitHub 连接器读取本仓库当前 `main` 的 SHA。只打包已合入的提交。如果用户要求包含尚未合入的修改，先说明待合入的内容，不要打旧版、擅自合并或用临时分支的代码发布。
2. 同时检查 `build.yml`、`build-router.yml` 和已有请求分支。有在运行或排队的正式任务就返回其链接，有待处理的请求就先查状态。每次需求只调度一次。响应不明先查记录，不自动重试。
3. **Codex Cloud 默认使用路由器当前 WAN 的 PPPoE 账号和密码。** 按[项目技能](.agents/skills/terry-immortalwrt/SKILL.md#设备与拨号)读取和校验，失败立即停止。直接调度 `main` 的 `build-router.yml`，传入核对过的 `expected_sha`，不创建请求分支。输入随运行保存，并写入公开固件。
4. 用户明确要求不预置拨号信息时，才能改用无凭据的 `codex-cloud/request-firmware` 入口。手动从 GitHub Actions 打包只用当次表单，两项留空不预置，仅填一项停止，不读取仓库保存的旧拨号设置。
5. 核对 `workflow_dispatch` 的运行编号、时间和 SHA，给用户正式运行链接。请求成功仅代表已调度。
6. 跟进正式运行至结束。成功验收后，除非用户明确跳过上传，按[固件上传步骤](.agents/skills/terry-immortalwrt/references/router.md#新固件上传)将本次 Release 或备用 Actions 产物中的 `.img.gz` 上传至路由器 `/root/`，无需再次确认。报告下载链接、远端路径、大小和 SHA-256。失败、取消、自检和单纯查进度均不上传。上传失败单独报告，不重编、不刷机、不重启。

## 一次性请求分支

- 明确要求不预置账号密码时，使用 GitHub 连接器在已核实的 `main` SHA 上创建 `codex-cloud/request-firmware`，先核对 `create` 事件的 `cloud-request.yml`，再查其调度的 `build.yml`。仅当缺少创建分支工具且确认尚未提交请求时，才可在核对 origin 和远端 main 后执行 `git push --force-with-lease=refs/heads/codex-cloud/request-firmware: origin <已核实的main完整SHA>:refs/heads/codex-cloud/request-firmware`。空租约只允许新建。
- 仅在用户要求**验证云端入口**时，用连接器创建 `codex-cloud/check-firmware`，只做检查点密钥预检和 `check-fixes.yml` 自检。两个保留名称都不用于开发，不覆盖已有分支，不用普通强推或其他分支触发。
- 定时预编译和存储清理由 GitHub 工作流负责。不要在会话启动时另行调度。
