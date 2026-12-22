# Delphi · 公网部署操作指南（DEPLOY.md）

本指南覆盖 **推上 GitHub → 部署到 Sealos 国内容器云 或 香港/国内云服务器** 的完整步骤，以及后续修改代码后的更新流程。

---

## 一、第一步：推送代码到 GitHub（通用前置步骤）

1. 在 GitHub 新建一个仓库（例如 `delphi-coding-agent`，公开或私有均可；若希望 Sealos 直接免密拉取镜像，建议设为 **Public**，或将 GHCR Package 设为 Public）。
2. 在本机 PowerShell 执行（把 `<你的GitHub用户名>` 和 `<仓库名>` 替换掉）：

```powershell
cd "c:\Users\林轩\OneDrive\Desktop\简历\coding-agent-mvp"
git remote add origin https://github.com/<你的GitHub用户名>/<仓库名>.git
git branch -M main
git push -u origin main
```

> **安全检查**：仓库里的 `.gitignore` 已强制屏蔽 `.env` 与 `workspaces/`，推送前可用 `git status --ignored` 确认 `.env` 未被纳入版本控制。

3. 推送后，GitHub 仓库顶部的 **Actions** 页面会自动运行 `Build & Push Delphi Docker Image`，约 1～2 分钟后生成现成镜像：
   `ghcr.io/<你的GitHub用户名>/<仓库名>:latest`（注意全小写）。
   - 如果仓库是私有的，或首次推送后 GHCR 包默认私有，请到 GitHub 个人主页 → **Packages** → 点进该镜像 → **Package settings** → **Change visibility → Public**，方便 Sealos / 云服务器免密拉取。

---

## 二、方案 A：Sealos 国内容器云部署（免备案 + 自带 HTTPS + 国内极速）

适合：**不想买服务器和域名、希望 5 分钟上线且国内面试官秒开**。

1. 打开 [cloud.sealos.run](https://cloud.sealos.run) 登录（微信扫码即可，新用户通常有免费体验额度，支付宝充几块钱可跑很久）。
2. 打开桌面应用 **应用管理（App Launchpad）** → 点击右上角 **新建应用**：
   - **应用名称**：`delphi`
   - **镜像名**：填入刚构建好的 `ghcr.io/<你的github用户名>/<仓库名>:latest`（若国内拉取 ghcr 较慢，可先在本地或阿里云免费个人镜像仓库 ACR 同步一份）
   - **配置规格**：`0.5 Core / 512 MiB`（或 `1 Core / 1 GiB`，日常简历展示 0.5C/512M 足够）
   - **容器端口**：`8000`，勾选 **开启外网访问**（协议选 `HTTP`，Sealos 会自动分配 `https://xxxx.cloud.sealos.run` 免费 HTTPS 域名，无需备案）
3. **挂载持久化存储（关键，防止重启丢用户与作品）**：
   - 展开 **高级配置 → 本地存储**：
   - 新增存储卷：挂载路径填 `/app/workspaces`，容量 `1 GiB`（够存数千个作品与头像）。
4. **配置环境变量**：
   - 展开 **高级配置 → 环境变量**，填入以下几项：
     - `LLM_BASE_URL` = 你的模型接口地址（如 `https://api.deepseek.com/v1`）
     - `LLM_API_KEY` = 你的真实 API Key
     - `LLM_MODEL` = 你的默认模型名（如 `deepseek-chat`）
     - `PREVIEW_SIGNING_SECRET` = 随便生成一串 64 位随机十六进制字符
     - `FREE_DAILY_USER_LIMIT` = `5`（每个访客/账号每日免费体验 5 次，填自有 API Key 不限）
     - `FREE_DAILY_GLOBAL_LIMIT` = `50`（全站每日默认 Key 最多消耗 50 次，防刷封顶）
     - `ADMIN_EMAILS` = `你的管理员注册邮箱`（逗号分隔；仅白名单账号登录后可见「管理后台」）
     - `DELPHI_ENV` = `development`（若配置了下方 SMTP 邮箱发信，改为 `production`）
     - （可选）`SMTP_HOST` / `SMTP_PORT` / `SMTP_USER` / `SMTP_PASS`（配 QQ 邮箱授权码后即可真发邮件验证码，同时把 `DELPHI_ENV` 改 `production`）
5. 点击右上角 **部署应用**，等待状态变为 **Running**，点击外网地址即可访问 `https://xxxx.cloud.sealos.run`！
   - 若想让「发布」弹窗里的链接固定显示该域名，可把分配到的 `https://xxxx.cloud.sealos.run` 补填进环境变量 `PUBLIC_BASE_URL`（不填也能通过反代请求头自动识别）。

---

## 三、方案 B：云服务器 + Docker Compose 部署（最稳、0 休眠）

适合：**阿里云 / 腾讯云轻量应用服务器**（推荐选 **中国香港 / 新加坡** 节点免备案，或大陆节点用 IP 直接访问 / 已备案域名）。

### 1. 服务器安装 Docker（Ubuntu / Debian 通用）

```bash
curl -fsSL https://get.docker.com | sh
docker compose version
```

### 2. 拉取代码并配置 `.env`

```bash
git clone https://github.com/<你的GitHub用户名>/<仓库名>.git delphi
cd delphi
cp .env.example .env
nano .env
```

在 `.env` 中重点填好：
- `LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL`
- `PREVIEW_SIGNING_SECRET`（可用 `python3 -c "import secrets; print(secrets.token_hex(32))"` 生成）
- 如果要直接用 **IP:8000** 访问：保持 `HOST_PORT=8000` 即可，记得在云厂商安全组/防火墙放行 `8000` 端口。
- 如果绑定了**自有域名**（如 `delphi.yourdomain.com`，已做 A 记录解析到服务器 IP）：
  - 在 `.env` 填 `DELPHI_DOMAIN=delphi.yourdomain.com` 与 `PUBLIC_BASE_URL=https://delphi.yourdomain.com`
  - 在安全组放行 `80` 和 `443` 端口。

### 3. 一键启动

- **方式 1：直接 IP + 端口访问（最快，免域名）**

```bash
docker compose up -d --build
```
浏览器访问 `http://<你的服务器公网IP>:8000`。

- **方式 2：自有域名 + Caddy 自动签发免费 HTTPS（推荐放简历）**

```bash
docker compose --profile https up -d --build
```
Caddy 会自动申请 Let's Encrypt 免费证书并开启 SSE 零缓冲反代，约 20 秒后即可访问 `https://delphi.yourdomain.com`。

### 4. 查看运行状态与日志

```bash
docker compose ps
docker compose logs -f delphi
```

---

## 四、后续修改代码后怎么更新线上？

1. 在本地电脑正常修改代码、运行 `.\.venv\Scripts\python.exe tests/test_smoke.py` 验证通过后推送：

```powershell
git add .
git commit -m "feat: 你的改动说明"
git push
```

2. 更新线上（**`workspaces/` 里的账号、作品与市场数据会完整保留，不会丢失**）：
   - **Sealos**：等 GitHub Actions 跑完（约 1 分钟），到 Sealos 应用详情页点一次 **变更/重启** 即可拉取最新 `:latest` 镜像。
   - **云服务器**：SSH 登录后执行两行命令（约 15 秒完成热更新）：

```bash
cd ~/delphi
git pull && docker compose up -d --build
# 若启用了 Caddy HTTPS，则执行：
# git pull && docker compose --profile https up -d --build
```

---

## 五、上线后快速验收清单

- [ ] 打开首页 `/api/health` 返回 `{"status": "ok", "llm_configured": true, ...}`
- [ ] 在电脑和手机浏览器都能正常打开首页、试玩市场里的贪吃蛇、玩工作台伊卡洛斯小游戏
- [ ] 实际用一句话让 Pythia 生成一个小应用，确认 SSE 流式动效与预览沙箱均正常
- [ ] 点击「发布」，确认生成的公网链接以 `https://` 或公网地址开头（不出现 `127.0.0.1` 或 `172.17.x.x`）
- [ ] 测试注册/登录流程（演示模式看模拟收件箱验证码，或生产模式查收真实 SMTP 邮件）
