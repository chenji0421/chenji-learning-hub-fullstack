# chenji.felixfu.xyz server deployment

This folder contains the Docker Compose setup for deploying Chenji Learning Hub on the server.

## DNS

Create an A record:

```text
chenji.felixfu.xyz -> 116.62.206.232
```

## 首次登录：给已有管理员设置本地密码

登录用本站自己的**账号 + 密码**（账号就是原来的用户名，例如 `chenji0421`），
**不需要 GitHub**。容器跑起来之后执行：

```bash
cd /opt/chenji-learning-hub
docker compose exec backend python scripts/set_local_password.py
```

脚本会：

1. 自动定位已有的管理员账号（不新建重复用户，账号 id、用户名和历史数据不变）
2. 显示该账号的 id / username / is_admin，确认没有选错人
3. 用 `getpass` 交互输入密码（输入时不显示，也不会进 shell 历史）

密码至少 8 位，库里只存 Argon2id 哈希，不保存明文。之后忘记密码也用同一个脚本重置。
邮箱是可选的，脚本会问但可以留空（只作为将来找回密码的资料，登录不需要它）。

设好之后打开 https://chenji.felixfu.xyz/#/login 用账号 + 密码登录。

> 数据库里原本没有任何账号时（全新部署），脚本会创建一个新的管理员账号。

## GitHub OAuth（可选，迁移期备用）

> 本地登录已不依赖 GitHub，**不配也能正常登录**。`GITHUB_CLIENT_ID` 留空时，登录页会自动隐藏「使用 GitHub 登录」备用入口。

Create a GitHub OAuth App with:

```text
Homepage URL:
https://chenji.felixfu.xyz

Authorization callback URL:
https://chenji.felixfu.xyz/api/auth/github/callback
```

## Server files

Clone the repository on the server, for example:

```bash
sudo mkdir -p /opt/chenji-learning-hub
sudo chown "$USER":"$USER" /opt/chenji-learning-hub
git clone https://github.com/chenji0421/chenji-learning-hub-fullstack.git /opt/chenji-learning-hub
cd /opt/chenji-learning-hub
cp .env.server.example .env
```

Fill `.env` with the real GitHub OAuth values and a strong `AUTH_SECRET`.

Generate a secret with:

```bash
openssl rand -hex 32
```

## Start the app

```bash
docker compose -f docker-compose.server.yml up -d --build
```

The frontend container listens on:

```text
127.0.0.1:18080
```

The backend is only reachable inside the Compose network. Requests to `/api` are proxied by the frontend Nginx container.

## Host Nginx

Use `deploy/nginx-host-example.conf` as the host-level Nginx site, then add HTTPS with Certbot or the server's existing certificate workflow.

## Update

```bash
cd /opt/chenji-learning-hub
git pull --ff-only
bash scripts/deploy-production.sh
```

## GitHub Actions deploy

The repository includes `.github/workflows/deploy.yml`. It deploys automatically when `main` receives a push, and it can also be run manually from the GitHub Actions page.

Add these repository secrets before relying on automatic deploys:

```text
DEPLOY_HOST=116.62.206.232
DEPLOY_USER=<server user>
DEPLOY_PORT=22
DEPLOY_PATH=/opt/chenji-learning-hub
DEPLOY_SSH_KEY=<private deploy key>
```

自动部署不要求服务器连接 GitHub。GitHub Actions 会检出已经通过 CI 的代码，打包后通过 SSH 上传到服务器。
上传的压缩包校验成功后，旧目录会改名为带时间戳的 `.pre-release-*` 备份，原有 `.env` 会复制回新目录。
部署目录始终保持 `/opt/chenji-learning-hub`，Docker 命名卷不会被删除或重建，因此 SQLite 和上传数据仍会保留。

The server-side `.env` file must still be created manually and must not be committed.

## Backup

The default SQLite database is stored in the Docker volume `chenji-learning-hub-fullstack_chenji_data`.
Back up this volume regularly before upgrading or deleting containers.
