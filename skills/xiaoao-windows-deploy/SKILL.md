---
name: xiaoao-windows-deploy
description: Deploy or resume deployment of the XiaoAo workbench portable Windows release as the current user. Use when asked to install 小奥工作台 or 小奥同学 on Windows with one sentence, including its mail, Tencent Meeting, QQ and application-admin setup.
---

# 一句话部署小奥工作台

默认请求是「在这台 Windows 上部署小奥工作台，用我自己的账号和 API」。使用当前 Windows 用户目录、本机访问和唯一正式发布包。应用管理员及其邀请的普通成员都由工作台管理。

如用户指定从公开源码安装，在干净的官方 Git 工作副本根目录运行 `python deploy/windows/install_source.py`，要求 Windows x64、Git、Python 3.11+ 和 pip。该命令构建并校验本地 ZIP、调用同一安装脚本并检查健康状态，完成后直接执行第 4 步。不得将 GitHub 自动生成的源码 ZIP 当作便携 ZIP。

1. 优先识别用户提供的便携 ZIP、发布链接或已有安装。否则使用本文件中已登记的官方发布源。只有来源符合用户授权且能取得该 ZIP 的发布 SHA-256 时才部署。没有登记来源或有多个候选时，集中请用户提供正式发布页，或便携 ZIP 和发布方公布的 SHA-256。源码下载包和现有云端目录不能作为便携包。
2. 使用相对于本文件的 `scripts/Install-XiaoAo.ps1` 在当前用户目录校验、解压、启动。用 shell 参数传文件路径及 SHA-256。对于远程发布，先把 ZIP 下载到当前用户有权写入的路径。脚本会复用同一 SHA-256 已安装的程序，不会把现有配置目录当成临时目录。
3. 查询 `http://127.0.0.1:49707/health/windows`，预期服务名为 `xiaoao-workbench`。根据 `setup_required` 确认当前应出现首次安装向导还是登录页。安装脚本返回的启动请求需要该检查通过才能报告启动成功。发现端口冲突时报告冲突，保留占用端口的进程。
4. 把需要用户操作的内容留在工作台或平台的授权界面。首次部署由用户设置应用管理员密码，按需配置邮箱授权码、QQ 和模型凭据，或完成腾讯会议的 OAuth。不要要求用户把密钥贴进对话、命令行或日志。用户完成后从现有状态续跑。使用已有的连接检查和状态页确认各模块，区分网页已启动、外部账号已授权和真实业务已验证。连接检查可自动执行，真实建会、发送通知和发邀请按用户授权办理。
5. 返回本机入口及模块状态。一句话未指定团队网络访问时，使用本机入口。管理员可以先在本机验收普通成员角色。只有用户提出从其他电脑访问时，才按发行包支持的方式配置并检查网络可达性。

便携 ZIP 约定见 [release.md](references/release.md)。正式包只从 [小奥工作台正式发布页](https://github.com/AaronChen1314/xiaoao-workbench/releases) 获取。没有对应的正式 ZIP 和校验值时，报告尚未发布。
