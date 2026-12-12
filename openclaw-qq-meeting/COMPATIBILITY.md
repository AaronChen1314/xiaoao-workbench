# QQ / OpenClaw 兼容性与安全边界

本地扩展实现真实 OpenClaw 插件接口，不代替 QQ 官方通道。当前仅声明支持 **OpenClaw 2026.11.3** 与 **`@tencent-connect/openclaw-qqbot` 2.0.4**；插件启动会拒绝其他 host 版本，升级必须重新验证。Node 使用 24.22.1。包版本存在已通过 npm registry 查询确认；这不等于真实机器人验收。

## 已检查的官方源码

- [OpenClaw 2026.11.3 tool context](https://github.com/openclaw/openclaw/blob/v2026.11.3/src/plugins/tool-types.ts)：`messageChannel`、`agentAccountId`、`requesterSenderId`、`sessionKey` 为可信工厂上下文，版本 2 要求 `assertInvocationCurrent`。该版本**没有**工具工厂 `messageId` 或 `runId`，扩展不伪造这些字段。
- [可信入站事件](https://github.com/openclaw/openclaw/blob/v2026.11.3/src/plugins/hook-message.types.ts) 与 [正文投影](https://github.com/openclaw/openclaw/blob/v2026.11.3/src/hooks/message-hook-mappers.ts)：`before_dispatch.content` 来自 `BodyForCommands` / `RawBody`。仅解析这个当前消息字段，绝不从 `bodyForAgent`、引用内容、历史或模型文本提取确认。
- [普通入站 dispatch](https://github.com/openclaw/openclaw/blob/v2026.11.3/src/auto-reply/reply/dispatch-from-config.choose-route.ts)：普通会话使用 `before_dispatch`，`inbound_claim` 主要服务插件拥有的 conversation binding。本扩展没有接管整个会话，因此选用前者；不依赖只存在于类型定义却未发出的事件。
- [QQ 正文构建](https://github.com/tencent-connect/openclaw-qqbot/blob/v2.0.4/src/dispatch/body-assembler.ts) 与 [QQ 入站上下文](https://github.com/tencent-connect/openclaw-qqbot/blob/v2.0.4/src/dispatch/ctx-builder.ts)：STT 供模型理解，语音的 RawBody 可能为空，因此语音可以准备草稿；最终确认使用摘要后的独立文字“确认”，不要求输入确认码。
- [OpenClaw 公开 runtime](https://github.com/openclaw/openclaw/blob/v2026.11.3/src/plugins/runtime/types-channel.ts) 的 `channel.outbound.loadAdapter` 与 [加载器](https://github.com/openclaw/openclaw/blob/v2026.11.3/src/channels/plugins/registry-loader.ts)：从运行中注册表取得实际 QQ adapter，避免重复加载另一份 QQ 插件状态。
- [QQ adapter](https://github.com/tencent-connect/openclaw-qqbot/blob/v2.0.4/src/channel.ts) 为 `deliveryMode=direct`，并在错误时抛出异常，成功返回 QQ 平台 messageId。扩展的摘要和 `qq.meeting.send` 直接调用该 adapter，避开 OpenClaw 自有延迟重试队列。PostgreSQL Worker 是唯一会议提醒调度者。
- [Gateway method 注册](https://github.com/openclaw/openclaw/blob/v2026.11.3/src/plugins/plugin-api.types.ts) 支持 `registerGatewayMethod`、`operator.write`。自定义方法另要求独立出站 HMAC 密钥，只允许 C2C、短有效期和有界文本；不向模型注册这个方法。

## 确认协议

网站请求为 `{tool:{…},event:{message_id,text,channel,chat_type,received_at,source}}`。完整 body 与 account/sender/session/timestamp 一起签名。模型参数只允许查询、准备草稿、匹配联系人；身份、事件、确认码执行均不能由模型自行提供。

`prepare` 成功后，插件将服务器摘要直接发送到当前工厂的可信 QQ sender。仅在收到平台 messageId 后发 `mark_presented`。确认码不返回模型，避免模型改写摘要后附上码。后续真实 `before_dispatch` 消息可用“确认”“确认预约”“确认修改”“确认取消”或“放弃”提交，旧 `确认 CODE` / `取消 CODE` 格式仍兼容。网站选择同一绑定/会话的最新草稿，并验证原消息区别、真实时间、有效期、版本和已展示状态；持久消息回执阻止重放确认新草稿。

工具工厂按 account + sender + session 缓存当前已接收事件，缓存仅关联草稿与查询，不具有执行确认的权限。缺少事件或可信元数据时不提供工具；主会话共享配置直接拒绝启动。模板采用 `session.dmScope=per-account-channel-peer`、关闭 memory 插件及跨会话/文件/命令工具。

## 官方 QQ 插件命令补丁

官方 2.0.4 的 [checkCommandAuth](https://github.com/tencent-connect/openclaw-qqbot/blob/v2.0.4/src/commands/config-util.ts) 把 `allowFrom` 普通成员同时视作管理命令操作人；`/bot-logs`、`/bot-approve`、`/bot-upgrade`、`/bot-clear-storage`、`/bot-streaming`、`/bot-group-always`、`/bot-pairing` 在 [QQ 中间件](https://github.com/tencent-connect/openclaw-qqbot/blob/v2.0.4/src/gateway/middleware-setup.ts) 中先于 OpenClaw hook 执行，不能用模型工具白名单或 host ownerAllowFrom 阻止。

因此交付镜像执行 `deploy/patch-qqbot-admin.mjs`，只将该管理回调改为无条件拒绝。机器人管理通过网站或主机完成；查看本人 OpenID 的 `/bot-me` 保留。该补丁是本项目的安全加固，**不是未经修改的官方包**，不改变 QQ 官方传输、STT 或平台权限。

补丁严格锁定 npm 发布的 `dist/index.cjs` SHA256：

- 原始：`fc6be46f07a79f4fac3ac1ac7baf7701bf18d116b70705b00994eeecc59007c3`
- 修改后：`e95e947696c49d9ad4e23c31fb6acca91d2ca8221a3068580256cb76385dca80`

版本、文件哈希、回调形状任一不同都会构建失败。禁用自动升级，重新安装插件后必须重新应用和核验补丁。不能直接用未加固的同版本插件开展多用户部署。

## 仍需真实环境证明

单元测试中的假 QQ receipt 仅证明控制逻辑，**不证明平台送达**。必须在部署后实测两名真实 QQ 用户分别添加同一 OpenClaw 专项机器人、文字和语音预约、后台权限隔离、主动私聊、邮件兜底以及服务重启恢复。

群聊当前关闭。官方 2.0.4 以群作为会话 route，尚不能证明成员级模型上下文隔离；也未验证个人主体专项机器人的群许可和主动群推送。禁止把插件功能列表当作套餐权限证明。腾讯会议 `--invitees` 不属于本扩展的必要条件；QQ OpenID 不能作为腾讯会议 OpenID 使用。
