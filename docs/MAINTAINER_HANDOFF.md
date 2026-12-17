# 小奥工作台目标、技术路径与 Agent 接手指南

## 产品目标

从 GitHub **一次公开发布同一个版本**。源码标签对应一个 Windows x64 便携 ZIP，正式发布页公布 SHA-256。管理员在目标机器上对 Agent 说「在这台 Windows 上部署小奥工作台，用我自己的账号和 API」，Agent 完成下载、校验、启动和就绪检查。Windows 普通账户即可运行。用户本人只需要设置应用管理员密码、按需提交自有凭据或扫码授权。

应用开放两个角色。管理员配置服务、管理成员并分配权限，普通用户使用本人及已获授权的资源。管理员在网页小奥用一句话生成 QQ 专属邀请，私发给新人。新人通过链接添加机器人后，只需在 QQ 私聊发「你好」即可完成配对。邮箱获取、真实腾讯会议和 QQ 小奥应能在同一个版本中接通。继续复用成熟的视图、权限和持久队列，优先通过小改动解决故障。

## 仓库与当前状态

- GitHub 发布仓库为 `AaronChen1314/xiaoao-workbench`，当前为公开仓库。当前发布工作副本是原工作区下的 `deliverables/xiaoao-workbench-release`。上游在线业务与其单独维护。
- 截至 2026-12-12，内部 ZIP 已用包内 Python 跑通本机启动、创建管理员、登录、配置网页模型、模拟对话和重启保留设置。邮件和 QQ 绑定已有隔离测试。真实 POP3、腾讯会议和 QQ 仍需用独立测试账号验收。
- 便携启动器显式使用本机 SQLite，包里包含工作台和 QQ 桥接源码。仍待落实正式包内的会议 CLI 运行方式、Windows OAuth 状态隔离、QQ 网关和 PostgreSQL 持久任务运行方式。保持这些问题在发布检查清单中。 [GitHub 仓库](https://github.com/AaronChen1314/xiaoao-workbench)

## 技术路径

| 功能 | 入口和数据流 | 排错起点 |
| --- | --- | --- |
| Windows 启动 | Agent 技能校验包哈希并调用启动器。启动器获取用户目录实例锁，加载本地密钥和 SQLite，只监听 `127.0.0.1`。首次设置凭据由启动器传给浏览器。 | [部署技能](../skills/xiaoao-windows-deploy/SKILL.md) · [安装脚本](../skills/xiaoao-windows-deploy/scripts/Install-XiaoAo.ps1) · [启动入口](../deploy/windows/launch.py) · [首次设置路由](../email_web/local_setup.py) |
| 构建便携 ZIP | 构建器基于仓库内的应用文件和 Windows Python 运行时生成 ZIP。开发机用 pip 装载 wheel 到包内，再校验真实解压实例能否启动。 | [构建脚本](../deploy/windows/build_portable.py) · [发布约定](../skills/xiaoao-windows-deploy/references/release.md) |
| 应用角色 | 登记入口创建管理员。普通成员由成员管理或 QQ 邀请产生。权限同时由服务端角色和资源授权约束。 | [账号与数据库](../email_web/models.py) · [成员管理路由](../email_web/module_management.py) · [权限判定](../email_web/permissions_catalog.py) |
| 邮件获取 | 邮箱授权码加密存储。普通用户提取前检查邮箱权限。后端通过 POP3 读取最新邮件，校验主题、发件人、时间及验证码。 | [Web 入口中的 `fetch_code` 与 `fetch_code_stream`](../email_web/app.py) · [邮件解析](../email_web/core/extractor.py) · [现有邮箱管理界面](../email_web/templates/admin.html) |
| 网页小奥 | 管理中心存储加密的对话和语音配置。便携版优先使用页面保存的配置，其他运行方式继续读取环境配置。调用既有工具编排、模型及转写接口。 | [设置路由](../email_web/assistant_admin.py) · [对话与转写](../email_web/assistant_web.py) · [现有管理界面](../email_web/templates/assistant_admin.html) |
| 腾讯会议 | Web 检查用户和会议账号权限，提交持久任务。Worker 领取任务，调用腾讯会议适配器并回写会议信息或待核实状态。OAuth 模块按授权范围管理 CLI 状态。 | [授权与 CLI 状态](../email_web/meeting_auth.py) · [平台适配器](../email_web/meeting_provider.py) · [会议 Worker](../email_web/meeting_worker.py) · [会议操作](../email_web/meeting_operations.py) |
| QQ 邀请与问候 | 网页聊天识别管理员邀请指令，生成含一次性标记的分享链接。官方插件收到好友事件，由签名桥接认领 OpenID。同一 OpenID 的「你好」触发普通成员和绑定的事务写入。 | [邀请逻辑](../email_web/qq_member_invites.py) · [好友事件补丁](../deploy/patch-qqbot-admin.mjs) · [QQ 分派](../openclaw-qq-meeting/index.mjs) · [签名与绑定入口](../email_web/qq_assistant.py) |
| 后台任务 | 会议、秘书和通知各有现有任务模块。生产的统一 Worker 检查 PostgreSQL，QQ 常规业务也有同一数据库约束。 | [统一 Worker](../email_web/unified_worker.py) · [秘书 Worker](../email_web/secretary_worker.py) · [QQ 通知](../email_web/qq_notifications.py) |

### 正式包仍需接通的运行环境

- **会议。** `TMEET_BIN` 指定 CLI。继续复用现有 OAuth 和会议 Worker，并在 Windows 的独立部署目录验证授权、重启和多账号隔离。创建保护以所打包的 CLI 重试行为为依据。`TMEET_CREATE_RETRY_SAFE` 是验证结果的开关，设置为真本身不能改变 CLI 的重试行为。
- **QQ。** 复用现有网关配置、请求签名和插件校验。Web 和网关需要匹配机器人 AppID、共享签名密钥以及本机入口。核对 `MEETING_ASSISTANT_BASE_URL` 指向实际服务端口，验证网关能收到好友事件。源码中已有配置参照，路径和变量需要按 Windows 实例适配。 [网关配置模板](../deploy/openclaw.gateway.json) · [环境变量模板](../.env.qq-assistant.example)
- **数据库。** 便携启动器当前显式设置 SQLite。把 PostgreSQL 接入正式安装时，需要设计明确的首次启动和重启流程，并保留 Worker 的任务持久性及幂等保障。仅修改环境变量模板无法切换便携启动器使用的数据库。

## 出现 Bug 时的接手步骤

1. **定复现范围。** 记录 Git 提交、ZIP 的 SHA-256、Windows 账户类型、模块状态和脱敏报错。优先在发布副本和独立数据目录复现。
2. **从入口查到真实结果。** 启动先看 `/health/windows` 和登录页面。邮箱区分连接、解析、授权。会议对照网页任务状态和腾讯会议客户端。QQ 依次确认分享链接签发、好友事件认领、问候签名和客户端回复。
3. **沿既有代码修复。** 界面优先复用已有模板、表单样式和后台设置页。会议保留持久任务、并发保护与待核实状态。QQ 以机器人账号和平台回传的 OpenID 为准，并保留邀请限时、一次性消耗和签名校验。
4. **验证角色与重启。** 用管理员和普通用户分别检查允许与拒绝的结果。任务重试时确认只执行一次。重启时核对数据、授权和运行状态。
5. **记录证据。** 写清复现输入、修复位置、运行命令，以及结果来自本地模拟、浏览器还是外部平台实测。避免把生产凭据、数据库、邀请链接或真实消息正文放进测试和日志。

常见分支可以这样定位。

| 现象 | 优先核对 |
| --- | --- |
| 安装脚本返回启动请求，但网页打不开 | ZIP 根目录的启动器和包内 Python、用户目录写入、端口占用、单实例锁与浏览器入口。 |
| 会议长时间停在处理中 | Worker 是否领取任务，使用了哪个授权账号及 CLI，存量任务是否进入待核实。真实客户端状态不明时，先确认远端再补偿。 |
| QQ 生成邀请成功，发「你好」无法绑定 | 平台有没有送达带邀请参数的好友事件，事件 OpenID 和发消息的 OpenID 是否属于同一机器人及会话身份，邀请是否已经被领取或过期。 |
| QQ 已能绑定，但会议或秘书指令失败 | 核对 QQ 常规业务的 PostgreSQL 约束和后台进程，再看成员权限与会议 OAuth。邀请激活成功仅验证了配对路径。 |
| 两级权限相关测试突然无法建账号 | 看数据准备是否仍在创建旧版 `admin` 团队管理员。当前发布版测试使用 `system_admin` 和 `user`，以真实权限结果为回归标准。 |

## 本地回归与公开发布验收

在发布仓库根目录执行现有测试。浏览器测试需要维护机已有 Python Playwright 和 Microsoft Edge。

```powershell
python -m unittest discover -s tests -v
python tests/windows_browser_smoke.py
node --check openclaw-qq-meeting/index.mjs
node --check deploy/patch-qqbot-admin.mjs
```

第一条使用独立 SQLite 测试数据，覆盖邮件提取与撤权、QQ 邀请及模型配置。第二条启动隔离的 Windows 实例，覆盖首次设置、管理员登录、模型接入和重启。两条命令均使用替代的外部服务或事件。修改打包或启动时，再用解压后的包运行同一个浏览器测试。

```powershell
python deploy/windows/build_portable.py .\xiaoao-workbench-windows-test.zip
Expand-Archive -LiteralPath .\xiaoao-workbench-windows-test.zip -DestinationPath .\xiaoao-workbench-windows-test
python tests/windows_browser_smoke.py --root .\xiaoao-workbench-windows-test
```

最终 ZIP 需用 Windows 标准账户复测 Agent 从校验到启动，并通过用户手册中的真实邮件、客户端建会与取消、QQ 邀请与「你好」配对，以及普通用户权限验证。检查源码标签与 ZIP 的 SHA-256 对应关系后，再公开发布。 [Windows 部署手册](WINDOWS_DEPLOYMENT.md)

## 2026-12-17 开源版同步记录

- 迁移 r4 成员抽屉、团队邮件筛选和会议管理标签。网页请求使用 `/admin/members/<id>/panel`，旧接口共用同一处理函数。若弹窗报错，先核对返回状态、Content-Type 和登录状态，再检查 `module_management.py` 与 `templates/member_management.html`。多团队不混查，单个团队可自动选中。
- 智能秘书从 `secretary_web.py` 聚合日程，`secretary_repeats.py` 处理重复范围，个人邮箱由 `personal_email_service.py` 维护。团队会议通知依赖 `meeting_notice.py` 和 `notice_dispatch.py`。旧数据库需保留数据目录和加密密钥，升级前备份。内部字段 system_admin 表示部署管理员，禁止恢复第三角色和平台运维入口。
- 从 Git 克隆后使用 `deploy/windows/install_source.py`。若应用控制阻止 SQLAlchemy 的原生扩展，确认构建器使用已锁定摘要的官方纯 Python wheel。禁止关闭安全策略。调试包执行 `python tests/windows_browser_smoke.py --root <解压目录>`，覆盖成员新增、抽屉保存并刷新、秘书切换、邮箱、会议管理和重启。真实平台验收仍按部署手册独立执行。
