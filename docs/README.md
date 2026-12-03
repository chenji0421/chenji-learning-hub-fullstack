# Chenji Learning Hub 文档

这里是 **Chenji Learning Hub**（https://chenji.felixfu.xyz ）的维护文档目录。

## 快速导航

| 文档 | 说明 |
|---|---|
| [账号登录与密码管理指南](./guides/账号登录与密码管理指南.md) | 本站账号密码登录、密码初始化 / 修改、忘记密码与常见问题 |
| [GitHub自动部署指南](./guides/GitHub自动部署指南.md) | GitHub Actions 自动部署的原理、Secrets 配置与排查 |
| [云服务器部署指南](./guides/云服务器部署指南.md) | 从零把全栈项目部署到云服务器（Docker + Nginx） |
| [数据库说明](./guides/数据库说明.md) | 本地 SQLite / 线上 PostgreSQL 的数据结构与连接方式 |
| [知识工作站使用指南](./guides/知识工作站使用指南.md) | v1.7.0 资料库、统一知识笔记、可编辑首页与 DeepSeek AI 的用法与安全配置 |
| [知识库 Agent 使用指南](./guides/知识库Agent使用指南.md) | v1.8/v1.9 自动摄取、后台 Worker、全库检索问答、多级知识分类与优化整理、隐私排除、费用与备份说明 |
| [数据库备份和恢复](./guides/数据库备份和恢复.md) | v1.6.3 三层备份：首次部署前置 L2、真实生产卷、数据库/PDF 一致性、配对恢复与隔离演练 |
| [整机灾难恢复方案](./guides/整机灾难恢复方案.md) | `.env` / `AUTH_SECRET` / SMTP / SSH 的独立保管、轮换与整机重建 Runbook（仅方案） |
| [服务器运维手册](./guides/服务器运维手册.md) | SSH 登录、日志、更新、重启、故障排查 |

## 仓库入口

- 项目主页：[README.md](../../README.md)
- 版本记录：[CHANGELOG.md](../../CHANGELOG.md)
- 部署辅助说明：[deploy/SERVER_DEPLOY.md](../../deploy/SERVER_DEPLOY.md)

## 文档约定

- 所有文档使用**简体中文**，文件名中的中文是有意为之，方便直接阅读。
- 涉及域名统一为 `chenji.felixfu.xyz`，GitHub 用户统一为 `chenji0421`。
- 不出现任何真实密钥、token、私钥内容。
