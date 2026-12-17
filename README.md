# 小奥工作台 Windows 发布仓库

小奥工作台提供邮件验证码获取、腾讯会议预约和 QQ 小奥同学。Windows 便携包支持当前用户部署，以及工作台内的管理员和普通成员账号。邮箱、腾讯会议、QQ 机器人和模型服务使用部署者或成员自己的授权。

## 现在就能用的 Agent 部署方式

> 请从 https://github.com/AaronChen1314/xiaoao-workbench 克隆当前 main，在 Windows 普通账户下按 docs/WINDOWS_DEPLOYMENT.md 用 deploy/windows/install_source.py 部署小奥工作台，验证本机健康检查并打开首次设置，账号和 API 由我自己填写。

Agent 需要能执行本机命令。源码安装需要 Git、Python 3.11 或以上版本和 pip，首次构建需联网。安装到当前用户目录，重复执行可复用同一提交的构建。首次启动请在浏览器设置部署管理员密码。

**当前范围**包括成员管理、邮件验证码、个人通知邮箱、智能秘书、网页小奥，以及腾讯会议与 QQ 邀请配对的接入代码。仅开放部署管理员和普通用户。真实收信、建会、后台推送与 QQ 配对需另行配置和联调。未包含科研工具、资讯榜单或平台管理控制台。

## 部署文档与便携包

从下载、首次登录到配置及真实链路验收，见 [Windows 部署手册](docs/WINDOWS_DEPLOYMENT.md)。

后续维护和故障修复，见 [目标、技术路径与 Agent 接手指南](docs/MAINTAINER_HANDOFF.md)。

正式发布后，将 [部署技能](skills/xiaoao-windows-deploy/SKILL.md) 加载到支持本机执行的 Codex，再输入：

> 在这台 Windows 上部署小奥工作台，用我自己的账号和 API。

首次启动时，在工作台设置应用管理员密码。按需连接服务并完成平台授权，然后由工作台管理员邀请普通成员。密码和 API 密钥直接填写在工作台或平台页面。

## 发布进度

源码和部署文档已公开。正式 Windows 便携包尚未发布，GitHub 的源码 ZIP 不含便携运行时。内部 Windows x64 ZIP 已通过浏览器测试，可用包内 Python 启动、创建管理员、登录和重启复用数据库。数据默认保存在 `%LOCALAPPDATA%\XiaoAoWorkbench\data`。正式发布时提供对应的源码标签、一个便携 ZIP 及其 SHA-256。

内部 ZIP 用 `python deploy/windows/build_portable.py <输出文件.zip>` 构建。解压后运行 `Start-XiaoAo.cmd`，工作台默认只监听 `127.0.0.1:49707`。Agent 可从 `/health/windows` 确认进程是否已就绪以及还需不需要创建管理员。首次创建管理员时，从启动器打开带一次性令牌的页面。

便携工作台的管理员可从首页「接入服务」进入「管理模型服务」。填写自己的 OpenAI 兼容接口地址、模型名称和 API Key，保存后即可用于网页小奥。对话可用一次测试请求验证，语音识别可单独配置。API Key 加密保存在本机工作台数据库中，保存后页面只显示是否已配置。QQ 网关继续使用它自己的模型和语音配置。

工作台开放部署管理员和普通用户两个应用角色。管理员在网页版小奥同学发送「将QQ账号为12345678的用户，姓名为张三添加至小奥同学」，复制生成的专属链接并私发给受邀人。对方通过链接添加机器人后，向机器人私聊发「你好」，工作台使用 QQ 回传的 OpenID 激活普通用户绑定。

部署时为工作台提供同一机器上 QQ 网关所用的机器人 AppID 和 AppSecret。构建 QQ 运行时时，`deploy/patch-qqbot-admin.mjs` 接入官方插件的好友添加事件。专属链接是一次性凭据，管理员应只转发给受邀人。数字 QQ 号用于工作台账号，QQ 平台回传的 OpenID 用于识别私聊发送者。

本地测试验证了 POP3 验证码解析与撤权、会议任务与通知、秘书网页、QQ 事件签名及重复问候。外部请求使用测试替身。内部 ZIP 带有工作台和 QQ 桥接源码，尚缺生产 QQ 所需的 PostgreSQL 与 OpenClaw 运行时，以及 Windows 腾讯会议 CLI/OAuth 的真实链路验收。正式发布前还需在 Windows 标准账户上，用测试邮箱、腾讯会议账号和全新的 QQ 成员走完真实收发。

发布包的入口和验收要求见 [Windows 正式发布约定](skills/xiaoao-windows-deploy/references/release.md)。
