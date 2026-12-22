# Delphi · 应愿而生（AI Coding Agent 应用与小游戏创作工作台）

> *Seek the Oracle.* —— 一句话描述灵感，由 AI 助理 **Pythia（皮提亚）** 驱动单 ReAct Coding Agent 实时规划、编码、静态校验、预览自修复并一键发布到作品市场与公网。
>
> **在线体验地址**：[https://delphi-agent.fun](https://delphi-agent.fun)（支持 PC 端与移动端直接访问，免配置即刻体验）

---

## 一、核心亮点

- **单 ReAct Coding Agent + 4 工具闭环 + 双层上下文压缩**（[app/agent.py](app/agent.py)、[app/prompts.py](app/prompts.py)）
  - 支持 `read_file`、`write_file`、批量原子 `patch_file(edits=[...])`（多处改动一次提交、省 50%+ Token 且避免版本碎片）与 `validate_html` 静态门禁；
  - **触发式双层上下文压缩**：单轮内自动折叠被后续改码取代的大段过期 `read_file`/`write_file` 观察；跨轮 10 条内零开销保护 KV Cache，超出后按批次（每 4 条）增量滚动摘要并持久化至 `meta.json`；
  - `stream=True` 实时探测 `tool_calls` 工具名并推送 SSE 活动状态，配合未触发工具时的 HTML 文本提取兜底。
- **沙箱实时预览 & 运行时报错自修复**（[app/main.py](app/main.py)）
  - 预览态 iframe 采用严格沙箱（无 `allow-same-origin`）并自动注入内存 `localStorage` 垫片与报错捕获桥接，出现运行时异常可一键/自动修复；
  - 发布态 `/published/{id}/` 输出纯净快照，彻底隔离调试脚本。
- **作品市场、自动封面与完整用户体系**（[app/market.py](app/market.py)、[app/cover.py](app/cover.py)、[app/auth.py](app/auth.py)）
  - 邮箱两步登录/注册（支持真实 SMTP / Cloudflare Turnstile 与免配置演示双模）、SQLite PBKDF2-SHA256 密码存储、多用户项目隔离、自定义头像上传；
  - 市场支持 AI/主题自动 SVG 封面（XML AST 白名单清洗防 XSS）、在线试玩、复刻、点赞收藏、楼中楼评论与通知中心。
- **等待期交互体验**：工作台输入框上方内置无边框伊卡洛斯主题飞行小游戏与持久化排行榜（[app/icarus.py](app/icarus.py)），支持桌面键盘/鼠标与移动端触控。
- **生产级安全加固与自动化测试**：内置 14 项核心冒烟测试（[tests/test_smoke.py](tests/test_smoke.py)）与 37 项红队安全探测脚本（[tests/security_probe.py](tests/security_probe.py)，0 漏洞通过）。

---

## 二、目录结构

```text
coding-agent-mvp/
├── app/
│   ├── main.py          # FastAPI 路由入口、SSE 流式接口、限流/安全响应头中间件、反代域名适配
│   ├── agent.py         # 单 ReAct Coding Agent 循环、流式工具探测与兜底提取
│   ├── prompts.py       # 分模式 System Prompt、提示词润色与运行时报错修复 Prompt
│   ├── workspace.py     # 多用户隔离工作区、版本快照、批量 patch_code_batch、无损回滚与静态校验
│   ├── auth.py          # SQLite 用户认证、人机/邮箱双模核验、防爆破与会话管理
│   ├── market.py        # 作品市场、试玩/评论/点赞收藏/通知中心
│   ├── cover.py         # 自动封面生成与 XML AST 白名单 SVG XSS 清洗
│   ├── icarus.py        # 等待期伊卡洛斯小游戏持久化排行榜与反作弊校验
│   ├── deploy.py        # 本地/公网发布快照与可选 GitHub Pages 推送
│   ├── usage.py         # 模型调用与 Token 用量统计
│   └── config.py        # 环境变量解析、防 SSRF 校验与公网地址配置
├── web/
│   ├── index.html       # 单文件响应式前端（PC + 移动端、浅/深双主题、L 型壳层、互动教程）
│   └── assets/          # 希腊风插画、Pythia 头像与预置封面资源
├── tests/
│   ├── test_smoke.py    # 14 项全链路自动化冒烟测试（Mock LLM，无需真实 Key）
│   └── security_probe.py# 37 项 OWASP & AI Agent 安全红队自动化探测
├── Dockerfile           # 生产容器镜像（Python 3.11-slim + 健康检查 + /app/workspaces 卷）
├── docker-compose.yml   # 一键部署（含可选 Caddy 自动 HTTPS 零缓冲 SSE 反代）
├── Caddyfile            # Caddy 反代配置（flush_interval -1 保障 SSE 实时推送）
├── .env.example         # 环境变量模板（零真实密钥）
└── DEPLOY.md            # Sealos 国内容器云 / 云服务器公网部署操作指南
```

---

## 三、本地快速启动

### 方式 1：Python 本地运行

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env   # 按需填入 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL
.\.venv\Scripts\python.exe run.py
```

访问 `http://127.0.0.1:8000`（也可不改 `.env`，启动后在页面左下角「设置 → 模型配置」填写密钥）。

### 方式 2：Docker Compose 一键运行

```bash
cp .env.example .env
docker compose up -d --build
```

---

## 四、运行测试

```powershell
# 14 项全链路功能冒烟验收（离线 Mock，约 2 秒完成）
.\.venv\Scripts\python.exe tests/test_smoke.py

# 37 项安全红队探测（启动测试实例后执行）
.\.venv\Scripts\python.exe tests/security_probe.py
```

---

## 五、公网部署

完整步骤请见 **[DEPLOY.md](DEPLOY.md)**，支持：
1. **Sealos 国内容器云**（国内直连极速、免备案、自带 HTTPS、持久化存储卷）；
2. **阿里云 / 腾讯云轻量服务器 + Docker Compose + Caddy 自动 HTTPS**（零休眠、最稳定）。
