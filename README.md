# 小奥工作台 Windows 发布仓库

小奥工作台提供邮件验证码获取、腾讯会议预约和 QQ 小奥同学。Windows 便携包计划支持当前用户部署，以及工作台内的管理员和普通成员账号。邮箱、腾讯会议、QQ 机器人和模型服务使用部署者或成员自己的授权。

## 一句话部署

正式发布后，将 [部署技能](skills/xiaoao-windows-deploy/SKILL.md) 加载到支持本机执行的 Codex，再输入：

> 在这台 Windows 上部署小奥工作台，用我自己的账号和 API。

首次启动时，在工作台设置应用管理员密码。按需连接服务并完成平台授权，然后由工作台管理员邀请普通成员。密码和 API 密钥直接填写在工作台或平台页面。

## 发布进度

当前为私有筹备仓库。内部 Windows x64 ZIP 已通过浏览器测试，可用包内 Python 启动、创建管理员、登录和重启复用数据库。数据默认保存在 `%LOCALAPPDATA%\XiaoAoWorkbench\data`。正式发布时提供对应的源码标签、一个便携 ZIP 及其 SHA-256。

内部 ZIP 用 `python deploy/windows/build_portable.py <输出文件.zip>` 构建。解压后运行 `Start-XiaoAo.cmd`，工作台默认只监听 `127.0.0.1:49707`。Agent 可从 `/health/windows` 确认进程是否已就绪以及还需不需要创建管理员。首次创建管理员时，从启动器打开带一次性令牌的页面。

工作台开放部署管理员和普通用户两个应用角色。管理员在网页版小奥同学发送「将QQ账号为12345678的用户，姓名为张三添加至小奥同学」，复制生成的专属链接并私发给受邀人。对方通过链接添加机器人后，向机器人私聊发「你好」，工作台使用 QQ 回传的 OpenID 激活普通用户绑定。

部署时为工作台提供同一机器上 QQ 网关所用的机器人 AppID 和 AppSecret。构建 QQ 运行时时，`deploy/patch-qqbot-admin.mjs` 接入官方插件的好友添加事件。专属链接是一次性凭据，管理员应只转发给受邀人。数字 QQ 号用于工作台账号，QQ 平台回传的 OpenID 用于识别私聊发送者。

本地测试验证了 POP3 验证码解析与撤权、会议任务与通知、秘书网页、QQ 事件签名及重复问候。外部请求使用测试替身。内部 ZIP 带有工作台和 QQ 桥接源码，尚缺生产 QQ 所需的 PostgreSQL 与 OpenClaw 运行时，以及 Windows 腾讯会议 CLI/OAuth 的真实链路验收。正式发布前还需在 Windows 标准账户上，用测试邮箱、腾讯会议账号和全新的 QQ 成员走完真实收发。

发布包的入口和验收要求见 [Windows 正式发布约定](skills/xiaoao-windows-deploy/references/release.md)。
